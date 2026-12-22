"""check-maintenance.py guards the ingress switch patches and the maintenance deployment."""
import contextlib
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/production-cutover/check-maintenance.py'
PUBLIC_HOSTS = 'matrix.reilly.asia,auth.reilly.asia'
IMAGE = 'registry.example.test/maintenance@sha256:' + 'a' * 64

spec = importlib.util.spec_from_file_location('check_maintenance', SCRIPT)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


def ingress(name, uid, backend):
    return {
        'metadata': {'name': name, 'uid': uid},
        'spec': {
            'tls': [{'hosts': ['matrix.reilly.asia']}],
            'rules': [{'http': {'paths': [{'backend': {'service': {'name': backend}}}]}}],
        },
    }


BACKEND = '/spec/rules/0/http/paths/0/backend/service/name'
SWITCH = [
    {'op': 'test', 'path': '/metadata/uid', 'value': 'uid-1'},
    {'op': 'test', 'path': BACKEND, 'value': 'ess-synapse'},
    {'op': 'replace', 'path': BACKEND, 'value': 'maintenance'},
]
RESTORE = [
    {'op': 'test', 'path': BACKEND, 'value': 'maintenance'},
    {'op': 'replace', 'path': BACKEND, 'value': 'ess-synapse'},
]


def deployment():
    return {'kind': 'Deployment', 'spec': {'replicas': 0, 'template': {'spec': {
        'automountServiceAccountToken': False,
        'enableServiceLinks': False,
        'securityContext': {'runAsNonRoot': True},
        'volumes': [{'name': 'page', 'configMap': {'name': 'page'}}],
        'containers': [{
            'image': IMAGE,
            'env': [{'name': 'PUBLIC_HOSTS', 'value': PUBLIC_HOSTS}],
            'securityContext': {
                'readOnlyRootFilesystem': True,
                'allowPrivilegeEscalation': False,
                'capabilities': {'drop': ['ALL']},
            },
        }],
    }}}}


class ApplyTests(unittest.TestCase):
    def test_replace_changes_a_copy_and_leaves_the_input_untouched(self):
        original = ingress('matrix', 'uid-1', 'ess-synapse')
        before = copy.deepcopy(original)
        changed = check.apply(original, SWITCH)
        self.assertEqual(changed['spec']['rules'][0]['http']['paths'][0]['backend']['service']['name'], 'maintenance')
        self.assertEqual(original, before)
        self.assertEqual(changed['metadata'], before['metadata'])

    def test_inverse_restores_the_original_exactly(self):
        original = ingress('matrix', 'uid-1', 'ess-synapse')
        self.assertEqual(check.apply(check.apply(original, SWITCH), RESTORE), original)

    def test_failed_test_op_rejects_a_changed_object(self):
        with self.assertRaisesRegex(ValueError, 'guard rejected'):
            check.apply(ingress('matrix', 'replacement-object', 'ess-synapse'), SWITCH)
        with self.assertRaisesRegex(ValueError, 'guard rejected'):
            check.apply(ingress('matrix', 'uid-1', 'other-backend'), SWITCH)

    def test_inverse_is_rejected_on_a_route_that_is_not_in_maintenance(self):
        with self.assertRaisesRegex(ValueError, 'guard rejected'):
            check.apply(ingress('matrix', 'uid-1', 'ess-synapse'), RESTORE)

    def test_unknown_operation_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'unexpected patch operation'):
            check.apply({'a': 1}, [{'op': 'remove', 'path': '/a'}])
        with self.assertRaisesRegex(ValueError, 'unexpected patch operation'):
            check.apply({'a': 1}, [{'op': 'add', 'path': '/a', 'value': 2}])

    def test_pointer_escapes_and_list_indexes(self):
        document = {'a/b': {'c~d': [10, 20]}}
        patch = [
            {'op': 'test', 'path': '/a~1b/c~0d/1', 'value': 20},
            {'op': 'replace', 'path': '/a~1b/c~0d/1', 'value': 30},
        ]
        self.assertEqual(check.apply(document, patch), {'a/b': {'c~d': [10, 30]}})
        self.assertEqual(document, {'a/b': {'c~d': [10, 20]}})

    def test_ops_apply_in_order_so_a_guard_sees_earlier_replaces(self):
        patch = [
            {'op': 'replace', 'path': '/x', 'value': 2},
            {'op': 'test', 'path': '/x', 'value': 2},
        ]
        self.assertEqual(check.apply({'x': 1}, patch), {'x': 2})
        with self.assertRaises(ValueError):
            check.apply({'x': 1}, list(reversed(patch)))


class MainTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.switch = copy.deepcopy(SWITCH)
        self.deployment = deployment()
        self.plan = {
            'pinned_image': IMAGE,
            'routes': ['/_matrix'],
            'patches': [{'ingress': 'matrix', 'switch_patch': 'matrix-switch.json',
                         'restore_patch': 'matrix-restore.json'}],
        }
        umask = os.umask(0o022)
        self.addCleanup(os.umask, umask)

    def write(self):
        original = {'items': [ingress('matrix', 'uid-1', 'ess-synapse'),
                              ingress('well-known', 'uid-2', 'well-known')]}
        files = {
            'plan.json': self.plan,
            'original-ingresses-private.json': original,
            'matrix-switch.json': self.switch,
            'matrix-restore.json': RESTORE,
            'resources.json': {'items': [{'kind': 'ConfigMap'}, self.deployment]},
        }
        for name, body in files.items():
            (self.dir / name).write_text(json.dumps(body))

    def run_main(self):
        stdout = io.StringIO()
        with mock.patch.object(sys, 'argv', ['check-maintenance.py', str(self.dir)]), \
                contextlib.redirect_stdout(stdout):
            check.main()
        return stdout.getvalue()

    def container(self):
        return self.deployment['spec']['template']['spec']['containers'][0]

    def test_valid_artifacts_write_a_passing_report(self):
        self.write()
        printed = self.run_main()
        report = json.loads((self.dir / 'verification.json').read_text())
        self.assertEqual(json.loads(printed), report)
        self.assertTrue(report['passed'])
        self.assertFalse(report['production_changes_applied'])
        self.assertEqual(report['changed_ingresses'], 1)
        self.assertEqual(report['changed_service_paths'], 1)
        self.assertEqual([m['method'] for m in report['methods']],
                         ['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'TRACE', 'CONNECT', 'PROPFIND'])
        self.assertEqual({m['status'] for m in report['methods']}, {503})

    def test_switch_patch_without_a_uid_guard_is_rejected(self):
        del self.switch[0]
        self.write()
        with self.assertRaisesRegex(AssertionError, 'stale source guard accepted'):
            self.run_main()
        self.assertFalse((self.dir / 'verification.json').exists())

    def test_switch_patch_that_also_touches_metadata_is_rejected(self):
        self.switch.append({'op': 'replace', 'path': '/metadata/name', 'value': 'renamed'})
        self.write()
        with self.assertRaises(AssertionError):
            self.run_main()

    def test_deployment_that_is_not_at_zero_replicas_is_rejected(self):
        self.deployment['spec']['replicas'] = 1
        self.write()
        with self.assertRaises(AssertionError):
            self.run_main()

    def test_image_that_is_not_the_pinned_digest_is_rejected(self):
        self.container()['image'] = 'registry.example.test/maintenance:latest'
        self.plan['pinned_image'] = 'registry.example.test/maintenance:latest'
        self.write()
        with self.assertRaises(AssertionError):
            self.run_main()

    def test_secret_backed_env_is_rejected(self):
        self.container()['env'].append({'name': 'TOKEN', 'valueFrom': {'secretKeyRef': {'name': 's', 'key': 'k'}}})
        self.write()
        with self.assertRaises(AssertionError):
            self.run_main()

    def test_volume_that_is_not_a_plain_config_map_is_rejected(self):
        self.deployment['spec']['template']['spec']['volumes'].append(
            {'name': 'src', 'persistentVolumeClaim': {'claimName': 'synapse-media'}})
        self.write()
        with self.assertRaises(AssertionError):
            self.run_main()


if __name__ == '__main__':
    unittest.main()
