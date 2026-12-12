import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import patch

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
except ImportError:
    Ed25519PrivateKey = None

from bonit import update_feed as feed


class Response(io.BytesIO):
    status = 200

    def __init__(self, value, *, size=None):
        super().__init__(value)
        self.headers = Message()
        if size is not None:
            self.headers["Content-Length"] = str(size)


@unittest.skipUnless(Ed25519PrivateKey, "cryptography is required to exercise release signing")
class UpdateFeedTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.signer = Ed25519PrivateKey.generate()
        self.key = self.directory / "public.pem"
        self.key.write_bytes(self.signer.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
        ))
        self.feed = feed.ReleaseFeed(public_key_path=self.key)
        self.installer = self.directory / feed.INSTALLER_NAME
        self.installer.write_bytes(b"test installer bytes")
        self.releases = []
        self.assets = {}

    def release(self, tag, *, prerelease=False, draft=False, signed=True, manifest_changes=None):
        names = [feed.INSTALLER_NAME]
        if signed:
            names.extend([feed.MANIFEST_NAME, feed.SIGNATURE_NAME])
            manifest = feed.build_manifest(self.installer, tag, prerelease)
            if manifest_changes:
                body = json.loads(manifest)
                body.update(manifest_changes)
                manifest = json.dumps(body).encode("utf-8")
            self.assets[feed._asset_url(tag, feed.MANIFEST_NAME)] = manifest
            self.assets[feed._asset_url(tag, feed.SIGNATURE_NAME)] = base64.b64encode(
                self.signer.sign(manifest),
            )
        entry = {
            "tag_name": tag,
            "prerelease": prerelease,
            "draft": draft,
            "body": "Release notes\x00",
            "assets": [{
                "name": name,
                "state": "uploaded",
                "size": self.installer.stat().st_size,
                "browser_download_url": feed._asset_url(tag, name),
            } for name in names],
        }
        self.releases.append(entry)
        return entry

    def read(self, url, hosts, limit, deadline):
        if hosts == feed._API_HOSTS:
            return json.dumps(self.releases).encode("utf-8")
        return self.assets[url]

    def check(self, current="0.2.7", channel="stable"):
        with patch.object(self.feed, "_read", side_effect=self.read):
            return self.feed.check(current, channel)

    def test_selects_signed_newer_release_per_channel(self):
        self.release("v0.2.12", signed=False)
        self.release("v0.2.10")
        self.release("v0.2.9")
        self.release("v0.2.11-rc.2", prerelease=True)
        self.release("v0.2.11-rc.10", prerelease=True)
        self.release("v0.2.13", prerelease=True, draft=True)
        self.release("v0.2.7")
        stable = self.check()
        preview = self.check(channel="preview")
        self.assertEqual(stable.version, "0.2.10")
        self.assertEqual(preview.version, "0.2.11-rc.10")
        self.assertEqual(preview.notes, "Release notes")
        self.assertIsNone(self.check("0.2.11"))
        self.assertEqual(self.check("0.2.10", "preview").tag, "v0.2.11-rc.10")
        self.assertEqual(self.check("0.2.11-rc.10", "preview"), None)
        self.release("v0.2.11")
        self.assertEqual(self.check("0.2.11-rc.10", "preview").tag, "v0.2.11")
        self.release("v0.2.13", prerelease=True)
        self.assertEqual(self.check(channel="preview").tag, "v0.2.13")

    def test_matches_manifest_fields_and_verifies_exact_bytes(self):
        tag = "v0.2.8"
        self.release(tag, manifest_changes={"repository": "example/fork"})
        with self.assertRaises(feed.UpdateFeedError):
            self.check()
        self.releases.clear()
        self.release(tag, manifest_changes={"prerelease": True})
        with self.assertRaises(feed.UpdateFeedError):
            self.check()
        self.releases.clear()
        self.release(tag)
        self.assets[feed._asset_url(tag, feed.MANIFEST_NAME)] += b" "
        with self.assertRaises(feed.UpdateFeedError):
            self.check()

    def test_untrusted_or_partial_release_cannot_supply_installer(self):
        self.assertTrue(self.feed.trusted)
        self.key.unlink()
        self.assertFalse(self.feed.trusted)
        with self.assertRaises(feed.UpdateFeedError):
            self.check()
        self.key.write_bytes(self.signer.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
        ))
        entry = self.release("v0.2.8")
        entry["assets"].pop()
        with self.assertRaises(feed.UpdateFeedError):
            self.check()
        self.releases.clear()
        entry = self.release("v0.2.8")
        entry["assets"][0]["browser_download_url"] = "https://github.com.evil.example/setup.exe"
        with self.assertRaises(feed.UpdateFeedError):
            self.check()

    def test_download_size_and_hash_before_atomic_replace(self):
        self.release("v0.2.8")
        offer = self.check()
        destination = self.directory / "updates"
        original = self.installer.read_bytes()
        issued = [original, original[:-1], b"X" * len(original), original + b"x"]
        progress = []
        with patch.object(self.feed, "_open", side_effect=[Response(value) for value in issued]):
            path = self.feed.download(offer, destination, progress=progress.append)
            self.assertEqual(progress, [0, 99, 100])
            self.assertEqual(path, destination / feed.INSTALLER_NAME)
            self.assertEqual(path.read_bytes(), original)
            feed.verify_installer(path, offer)
            for value in issued[1:]:
                with self.subTest(value=value), self.assertRaises(feed.UpdateFeedError):
                    self.feed.download(offer, destination)
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(list(destination.iterdir()), [path])
        path.write_bytes(b"changed")
        with self.assertRaises(feed.UpdateFeedError):
            feed.verify_installer(path, offer)

    def test_redirect_host_checked_before_fetch(self):
        url = feed._asset_url("v0.2.8", feed.MANIFEST_NAME)
        for location in (
            "https://not-github.example/file",
            "http://github.com/file",
            "https://user@github.com/file",
            "https://github.com:444/file",
        ):
            with self.subTest(location=location):
                headers = Message()
                headers["Location"] = location
                response = urllib.error.HTTPError(url, 302, "", headers, io.BytesIO())
                with patch("urllib.request.build_opener") as build:
                    opener = build.return_value
                    opener.open.side_effect = response
                    with self.assertRaises(feed.UpdateFeedError):
                        self.feed._open(url, feed._ASSET_HOSTS, time.monotonic() + 10)
                    opener.open.assert_called_once()
                    request = opener.open.call_args.args[0]
                    self.assertIsNone(request.get_header("Authorization"))
        headers = Message()
        headers["Location"] = "https://release-assets.githubusercontent.com/github-production-release-asset/a"
        redirect = urllib.error.HTTPError(url, 302, "", headers, io.BytesIO())
        with patch("urllib.request.build_opener") as build:
            opener = build.return_value
            opener.open.side_effect = [redirect, Response(b"ok")]
            with self.feed._open(url, feed._ASSET_HOSTS, time.monotonic() + 10) as response:
                self.assertEqual(response.read(), b"ok")
            self.assertEqual(opener.open.call_args.args[0].full_url, headers["Location"])

    def test_signing_cli_works_and_rejects_mismatching_key(self):
        command = [
            sys.executable, str(Path(__file__).resolve().parents[1] / "packaging/windows/sign-update.py"),
            "--installer", str(self.installer), "--tag", "v0.2.8", "--prerelease", "false",
            "--public-key", str(self.key), "--output-dir", str(self.directory),
        ]
        env = dict(os.environ)
        for signer, exit_code in [(Ed25519PrivateKey.generate(), 1), (self.signer, 0)]:
            env["BONIT_UPDATE_SIGNING_KEY"] = signer.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode("ascii")
            result = subprocess.run(command, env=env, capture_output=True, timeout=20)
            self.assertEqual(result.returncode, exit_code, result.stderr.decode("utf-8"))
        manifest = (self.directory / feed.MANIFEST_NAME).read_bytes()
        signature = (self.directory / feed.SIGNATURE_NAME).read_bytes()
        self.signer.public_key().verify(base64.b64decode(signature), manifest)
        self.assertEqual(json.loads(manifest)["sha256"], hashlib.sha256(self.installer.read_bytes()).hexdigest())
