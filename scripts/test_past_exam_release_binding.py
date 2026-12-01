"""Exercise the receiver's exam binding with synthetic files and Docker metadata."""
import copy
import json
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import call, patch

import test_codex_activation as activation


def pins(ref, image, revision, importer):
    return dict(
        api_image=f'docker.cnb.cool/shukezhinao/edu-agent-cloud-build/api@sha256:{ref * 64}',
        api_image_id='sha256:' + image * 64,
        api_revision=revision * 40,
        importer_sha256=importer * 64,
    )


PREVIOUS = pins('a', 'b', 'c', 'd')
CANDIDATE = pins('e', 'f', '0', '1')
OTHER = pins('2', '3', '4', '5')
NONPINS = {'db_password': 'synthetic-password', 'owner_email': 'preflight@example.test'}


class ExamBindingTests(unittest.TestCase):
    def setUp(self):
        self.r = activation.load_receiver()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.r.EXAM_BINDING = Path(directory.name) / 'binding.json'
        self.r.EXAM_WORKER_LOCK = Path(directory.name) / 'worker.lock'
        self.r.EXAM_WORKER_LOCK.touch(mode=0o600)
        self.value = dict(version='0.0.155', buildSha=PREVIOUS['api_revision'])
        self.header = dict(version='0.0.156', sourceSha=CANDIDATE['api_revision'])
        self.receipt = dict(status='deployed', sourceSha=self.value['buildSha'], version=self.value['version'],
                            verification=dict(healthy=True, images=dict(api=dict(targetId=PREVIOUS['api_image_id']))))
        self.manifest = dict(images=dict(api=dict(tag=CANDIDATE['api_image'])))
        self.proof = dict(api=dict(targetId=CANDIDATE['api_image_id']))

    def api(self, binding, container='6'):
        r = self.r
        return dict(Id=container * 64, Image=binding['api_image_id'], State=dict(Running=True),
                    Config=dict(Image=binding['api_image'], Labels={
                        'com.docker.compose.project': r.PROJECT,
                        'com.docker.compose.service': 'api',
                        'org.opencontainers.image.revision': binding['api_revision'],
                    }), Mounts=[dict(Destination=r.EXAM_GATEWAY_MOUNT, Type='bind',
                                    Source=r.EXAM_GATEWAY_SOURCE, RW=False)])

    def digest_output(self, binding):
        return f"{binding['importer_sha256']}  {self.r.EXAM_IMPORTER}\n".encode()

    def prepare(self, api=None):
        before = {'api': self.api(PREVIOUS) if api is None else api}
        return self.r.prepare_exam_binding(self.value, before, self.header, self.manifest, self.proof)

    def test_prepare_uses_verified_immutable_identity_and_isolated_importer_hash(self):
        r = self.r
        with patch.object(r, 'read_state', return_value=self.receipt) as read_state, \
             patch.object(r, 'exam_config', return_value={**PREVIOUS, **NONPINS}), \
             patch.object(r, 'command', side_effect=[self.digest_output(PREVIOUS),
                                                     self.digest_output(CANDIDATE)]) as command, \
             patch.object(r, 'apply_exam_binding') as apply:
            self.assertEqual(self.prepare(), (PREVIOUS, CANDIDATE))
        read_state.assert_called_once_with('last-success.json')
        apply.assert_not_called()
        self.assertEqual(command.call_args_list, [
            call(r.DOCKER + ['exec', '6' * 64, '/usr/bin/sha256sum', r.EXAM_IMPORTER], timeout=15),
            call(r.DOCKER + ['run', '--rm', '--pull', 'never', '--network', 'none', '--read-only',
                             '--user', '65534:65534', '--cap-drop', 'ALL', '--security-opt',
                             'no-new-privileges', '--memory', '64m', '--pids-limit', '16', '--entrypoint',
                             '/usr/bin/env', CANDIDATE['api_image_id'], '/usr/bin/sha256sum',
                             r.EXAM_IMPORTER], timeout=15),
        ])

    def test_untrusted_receipt_or_running_image_refuses_before_hash_lock_or_write(self):
        r = self.r
        for receipt, live, reason in (
            ({**self.receipt, 'sourceSha': OTHER['api_revision']}, self.api(PREVIOUS),
             'EXAM_PREFLIGHT_PREVIOUS_RECEIPT_MISMATCH'),
            (self.receipt, {**self.api(PREVIOUS), 'Image': OTHER['api_image_id']},
             'EXAM_PREFLIGHT_RUNNING_API_MISMATCH'),
        ):
            with self.subTest(reason=reason), patch.object(r, 'read_state', return_value=receipt), \
                 patch.object(r, 'command') as command, patch.object(r.os, 'open') as open_file, \
                 patch.object(r, 'atomic') as atomic:
                with self.assertRaisesRegex(r.Refused, reason):
                    self.prepare(live)
                command.assert_not_called()
                open_file.assert_not_called()
                atomic.assert_not_called()

    def test_candidate_without_immutable_identity_never_starts_hash_sandbox(self):
        r = self.r
        self.manifest['images']['api']['tag'] = 'docker.cnb.cool/shukezhinao/edu-agent-cloud-build/api:latest'
        with patch.object(r, 'read_state', return_value=self.receipt), \
             patch.object(r, 'exam_config', return_value={**PREVIOUS, **NONPINS}), \
             patch.object(r, 'command', return_value=self.digest_output(PREVIOUS)) as command:
            with self.assertRaisesRegex(r.Refused, 'EXAM_PREFLIGHT_ARTIFACT_UNVERIFIED'):
                self.prepare()
        command.assert_called_once_with(r.DOCKER + ['exec', '6' * 64, '/usr/bin/sha256sum', r.EXAM_IMPORTER],
                                        timeout=15)

    def test_live_importer_mismatch_refuses_before_lock_or_write(self):
        r = self.r
        r.ops = types.SimpleNamespace(inspect=lambda: {'api': self.api(CANDIDATE)})
        with patch.object(r, 'command', return_value=self.digest_output(OTHER)), \
             patch.object(r.os, 'open') as open_file, patch.object(r, 'atomic') as atomic:
            with self.assertRaisesRegex(r.Refused, 'EXAM_PREFLIGHT_ARTIFACT_MISMATCH'):
                r.bind_exam_to_live(CANDIDATE, PREVIOUS)
        open_file.assert_not_called()
        atomic.assert_not_called()

    def test_no_gateway_mount_or_binding_is_a_noop(self):
        r = self.r
        api = {**self.api(PREVIOUS), 'Mounts': []}
        with patch.object(r, 'read_state') as read_state, patch.object(r, 'command') as command, \
             patch.object(r, 'exam_config') as config:
            self.assertIsNone(self.prepare(api))
        read_state.assert_not_called()
        command.assert_not_called()
        config.assert_not_called()

    def test_bad_or_missing_configured_mount_refuses(self):
        r = self.r
        r.EXAM_BINDING.touch(mode=0o600)
        mount = self.api(PREVIOUS)['Mounts'][0]
        for mounts in ([], [mount, mount], [{**mount, 'RW': True}], [{**mount, 'Source': '/synthetic'}],
                       [{**mount, 'Type': 'volume'}]):
            with self.subTest(mounts=mounts), patch.object(r, 'read_state') as read_state:
                with self.assertRaisesRegex(r.Refused, 'EXAM_PREFLIGHT_GATEWAY_MOUNT_CHANGED'):
                    self.prepare({**self.api(PREVIOUS), 'Mounts': mounts})
                read_state.assert_not_called()

    def test_compare_and_swap_preserves_nonpins_and_rebinds_restored_api(self):
        r = self.r
        path = r.EXAM_BINDING
        path.write_text(json.dumps({**PREVIOUS, **NONPINS}))
        state = {'api': self.api(CANDIDATE)}
        r.ops = types.SimpleNamespace(inspect=lambda: state)
        real_fstat = os.fstat

        def synthetic_owner(fd):
            return types.SimpleNamespace(st_mode=real_fstat(fd).st_mode, st_uid=0, st_gid=0)

        def importer(*_args, **_kwargs):
            return self.digest_output(CANDIDATE if state['api']['Image'] == CANDIDATE['api_image_id'] else PREVIOUS)

        with patch.object(r, 'command', side_effect=importer), \
             patch.object(r, 'exam_config', side_effect=lambda: json.loads(path.read_text())), \
             patch.object(r, 'atomic', side_effect=lambda target, data: target.write_text(json.dumps(data))) as atomic, \
             patch.object(r, 'sync_directory') as sync, patch.object(r.os, 'fstat', side_effect=synthetic_owner):
            r.bind_exam_to_live(CANDIDATE, PREVIOUS)
            r.bind_exam_to_live(CANDIDATE, PREVIOUS)
            self.assertEqual(json.loads(path.read_text()), {**CANDIDATE, **NONPINS})
            state['api'] = self.api(PREVIOUS, container='7')
            r.bind_exam_to_live(PREVIOUS, CANDIDATE)
            self.assertEqual(json.loads(path.read_text()), {**PREVIOUS, **NONPINS})

            path.write_text(json.dumps({**OTHER, **NONPINS}))
            with self.assertRaisesRegex(r.Refused, 'EXAM_PREFLIGHT_BINDING_CHANGED'):
                r.bind_exam_to_live(PREVIOUS, CANDIDATE)
            self.assertEqual(json.loads(path.read_text()), {**OTHER, **NONPINS})
        self.assertEqual(atomic.call_args_list, [call(path, {**CANDIDATE, **NONPINS}),
                                                call(path, {**PREVIOUS, **NONPINS})])
        self.assertEqual(sync.call_args_list, [call(path.parent), call(path.parent)])


class ReceiverDeploymentBindingTests(unittest.TestCase):
    def deploy(self, fail_after_binding):
        harness = activation.ActivationTests()
        harness.setUp()
        r = harness.receiver
        bound = PREVIOUS
        receipts = []

        def bind(expected, alternate):
            nonlocal bound
            self.assertEqual(bound, alternate)
            bound = expected

        def capture_receipt(receipt):
            if fail_after_binding and receipt['status'] == 'deployed':
                self.assertEqual(bound, CANDIDATE)
                raise r.Refused('POST_BIND_RECEIPT_INTERRUPTED')
            receipts.append(copy.deepcopy(receipt))

        with patch.object(r, 'prepare_exam_binding', return_value=(PREVIOUS, CANDIDATE)), \
             patch.object(r, 'bind_exam_to_live', side_effect=bind) as rebind, \
             patch.object(r, 'attach_timings', side_effect=capture_receipt):
            harness.deployment('write-receipt' if fail_after_binding else None)
        return receipts, rebind.call_args_list, bound

    def test_healthy_deploy_records_the_verified_binding(self):
        receipts, calls, bound = self.deploy(False)
        self.assertEqual(calls, [call(CANDIDATE, PREVIOUS)])
        self.assertEqual(bound, CANDIDATE)
        self.assertEqual(len(receipts), 1)
        self.assertIs(receipts[0]['verification']['pastExamPreflightBindingVerified'], True)

    def test_failure_after_binding_rebinds_previous_before_recording_restored_receipt(self):
        receipts, calls, bound = self.deploy(True)
        self.assertEqual(calls, [call(CANDIDATE, PREVIOUS), call(PREVIOUS, CANDIDATE)])
        self.assertEqual(bound, PREVIOUS)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]['causeCode'], 'POST_BIND_RECEIPT_INTERRUPTED')
        self.assertIs(receipts[0]['configurationRollbackSucceeded'], True)


if __name__ == '__main__':
    unittest.main()
