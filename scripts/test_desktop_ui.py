"""Production desktop renderer sign-off uses only receiver-owned keys."""
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import tencent_production as controller
from unittest.mock import patch


class DesktopUiTests(unittest.TestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[1] / 'server/tencent_receiver.py'
        spec = importlib.util.spec_from_file_location('test_ui_receiver', source)
        self.r = r = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(r)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        r.OPS = root = Path(temp.name).resolve()
        self.web = root/'web'
        self.folder = self.web/'desktop-ui'
        self.folder.mkdir(parents=True)
        self.key = root/'desktop-ui-ed25519.pem'
        self.openssl = shutil.which('openssl')
        subprocess.run([self.openssl, 'genpkey', '-algorithm', 'ED25519', '-out', self.key], check=True)
        public = subprocess.check_output([self.openssl, 'pkey', '-in', self.key, '-pubout', '-outform', 'DER'])
        self.header = dict(version='2.0.0', sourceSha='a'*40)
        self.data = b'index' + b'published'
        self.value = dict(version='2.0.0', buildSha='a'*40, format='skzn-desktop-ui-v1',
                          publicKey=base64.b64encode(public).decode(), storage='c'*64,
                          bytes=len(self.data), sha256=hashlib.sha256(self.data).hexdigest(),
                          indexBytes=5, indexHash=hashlib.sha256(b'index').hexdigest())
        self.pack = self.folder/(self.value['sha256']+'.pack')
        self.pack.write_bytes(self.data)
        self.request = self.folder/'request.json'
        self.request.write_text(json.dumps(self.value))
        self.pointer = self.folder/'manifest.json'
        self.argv = []

        def command(args, timeout):
            if args[0] == '/usr/bin/curl':
                self.assertEqual(args[-1], 'http://127.0.0.1:28080/desktop-ui/manifest.json')
                return self.pointer.read_bytes()
            self.assertEqual(args[0], '/usr/bin/openssl')
            self.argv.append(args[1])
            return subprocess.check_output([self.openssl, *args[1:]], timeout=timeout)

        r.command = command
        if os.geteuid() != 0:
            r.private = lambda path: self.assertEqual(path, self.key)
            r.atomic = lambda path, data: path.write_bytes(data)

    def test_preflight_rejects_an_old_receiver_without_attempting_a_release(self):
        source = self.r.OPS/'source'
        marker = source/'apps/desktop/main/desktop-ui/contract.json'
        controller.require_desktop_ui_signer(source, {})
        marker.parent.mkdir(parents=True)
        marker.write_text(json.dumps(dict(publicKey=self.value['publicKey'])))
        controller.require_desktop_ui_signer(source, {'desktopUiSigner': self.r.desktop_ui_signer()})
        with patch.object(controller, 'status'):
            for host in [{}, {'desktopUiSigner': 'other'}]:
                with self.assertRaises(controller.BuildPreflightFailure):
                    controller.require_desktop_ui_signer(source, host)

    def test_previous_releases_and_checked_staging_do_not_sign(self):
        r = self.r
        self.assertIsNone(r.desktop_ui_candidate(self.web/'old', self.header))
        r.publish_desktop_ui(self.web/'old', None)
        self.assertEqual(r.desktop_ui_candidate(self.web, self.header, incoming=True), self.request.read_bytes())
        self.assertEqual(self.argv, ['pkey'])
        self.assertFalse(self.pointer.exists())

    def test_public_pointer_signs_the_checked_bytes_and_resume_cannot_overwrite(self):
        r = self.r
        raw = r.desktop_ui_candidate(self.web, self.header, incoming=True)
        r.publish_desktop_ui(self.web, raw)
        envelope = json.loads(self.pointer.read_bytes())
        self.assertEqual(base64.b64decode(envelope['payload']), self.request.read_bytes())
        signature = r.OPS/'sig'
        signature.write_bytes(base64.b64decode(envelope['signature']))
        subprocess.run([self.openssl, 'pkeyutl', '-verify', '-rawin', '-inkey', self.key,
                        '-in', self.request, '-sigfile', signature], check=True, capture_output=True)
        self.assertEqual(self.pointer.stat().st_mode & 0o777, 0o644)
        r.publish_desktop_ui(self.web, raw)
        self.pointer.write_bytes(b'stale')
        with self.assertRaisesRegex(r.Refused, 'UI_SIGNATURE_COLLISION'):
            r.publish_desktop_ui(self.web, raw)
        self.assertEqual(self.pointer.read_bytes(), b'stale')

    def test_mutated_request_and_failed_readback_refuse_deployment(self):
        r = self.r
        raw = r.desktop_ui_candidate(self.web, self.header)
        self.request.write_bytes(raw + b' ')
        with self.assertRaisesRegex(r.Refused, 'UI_REQUEST_CHANGED'):
            r.publish_desktop_ui(self.web, raw)
        self.assertFalse(self.pointer.exists())
        self.request.write_bytes(raw)
        original = r.command
        with patch.object(r, 'command', side_effect=lambda args, timeout:
                          b'<html>' if args[0].endswith('curl') else original(args, timeout)):
            with self.assertRaisesRegex(r.Refused, 'UI_PUBLIC_MANIFEST_MISMATCH'):
                r.publish_desktop_ui(self.web, raw)

    def test_source_pack_signer_and_preexisting_pointer_are_checked_before_activation(self):
        r = self.r
        for key, value in [('buildSha', 'b'*40), ('version', '2.0.1'), ('indexHash', 'c'*64),
                           ('publicKey', 'other'), ('sha256', '../other')]:
            with self.subTest(key=key):
                self.request.write_text(json.dumps({**self.value, key: value}))
                with self.assertRaises(r.Refused):
                    r.desktop_ui_candidate(self.web, self.header, incoming=True)
        self.request.write_text(json.dumps(self.value))
        self.pointer.write_bytes(b'unsigned')
        with self.assertRaises(r.Refused):
            r.desktop_ui_candidate(self.web, self.header, incoming=True)
        self.pointer.unlink()
        self.pack.write_bytes(self.data[::-1])
        with self.assertRaisesRegex(r.Refused, 'UI_BUNDLE_MISMATCH'):
            r.desktop_ui_candidate(self.web, self.header, incoming=True)
        self.pack.write_bytes(self.data)
        self.key.unlink()
        with self.assertRaisesRegex(r.Refused, 'UI_SIGNER_MISSING'):
            r.desktop_ui_candidate(self.web, self.header, incoming=True)
        self.assertNotIn('pkeyutl', self.argv)


if __name__ == '__main__':
    unittest.main()
