"""Offline verification of the worker's projected runner-control identity."""

from __future__ import annotations

import json
import stat
import time
from pathlib import Path

import jwt

AUDIENCE = "taskonaut-runner-control"


class RunnerAuthority:
    """An immutable installation-owned issuer, subject and RSA public key set."""

    def __init__(self, issuer: str, subject: str, jwks: dict):
        if not isinstance(issuer, str) or not issuer or not isinstance(subject, str) or not subject:
            raise ValueError("Invalid runner authority")
        if not isinstance(jwks, dict) or set(jwks) != {"keys"} or not isinstance(jwks["keys"], list):
            raise ValueError("Invalid runner public keys")
        self.issuer, self.subject = issuer, subject
        self.keys = {}
        for item in jwks["keys"]:
            if (not isinstance(item, dict) or set(item) != {"kty", "alg", "use", "kid", "n", "e"}
                    or item.get("kty") != "RSA" or item.get("alg") != "RS256"
                    or item.get("use") != "sig" or not isinstance(item.get("kid"), str)
                    or not item["kid"] or item["kid"] in self.keys):
                raise ValueError("Invalid runner public key")
            self.keys[item["kid"]] = jwt.PyJWK.from_dict(item, algorithm="RS256").key
        if not self.keys:
            raise ValueError("Missing runner public key")

    @classmethod
    def load(cls, path: Path) -> RunnerAuthority:
        # Check ownership and write access before reading or parsing the authority.
        for item in (path, *path.parents):
            if item.is_symlink():
                raise PermissionError("Runner authority path must not contain symlinks")
            info = item.stat()
            if info.st_uid != 0 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                raise PermissionError("Runner authority path must be root-owned and immutable")
        if not path.is_file():
            raise ValueError("Runner authority must be a regular file")
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict) or set(data) != {"issuer", "subject", "jwks"}:
            raise ValueError("Invalid runner authority")
        return cls(data["issuer"], data["subject"], data["jwks"])

    def verify(self, token: str) -> int:
        """Return expiry only after offline signature and exact claim validation."""
        if not isinstance(token, str) or not token or len(token) > 16384:
            raise ValueError("Invalid runner assertion")
        try:
            header = jwt.get_unverified_header(token)
            if set(header) - {"alg", "kid", "typ"} or header.get("alg") != "RS256":
                raise ValueError("Invalid runner assertion header")
            kid = header.get("kid")
            if not isinstance(kid, str) or kid not in self.keys:
                raise ValueError("Unknown runner assertion key")
            claims = jwt.decode(token, self.keys[kid], algorithms=["RS256"], issuer=self.issuer,
                                audience=AUDIENCE,
                                options={"require": ["iss", "sub", "aud", "iat", "nbf", "exp"]})
            if (claims["aud"] != [AUDIENCE] or claims["sub"] != self.subject
                    or any(type(claims[key]) is not int for key in ("iat", "nbf", "exp"))):
                raise ValueError("Invalid runner assertion claims")
            if not (claims["iat"] <= claims["nbf"] <= claims["exp"] and 0 < claims["exp"] - claims["iat"] <= 600):
                raise ValueError("Invalid runner assertion lifetime")
            if claims["exp"] <= time.time():
                raise ValueError("Expired runner assertion")
            return claims["exp"]
        except (jwt.PyJWTError, KeyError, TypeError) as exc:
            raise ValueError("Invalid runner assertion") from exc
