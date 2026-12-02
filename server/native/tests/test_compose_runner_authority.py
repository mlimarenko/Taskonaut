import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from taskonaut.compose_runner_authority import (
    PUBLIC_AUTHORITY_NAME,
    READINESS_NAME,
    READINESS_SCHEMA,
    compose_identity,
    initialize,
    issue,
    prepare_authority,
    publish_authority,
    read_installation_readiness,
    read_public_readiness,
    readiness_document,
)
from taskonaut.runner_auth import RunnerAuthority
from taskonaut.runner_contracts import read_control_token


def owned(writable=(), uid=0):
    """Report every path root-owned and, except the named ones, not writable."""
    original = Path.stat
    writable = {Path(item) for item in writable}

    def stat(item, **kwargs):
        values = list(original(item, **kwargs))
        values[4] = uid
        if Path(item) not in writable:
            values[0] &= ~0o022
        return os.stat_result(values)

    return stat


def write_readiness(path, authority, issued_at, expires_at):
    path.write_text(json.dumps(readiness_document(authority, issued_at=issued_at, expires_at=expires_at)))


def read_ready(path, *, now=None):
    return read_installation_readiness(path, "taskonaut", now=now)


class ComposeRunnerAuthorityTest(unittest.TestCase):
    def test_persistent_authority_and_atomic_renewal(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "signer"
            directory.mkdir(mode=0o700)
            public = Path(root) / "public"
            public.mkdir(mode=0o755)
            projection = Path(root) / "worker-token"
            readiness = public / READINESS_NAME
            authority = initialize(directory, "taskonaut-installation:test", "worker:test")
            verifier = RunnerAuthority(**authority)
            with self.assertRaises(FileExistsError):
                initialize(directory, "other", "other")
            now = int(time.time())
            expiry = issue(directory, projection, readiness=readiness, now=now - 1)
            first = read_control_token(projection)
            self.assertEqual(verifier.verify(first), expiry)
            self.assertEqual(projection.stat().st_mode & 0o777, 0o644)
            self.assertEqual((directory / "signing-key.pem").stat().st_mode & 0o777, 0o600)
            document = json.loads(readiness.read_text())
            self.assertEqual(set(document), {"schema", "issuer", "subject", "issued_at", "expires_at"})
            self.assertEqual(document["schema"], READINESS_SCHEMA)
            self.assertEqual((document["issued_at"], document["expires_at"]), (now - 1, expiry))
            self.assertEqual(
                (document["issuer"], document["subject"]), ("taskonaut-installation:test", "worker:test")
            )
            self.assertEqual(readiness.stat().st_mode & 0o777, 0o644)
            self.assertNotIn(first, readiness.read_text())
            with self.assertRaises(ValueError):
                verifier.verify(readiness.read_text().strip())
            self.assertEqual(issue(directory, projection, readiness=readiness, now=now), expiry + 1)
            second = read_control_token(projection)
            self.assertNotEqual(first, second)
            self.assertEqual(verifier.verify(second), expiry + 1)
            self.assertEqual(json.loads(readiness.read_text())["expires_at"], expiry + 1)
            foreign = RunnerAuthority("other", authority["subject"], authority["jwks"])
            with self.assertRaises(ValueError):
                foreign.verify(second)
            issue(directory, projection, now=now - 601)
            with self.assertRaises(ValueError):
                verifier.verify(read_control_token(projection))

    def test_assertion_precedes_readiness(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "signer"
            directory.mkdir(mode=0o700)
            projection = Path(root) / "worker-token"
            authority = initialize(directory, "taskonaut-compose:test", "taskonaut-compose-worker:test")
            now = int(time.time())
            with self.assertRaises(FileNotFoundError):
                issue(directory, projection, readiness=Path(root) / "absent" / READINESS_NAME, now=now)
            self.assertEqual(RunnerAuthority(**authority).verify(read_control_token(projection)), now + 600)

    def test_rejects_non_private_signing_directory(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "signer"
            directory.mkdir(mode=0o755)
            with self.assertRaises(PermissionError):
                initialize(directory, "issuer", "worker")

    def test_prepare_authority_is_idempotent_and_never_replaces(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "signer"
            authority = prepare_authority(directory, "taskonaut")
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
            self.assertEqual((authority["issuer"], authority["subject"]), compose_identity("taskonaut"))
            snapshot = (directory / "signing-key.pem").read_bytes()
            self.assertEqual(prepare_authority(directory, "taskonaut"), authority)
            self.assertEqual((directory / "signing-key.pem").read_bytes(), snapshot)
            with self.assertRaises(ValueError):
                prepare_authority(directory, "other")
            self.assertEqual((directory / "signing-key.pem").read_bytes(), snapshot)
            partial = Path(root) / "partial"
            partial.mkdir(mode=0o700)
            (partial / "signing-key.pem").write_bytes(snapshot)
            with self.assertRaises(OSError):
                prepare_authority(partial, "taskonaut")
            self.assertFalse((partial / "authority.json").exists())

    def test_published_authority_is_public_immutable_and_loadable(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "signer"
            public = Path(root) / "public"
            authority = prepare_authority(directory, "taskonaut")
            path = publish_authority(directory, public)
            self.assertEqual(path, public / PUBLIC_AUTHORITY_NAME)
            published = json.loads(path.read_text())
            self.assertEqual(set(published), {"issuer", "subject", "jwks"})
            self.assertEqual(published, authority)
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            self.assertEqual(public.stat().st_mode & 0o777, 0o755)
            self.assertEqual(publish_authority(directory, public), path)
            with patch.object(Path, "stat", owned()):
                loaded = RunnerAuthority.load(path)
            self.assertEqual((loaded.issuer, loaded.subject), compose_identity("taskonaut"))
            path.write_text(json.dumps({"issuer": "other", "subject": "other", "jwks": {"keys": []}}))
            with self.assertRaises(FileExistsError):
                publish_authority(directory, public)
            self.assertEqual(json.loads(path.read_text())["issuer"], "other")

    def test_world_writable_public_directory_is_refused(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "signer"
            prepare_authority(directory, "taskonaut")
            public = Path(root) / "public"
            public.mkdir()
            public.chmod(0o777)
            with self.assertRaises(PermissionError):
                publish_authority(directory, public)

    def test_readiness_requires_root_owned_read_only_current_evidence(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "signer"
            public = Path(root) / "public"
            public.mkdir(mode=0o755)
            authority = prepare_authority(directory, "taskonaut")
            readiness = public / READINESS_NAME
            now = int(time.time())
            issue(directory, Path(root) / "worker-token", readiness=readiness, now=now)
            with patch.object(Path, "stat", owned()):
                proof = read_ready(readiness, now=now + 1)
            self.assertEqual(proof.expires_at, now + 600)
            self.assertEqual((proof.issuer, proof.subject), compose_identity("taskonaut"))
            with patch.object(Path, "stat", owned()), self.assertRaises(ValueError):
                read_ready(readiness, now=now + 600)

            for issued_at, expires_at in ((now + 61, now + 661), (now, now + 601), (now + 10, now + 5)):
                write_readiness(readiness, authority, issued_at, expires_at)
                with patch.object(Path, "stat", owned()), self.assertRaises(ValueError):
                    read_ready(readiness, now=now)
            for payload in (
                b"not json",
                json.dumps({"schema": READINESS_SCHEMA}).encode(),
                json.dumps(
                    {**readiness_document(authority, issued_at=now, expires_at=now + 600), "extra": 1}
                ).encode(),
                json.dumps(
                    {**readiness_document(authority, issued_at=now, expires_at=now + 600), "schema": "other"}
                ).encode(),
                json.dumps(
                    {**readiness_document(authority, issued_at=str(now), expires_at=now + 600)}
                ).encode(),
            ):
                readiness.write_bytes(payload)
                with patch.object(Path, "stat", owned()), self.assertRaises(ValueError):
                    read_ready(readiness, now=now)

            write_readiness(readiness, authority, now, now + 600)
            readiness.chmod(0o666)
            with patch.object(Path, "stat", owned(writable=(readiness,))), self.assertRaises(PermissionError):
                read_ready(readiness, now=now)
            readiness.chmod(0o644)
            with patch.object(Path, "stat", owned(uid=1000)), self.assertRaises(PermissionError):
                read_ready(readiness, now=now)
            os.chmod(readiness.parent, 0o777)
            with (
                patch.object(Path, "stat", owned(writable=(readiness.parent,))),
                self.assertRaises(PermissionError),
            ):
                read_ready(readiness, now=now)
            os.chmod(readiness.parent, 0o755)
            with self.assertRaises(FileNotFoundError):
                read_ready(public / "missing.json", now=now)

    def test_readiness_is_bound_to_the_exact_installation_identity(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "signer"
            public = Path(root) / "public"
            public.mkdir(mode=0o755)
            prepare_authority(directory, "foreign")
            readiness = public / READINESS_NAME
            now = int(time.time())
            issue(directory, Path(root) / "worker-token", readiness=readiness, now=now)
            issuer, subject = compose_identity("foreign")
            with patch.object(Path, "stat", owned()):
                proof = read_public_readiness(readiness, issuer=issuer, subject=subject, now=now)
                self.assertEqual((proof.issuer, proof.subject), (issuer, subject))
                for expected in (compose_identity("taskonaut"), (issuer, "other"), ("other", subject)):
                    with self.assertRaises(ValueError):
                        read_public_readiness(readiness, issuer=expected[0], subject=expected[1], now=now)
            for invalid in ("", "Taskonaut", "taskonaut-compose"):
                with self.assertRaises(ValueError):
                    compose_identity(invalid)


if __name__ == "__main__":
    unittest.main()
