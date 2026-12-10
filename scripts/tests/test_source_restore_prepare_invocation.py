"""prepare-invocation.py turns a completed capture into a reviewable restore script and never runs it."""
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/source-restore/prepare-invocation.py'
PREFIX = 'postgres/spindle-cutover/capture-1'
MARKER_KEY = PREFIX + '/source/CAPTURE-COMPLETE.json'
RESTORE_MARKERS_KEY = PREFIX + '/source/source-restore-markers.json'


def verified(key):
    return {'key': key, 'full_object_reread_verified': True, 'overwrite_prevented': True}


def write_capture(directory, reports=None, manifest=None):
    """Write a valid capture directory, optionally replacing objects.json or manifest.json."""
    if reports is None:
        reports = [verified(MARKER_KEY), verified(PREFIX + '/source/synapse.dump')]
    if manifest is None:
        manifest = {'status': 'capture_complete_restore_pending', 'full_local_spool': False,
                    'objects': [{'key': RESTORE_MARKERS_KEY}]}
    (directory / 'objects.json').write_text(json.dumps(reports))
    (directory / 'manifest.json').write_text(json.dumps(manifest))


class PrepareInvocationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.capture = self.tmp / 'work' / 'capture'
        self.capture.mkdir(parents=True)
        self.out = self.tmp / 'out' / 'restore.sh'

    def run_script(self, *extra, capture=None):
        argv = [sys.executable, str(SCRIPT), '--capture-directory', str(capture or self.capture),
                '--output-script', str(self.out), *extra]
        return subprocess.run(argv, capture_output=True, text=True, timeout=30)

    def command_line(self):
        """The shell-split `exec ...` line of the generated script."""
        exec_line = [line for line in self.out.read_text().splitlines() if line.startswith('exec ')]
        self.assertEqual(len(exec_line), 1)
        return shlex.split(exec_line[0])[1:]

    def assert_rejected(self, result):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Restore invocation preparation failed', result.stderr)
        self.assertIn('no cluster action executed', result.stderr)
        self.assertFalse(self.out.exists())

    def test_writes_private_script_and_reports_what_it_prepared(self):
        write_capture(self.capture)
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        suffix = summary['synapse_database'].removeprefix('spindle_restore_synapse_')
        self.assertEqual(len(suffix), 16)
        self.assertEqual(summary['mas_database'], 'spindle_restore_mas_' + suffix)
        self.assertEqual(summary['prepared'], True)
        self.assertEqual(summary['executed'], False)
        self.assertEqual(summary['prefix'], PREFIX)
        self.assertEqual(summary['script'], str(self.out))
        self.assertEqual(summary['restore_output'],
                         str(self.capture.parent / ('source-restore-proof-' + suffix)))
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o700)
        text = self.out.read_text()
        self.assertTrue(text.startswith('#!/bin/sh\nset -eu\numask 077\n'))
        self.assertIn('root owns execution', text)

    def test_generated_command_pins_the_capture_and_defaults(self):
        write_capture(self.capture)
        summary = json.loads(self.run_script().stdout)
        suffix = summary['synapse_database'].removeprefix('spindle_restore_synapse_')
        argv = self.command_line()
        self.assertEqual(argv[0:2], ['/usr/bin/env',
                                     'PATH=/home/linuxbrew/.linuxbrew/bin:/home/ubuntu/.local/bin:/usr/local/bin:/usr/bin:/bin'])
        self.assertEqual(argv[2], '/usr/bin/python3')
        self.assertEqual(Path(argv[3]), SCRIPT.with_name('verify.py'))
        options = dict(zip(argv[4::2], argv[5::2]))
        self.assertEqual(options, {
            '--kubeconfig': '/home/ubuntu/.kube/config-aws-migration',
            '--context': 'admin@aws-migration',
            '--prefix': PREFIX,
            '--capture-reports': str(self.capture.resolve() / 'objects.json'),
            '--uploader': 'spindle-cutover-stream-upload-v2',
            '--pg-pod': 'source-backup-restore-pg16-node12',
            '--expected-pg-node': 'ip-10-20-1-12',
            '--concurrent-reserve-bytes': str(8589934592),
            '--floor-bytes': str(24 * 1024 ** 3),
            '--suffix': suffix,
            '--output': summary['restore_output'],
        })
        self.assertNotIn('--exclusive-restore', argv)

    def test_overrides_are_passed_through(self):
        write_capture(self.capture)
        proof = self.tmp / 'proof'
        result = self.run_script('--restore-output', str(proof), '--kubeconfig', '/k/config',
                                 '--context', 'ctx', '--pg-pod', 'pg-x', '--expected-pg-node', 'node-9',
                                 '--concurrent-reserve-bytes', '1', '--floor-bytes', '2')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['restore_output'], str(proof))
        argv = self.command_line()
        options = dict(zip(argv[4::2], argv[5::2]))
        self.assertEqual(options['--output'], str(proof))
        self.assertEqual(options['--kubeconfig'], '/k/config')
        self.assertEqual(options['--context'], 'ctx')
        self.assertEqual(options['--pg-pod'], 'pg-x')
        self.assertEqual(options['--expected-pg-node'], 'node-9')
        self.assertEqual(options['--concurrent-reserve-bytes'], '1')
        self.assertEqual(options['--floor-bytes'], '2')

    def test_exclusive_restore_appends_importer_flags(self):
        write_capture(self.capture)
        self.assertEqual(self.run_script('--exclusive-restore', '--importer-pod', 'imp-1').returncode, 0)
        self.assertEqual(self.command_line()[-3:], ['--exclusive-restore', '--importer-pod', 'imp-1'])

    def test_exclusive_restore_defaults_the_importer_pod(self):
        write_capture(self.capture)
        self.assertEqual(self.run_script('--exclusive-restore').returncode, 0)
        self.assertEqual(self.command_line()[-3:], ['--exclusive-restore', '--importer-pod', 'migrator-import'])

    def test_suffix_is_fresh_for_every_preparation(self):
        write_capture(self.capture)
        first = json.loads(self.run_script().stdout)['synapse_database']
        self.out.unlink()
        second = json.loads(self.run_script().stdout)['synapse_database']
        self.assertNotEqual(first, second)

    def test_shell_metacharacters_in_arguments_are_quoted(self):
        write_capture(self.capture)
        hostile = 'ctx; touch /tmp/pwned $(id)'
        self.assertEqual(self.run_script('--context', hostile).returncode, 0)
        self.assertIn(hostile, self.command_line())

    def test_output_script_parent_directories_are_created(self):
        write_capture(self.capture)
        self.out = self.tmp / 'a' / 'b' / 'restore.sh'
        self.assertEqual(self.run_script().returncode, 0)
        self.assertTrue(self.out.is_file())

    def test_existing_output_script_is_never_overwritten(self):
        write_capture(self.capture)
        self.out.parent.mkdir(parents=True)
        self.out.write_text('keep me')
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('FileExistsError', result.stderr)
        self.assertEqual(self.out.read_text(), 'keep me')

    def test_existing_restore_output_is_rejected(self):
        write_capture(self.capture)
        proof = self.tmp / 'proof'
        proof.mkdir()
        self.assert_rejected(self.run_script('--restore-output', str(proof)))

    def test_missing_capture_directory_is_rejected(self):
        self.assert_rejected(self.run_script(capture=self.tmp / 'absent'))

    def test_missing_objects_report_is_rejected(self):
        self.assert_rejected(self.run_script())

    def test_requires_exactly_one_completion_marker(self):
        for reports in ([verified(PREFIX + '/source/synapse.dump')],
                        [verified(MARKER_KEY), verified('postgres/spindle-cutover/other/source/CAPTURE-COMPLETE.json')]):
            with self.subTest(markers=len(reports)):
                write_capture(self.capture, reports=reports)
                self.assert_rejected(self.run_script())

    def test_marker_must_be_reread_and_overwrite_protected(self):
        for field in ('full_object_reread_verified', 'overwrite_prevented'):
            for value in (False, None, 'yes'):
                with self.subTest(field=field, value=value):
                    marker = verified(MARKER_KEY)
                    marker[field] = value
                    write_capture(self.capture, reports=[marker])
                    self.assert_rejected(self.run_script())

    def test_marker_key_must_live_under_the_cutover_prefix(self):
        for key in ('elsewhere/capture-1/source/CAPTURE-COMPLETE.json',
                    'postgres/spindle-cutover/../escape/source/CAPTURE-COMPLETE.json'):
            with self.subTest(key=key):
                write_capture(self.capture, reports=[verified(key)])
                self.assert_rejected(self.run_script())

    def test_manifest_must_be_capture_complete_restore_pending(self):
        markers = [{'key': RESTORE_MARKERS_KEY}]
        for manifest in ({'status': 'capture_started', 'full_local_spool': False, 'objects': markers},
                         {'status': 'capture_complete_restore_pending', 'full_local_spool': True, 'objects': markers},
                         {'status': 'capture_complete_restore_pending', 'full_local_spool': False,
                          'objects': [{'key': PREFIX + '/source/other.json'}]}):
            with self.subTest(manifest=manifest):
                write_capture(self.capture, manifest=manifest)
                self.assert_rejected(self.run_script())

    def test_manifest_missing_a_required_field_is_rejected(self):
        write_capture(self.capture, manifest={'status': 'capture_complete_restore_pending'})
        self.assert_rejected(self.run_script())

    def test_unparseable_capture_files_are_rejected_without_leaking_contents(self):
        write_capture(self.capture)
        (self.capture / 'objects.json').write_text('secret-token {not json')
        result = self.run_script()
        self.assert_rejected(result)
        self.assertNotIn('secret-token', result.stderr)


if __name__ == '__main__':
    unittest.main()
