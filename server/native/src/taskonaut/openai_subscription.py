"""Taskonaut-owned encrypted subscription credentials; no CLI credential imports."""

from __future__ import annotations

import asyncio
import fcntl
import math
import os
import stat
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx2
import jwt
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from pydantic_ai.providers.openai_codex import OpenAICodexCredentials, OpenAICodexOAuthFlow

from .security import Security

TOKEN_URL = "https://auth.openai.com/oauth/token"
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"


class SubscriptionError(RuntimeError):
    """Safe credential failure, without provider payloads or token values."""


class SubscriptionCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    access_token: SecretStr = Field(min_length=1)
    refresh_token: SecretStr = Field(min_length=1)
    account_id: str = Field(min_length=1, max_length=200, pattern=r"^[!-~]+$")
    expires_at: float = Field(gt=0, allow_inf_nan=False, strict=True)

    def validate_headers(self) -> None:
        for value in (self.access_token.get_secret_value(), self.refresh_token.get_secret_value()):
            if len(value) > 32768 or any(ord(c) < 33 or ord(c) > 126 for c in value):
                raise SubscriptionError("Invalid subscription credential encoding.")


class SubscriptionStore:
    def __init__(self, directory: Path, account: str, security: Security):
        # Account references are configuration, not paths supplied by a provider.
        if not account or len(account) > 64 or not account.isascii() or not all(
            c.isalnum() or c in "_-" for c in account
        ) or not account[0].isalnum():
            raise SubscriptionError("Invalid subscription account reference.")
        self.directory, self.account, self.security = directory, account, security
        self.path = directory / (account + ".enc")

    def _directory(self) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise SubscriptionError("Subscription storage must be an owner-only directory.")

    def _open(self, path: Path, flags: int) -> int:
        descriptor = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            os.close(descriptor)
            raise SubscriptionError("Subscription files must be owner-only regular files.")
        return descriptor

    @asynccontextmanager
    async def locked(self):
        self._directory()
        descriptor = self._open(self.directory / (self.account + ".lock"), os.O_CREAT | os.O_RDWR)
        try:
            # A bounded nonblocking lock avoids stranded threads retaining locks after cancellation.
            deadline = asyncio.get_running_loop().time() + 25
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if asyncio.get_running_loop().time() >= deadline:
                        raise SubscriptionError("Subscription credential lock timed out.") from None
                    await asyncio.sleep(0.05)
            yield
        finally:
            os.close(descriptor)

    def load(self) -> SubscriptionCredentials:
        try:
            with os.fdopen(self._open(self.path, os.O_RDONLY), "rb") as handle:
                encrypted = handle.read(128 * 1024 + 1)
            if len(encrypted) > 128 * 1024:
                raise ValueError("oversized")
            record = SubscriptionCredentials.model_validate_json(self.security.unseal(encrypted.decode()))
            record.validate_headers()
            return record
        except Exception:  # noqa: BLE001 - credential boundary must not expose decrypt/validation details
            # Filesystem, decrypt and validation errors may contain private paths or values.
            raise SubscriptionError("Subscription credentials unavailable; authorize this account again.") from None

    def save(self, record: SubscriptionCredentials) -> None:
        record.validate_headers()
        self._directory()
        descriptor, temporary = tempfile.mkstemp(prefix=".subscription-", dir=self.directory)
        try:
            payload = record.model_dump(mode="json")
            payload["access_token"] = record.access_token.get_secret_value()
            payload["refresh_token"] = record.refresh_token.get_secret_value()
            with os.fdopen(descriptor, "w") as handle:
                handle.write(self.security.seal(payload))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            directory_fd = os.open(self.directory, os.O_DIRECTORY | os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except Exception:  # noqa: BLE001 - persistence failures must not expose credentials or private paths
            raise SubscriptionError("Subscription credential persistence failed.") from None
        finally:
            Path(temporary).unlink(missing_ok=True)

    async def headers(self, client: httpx2.AsyncClient | None = None) -> dict[str, str]:
        async with self.locked():
            record = self.load()  # Always reread under the cross-process lock.
            if record.expires_at <= time.time() + 30:
                from .product_inference import drain
                async def rotate():
                    updated = await self._refresh(record, client)
                    self.save(updated)  # No inference before durable persistence.
                    return updated
                # Keep the lock until an in-flight rotation is persisted, even
                # when Stop cancels this request while the token exchange runs.
                record = await drain(asyncio.create_task(rotate()))
            headers = {
                "Authorization": "Bearer " + record.access_token.get_secret_value(),
                "ChatGPT-Account-Id": record.account_id,
                "originator": "pydantic-ai",
            }
            claims = token_claims(record.access_token.get_secret_value())
            auth = claims.get("https://api.openai.com/auth", {})
            if not isinstance(auth, dict):
                raise SubscriptionError("Invalid subscription account claims.")
            residency = auth.get("chatgpt_compute_residency", claims.get("chatgpt_compute_residency"))
            if residency is not None and residency != "no_constraint":
                if not isinstance(residency, str) or not 1 <= len(residency) <= 64 or any(
                    ord(c) < 33 or ord(c) > 126 for c in residency
                ):
                    raise SubscriptionError("Invalid subscription residency hint.")
                headers["x-openai-internal-codex-residency"] = residency
            return headers

    async def _refresh(self, record: SubscriptionCredentials, client: httpx2.AsyncClient | None):
        owned = client is None
        client = client or httpx2.AsyncClient(timeout=20, follow_redirects=False)
        try:
            response = await client.post(TOKEN_URL, data={
                "grant_type": "refresh_token", "client_id": CLIENT_ID,
                "refresh_token": record.refresh_token.get_secret_value(),
            })
            if response.status_code != 200 or len(response.content) > 128 * 1024:
                raise SubscriptionError("Subscription refresh rejected; authorize this account again.")
            data = response.json()
            expires = data.get("expires_in")
            if type(expires) not in (int, float) or not math.isfinite(expires) or not 0 < expires <= 86400 * 30:
                raise ValueError("invalid expiry")
            updated = SubscriptionCredentials(
                access_token=data["access_token"], refresh_token=data["refresh_token"],
                account_id=record.account_id, expires_at=time.time() + expires,
            )
            updated.validate_headers()
            # Refresh cannot silently select a different account.
            claims = token_claims(updated.access_token.get_secret_value())
            hints = (
                claims.get("https://api.openai.com/auth", {}).get("chatgpt_account_id"),
                claims.get("chatgpt_account_id"), claims.get("account_id"),
            )
            if any(account is not None and account != record.account_id for account in hints):
                raise ValueError("account changed")
            return updated
        except Exception:  # noqa: BLE001 - provider/validation errors may contain token response values
            raise SubscriptionError("Subscription refresh failed; authorize this account again.") from None
        finally:
            if owned:
                await client.aclose()

    async def logout(self) -> None:
        async with self.locked():
            self.path.unlink(missing_ok=True)


def token_claims(token: str) -> dict:
    try:
        # Hints only: the server validates authorization. Never use these as local role authority.
        return jwt.decode(token, options={"verify_signature": False, "verify_exp": False})
    except (jwt.PyJWTError, ValueError, TypeError):
        raise SubscriptionError("Invalid subscription access token.") from None


def from_oauth(credentials: OpenAICodexCredentials) -> SubscriptionCredentials:
    try:
        record = SubscriptionCredentials(
            access_token=SecretStr(credentials.access_token), refresh_token=SecretStr(credentials.refresh_token),
            account_id=credentials.account_id, expires_at=token_claims(credentials.access_token)["exp"],
        )
        record.validate_headers()
        return record
    except (KeyError, ValidationError):
        raise SubscriptionError("Subscription login returned invalid credentials.") from None


async def login(store: SubscriptionStore) -> None:
    flow = OpenAICodexOAuthFlow()
    # Print only the authorization URL, never callback codes or credentials.
    print(flow.authorization_url())
    try:
        async with asyncio.timeout(300):
            credentials = await flow.exchange_code_from_callback()
        async with store.locked():
            store.save(from_oauth(credentials))
    except Exception:  # noqa: BLE001 - callback and provider exceptions can include authorization codes
        raise SubscriptionError("Subscription login failed.") from None
