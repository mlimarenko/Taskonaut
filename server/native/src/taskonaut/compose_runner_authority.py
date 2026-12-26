"""Offline, installation-owned runner-control signing authority for Compose.

The signer owns one private directory with the RSA key and the recorded public
authority. It writes two separate projections:

- the worker credential, a short-lived signed assertion for the trusted worker;
- a public directory readable by admission consumers: the immutable public
  authority and a non-secret readiness document.

The readiness document states that the signer just replaced a valid worker
assertion. It carries no secret, no signature and no audience, so it can never
authorize transport; it only lets a consumer without the worker credential
apply the same admission decision as the worker. A consumer binds both issuer
and subject to the installation identity from its own runtime configuration, so
current evidence from another installation on the same mount is still refused.
"""

import argparse
import hashlib
import json
import os
import re
import stat
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from .runner_auth import AUDIENCE, RunnerAuthority

INVALID_READINESS_DOCUMENT = "Invalid public readiness document"

READINESS_SCHEMA = "taskonaut-runner-readiness-v1"
PUBLIC_AUTHORITY_NAME = "runner-authority.json"
READINESS_NAME = "runner-readiness.json"
READINESS_LIFETIME = 600
READINESS_CLOCK_SKEW = 60
READINESS_MAX_BYTES = 1024
RENEWAL_INTERVAL = 300
_INSTALLATION = re.compile(r"^[a-z][a-z0-9]{0,8}$")
_READINESS_FIELDS = frozenset({"schema", "issuer", "subject", "issued_at", "expires_at"})


def compose_identity(installation: str) -> tuple[str, str]:
    """Return the fixed issuer and subject of one Compose installation."""
    if not isinstance(installation, str) or not _INSTALLATION.fullmatch(installation):
        raise ValueError("Installation must be 1-9 lowercase letters or digits starting with a letter")
    return "taskonaut-compose:" + installation, "taskonaut-compose-worker:" + installation


def _private_directory(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("Signing directory must be private and owned by the signer")


def _public_directory(path: Path) -> None:
    try:
        path.mkdir(mode=0o755)
    except FileExistsError:
        pass
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise PermissionError(
            "Public projection directory must be signer-owned and not group- or world-writable"
        )


def _read_regular(path: Path, description: str, *, private: bool) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise PermissionError(description + " must be a regular file owned by the signer")
        if private and info.st_mode & 0o077:
            raise PermissionError(description + " must be private and owned by the signer")
        return stream.read()


def _write_once(path: Path, data: bytes, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _atomic_write(path: Path, data: bytes, mode: int, *, prefix: str) -> None:
    fd, name = tempfile.mkstemp(prefix=prefix, dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _document_bytes(document: dict) -> bytes:
    return (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()


def initialize(directory: Path, issuer: str, subject: str) -> dict:
    """Create an authority only in a fresh private directory; never replace one."""
    _private_directory(directory)
    if not issuer or not subject:
        raise ValueError("Issuer and subject are required")
    if any(directory.iterdir()):
        raise FileExistsError("Signing directory is not empty")
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    public = json.loads(RSAAlgorithm.to_jwk(key.public_key()))
    public.pop("key_ops", None)
    fingerprint = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    public.update(kid=hashlib.sha256(fingerprint).hexdigest(), alg="RS256", use="sig")
    authority = {"issuer": issuer, "subject": subject, "jwks": {"keys": [public]}}
    _write_once(directory / "signing-key.pem", private, 0o600)
    _write_once(directory / "authority.json", _document_bytes(authority), 0o600)
    return authority


def _load(directory: Path) -> tuple[rsa.RSAPrivateKey, dict, dict]:
    """Re-read the recorded authority and prove the key it names is the private key."""
    _private_directory(directory)
    key = serialization.load_pem_private_key(
        _read_regular(directory / "signing-key.pem", "Signing key", private=True), password=None
    )
    try:
        authority = json.loads(_read_regular(directory / "authority.json", "Authority", private=True))
    except ValueError as exc:
        raise ValueError("Invalid recorded runner authority") from exc
    if not isinstance(authority, dict) or set(authority) != {"issuer", "subject", "jwks"}:
        raise ValueError("Invalid recorded runner authority")
    RunnerAuthority(authority["issuer"], authority["subject"], authority["jwks"])
    public = authority["jwks"]["keys"][0]
    if not isinstance(key, rsa.RSAPrivateKey):
        raise TypeError("Signing key must be RSA")
    fingerprint = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    if (
        public["kid"] != hashlib.sha256(fingerprint).hexdigest()
        or jwt.PyJWK.from_dict(public, algorithm="RS256").key.public_numbers()
        != key.public_key().public_numbers()
    ):
        raise ValueError("Signing key does not match the installation authority")
    return key, public, authority


def prepare_authority(directory: Path, installation: str) -> dict:
    """Create the private authority once, then only validate the recorded one."""
    issuer, subject = compose_identity(installation)
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    _private_directory(directory)
    if any(directory.iterdir()):
        _key, _public, authority = _load(directory)
        if authority["issuer"] != issuer or authority["subject"] != subject:
            raise ValueError("Recorded signer authority belongs to another installation")
        return authority
    return initialize(directory, issuer, subject)


def publish_authority(directory: Path, public_directory: Path) -> Path:
    """Publish the public authority once; never replace differing published evidence."""
    _key, _public, authority = _load(directory)
    _public_directory(public_directory)
    document = {"issuer": authority["issuer"], "subject": authority["subject"], "jwks": authority["jwks"]}
    data = _document_bytes(document)
    path = public_directory / PUBLIC_AUTHORITY_NAME
    try:
        _write_once(path, data, 0o644)
    except FileExistsError:
        if _read_regular(path, "Published runner authority", private=False) != data:
            raise FileExistsError(
                "Published runner authority differs from the recorded signer authority"
            ) from None
    return path


def readiness_document(authority: dict, *, issued_at: int, expires_at: int) -> dict:
    return {
        "schema": READINESS_SCHEMA,
        "issuer": authority["issuer"],
        "subject": authority["subject"],
        "issued_at": issued_at,
        "expires_at": expires_at,
    }


def issue(
    directory: Path, destination: Path, *, readiness: Path | None = None, now: int | None = None
) -> int:
    """Atomically replace the worker assertion, then optionally its public readiness."""
    key, public, authority = _load(directory)
    now = int(time.time()) if now is None else now
    expiry = now + READINESS_LIFETIME
    token = jwt.encode(
        {
            "iss": authority["issuer"],
            "sub": authority["subject"],
            "aud": [AUDIENCE],
            "iat": now,
            "nbf": now,
            "exp": expiry,
        },
        key,
        algorithm="RS256",
        headers={"kid": public["kid"]},
    )
    _atomic_write(destination, (token + "\n").encode(), 0o644, prefix=".assertion-")
    if readiness is not None:
        document = readiness_document(authority, issued_at=now, expires_at=expiry)
        _atomic_write(readiness, _document_bytes(document), 0o644, prefix=".readiness-")
    return expiry


@dataclass(frozen=True)
class RunnerPublicReadiness:
    """Validated non-secret readiness evidence from the installer's signer."""

    issuer: str
    subject: str
    issued_at: int
    expires_at: int


def read_public_readiness(
    path: str | Path,
    *,
    issuer: str,
    subject: str,
    now: float | None = None,
) -> RunnerPublicReadiness:
    """Accept only current, root-owned, read-only evidence naming the expected installation."""
    evidence = Path(path)
    for item in (evidence, *evidence.parents):
        if item.is_symlink():
            raise PermissionError("Public readiness path must not contain symlinks")
        info = item.stat()
        if info.st_uid != 0 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise PermissionError("Public readiness path must be root-owned and immutable")
    if not evidence.is_file():
        raise ValueError("Public readiness must be a regular file")
    data = evidence.read_bytes()
    if not data or len(data) > READINESS_MAX_BYTES:
        raise ValueError(INVALID_READINESS_DOCUMENT)
    try:
        document = json.loads(data)
    except ValueError as exc:
        raise ValueError(INVALID_READINESS_DOCUMENT) from exc
    if not isinstance(document, dict) or frozenset(document) != _READINESS_FIELDS:
        raise ValueError(INVALID_READINESS_DOCUMENT)
    if document["schema"] != READINESS_SCHEMA:
        raise ValueError("Unsupported public readiness schema")
    for name in ("issuer", "subject"):
        value = document[name]
        if not isinstance(value, str) or not 0 < len(value) <= 256:
            raise ValueError("Invalid public readiness identity")
    if document["issuer"] != issuer or document["subject"] != subject:
        raise ValueError("Public readiness belongs to another installation")
    for name in ("issued_at", "expires_at"):
        if type(document[name]) is not int:
            raise ValueError("Invalid public readiness window")
    issued_at, expires_at = document["issued_at"], document["expires_at"]
    current = time.time() if now is None else now
    if issued_at > current + READINESS_CLOCK_SKEW:
        raise ValueError("Public readiness is future-dated")
    if not 0 < expires_at - issued_at <= READINESS_LIFETIME:
        raise ValueError("Invalid public readiness lifetime")
    if expires_at <= current:
        raise ValueError("Public readiness is stale")
    return RunnerPublicReadiness(document["issuer"], document["subject"], issued_at, expires_at)


def read_installation_readiness(
    path: str | Path,
    installation: str,
    *,
    now: float | None = None,
) -> RunnerPublicReadiness:
    """Read readiness already bound to the exact identity of one installation."""
    issuer, subject = compose_identity(installation)
    return read_public_readiness(path, issuer=issuer, subject=subject, now=now)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compose runner-control signer and public readiness producer."
    )
    parser.add_argument("--directory", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    renew = commands.add_parser("renew")
    renew.add_argument("--installation", required=True)
    renew.add_argument("--destination", type=Path, required=True)
    renew.add_argument("--public-directory", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "renew":
        prepare_authority(args.directory, args.installation)
        publish_authority(args.directory, args.public_directory)
        readiness = args.public_directory / READINESS_NAME
        while True:
            issue(args.directory, args.destination, readiness=readiness)
            threading.Event().wait(RENEWAL_INTERVAL)


if __name__ == "__main__":
    main()
