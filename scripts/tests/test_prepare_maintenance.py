"""prepare-maintenance.py builds the ingress switch/restore patches and the maintenance resources."""
import copy
import hashlib
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

import yaml

CUTOVER = Path(__file__).resolve().parents[1] / 'production-cutover'
SCRIPT = CUTOVER / 'prepare-maintenance.py'
SERVER = CUTOVER / 'maintenance-server.py'
BACKEND = '/spec/rules/{}/http/paths/{}/backend/service'


def ingress(name, uid, services, host_prefix):
    """One rule per service name, one path each; hosts are unique per rule."""
    rules = [{'host': f'{host_prefix}{i}.example.test',
              'http': {'paths': [{'path': f'/p{i}', 'backend': {'service': {'name': svc, 'port': {'number': 80}}}}]}}
             for i, svc in enumerate(services)]
    return {'metadata': {'name': name, 'uid': uid}, 'spec': {'rules': rules}}


def live_ingresses():
    """Eight routes on ess-synapse and seven on ess-matrix-authentication-service: the 15 the script demands."""
    return {'items': [
        ingress('ess-synapse', 'uid-syn', ['ess-synapse'] * 8, 'syn'),
        ingress('ess-matrix-authentication-service', 'uid-mas', ['ess-matrix-authentication-service'] * 7, 'mas'),
        ingress('ess-other', 'uid-other', ['ess-element-web'], 'web'),
    ]}


def helm_manifest(ingresses):
    docs = [None, {'kind': 'Service', 'metadata': {'name': 'ess-synapse'}}]
    docs += [{'kind': 'Ingress', 'metadata': {'name': i['metadata']['name']}, 'spec': i['spec']}
             for i in ingresses['items']]
    return yaml.safe_dump_all(docs)


def apply_patch(doc, patch):
    """Minimal JSON Patch: test and replace on /-separated pointers, as the script emits."""
    doc = copy.deepcopy(doc)
    for op in patch:
        parts = [int(p) if p.isdigit() else p for p in op['path'].strip('/').split('/')]
        parent = doc
        for part in parts[:-1]:
            parent = parent[part]
        if op['op'] == 'test':
            if parent[parts[-1]] != op['value']:
                raise AssertionError(f"test failed at {op['path']}")
        elif op['op'] == 'replace':
            parent[parts[-1]] = op['value']
        else:
            raise AssertionError(op['op'])
    return doc


class PrepareMaintenanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.live = live_ingresses()
        self.helm = helm_manifest(self.live)
        self.out = self.tmp / 'out'

    def run_script(self, live=None, helm=None, out=None):
        ingresses = self.tmp / 'ingresses.json'
        manifest = self.tmp / 'helm.yaml'
        ingresses.write_text(json.dumps(self.live if live is None else live))
        manifest.write_text(self.helm if helm is None else helm)
        return subprocess.run(
            [sys.executable, '-B', str(SCRIPT), '--ingresses', str(ingresses), '--helm-manifest', str(manifest),
             '--output', str(out or self.out)],
            capture_output=True, text=True, timeout=60)

    def load(self, name):
        return json.loads((self.out / name).read_text())

    def test_writes_every_artifact_and_leaves_the_output_private(self):
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), sorted([
            'original-ingresses-private.json', 'maintenance-ingresses-private.json', 'resources.json', 'plan.json',
            'ess-synapse-maintenance.patch.json', 'ess-synapse-restore.patch.json',
            'ess-matrix-authentication-service-maintenance.patch.json',
            'ess-matrix-authentication-service-restore.patch.json']))
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o700)
        for p in self.out.iterdir():
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p.name)

    def test_plan_records_routes_hashes_and_that_nothing_was_applied(self):
        self.assertEqual(self.run_script().returncode, 0)
        plan = self.load('plan.json')
        self.assertEqual(len(plan['routes']), 15)
        self.assertEqual(sum(r['source_service'] == 'ess-synapse' for r in plan['routes']), 8)
        self.assertEqual(plan['routes'][0], {'ingress': 'ess-synapse', 'host': 'syn0.example.test',
                                             'path': '/p0', 'source_service': 'ess-synapse'})
        self.assertEqual(plan['source_services'], ['ess-matrix-authentication-service', 'ess-synapse'])
        self.assertIs(plan['production_changes_applied'], False)
        self.assertIs(plan['helm_specs_match'], True)
        self.assertEqual(plan['deployment_replicas'], 0)
        self.assertEqual(plan['script_sha256'], hashlib.sha256(SERVER.read_text().encode()).hexdigest())
        self.assertEqual(plan['original_snapshot_sha256'],
                         hashlib.sha256((self.tmp / 'ingresses.json').read_bytes()).hexdigest())
        self.assertEqual(plan['helm_desired_manifest_sha256'],
                         hashlib.sha256((self.tmp / 'helm.yaml').read_bytes()).hexdigest())
        self.assertEqual([p['ingress'] for p in plan['patches']],
                         ['ess-synapse', 'ess-matrix-authentication-service'])
        self.assertEqual(plan['patches'][0], {'ingress': 'ess-synapse', 'uid': 'uid-syn',
                                              'switch_patch': 'ess-synapse-maintenance.patch.json',
                                              'restore_patch': 'ess-synapse-restore.patch.json'})

    def test_switch_patch_guards_uid_and_spec_then_swaps_each_source_backend(self):
        self.assertEqual(self.run_script().returncode, 0)
        patch = self.load('ess-synapse-maintenance.patch.json')
        spec = self.live['items'][0]['spec']
        self.assertEqual(patch[:2], [{'op': 'test', 'path': '/metadata/uid', 'value': 'uid-syn'},
                                     {'op': 'test', 'path': '/spec', 'value': spec}])
        self.assertEqual(len(patch), 2 + 2 * 8)
        replacement = {'name': 'ess-spindle-maintenance', 'port': {'name': 'http'}}
        self.assertEqual(patch[2:4], [
            {'op': 'test', 'path': BACKEND.format(0, 0), 'value': spec['rules'][0]['http']['paths'][0]['backend']['service']},
            {'op': 'replace', 'path': BACKEND.format(0, 0), 'value': replacement}])

    def test_switch_then_restore_round_trips_the_live_ingress(self):
        self.assertEqual(self.run_script().returncode, 0)
        targets = {i['metadata']['name']: i for i in self.load('maintenance-ingresses-private.json')['items']}
        for live in self.live['items'][:2]:
            name = live['metadata']['name']
            switched = apply_patch(live, self.load(name + '-maintenance.patch.json'))
            self.assertEqual(switched, targets[name])
            for rule in switched['spec']['rules']:
                self.assertEqual(rule['http']['paths'][0]['backend']['service']['name'], 'ess-spindle-maintenance')
            self.assertEqual(apply_patch(switched, self.load(name + '-restore.patch.json')), live)

    def test_restore_patch_refuses_an_ingress_that_was_not_switched(self):
        self.assertEqual(self.run_script().returncode, 0)
        restore = self.load('ess-synapse-restore.patch.json')
        with self.assertRaises(AssertionError):
            apply_patch(self.live['items'][0], restore)

    def test_ingress_without_a_source_backend_is_left_alone(self):
        self.assertEqual(self.run_script().returncode, 0)
        names = [i['metadata']['name'] for i in self.load('maintenance-ingresses-private.json')['items']]
        self.assertEqual(names, ['ess-synapse', 'ess-matrix-authentication-service'])
        self.assertFalse((self.out / 'ess-other-maintenance.patch.json').exists())
        self.assertEqual(self.load('original-ingresses-private.json'), self.live)

    def test_unreviewed_non_source_ingress_missing_from_helm_is_not_an_error(self):
        helm = helm_manifest({'items': self.live['items'][:2]})
        self.assertEqual(self.run_script(helm=helm).returncode, 0)

    def test_deployment_is_scaled_to_zero_pinned_and_hardened(self):
        self.assertEqual(self.run_script().returncode, 0)
        cm, service, deployment = self.load('resources.json')['items']
        self.assertTrue(cm['immutable'])
        self.assertEqual(cm['data']['server.py'], SERVER.read_text())
        self.assertEqual(service['spec']['ports'][0]['port'], 8008)
        spec = deployment['spec']
        self.assertEqual(spec['replicas'], 0)
        pod = spec['template']['spec']
        container = pod['containers'][0]
        self.assertRegex(container['image'], r'@sha256:[0-9a-f]{64}$')
        self.assertIs(pod['automountServiceAccountToken'], False)
        self.assertIs(pod['securityContext']['runAsNonRoot'], True)
        self.assertIs(container['securityContext']['readOnlyRootFilesystem'], True)
        self.assertIs(container['securityContext']['allowPrivilegeEscalation'], False)
        self.assertEqual(container['securityContext']['capabilities'], {'drop': ['ALL']})
        self.assertEqual(spec['selector']['matchLabels'], service['spec']['selector'])
        self.assertEqual(spec['template']['metadata']['labels'], service['spec']['selector'])

    def test_public_hosts_env_is_the_sorted_set_of_switched_hosts(self):
        self.assertEqual(self.run_script().returncode, 0)
        env = self.load('resources.json')['items'][2]['spec']['template']['spec']['containers'][0]['env']
        hosts = env[0]['value'].split(',')
        self.assertEqual(env[0]['name'], 'PUBLIC_HOSTS')
        self.assertEqual(hosts, sorted(hosts))
        self.assertEqual(len(hosts), 15)
        self.assertIn('syn0.example.test', hosts)
        self.assertNotIn('web0.example.test', hosts)

    def test_live_spec_drifted_from_helm_is_rejected(self):
        drifted = live_ingresses()
        drifted['items'][0]['spec']['rules'][0]['host'] = 'drift.example.test'
        r = self.run_script(helm=helm_manifest(drifted))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('live ingress spec differs from reviewed Helm desired state', r.stderr)
        self.assertFalse((self.out / 'plan.json').exists())

    def test_switched_ingress_absent_from_helm_is_rejected(self):
        helm = helm_manifest({'items': self.live['items'][1:]})
        r = self.run_script(helm=helm)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('live ingress spec differs', r.stderr)

    def test_a_non_ingress_helm_document_does_not_count_as_a_match(self):
        docs = [d for d in yaml.safe_load_all(self.helm) if not (d and d.get('kind') == 'Ingress'
                                                                    and d['metadata']['name'] == 'ess-synapse')]
        r = self.run_script(helm=yaml.safe_dump_all(docs))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('live ingress spec differs', r.stderr)

    def test_route_count_other_than_fifteen_is_rejected(self):
        live = live_ingresses()
        live['items'][0]['spec']['rules'].pop()
        r = self.run_script(live=live, helm=helm_manifest(live))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('unexpected source ingress routing shape', r.stderr)
        self.assertFalse((self.out / 'plan.json').exists())

    def test_missing_source_ingress_is_rejected(self):
        live = live_ingresses()
        del live['items'][1]
        r = self.run_script(live=live, helm=helm_manifest(live))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('unexpected source ingress routing shape', r.stderr)

    def test_extra_source_ingress_is_rejected(self):
        live = live_ingresses()
        live['items'].append(ingress('ess-extra', 'uid-x', ['ess-synapse'], 'x'))
        r = self.run_script(live=live, helm=helm_manifest(live))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('unexpected source ingress routing shape', r.stderr)

    def test_existing_output_directory_is_never_reused(self):
        self.out.mkdir()
        (self.out / 'keep.txt').write_text('keep')
        r = self.run_script()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('FileExistsError', r.stderr)
        self.assertEqual([p.name for p in self.out.iterdir()], ['keep.txt'])


if __name__ == '__main__':
    unittest.main()
