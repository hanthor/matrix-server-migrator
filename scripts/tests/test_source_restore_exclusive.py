"""The exclusive restore guard must fail closed on any live ESS target writer."""
import importlib.util
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'source-restore/exclusive.py'
spec = importlib.util.spec_from_file_location('source_restore_exclusive', SCRIPT)
exclusive = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exclusive)

STOPPED = {'spec': {'replicas': 0}, 'status': {}}


def pod(phase='Succeeded', claim=None, job_owner=None, states=None, key='containerStatuses'):
    """Build a pod; `states` is a list of container state dicts reported under `key`."""
    volumes = [{'persistentVolumeClaim': {'claimName': claim}}] if claim else []
    owners = [{'kind': 'Job', 'name': job_owner}] if job_owner else []
    statuses = [{'state': s} for s in (states if states is not None else [{'terminated': {}}])]
    return {'metadata': {'ownerReferences': owners},
            'spec': {'volumes': volumes},
            'status': {'phase': phase, key: statuses}}


class ValidateTests(unittest.TestCase):
    def test_returns_sanitized_verdict_when_everything_is_stopped(self):
        verdict = exclusive.validate(None, STOPPED, [])
        self.assertEqual(verdict, {
            'namespace': 'ess', 'import_job': 'ess-spindle-import-fresh',
            'import_job_absent': True, 'runtime_deployment': 'ess-spindle',
            'runtime_replicas': 0, 'target_pvc': 'ess-spindle-data', 'target_writer_pods': 0})

    def test_any_present_import_job_is_rejected(self):
        for job in ({}, {'spec': {'suspend': True}}, {'status': {'succeeded': 1}}):
            with self.subTest(job=job):
                with self.assertRaisesRegex(RuntimeError, 'import Job absent'):
                    exclusive.validate(job, STOPPED, [])

    def test_missing_runtime_deployment_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'replicas zero'):
            exclusive.validate(None, None, [])

    def test_desired_replicas_must_be_zero(self):
        for deployment in ({'spec': {'replicas': 1}}, {'spec': {}}, {}):
            with self.subTest(deployment=deployment):
                with self.assertRaisesRegex(RuntimeError, 'replicas zero'):
                    exclusive.validate(None, deployment, [])

    def test_any_reported_live_replica_count_is_rejected(self):
        for key in ('replicas', 'readyReplicas', 'availableReplicas', 'updatedReplicas'):
            with self.subTest(key=key):
                deployment = {'spec': {'replicas': 0}, 'status': {key: 1}}
                with self.assertRaisesRegex(RuntimeError, 'fully stopped'):
                    exclusive.validate(None, deployment, [])

    def test_running_pod_mounting_target_pvc_is_rejected(self):
        running = pod('Running', claim='ess-spindle-data', states=[{'running': {}}])
        with self.assertRaisesRegex(RuntimeError, 'able to open ESS target data'):
            exclusive.validate(None, STOPPED, [running])

    def test_pod_owned_by_import_job_is_rejected_even_without_the_pvc(self):
        owned = pod('Pending', job_owner='ess-spindle-import-fresh', states=[{'waiting': {}}])
        with self.assertRaisesRegex(RuntimeError, 'able to open ESS target data'):
            exclusive.validate(None, STOPPED, [owned])

    def test_pod_without_reported_containers_is_not_terminal(self):
        # A Succeeded phase alone is not trusted: no container statuses means nothing proves it stopped.
        unknown = pod('Succeeded', claim='ess-spindle-data', states=[])
        with self.assertRaisesRegex(RuntimeError, 'able to open ESS target data'):
            exclusive.validate(None, STOPPED, [unknown])

    def test_phase_must_be_succeeded_or_failed(self):
        terminating = pod('Running', claim='ess-spindle-data', states=[{'terminated': {}}])
        with self.assertRaisesRegex(RuntimeError, 'able to open ESS target data'):
            exclusive.validate(None, STOPPED, [terminating])

    def test_every_container_kind_must_be_terminated(self):
        for key in ('initContainerStatuses', 'ephemeralContainerStatuses'):
            with self.subTest(key=key):
                alive = pod('Succeeded', claim='ess-spindle-data')
                alive['status'][key] = [{'state': {'running': {}}}]
                with self.assertRaisesRegex(RuntimeError, 'able to open ESS target data'):
                    exclusive.validate(None, STOPPED, [alive])

    def test_terminal_target_pods_are_ignored(self):
        for phase in ('Succeeded', 'Failed'):
            with self.subTest(phase=phase):
                done = pod(phase, claim='ess-spindle-data')
                self.assertEqual(exclusive.validate(None, STOPPED, [done])['target_writer_pods'], 0)

    def test_unrelated_pods_are_ignored_whatever_their_state(self):
        other_claim = pod('Running', claim='something-else', states=[{'running': {}}])
        other_job = pod('Running', job_owner='another-job', states=[{'running': {}}])
        bare = {'metadata': {}, 'spec': {}, 'status': {}}
        exclusive.validate(None, STOPPED, [other_claim, other_job, bare])

    def test_ownership_requires_kind_job(self):
        impostor = pod('Running', states=[{'running': {}}])
        impostor['metadata']['ownerReferences'] = [{'kind': 'ReplicaSet', 'name': 'ess-spindle-import-fresh'}]
        exclusive.validate(None, STOPPED, [impostor])


class CheckTests(unittest.TestCase):
    KUBECTL = ['kubectl', '--context', 'ctx']
    JOB = ('job', 'ess-spindle-import-fresh')
    DEPLOYMENT = ('deployment', 'ess-spindle')
    PODS = ('pods', None)

    def healthy(self):
        return {
            self.JOB: b'',
            self.DEPLOYMENT: json.dumps(STOPPED).encode(),
            self.PODS: json.dumps({'items': []}).encode(),
        }

    def check(self, responses):
        """Run exclusive.check against canned kubectl output; an int is a failing exit code."""
        calls = []

        def run(command, **kwargs):
            calls.append((command, kwargs))
            self.assertEqual(command[:len(self.KUBECTL) + 3], self.KUBECTL + ['-n', 'ess', 'get'])
            rest = command[len(self.KUBECTL) + 3:]
            kind = rest[0]
            name = rest[1] if rest[1] != '-o' else None
            payload = responses[(kind, name)]
            if isinstance(payload, int):
                return subprocess.CompletedProcess(command, payload, stdout=b'')
            return subprocess.CompletedProcess(command, 0, stdout=payload)
        with patch.object(exclusive.subprocess, 'run', run):
            self.result = exclusive.check(self.KUBECTL)
        return calls

    def test_check_passes_with_job_absent_and_runtime_stopped(self):
        calls = self.check(self.healthy())
        self.assertTrue(self.result['import_job_absent'])
        self.assertEqual(len(calls), 3)

    def test_check_requests_json_with_a_timeout_and_tolerates_only_named_objects_being_absent(self):
        calls = self.check(self.healthy())
        for command, kwargs in calls:
            self.assertEqual(command[-3:-1] if '--ignore-not-found=true' in command else command[-2:], ['-o', 'json'])
            self.assertEqual(kwargs['timeout'], 60)
            self.assertEqual(kwargs['stderr'], subprocess.DEVNULL)
        ignoring = {c[0][len(self.KUBECTL) + 3] for c in calls if '--ignore-not-found=true' in c[0]}
        self.assertEqual(ignoring, {'job', 'deployment'})

    def test_present_job_fails_the_check(self):
        responses = self.healthy()
        responses[self.JOB] = b'{"kind": "Job"}'
        with self.assertRaisesRegex(RuntimeError, 'import Job absent'):
            self.check(responses)

    def test_kubectl_failure_fails_closed(self):
        for failing in (self.JOB, self.DEPLOYMENT, self.PODS):
            with self.subTest(failing=failing):
                responses = self.healthy()
                responses[failing] = 1
                with self.assertRaisesRegex(RuntimeError, 'inspection failed'):
                    self.check(responses)

    def test_missing_deployment_fails_the_check(self):
        responses = self.healthy()
        responses[self.DEPLOYMENT] = b'  \n'
        with self.assertRaisesRegex(RuntimeError, 'replicas zero'):
            self.check(responses)

    def test_running_target_pod_listed_by_kubectl_fails_the_check(self):
        responses = self.healthy()
        running = pod('Running', claim='ess-spindle-data', states=[{'running': {}}])
        responses[self.PODS] = json.dumps({'items': [running]}).encode()
        with self.assertRaisesRegex(RuntimeError, 'able to open ESS target data'):
            self.check(responses)


if __name__ == '__main__':
    unittest.main()
