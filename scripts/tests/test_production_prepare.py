"""prepare.py rewrites the live HAProxy config only after proving the source topology is the one it expects."""
import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / 'production-cutover/prepare.py'
spec = importlib.util.spec_from_file_location('production_prepare', SCRIPT)
prepare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prepare)

OLD_MAIN = '_synapse-http._tcp.ess-synapse-main.ess.svc.cluster.local.'
OLD_SLIDING = '_synapse-http._tcp.ess-synapse-sliding-sync.ess.svc.cluster.local.'
NEW = '_synapse-http._tcp.ess-spindle.ess.svc.cluster.local.'

HAPROXY = f"""global
  log stdout format raw local0

defaults
  mode http

frontend http
  bind *:8008
  default_backend synapse-main

backend synapse-main
  http-check send meth GET uri /health
  server-template main 1-5 {OLD_MAIN}:8008 check

backend synapse-main-failover
  http-check send meth GET uri /health
  server-template failover 1-5 {OLD_MAIN}:8008 check backup

backend synapse-sliding-sync
  http-check send meth GET uri /health
  server-template sliding 1-5 {OLD_SLIDING}:8008 check

backend synapse-other
  http-check send meth GET uri /health
  server-template other 1-5 {OLD_MAIN}:8008 check

listen stats
  server-template stats 1 {OLD_MAIN}:8008 check
"""


def workload(kind, name, uid, volumes=None, replicas=1):
    return {'kind': kind, 'metadata': {'name': name, 'uid': uid},
            'spec': {'replicas': replicas, 'template': {'spec': {
                'containers': [{'image': f'img/{name}:1'}], 'volumes': volumes or []}}},
            'status': {'readyReplicas': replicas}}


def cluster(haproxy=HAPROXY):
    return {
        'deploy,sts': {'items': [
            workload('Deployment', 'ess-synapse-main', 'uid-main', [
                {'secret': {'secretName': 'b-secret'}}, {'secret': {'secretName': 'a-secret'}},
                {'secret': {'secretName': 'a-secret'}}, {'configMap': {'name': 'cfg'}},
                {'persistentVolumeClaim': {'claimName': 'media'}}]),
            workload('StatefulSet', 'ess-haproxy', 'uid-haproxy'),
            workload('Deployment', 'ess-matrix-authentication-service', 'uid-mas'),
            workload('Deployment', 'ess-spindle', 'uid-spindle', replicas=0),
            workload('Deployment', 'ess-element-web', 'uid-web'),
            workload('Deployment', 'unrelated', 'uid-unrelated'),
        ]},
        'ingress ess-synapse': {'metadata': {'uid': 'uid-ingress'}, 'spec': {'rules': [
            {'host': 'matrix.example', 'http': {'paths': [
                {'path': '/_matrix', 'backend': {'service': {'name': 'ess-synapse'}}},
                {'path': '/_synapse', 'backend': {'service': {'name': 'ess-synapse'}}}]}}]}},
        'pvc synapse-media-preseed': {'metadata': {'name': 'synapse-media-preseed', 'uid': 'uid-pvc'},
                                      'spec': {'volumeName': 'pv-1'},
                                      'status': {'capacity': {'storage': '10Gi'}}},
        'cm ess-well-known-haproxy': {'data': {'client': json.dumps({'m.homeserver': {'base_url': 'https://m.example'}}),
                                               'server': json.dumps({'m.server': 'm.example:443'})}},
        'svc ess-synapse': {'spec': {'selector': {'app': 'ess-synapse'},
                                     'ports': [{'name': 'http', 'port': 8008}]}},
        'cm ess-haproxy': {'metadata': {'uid': 'uid-cm'}, 'data': {'haproxy.cfg': haproxy}},
    }


class PrepareTests(unittest.TestCase):
    def run_prepare(self, resources, output=None):
        """Runs main() against canned kubectl output; returns (output dir, stdout, kubectl argv list)."""
        calls = []

        def fake_kubectl(argv):
            calls.append(argv)
            return json.dumps(resources[' '.join(argv[argv.index('get') + 1:-2])]).encode()

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = Path(tmp.name) / 'pack' if output is None else output
        argv = ['prepare.py', '--kubeconfig', '/kube/config', '--context', 'prod', '--output', str(out)]
        stdout = io.StringIO()
        with mock.patch.object(sys, 'argv', argv), \
                mock.patch.object(prepare.subprocess, 'check_output', side_effect=fake_kubectl), \
                contextlib.redirect_stdout(stdout):
            prepare.main()
        return out, stdout.getvalue(), calls

    def read(self, out, name):
        return json.loads((out / name).read_text())

    def test_haproxy_candidate_repoints_only_the_three_required_backends(self):
        out, _, _ = self.run_prepare(cluster())
        candidate = (out / 'haproxy-candidate.cfg').read_text()
        before = (out / 'haproxy-before.cfg').read_text()
        self.assertEqual(before, HAPROXY)
        self.assertEqual(candidate.count(NEW), 3)
        self.assertEqual(candidate.count('meth GET uri /ready'), 3)
        # Untouched: the other backend, the listen block, and the frontend keep the source topology.
        self.assertIn(f'server-template other 1-5 {OLD_MAIN}:8008 check', candidate)
        self.assertIn(f'server-template stats 1 {OLD_MAIN}:8008 check', candidate)
        self.assertEqual(candidate.count('meth GET uri /health'), 1)
        self.assertIn(f'server-template sliding 1-5 {NEW}:8008 check', candidate)
        self.assertNotIn(OLD_SLIDING, candidate)
        # Nothing but the rewritten lines differs.
        changed = [(b, a) for b, a in zip(before.splitlines(), candidate.splitlines()) if b != a]
        self.assertEqual(len(changed), 6)

    def test_switch_and_rollback_patches_are_exact_inverses_guarded_by_uid(self):
        out, _, _ = self.run_prepare(cluster())
        switch = self.read(out, 'haproxy-switch.json')
        rollback = self.read(out, 'haproxy-rollback.json')
        candidate = (out / 'haproxy-candidate.cfg').read_text()
        self.assertEqual([op['op'] for op in switch], ['test', 'test', 'replace'])
        self.assertEqual(switch[0], {'op': 'test', 'path': '/metadata/uid', 'value': 'uid-cm'})
        self.assertEqual(switch[1]['value'], HAPROXY)
        self.assertEqual(switch[2], {'op': 'replace', 'path': '/data/haproxy.cfg', 'value': candidate})
        self.assertEqual(rollback[0], switch[0])
        self.assertEqual(rollback[1]['value'], candidate)
        self.assertEqual(rollback[2]['value'], HAPROXY)

    def test_inventory_records_hashes_counts_and_filters_workloads(self):
        out, _, _ = self.run_prepare(cluster())
        topology = self.read(out, 'topology.json')
        candidate = (out / 'haproxy-candidate.cfg').read_text()
        self.assertEqual(topology['haproxy'], {
            'uid': 'uid-cm',
            'before_sha256': hashlib.sha256(HAPROXY.encode()).hexdigest(),
            'after_sha256': hashlib.sha256(candidate.encode()).hexdigest(),
            'changes': {name: {'servers': 1, 'health_paths': 1} for name in
                        ('synapse-main', 'synapse-main-failover', 'synapse-sliding-sync')}})
        self.assertFalse(topology['production_changed'])
        self.assertEqual(topology['context'], 'prod')
        names = [w['name'] for w in topology['workloads']]
        self.assertEqual(names, ['ess-synapse-main', 'ess-haproxy', 'ess-matrix-authentication-service', 'ess-spindle'])
        main = topology['workloads'][0]
        self.assertEqual((main['kind'], main['uid'], main['replicas'], main['ready']), ('Deployment', 'uid-main', 1, 1))
        self.assertEqual(main['images'], ['img/ess-synapse-main:1'])
        self.assertEqual(main['secret_refs'], ['a-secret', 'b-secret'])
        self.assertEqual(main['config_refs'], ['cfg'])
        self.assertEqual(main['pvcs'], ['media'])
        self.assertEqual(topology['workloads'][3]['replicas'], 0)
        self.assertEqual(topology['ingress_uid'], 'uid-ingress')
        self.assertEqual([(r['host'], r['path']) for r in topology['routes']],
                         [('matrix.example', '/_matrix'), ('matrix.example', '/_synapse')])
        self.assertEqual(topology['media'], [{'name': 'synapse-media-preseed', 'uid': 'uid-pvc',
                                              'volume': 'pv-1', 'capacity': {'storage': '10Gi'}}])
        self.assertEqual(topology['well_known']['server'], {'m.server': 'm.example:443'})
        self.assertEqual(topology['front_service']['selector'], {'app': 'ess-synapse'})

    def test_workload_without_ready_status_reports_zero(self):
        resources = cluster()
        del resources['deploy,sts']['items'][0]['status']
        out, _, _ = self.run_prepare(resources)
        self.assertEqual(self.read(out, 'topology.json')['workloads'][0]['ready'], 0)

    def test_target_service_points_at_the_spindle_instance(self):
        out, _, _ = self.run_prepare(cluster())
        service = self.read(out, 'target-service.json')
        self.assertEqual(service['metadata'], {'name': 'ess-spindle', 'namespace': 'ess'})
        self.assertEqual(service['spec']['selector'], {'app.kubernetes.io/instance': 'ess-spindle'})
        self.assertEqual([p['port'] for p in service['spec']['ports']], [8008, 8080])

    def test_output_dir_is_private_and_stdout_reports_no_production_change(self):
        out, stdout, calls = self.run_prepare(cluster())
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o700)
        report = json.loads(stdout)
        self.assertFalse(report['production_changed'])
        self.assertEqual(report['output'], str(out))
        self.assertEqual(report['haproxy'], self.read(out, 'topology.json')['haproxy'])
        # Read-only: only `get`, always scoped to the requested kubeconfig, context and namespace.
        self.assertTrue(calls)
        for argv in calls:
            self.assertEqual(argv[:5], ['kubectl', '--kubeconfig', '/kube/config', '--context', 'prod'])
            self.assertEqual(argv[5:7], ['-n', 'ess'])
            self.assertEqual(argv[7], 'get')
            self.assertEqual(argv[-2:], ['-o', 'json'])

    def test_existing_output_dir_is_never_reused(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileExistsError):
                self.run_prepare(cluster(), output=Path(tmp))
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def refuses(self, haproxy, message):
        with self.assertRaises(SystemExit) as caught:
            self.run_prepare(cluster(haproxy))
        self.assertIn(message, str(caught.exception))

    def test_changed_source_backend_is_refused(self):
        self.refuses(HAPROXY.replace(OLD_SLIDING, '_synapse-http._tcp.something-else.ess.svc.cluster.local.'),
                     'Source backend changed')

    def test_sliding_sync_backend_pointing_at_the_main_service_is_refused(self):
        self.refuses(HAPROXY.replace(OLD_SLIDING, OLD_MAIN), 'Source backend changed')

    def test_unexpected_health_check_is_refused(self):
        self.refuses(HAPROXY.replace('http-check send meth GET uri /health',
                                     'http-check send meth HEAD uri /alive', 1),
                     'Unexpected backend health check')

    def test_missing_required_backend_is_refused(self):
        self.refuses(HAPROXY.replace('backend synapse-main-failover', 'backend renamed-failover'),
                     'Expected exactly three backend templates and health checks')

    def test_duplicate_server_template_is_refused(self):
        line = f'  server-template main 1-5 {OLD_MAIN}:8008 check\n'
        self.refuses(HAPROXY.replace(line, line + line, 1),
                     'Expected exactly three backend templates and health checks')

    def test_missing_health_check_is_refused(self):
        self.refuses(HAPROXY.replace('backend synapse-main\n  http-check send meth GET uri /health\n',
                                     'backend synapse-main\n', 1),
                     'Expected exactly three backend templates and health checks')

    def test_refusal_leaves_no_haproxy_artifacts(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = Path(tmp.name) / 'pack'
        with self.assertRaises(SystemExit):
            self.run_prepare(cluster(HAPROXY.replace(OLD_MAIN, 'x.invalid.', 1)), output=out)
        self.assertFalse((out / 'haproxy-switch.json').exists())
        self.assertFalse((out / 'haproxy-candidate.cfg').exists())


if __name__ == '__main__':
    unittest.main()
