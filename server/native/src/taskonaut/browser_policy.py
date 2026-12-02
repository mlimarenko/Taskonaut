"""Task-scoped browser policy prepared from admitted workspace authority.

The policy is derived on the trusted worker, never accepted from model output
or page content. It names the task's browser state, the origins the task may
act on, the structured actions it may dispatch, and the lifetime and
task-owned data roots. It does not mount cookies, homes or workstation
credentials; authenticated access stays in the shared visible browser through
the human sign-in handoff.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from .browser_outcomes import BrowserNotDispatched
from .models import SessionLink

if TYPE_CHECKING:
    from pydantic_ai.workspaces import WorkspaceRef

    from .contracts import RunScope
    from .database import Database

ActionName = Literal[
    "open", "select", "close", "back", "forward", "reload",
    "click", "fill", "type", "key", "scroll",
    "tabs", "inspect", "screenshot",
]
# Structured actions only: navigation, page input and passive observation.
# Raw JavaScript, CDP methods, shell fragments and filesystem paths are not
# representable. The guest additionally requires a prepared origin before it
# submits page input (click, fill, type, key, scroll).
PERMITTED_ACTIONS: tuple[ActionName, ...] = (
    "open", "select", "close", "back", "forward", "reload", "click", "fill",
    "type", "key", "scroll", "tabs", "inspect", "screenshot",
)
# The prepared runner keeps one retained Chromium profile per slot. It is the
# human and task browser state, never a mounted Hermes home or a second runtime.
SHARED_PROFILE_ROOT = "/home/taskonaut/.taskonaut-browser"
FORBIDDEN_ROOTS = ("/hermes-personal-browser", SHARED_PROFILE_ROOT)
CAPTURE_BASE = "/workspace/.taskonaut/browser-captures"
DOWNLOAD_BASE = "/downloads"
# Page-input actions; the sealed browser acceptance policy can withhold them.
STATEFUL_ACTIONS = frozenset({"click", "fill", "type", "key", "scroll"})


def origin_key(url: str) -> str | None:
    """Canonical scheme/host/port key, or None for a non-HTTP(S) address."""
    if (
        not isinstance(url, str) or not url
        or any(ord(character) < 33 or ord(character) == 127 for character in url)
    ):
        return None
    try:
        parsed = urlsplit(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
        return None
    if ":" in host:
        host = f"[{host}]"
    return f"{parsed.scheme.lower()}|{host}|{port}"


def task_identity(reference: WorkspaceRef, scope: RunScope) -> str:
    """One browser state identity per conversation's prepared workspace."""
    material = json.dumps(
        {"provider": reference.provider, "workspace": reference.id,
         "workspace_scope": scope.workspace_key, "session": scope.session_id},
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode()
    return hashlib.sha256(b"taskonaut-browser-state-v1:" + material).hexdigest()


class BrowserWorkspacePolicy(BaseModel):
    """Prepared limits for one task's browser work.

    ``identity`` names only task-owned captures, downloads and traces. The
    retained shared Chromium profile is outside every task-owned root, so
    cleanup cannot touch it, a retained computer, or a neighbouring run.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    identity: str = Field(pattern=r"^[0-9a-f]{64}$")
    allowed_origins: tuple[str, ...]
    permitted_actions: tuple[ActionName, ...]
    issued_at: float
    expires_at: float
    capture_root: str
    download_root: str
    redacted_traces: Literal[True] = True
    acl_mode: Literal["0700"] = "0700"
    viewport: tuple[int, int] | None = None

    @field_validator("viewport")
    @classmethod
    def bounded_viewport(cls, value: tuple[int, int] | None) -> tuple[int, int] | None:
        if value is None:
            return value
        width, height = value
        if not (320 <= width <= 3840 and 320 <= height <= 2160):
            raise ValueError("The browser viewport must be between 320x320 and 3840x2160.")
        return value

    def active(self, now: float | None = None) -> bool:
        return (now if now is not None else time.time()) < self.expires_at

    def require_action(self, action: object, now: float | None = None) -> ActionName:
        if not self.active(now):
            raise BrowserNotDispatched("The prepared browser policy expired. Inspect the computer before another action.")
        if not isinstance(action, str) or action not in self.permitted_actions:
            raise BrowserNotDispatched(
                "This browser command is outside the task's prepared policy. "
                "Use the structured browser tools; shell, CDP and arbitrary evaluation are not permitted."
            )
        return action

    def owns(self, path: str) -> bool:
        """True only for paths strictly inside the task-owned data roots."""
        value = os.path.normpath(path) if isinstance(path, str) else ""
        if not value or not os.path.isabs(value) or value.startswith("//"):
            return False
        for forbidden in FORBIDDEN_ROOTS:
            if value == forbidden or value.startswith(forbidden + os.sep):
                return False
        for root in (self.capture_root, self.download_root):
            if value == root:
                continue
            if value.startswith(root + os.sep):
                return True
        return False

    def dispatch_view(self) -> dict[str, object]:
        """Bounded policy data for the pinned guest helper."""
        return {
            "identity": self.identity,
            "allowed_origins": list(self.allowed_origins),
            "permitted_actions": list(self.permitted_actions),
            "expires_at": self.expires_at,
            "capture_root": self.capture_root,
            "download_root": self.download_root,
            "redacted_traces": self.redacted_traces,
            "acl_mode": self.acl_mode,
            "viewport": [self.viewport[0], self.viewport[1]] if self.viewport is not None else None,
        }


class BrowserAssertion(BaseModel):
    """One mechanical assertion over an observed page."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["url", "text"]
    expected: str = Field(min_length=1, max_length=2000)

    @field_validator("expected")
    @classmethod
    def bounded_expected(cls, value: str) -> str:
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError("A browser assertion must not contain control characters.")
        return value


def evaluate_assertions(
    assertions: list[BrowserAssertion], url: str, snapshot: str, *, truncated: bool,
) -> dict[str, object]:
    """Evaluate the declared assertions against one observed page.

    A truncated snapshot cannot prove a text assertion, so it is a failure, not
    a silent pass. The caller must not treat a screenshot as a pass either.
    """
    results = []
    for assertion in assertions:
        if assertion.kind == "url":
            passed = url == assertion.expected
        else:
            passed = not truncated and assertion.expected in snapshot
        results.append({"kind": assertion.kind, "expected": assertion.expected, "passed": passed})
    return {
        "assertions": results,
        "passed": bool(results) and all(item["passed"] for item in results),
        "truncated": truncated,
    }


def prepared(
    reference: WorkspaceRef, scope: RunScope, *, origins: tuple[str, ...] = (),
    now: float | None = None, lifetime: float = 90, mutations: bool = True,
    viewport: tuple[int, int] | None = None,
) -> BrowserWorkspacePolicy:
    identity = task_identity(reference, scope)
    issued = time.time() if now is None else now
    return BrowserWorkspacePolicy(
        identity=identity,
        allowed_origins=tuple(sorted({key for url in origins if (key := origin_key(url))})),
        permitted_actions=tuple(
            action for action in PERMITTED_ACTIONS if mutations or action not in STATEFUL_ACTIONS
        ),
        issued_at=issued,
        expires_at=issued + lifetime,
        capture_root=f"{CAPTURE_BASE}/{identity}",
        download_root=f"{DOWNLOAD_BASE}/{identity}",
        viewport=viewport,
    )


async def for_scope(
    database: Database, scope: RunScope, reference: WorkspaceRef, *, starting: bool, now: float | None = None,
) -> BrowserWorkspacePolicy:
    """Prepare the policy from the sealed owner contract, else owner-trusted session links.

    A browser acceptance policy in the goal contract is the owner-authored
    boundary: its origins and mutation allowance replace the chat link list, so
    the model cannot widen its own browser rights by attaching a link.
    Without such a contract only owner-trusted links apply: ``attach_link``
    writes links that stay untrusted here, so the model cannot widen its own
    browser origins between turns.
    """
    terms = getattr(getattr(scope, "goal_contract", None), "terms", None)
    acceptance = getattr(terms, "acceptance_policy", None) if terms is not None else None
    from .acceptance_contracts import BrowserAcceptancePolicy

    if isinstance(acceptance, BrowserAcceptancePolicy):
        return prepared(
            reference, scope, origins=acceptance.allowed_origins, now=now,
            lifetime=660 if starting else 90, mutations=acceptance.allow_mutations,
            viewport=(acceptance.viewport.width, acceptance.viewport.height),
        )
    async with database.sessions() as db:
        origins = tuple((await db.scalars(select(SessionLink.url).where(
            SessionLink.session_id == scope.session_id,
            SessionLink.origin_trusted.is_(True),
        ))).all())
    return prepared(reference, scope, origins=origins, now=now, lifetime=660 if starting else 90)


def attach(policy: BrowserWorkspacePolicy, command: dict[str, object]) -> dict[str, object]:
    """Validate one command and carry the bounded policy to the guest helper."""
    policy.require_action(command.get("action"))
    return {**command, "policy": policy.dispatch_view()}
