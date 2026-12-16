"""User authentication and encrypted application records; no agent-owned authority."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from typing import Any

from cryptography.fernet import Fernet
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer


def valid_initial_administrator(login: str, password: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@+-]{0,199}", login)) and 16 <= len(password) <= 4096


def password_hash(password: str) -> str:
    if len(password) < 12:
        raise ValueError("Use a password of at least 12 characters.")
    salt = secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()
    return f"scrypt:{salt}:{digest}"


def check_password(password: str, encoded: str) -> bool:
    try:
        algorithm, salt, expected = encoded.split(":")
        if algorithm != "scrypt":
            return False
        actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


class Security:
    def __init__(self, key: bytes):
        self.cipher = Fernet(key)
        self.signer = URLSafeTimedSerializer(key, salt="taskonaut-session-v1")
        self.object_key = hmac.digest(key, b"taskonaut-object-identity-v1", "sha256")
        self._mcp_key = hmac.digest(key, b"taskonaut-personal-mcp-v1", "sha256")

    def mcp_digest(self, token: str, *, installation: str, owner: str, epoch: int, created: str) -> str:
        binding = json.dumps([installation, owner, epoch, created, token], separators=(",", ":"))
        return hmac.digest(self._mcp_key, binding.encode(), "sha256").hex()

    def object_id(self, data: bytes) -> str:
        """Stable private references without exposing plaintext content hashes."""
        return hmac.digest(self.object_key, data, "sha256").hex()

    def seal(self, value: bytes | str | dict[str, Any] | list[Any]) -> str:
        if isinstance(value, str):
            raw = value.encode()
        elif isinstance(value, bytes):
            raw = value
        else:
            raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        return self.cipher.encrypt(raw).decode()

    def unseal(self, value: str) -> bytes:
        return self.cipher.decrypt(value.encode())

    def issue_session(self, user_id: str, version: int) -> tuple[str, str]:
        csrf = secrets.token_urlsafe(24)
        token = self.signer.dumps({"user": user_id, "version": version, "csrf": csrf})
        return token, csrf

    def read_session(self, token: str) -> dict[str, Any] | None:
        try:
            value = self.signer.loads(token, max_age=7 * 86400)
            if not isinstance(value, dict) or not all(key in value for key in ("user", "version", "csrf")):
                return None
            return value
        except (BadSignature, SignatureExpired):
            return None

