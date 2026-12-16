"""Durable cross-worker fencing for one canonical engineering target.

The claim is an additive row keyed by the canonical target. It is not a second
parallel gate: ``effect_gate`` still serialises sibling workflow effects and the
computer keeps its advisory lease. This row only lets every worker see one
holder and one fencing epoch before provider I/O.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from cryptography.fernet import InvalidToken
from pydantic_ai.exceptions import ToolFailed
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .contracts import RunScope
from .models import Connection, Effect, Session, Turn, now
from .target_claim_models import TargetClaim

if TYPE_CHECKING:
    from .database import Database

# Routine reversible workspace writes obtain bounded pre-authorization; a
# higher-risk effect still needs the explicit contract allowance that
# ``goals.authorize_tool`` checks before this service is reached.
WRITE_TTL_SECONDS = 60
CLAIM_TTL_SECONDS = 120
REMEDIATION_HOLD_EXPIRES_AT = 2_147_483_647
MUTATING_EFFECTS = frozenset({"write", "publish", "deploy", "delete"})
TARGET = re.compile(r"^(?:grant|workspace):[^\s]+$")


class TargetClaimRefused(PermissionError):
    """The target is held by another writer or the presented claim is stale."""


class TargetClaimBusy(TargetClaimRefused):
    """Another task or its unresolved effect holds the target."""


@dataclass(frozen=True)
class TargetClaimGrant:
    target: str
    epoch: int
    digest: str
    policy_generation: int
    policy_key: str
    expires_at: int


@dataclass(frozen=True)
class FindingReservation:
    target: str
    epoch: int
    status: Literal["reserved", "already_reserved"]


def inputs_digest(name: str, args: dict[str, Any], *, grant_id: str | None = None) -> str:
    """Bind one dispatch to its tool, arguments and selected grant."""
    try:
        encoded = json.dumps(
            {"grant": grant_id, "arguments": args, "operation": name},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        )
    except (TypeError, ValueError, RecursionError) as error:
        raise TargetClaimRefused("The target claim inputs are not bounded stable JSON.") from error
    return hashlib.sha256(encoded.encode()).hexdigest()


# Only an explicit numeric project ID is an unambiguous provider identity. A
# namespace path can alias the same project, so it keeps the grant-wide fence
# rather than creating a second, non-conflicting key for one project.
_GITLAB_PROJECT = re.compile(r"^[1-9][0-9]*$")
_GITLAB_REF = re.compile(r"^[^\s\x00-\x1f\x7f]+$")
_GITLAB_SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_YOUTRACK_ID = re.compile(r"(?:0|[1-9][0-9]*)-(?:0|[1-9][0-9]*)")
_YOUTRACK_READABLE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:-A)?-[0-9]+")
_MERGE_REQUEST_OPERATIONS = frozenset({
    "gitlab_update_merge_request", "gitlab_comment_merge_request", "gitlab_merge_merge_request",
})


def gitlab_project_id(value: object) -> str | None:
    """Return one exact positive decimal GitLab project ID, never an alias or path."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if (not isinstance(value, str) or not value or len(value) > 512
            or _GITLAB_PROJECT.fullmatch(value) is None):
        return None
    return value


def _gitlab_ref(value: object, *, maximum: int) -> str | None:
    if (not isinstance(value, str) or not value or len(value) > maximum
            or _GITLAB_REF.fullmatch(value) is None or "\\" in value
            or any(part in {"", ".", ".."} for part in value.split("/"))):
        return None
    return value


def _gitlab_claim_target(grant_id: str, kind: str, *parts: str) -> str:
    key = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return f"grant:{grant_id}:gitlab-{kind}:" + hashlib.sha256(key.encode()).hexdigest()


def connector_claim_target(
    name: str, args: dict[str, Any], *, grant_id: str | None, provider: str,
) -> str:
    """The canonical target one connector write actually serialises.

    Operations without an unambiguous resource keep the account-wide fence.
    The engineering contract still checks the grant separately.
    """
    base = f"grant:{grant_id}"
    if provider == "youtrack" and grant_id:
        from app.youtrack_tools import WORK_OPERATIONS

        # An exact existing issue selection only reads and confirms that issue, so
        # its exact numeric or readable key can share the per-issue fence. Writes
        # use only the canonical internal ID; discovery or creation serializes
        # per project because one search phrase can match another search's issue.
        if name == "youtrack_issue_find_or_create":
            issue = args.get("issue_id")
            if isinstance(issue, str) and (
                _YOUTRACK_ID.fullmatch(issue) or _YOUTRACK_READABLE.fullmatch(issue)
            ):
                return f"{base}:youtrack-issue:{issue}"
            project = args.get("project")
            if isinstance(project, str) and _YOUTRACK_ID.fullmatch(project):
                return f"{base}:youtrack-project:{project}"
        elif name in WORK_OPERATIONS:
            # A readable key is a mutable alias, so real holder transitions
            # narrow only on the canonical internal issue ID.
            issue = args.get("issue_id")
            if isinstance(issue, str) and _YOUTRACK_ID.fullmatch(issue):
                return f"{base}:youtrack-issue:{issue}"
    if provider != "gitlab" or not grant_id:
        return base
    project = gitlab_project_id(args.get("project_id"))
    if project is None:
        return base
    if name == "gitlab_create_commit":
        branch = _gitlab_ref(args.get("branch"), maximum=1024)
        if branch is not None:
            return _gitlab_claim_target(grant_id, "branch", project, branch)
        # A first commit derives its isolated branch after admission. Identical
        # retries still share one target, while another change from the same
        # base is a different future branch and may proceed in parallel.
        digest = inputs_digest(name, args, grant_id=grant_id)
        start_sha = args.get("start_sha")
        start = start_sha if isinstance(start_sha, str) and _GITLAB_SHA.fullmatch(start_sha) else ""
        return _gitlab_claim_target(grant_id, "commit-base", project, start, digest)
    if name == "gitlab_create_merge_request":
        source = _gitlab_ref(args.get("source_branch"), maximum=1024)
        return base if source is None else _gitlab_claim_target(grant_id, "branch", project, source)
    if name in _MERGE_REQUEST_OPERATIONS:
        iid = args.get("iid")
        return _gitlab_claim_target(grant_id, "merge-request", project, str(iid)) if (
            type(iid) is int and iid > 0
        ) else base
    return base


def _validate(target: str, effect: str) -> None:
    if not isinstance(target, str) or len(target) > 550 or TARGET.fullmatch(target) is None:
        raise TargetClaimRefused("A target claim requires one canonical engineering target.")
    if effect not in MUTATING_EFFECTS:
        raise TargetClaimRefused("A target claim requires a mutating engineering effect.")


def _policy(scope: RunScope) -> tuple[int, str]:
    return scope.goal_generation or 0, scope.grants_key


MAX_ADMITTED_PAIRS = 8
"""One holder may have several calls in flight; each admitted pair stays verifiable."""


def _admitted(value: str | None) -> list[dict[str, str]]:
    """The bounded (effect, digest) pairs admitted under the current holder."""
    if not value:
        return []
    try:
        items = json.loads(value)
    except ValueError:
        return []
    if not isinstance(items, list):
        return []
    return [
        {"effect": item["effect"], "digest": item["digest"]}
        for item in items
        if isinstance(item, dict)
        and isinstance(item.get("effect"), str) and isinstance(item.get("digest"), str)
    ][-MAX_ADMITTED_PAIRS:]


def _admitted_json(pairs: list[dict[str, str]]) -> str:
    return json.dumps(pairs[-MAX_ADMITTED_PAIRS:], sort_keys=True, separators=(",", ":"))


class TargetClaims:
    def __init__(self, database: Database):
        self.database = database

    @asynccontextmanager
    async def _session(self, db: AsyncSession | None) -> AsyncIterator[AsyncSession]:
        if db is not None:
            yield db
            return
        async with self.database.sessions.begin() as session:
            yield session

    async def _lock_grant(self, db: AsyncSession, scope: RunScope, target: str) -> str | None:
        # Serialize admission, not provider I/O. The first claim may have no row to lock.
        for grant in scope.grants:
            general = f"grant:{grant.id}"
            if grant.kind not in {"gitlab", "youtrack"} or not (
                target == general or target.startswith(f"{general}:{grant.kind}-")
            ):
                continue
            if db.get_bind().dialect.name == "postgresql":
                await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:target, 0))"), {"target": general})
            else:
                await db.execute(update(Connection).where(Connection.id == grant.id).values(revision=Connection.revision))
            return general
        return None

    async def _live_holder(self, db: AsyncSession, row: TargetClaim) -> bool:
        turn = await db.get(Turn, row.turn_id)
        session = await db.get(Session, row.session_id)
        return (turn is not None and turn.status == "running"
                and session is not None and session.active_turn == turn.id)

    async def _check_overlap(self, db: AsyncSession, scope: RunScope, general: str, target: str, stamp: int) -> None:
        overlap = (TargetClaim.target.startswith(general + ":", autoescape=True)
                   if target == general else TargetClaim.target == general)
        foreign = select(TargetClaim).where(overlap, TargetClaim.turn_id != scope.turn_id)
        live = foreign.join(Turn, Turn.id == TargetClaim.turn_id).join(Session, Session.id == TargetClaim.session_id).where(
            TargetClaim.state == "claimed", TargetClaim.expires_at > stamp,
            Turn.status == "running", Session.active_turn == Turn.id,
        )
        if await db.scalar(live.limit(1)):
            raise TargetClaimBusy("Another task holds this engineering target.")
        pending = await db.scalars(select(Effect).where(
            Effect.turn_id.in_(foreign.with_only_columns(TargetClaim.turn_id)), Effect.state == "pending",
        ))
        if any(self._pending_conflicts(row, general, target) for row in pending):
            raise TargetClaimBusy("The previous holder still has an unresolved effect on this target.")

    def _pending_conflicts(self, effect: Effect, general: str | None, target: str) -> bool:
        if general is None:
            return True
        from .connector_effects import load_evidence

        try:
            evidence = load_evidence(self.database, effect)
        except (ToolFailed, InvalidToken, ValueError, TypeError, RecursionError):
            return True
        binding = evidence.binding
        if (binding.scope.session_id, binding.scope.turn_id, binding.scope.actor_id) != (
            effect.session_id, effect.turn_id, effect.actor_id,
        ):
            return True
        if general != f"grant:{binding.grant_id}":
            return False
        # Model arguments precede normalization and cannot recreate admission keys.
        # Without a durable dispatch receipt, keep the full existing fence.
        if evidence.dispatch is None or not evidence.dispatch.claim_targets:
            return True
        targets = evidence.dispatch.claim_targets
        return target == general or general in targets or target in targets

    async def admit(
        self, scope: RunScope, *, target: str, effect: str, name: str, args: dict[str, Any],
        grant_id: str | None = None,
    ) -> TargetClaimGrant | None:
        """Take the pre-dispatch claim for one admitted mutating call."""
        if effect not in MUTATING_EFFECTS:
            return None
        from .connection_policy import PROHIBITED_TOOLS

        if name in PROHIBITED_TOOLS:
            raise TargetClaimRefused("This operation is prohibited by connection policy.")
        ttl = WRITE_TTL_SECONDS if effect == "write" and target.startswith("workspace:") else CLAIM_TTL_SECONDS
        return await self.claim(
            scope, target=target, effect=effect, intent=name,
            digest=inputs_digest(name, args, grant_id=grant_id), ttl=ttl,
        )

    async def claim(
        self, scope: RunScope, *, target: str, effect: str, intent: str,
        digest: str, ttl: int = CLAIM_TTL_SECONDS,
    ) -> TargetClaimGrant:
        """Insert epoch 1, renew the current holder, or take over an expired claim."""
        _validate(target, effect)
        if len(intent) > 200:
            raise TargetClaimRefused("The target claim intent is too long.")
        generation, key = _policy(scope)
        pair = {"effect": effect, "digest": digest}
        async with self._session(None) as db:
            general = await self._lock_grant(db, scope, target)
            stamp = int(time.time())
            expires_at = stamp + max(1, int(ttl))
            if general is not None:
                await self._check_overlap(db, scope, general, target, stamp)
            row = await db.get(TargetClaim, target, populate_existing=True)
            if row is not None and row.state == "remediation_held":
                raise TargetClaimRefused("This project finding already has a remediation reservation.")
            if row is None:
                db.add(TargetClaim(
                    target=target, epoch=1, actor_id=scope.actor_id, session_id=scope.session_id,
                    turn_id=scope.turn_id, intent=intent, effect=effect, digests=_admitted_json([pair]),
                    policy_generation=generation, policy_key=key, state="claimed",
                    expires_at=expires_at,
                ))
                try:
                    await db.flush()
                except IntegrityError as error:
                    raise TargetClaimRefused("Another worker claimed this target.") from error
                return TargetClaimGrant(target, 1, digest, generation, key, expires_at)
            seen = row.epoch
            same_holder = (
                row.actor_id == scope.actor_id and row.session_id == scope.session_id
                and row.turn_id == scope.turn_id
            )
            if row.state == "claimed" and same_holder:
                # The same task keeps its claim across expiry: an expired row of
                # the caller's own turn is a renewal, never a takeover, so its own
                # unresolved effect cannot refuse its next step.
                admitted = _admitted(row.digests)
                if pair not in admitted:
                    admitted.append(pair)
                epoch = await db.scalar(update(TargetClaim).where(
                    TargetClaim.target == target, TargetClaim.epoch == seen,
                    TargetClaim.state == "claimed",
                    TargetClaim.actor_id == scope.actor_id,
                    TargetClaim.session_id == scope.session_id,
                    TargetClaim.turn_id == scope.turn_id,
                ).values(
                    epoch=seen + 1, intent=intent, effect=effect, digests=_admitted_json(admitted),
                    policy_generation=generation, policy_key=key, expires_at=expires_at,
                    settled_at=None,
                ).returning(TargetClaim.epoch))
                if epoch is None:
                    raise TargetClaimRefused("The target claim changed during renewal.")
                return TargetClaimGrant(target, epoch, digest, generation, key, expires_at)
            if row.state == "claimed" and row.expires_at > stamp and await self._live_holder(db, row):
                raise TargetClaimBusy("Another task holds this engineering target.")
            # An unresolved effect of the previous holder turn is never preempted:
            # its outcome must be reconciled before another task may write the
            # target. Each session can have only one pending effect.
            pending = await db.scalar(select(Effect).where(
                Effect.session_id == row.session_id, Effect.turn_id == row.turn_id, Effect.state == "pending",
            ))
            if pending is not None and self._pending_conflicts(pending, general, target):
                raise TargetClaimBusy("The previous holder still has an unresolved effect on this target.")
            epoch = await db.scalar(update(TargetClaim).where(
                TargetClaim.target == target, TargetClaim.epoch == seen,
            ).values(
                epoch=seen + 1, actor_id=scope.actor_id, session_id=scope.session_id,
                turn_id=scope.turn_id, intent=intent, effect=effect,
                digests=_admitted_json([pair]),
                policy_generation=generation, policy_key=key, state="claimed",
                expires_at=expires_at, settled_at=None,
            ).returning(TargetClaim.epoch))
            if epoch is None:
                raise TargetClaimRefused("The target claim changed during takeover.")
            return TargetClaimGrant(target, epoch, digest, generation, key, expires_at)

    async def reserve_once(
        self, scope: RunScope, *, target: str, effect: str, intent: str, digest: str,
        db: AsyncSession | None = None,
    ) -> FindingReservation:
        """Insert one permanent finding reservation; never renew or expire it."""
        _validate(target, effect)
        if len(intent) > 200:
            raise TargetClaimRefused("The target claim intent is too long.")
        generation, key = _policy(scope)
        pair = {"effect": effect, "digest": digest}
        async with self._session(db) as transaction:
            row = await transaction.get(TargetClaim, target, populate_existing=True)
            if row is not None:
                if row.state != "remediation_held":
                    raise TargetClaimRefused("The target is not available for a remediation reservation.")
                return FindingReservation(target, row.epoch, "already_reserved")
            expires_at = REMEDIATION_HOLD_EXPIRES_AT
            transaction.add(TargetClaim(
                target=target, epoch=1, actor_id=scope.actor_id, session_id=scope.session_id,
                turn_id=scope.turn_id, intent=intent, effect=effect, digests=_admitted_json([pair]),
                policy_generation=generation, policy_key=key, state="remediation_held",
                expires_at=expires_at,
            ))
            try:
                await transaction.flush()
            except IntegrityError as error:
                raise TargetClaimRefused("Another worker reserved this finding.") from error
            return FindingReservation(target, 1, "reserved")

    async def verify_finding_reservation(
        self, scope: RunScope, *, target: str, intent: str, digest: str,
    ) -> None:
        generation, key = _policy(scope)
        async with self._session(None) as db:
            row = await db.get(TargetClaim, target)
            if (row is None or row.state != "remediation_held" or row.intent != intent
                    or (row.actor_id, row.session_id, row.turn_id) != (scope.actor_id, scope.session_id, scope.turn_id)
                    or (row.policy_generation, row.policy_key) != (generation, key)
                    or _admitted(row.digests) != [{"effect": "write", "digest": digest}]):
                raise TargetClaimRefused("This run does not own the retained finding reservation.")

    async def verify_once(self, scope: RunScope, *, target: str, effect: str, intent: str, digest: str) -> None:
        """Verify the permanent stop/settle claim fence created by reserve_once."""
        _validate(target, effect)
        generation, key = _policy(scope)
        async with self._session(None) as db:
            row = await db.get(TargetClaim, target, populate_existing=True)
            if (row is None or row.state != "remediation_held" or row.intent != intent
                    or row.effect != effect
                    or (row.actor_id, row.session_id, row.turn_id) != (scope.actor_id, scope.session_id, scope.turn_id)
                    or (row.policy_generation, row.policy_key) != (generation, key)
                    or _admitted(row.digests) != [{"effect": effect, "digest": digest}]):
                raise TargetClaimRefused("This run does not own the retained one-shot reservation.")

    async def verify_claimed(self, scope: RunScope, *, target: str, effect: str, intent: str, digest: str) -> None:
        """Verify the original holder's durable target claim without renewing or extending it."""
        _validate(target, effect)
        generation, key = _policy(scope)
        async with self._session(None) as db:
            row = await db.get(TargetClaim, target, populate_existing=True)
            if (row is None or row.state != "claimed" or row.intent != intent
                    or row.effect != effect
                    or (row.actor_id, row.session_id, row.turn_id) != (scope.actor_id, scope.session_id, scope.turn_id)
                    or (row.policy_generation, row.policy_key) != (generation, key)
                    or {"effect": effect, "digest": digest} not in _admitted(row.digests)):
                raise TargetClaimRefused("This run does not own the original target claim.")

    async def verify(
        self, scope: RunScope, *, target: str, epoch: int, digest: str, effect: str,
    ) -> TargetClaimGrant:
        """Refuse a dispatch whose authority, holder, epoch or inputs changed."""
        _validate(target, effect)
        return await self._verify(scope, target=target, epoch=epoch, digest=digest, effect=effect)

    async def verify_holder(
        self, scope: RunScope, *, target: str, digest: str, effect: str,
    ) -> TargetClaimGrant:
        """Recheck the current holder immediately before provider I/O.

        The dispatch does not need to carry an epoch: a stale or competing
        holder, an expired claim, changed inputs and a changed policy revision
        all refuse. An explicit ``verify(epoch=...)`` remains available where a
        caller does carry the acquisition epoch.
        """
        _validate(target, effect)
        return await self._verify(scope, target=target, epoch=None, digest=digest, effect=effect)

    async def _verify(
        self, scope: RunScope, *, target: str, epoch: int | None, digest: str, effect: str,
    ) -> TargetClaimGrant:
        generation, key = _policy(scope)
        async with self._session(None) as db:
            row = await db.get(TargetClaim, target, populate_existing=True)
            if row is None:
                raise TargetClaimRefused("This engineering target has no claim.")
            if epoch is not None and row.epoch != epoch:
                raise TargetClaimRefused("The target claim epoch moved; this dispatch is stale.")
            if row.state != "claimed":
                raise TargetClaimRefused("This engineering target claim is no longer active.")
            if row.expires_at <= int(time.time()):
                raise TargetClaimRefused("The engineering target claim expired; reauthorize before dispatch.")
            if (row.actor_id != scope.actor_id or row.session_id != scope.session_id
                    or row.turn_id != scope.turn_id):
                raise TargetClaimRefused("This dispatch does not hold the engineering target claim.")
            if {"effect": effect, "digest": digest} not in _admitted(row.digests):
                raise TargetClaimRefused("The target claim inputs or effect changed.")
            if row.policy_generation != generation or row.policy_key != key:
                raise TargetClaimRefused("The engineering target policy revision changed.")
            return TargetClaimGrant(
                row.target, row.epoch, digest, row.policy_generation, row.policy_key, row.expires_at,
            )

    async def settle(self, scope: RunScope, *, target: str, epoch: int) -> None:
        await self._finish(scope, target=target, epoch=epoch, state="settled")

    async def release(self, scope: RunScope, *, target: str, epoch: int) -> None:
        await self._finish(scope, target=target, epoch=epoch, state="released")

    async def _finish(self, scope: RunScope, *, target: str, epoch: int, state: str) -> None:
        if TARGET.fullmatch(target) is None:
            raise TargetClaimRefused("A target claim requires one canonical engineering target.")
        async with self._session(None) as db:
            changed = await db.scalar(update(TargetClaim).where(
                TargetClaim.target == target, TargetClaim.epoch == epoch,
                TargetClaim.state == "claimed", TargetClaim.actor_id == scope.actor_id,
                TargetClaim.session_id == scope.session_id, TargetClaim.turn_id == scope.turn_id,
            ).values(state=state, settled_at=now(), expires_at=int(time.time()) - 1).returning(TargetClaim.epoch))
            if changed is None:
                raise TargetClaimRefused("The target claim is not held by this dispatch.")
