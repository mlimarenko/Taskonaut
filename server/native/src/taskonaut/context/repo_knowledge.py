"""Encrypted per-repository knowledge cache with live grant verification."""

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar, Protocol

from app.connector_errors import ConnectorError
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select

from ..contracts import Grant, RunScope
from ..models import Event
from .base import ContextSource

if TYPE_CHECKING:
    from ..database import Database
    from ..product_connections import ProductConnections
    from ..storage import ObjectStore

REPO_KNOWLEDGE_EVENT_KIND = "repo_knowledge.v1"
MAX_SUMMARY_BYTES = 2048
MAX_LIST_ITEMS = 20
MAX_ITEM_CHARS = 240
MAX_NOTES_CHARS = 1200

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _clean_line(value: str, *, field_name: str, max_length: int = MAX_ITEM_CHARS) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be blank.")
    if _CONTROL_RE.search(cleaned):
        raise ValueError(f"{field_name} must not contain control characters.")
    if len(cleaned) > max_length:
        raise ValueError(f"{field_name} exceeds {max_length} characters.")
    return cleaned


def _normalize_repo_key(repo_key: str) -> str:
    cleaned = _clean_line(repo_key, field_name="repo_key", max_length=300)
    if "\n" in cleaned or "\r" in cleaned:
        raise ValueError("repo_key must be a single line.")
    return cleaned


def _normalize_tenant_scope(tenant_scope: str) -> str:
    cleaned = _clean_line(tenant_scope, field_name="tenant_scope", max_length=200)
    if "\n" in cleaned or "\r" in cleaned:
        raise ValueError("tenant_scope must be a single line.")
    return cleaned


def compute_scope_hash(tenant_scope: str, repo_key: str) -> str:
    """Deterministic SHA-256 scope identifier for one tenant/repo pair."""
    payload = json.dumps(
        [_normalize_tenant_scope(tenant_scope), _normalize_repo_key(repo_key)],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _index_config_key(scope_hash: str) -> str:
    return f"rk-{scope_hash[:60]}"


def receipt_event_identity(scope_hash: str) -> str:
    return f"repo-knowledge:{scope_hash}"


def _truncate_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix = "…"
    suffix_bytes = len(suffix.encode("utf-8"))
    if max_bytes <= suffix_bytes:
        return ""
    budget = max_bytes - suffix_bytes
    return encoded[:budget].decode("utf-8", errors="ignore").rstrip() + suffix


class RepoKnowledgeProfile(BaseModel):
    """Cached engineering knowledge for a single repository revision."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    repo_key: str = Field(min_length=1, max_length=300)
    revision_sha: str = Field(default="", max_length=128)
    build_commands: tuple[str, ...] = Field(default=(), max_length=MAX_LIST_ITEMS)
    test_commands: tuple[str, ...] = Field(default=(), max_length=MAX_LIST_ITEMS)
    key_modules: tuple[str, ...] = Field(default=(), max_length=MAX_LIST_ITEMS)
    pitfalls: tuple[str, ...] = Field(default=(), max_length=MAX_LIST_ITEMS)
    notes: str = Field(default="", max_length=MAX_NOTES_CHARS)
    updated_at: str = Field(default_factory=_utc_now, min_length=1, max_length=64)

    @field_validator("repo_key")
    @classmethod
    def _validate_repo_key(cls, value: str) -> str:
        return _normalize_repo_key(value)

    @field_validator("revision_sha")
    @classmethod
    def _validate_revision_sha(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned and _CONTROL_RE.search(cleaned):
            raise ValueError("revision_sha must not contain control characters.")
        return cleaned

    @field_validator("build_commands", "test_commands", "key_modules", "pitfalls")
    @classmethod
    def _validate_items(cls, items: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_clean_line(item, field_name="entry") for item in items)

    @field_validator("notes")
    @classmethod
    def _validate_notes(cls, value: str) -> str:
        if _CONTROL_RE.search(value):
            raise ValueError("notes must not contain control characters.")
        return value.strip()


def render_profile_summary(profile: RepoKnowledgeProfile, *, max_bytes: int = MAX_SUMMARY_BYTES) -> str:
    """Format a concise, byte-bounded prompt summary for one repository profile."""
    if max_bytes <= 0:
        return ""
    header = f"Repository knowledge ({profile.repo_key}"
    if profile.revision_sha:
        header += f" @ {profile.revision_sha[:12]}"
    header += "):"
    lines = [header]
    if profile.build_commands:
        lines.append("Build: " + "; ".join(f"`{cmd}`" for cmd in profile.build_commands))
    if profile.test_commands:
        lines.append("Test: " + "; ".join(f"`{cmd}`" for cmd in profile.test_commands))
    if profile.key_modules:
        lines.append("Key modules: " + ", ".join(profile.key_modules))
    if profile.pitfalls:
        lines.append("Pitfalls: " + "; ".join(profile.pitfalls))
    if profile.notes:
        lines.append("Notes: " + " ".join(profile.notes.split()))
    return _truncate_utf8("\n".join(lines), max_bytes)


class RepoKnowledgeStore:
    """Stores encrypted RepoKnowledgeProfile payloads in ObjectStore.

    Uses a deterministic ObjectStore config index keyed by `(tenant_scope, repo_key)`
    so no SQLAlchemy schema changes are required. When `turn_id` and `session_id`
    are provided alongside a `Database`, an audit receipt `Event` with
    `kind="repo_knowledge.v1"` and `identity=f"repo-knowledge:{scope_hash}"` is recorded.
    """

    def __init__(self, objects: ObjectStore, *, database: Database | None = None) -> None:
        self.objects = objects
        self.database = database

    async def save(
        self,
        tenant_scope: str,
        profile: RepoKnowledgeProfile,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
        db: Any | None = None,
    ) -> str:
        """Persist an encrypted profile and return its ObjectStore digest."""
        normalized_scope = _normalize_tenant_scope(tenant_scope)
        scope_hash = compute_scope_hash(normalized_scope, profile.repo_key)
        payload = profile.model_dump_json().encode("utf-8")
        digest = await self.objects.put(payload)
        index_record = {
            "format": REPO_KNOWLEDGE_EVENT_KIND,
            "scope_hash": scope_hash,
            "repo_key": profile.repo_key,
            "digest": digest,
            "revision_sha": profile.revision_sha,
            "updated_at": profile.updated_at,
        }
        await self.objects.put_config(
            _index_config_key(scope_hash),
            json.dumps(index_record, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
        )
        if turn_id is not None:
            if not session_id:
                raise ValueError("session_id is required when recording a repo knowledge Event receipt.")
            await self._record_event(
                scope_hash=scope_hash,
                repo_key=profile.repo_key,
                digest=digest,
                revision_sha=profile.revision_sha,
                session_id=session_id,
                turn_id=turn_id,
                db=db,
            )
        return digest

    async def _record_event(
        self,
        *,
        scope_hash: str,
        repo_key: str,
        digest: str,
        revision_sha: str,
        session_id: str,
        turn_id: str,
        db: Any | None,
    ) -> None:
        if db is None and self.database is None:
            raise ValueError("A database or session is required to record an Event receipt.")
        identity = receipt_event_identity(scope_hash)
        sealed = self.objects.security.seal({
            "format": REPO_KNOWLEDGE_EVENT_KIND,
            "scope_hash": scope_hash,
            "repo_key": repo_key,
            "digest": digest,
            "revision_sha": revision_sha,
        })

        async def _upsert(session: Any) -> None:
            existing = await session.scalar(select(Event).where(Event.identity == identity))
            if existing is not None:
                existing.session_id = session_id
                existing.turn_id = turn_id
                existing.kind = REPO_KNOWLEDGE_EVENT_KIND
                existing.content = sealed
            else:
                session.add(Event(
                    session_id=session_id,
                    turn_id=turn_id,
                    kind=REPO_KNOWLEDGE_EVENT_KIND,
                    content=sealed,
                    identity=identity,
                ))

        if db is not None:
            await _upsert(db)
        else:
            assert self.database is not None
            async with self.database.sessions.begin() as session:
                await _upsert(session)

    async def load(self, tenant_scope: str, repo_key: str) -> RepoKnowledgeProfile | None:
        """Load and validate a cached profile for `(tenant_scope, repo_key)`."""
        normalized_scope = _normalize_tenant_scope(tenant_scope)
        normalized_repo = _normalize_repo_key(repo_key)
        scope_hash = compute_scope_hash(normalized_scope, normalized_repo)
        raw_index = await self.objects.get_config(_index_config_key(scope_hash))
        if raw_index is None:
            return None
        try:
            index_record = json.loads(raw_index.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(index_record, dict):
            return None
        if (
            index_record.get("scope_hash") != scope_hash
            or index_record.get("repo_key") != normalized_repo
        ):
            return None
        digest = index_record.get("digest")
        if not isinstance(digest, str):
            return None
        try:
            raw_profile = await self.objects.get(digest)
            profile = RepoKnowledgeProfile.model_validate_json(raw_profile)
        except (OSError, ValueError, ValidationError):
            return None
        if profile.repo_key != normalized_repo:
            return None
        return profile

    async def delete(self, tenant_scope: str, repo_key: str) -> None:
        scope_hash = compute_scope_hash(tenant_scope, repo_key)
        await self.objects.delete_config(_index_config_key(scope_hash))


class RepoAccessResolver(Protocol):
    """Returns repository keys currently authorized for `scope`."""

    async def __call__(self, scope: RunScope) -> Sequence[str]: ...


def _default_tenant_scope(scope: RunScope) -> str:
    product_grant = scope.product_grant
    if product_grant is not None:
        installation = getattr(product_grant, "installation_id", None)
        if isinstance(installation, str) and installation.strip():
            return installation.strip()
        tenant = getattr(product_grant, "tenant_id", None)
        if isinstance(tenant, str) and tenant.strip():
            return tenant.strip()
    return "default"


def make_repo_access_resolver(connections: ProductConnections) -> RepoAccessResolver:
    """Resolve currently granted repository keys via ProductConnections."""

    async def resolve(scope: RunScope) -> list[str]:
        grants: tuple[Grant, ...] = tuple(
            grant
            for grant in scope.grants
            if grant.kind == "github"
            for repository_id in (grant.policy.get("product", {}).get("repository_id"),)
            if type(repository_id) is int and repository_id > 0
        )
        if not grants:
            return []
        await connections.require_scope(scope)
        names: list[str] = []
        for grant in grants:
            try:
                name = await connections.github_repository_name(grant)
            except ConnectorError:
                continue
            if name:
                names.append(name)
        await connections.require_scope(scope)
        return sorted(set(names))

    return resolve


class RepoKnowledgeSource(ContextSource):
    """Injects cached repository knowledge only for currently authorized grants."""

    name: ClassVar[str] = "repo_knowledge"

    def __init__(
        self,
        store: RepoKnowledgeStore,
        resolve_repos: RepoAccessResolver,
        *,
        tenant_scope_resolver: Callable[[RunScope], str] | None = None,
        max_bytes: int = MAX_SUMMARY_BYTES,
    ) -> None:
        if max_bytes <= 0 or max_bytes > MAX_SUMMARY_BYTES:
            raise ValueError(f"max_bytes must be between 1 and {MAX_SUMMARY_BYTES}.")
        self.store = store
        self.resolve_repos = resolve_repos
        self.tenant_scope_resolver = tenant_scope_resolver or _default_tenant_scope
        self.max_bytes = max_bytes

    async def _authorized_repos(self, scope: RunScope) -> list[str]:
        if not scope.grants:
            return []
        try:
            resolved = await self.resolve_repos(scope)
        except (ConnectorError, PermissionError):
            return []
        except HTTPException as error:
            if error.status_code in {401, 403, 404}:
                return []
            raise
        normalized: list[str] = []
        seen: set[str] = set()
        for repo in resolved:
            if not isinstance(repo, str):
                continue
            try:
                key = _normalize_repo_key(repo)
            except ValueError:
                continue
            if key not in seen:
                seen.add(key)
                normalized.append(key)
        return sorted(normalized)

    async def read_for_actor(self, scope: RunScope, repo_key: str) -> RepoKnowledgeProfile | None:
        """Read a single cached profile after verifying the actor's current grant."""
        normalized_repo = _normalize_repo_key(repo_key)
        authorized = await self._authorized_repos(scope)
        if normalized_repo not in authorized:
            raise PermissionError("Repository knowledge access denied: grant missing or revoked.")
        tenant_scope = self.tenant_scope_resolver(scope)
        profile = await self.store.load(tenant_scope, normalized_repo)
        # Re-verify grant after async read to prevent leaking revoked knowledge.
        rechecked = await self._authorized_repos(scope)
        if normalized_repo not in rechecked:
            raise PermissionError("Repository knowledge access denied: grant revoked.")
        return profile

    async def render(self, scope: RunScope) -> str:
        authorized = await self._authorized_repos(scope)
        if not authorized:
            return ""
        tenant_scope = self.tenant_scope_resolver(scope)
        loaded: list[tuple[str, RepoKnowledgeProfile]] = []
        for repo_key in authorized:
            profile = await self.store.load(tenant_scope, repo_key)
            if profile is not None:
                loaded.append((repo_key, profile))
        if not loaded:
            return ""
        # Re-check current grants before releasing cached text into the prompt.
        still_authorized = set(await self._authorized_repos(scope))
        summaries: list[str] = []
        for repo_key, profile in loaded:
            if repo_key not in still_authorized:
                continue
            summaries.append(render_profile_summary(profile, max_bytes=self.max_bytes))
        if not summaries:
            return ""
        return _truncate_utf8("\n\n".join(summaries), self.max_bytes)
