"""Task-scoped browser policy prepared from admitted workspace authority.

The policy is derived on the trusted worker, never accepted from model output
or page content. It names the task's browser state, the origins the task may
act on, the structured actions it may dispatch, and the lifetime and
task-owned data roots. It does not mount cookies, homes or workstation
credentials; authenticated access stays in the shared visible browser through
the human sign-in handoff.
"""
import hashlib
import json
import os
import re
import time
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select

from .browser_outcomes import BrowserNotDispatched
from .models import Event, SessionLink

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
PREVIEW_EVENT_KIND = "runner_preview"
PREVIEW_MIN_PORT = 10000
PREVIEW_MAX_PORT = 19999
# Page-input actions; the sealed browser acceptance policy can withhold them.
STATEFUL_ACTIONS = frozenset({"click", "fill", "type", "key", "scroll"})


def preview_origin(url: str) -> str | None:
    """Return canonical http://127.0.0.1:<port> for a safe preview port, else None."""
    if (
        not isinstance(url, str) or not url
        or any(ord(character) < 33 or ord(character) == 127 for character in url)
    ):
        return None
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.lower() != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.username is not None
        or parsed.password is not None
        or port is None
        or not PREVIEW_MIN_PORT <= port <= PREVIEW_MAX_PORT
    ):
        return None
    return f"http://127.0.0.1:{port}"


def preview_event_identity(session_id: str, workspace_id: str) -> str:
    """Host event identity for one active local preview bound to a workspace."""
    return "runner-preview:" + hashlib.sha256(f"{session_id}:{workspace_id}".encode()).hexdigest()


async def record_preview_event(
    database: Database, scope: RunScope, workspace_id: str, *,
    preview_id: str, url: str, expires_at: float, active: bool,
) -> dict[str, object]:
    """Persist a host-sealed runner_preview event for an exact 127.0.0.1 preview port."""
    origin = preview_origin(url)
    if origin is None:
        raise ValueError("Preview URL must target http://127.0.0.1 on ports 10000-19999.")
    if not isinstance(preview_id, str) or not preview_id:
        raise ValueError("Preview identity is required.")
    payload: dict[str, object] = {
        "preview_id": preview_id,
        "workspace_id": workspace_id,
        "origin": origin,
        "url": url,
        "expires_at": float(expires_at),
        "active": bool(active),
    }
    identity = preview_event_identity(scope.session_id, workspace_id)
    content = database.security.seal(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    async with database.sessions.begin() as db:
        row = await db.scalar(select(Event).where(Event.kind == PREVIEW_EVENT_KIND, Event.identity == identity))
        if row is None:
            db.add(Event(
                session_id=scope.session_id, turn_id=scope.turn_id,
                kind=PREVIEW_EVENT_KIND, identity=identity, content=content,
            ))
        else:
            row.turn_id = scope.turn_id
            row.content = content
    return payload


async def active_preview_origin(
    database: Database, session_id: str, workspace_id: str, *, now: float | None = None,
) -> str | None:
    """Return the exact active http://127.0.0.1:<port> origin for this session/workspace, if any."""
    identity = preview_event_identity(session_id, workspace_id)
    async with database.sessions() as db:
        row = await db.scalar(select(Event).where(Event.kind == PREVIEW_EVENT_KIND, Event.identity == identity))
    if row is None:
        return None
    try:
        payload = json.loads(database.security.unseal(row.content))
    except Exception:  # noqa: BLE001 - tampered/unreadable receipt fails closed
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("active") is not True or payload.get("workspace_id") != workspace_id:
        return None
    expires_at = payload.get("expires_at")
    if type(expires_at) not in (int, float) or (now if now is not None else time.time()) >= expires_at:
        return None
    origin = preview_origin(str(payload.get("url") or ""))
    if origin is None or origin != payload.get("origin"):
        return None
    return origin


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

    def require_keyboard(self) -> None:
        """Refuse keyboard input the prepared policy withholds.

        Keyboard input is stateful page input: a sealed acceptance policy that
        denies mutations prepares no stateful actions, so a keyboard_sequence
        assertion cannot run under that owner-declared boundary even though
        its carrier action is the stateless ``inspect``.
        """
        if "key" not in self.permitted_actions:
            raise BrowserNotDispatched(
                "The prepared browser policy withholds keyboard input, so a keyboard_sequence "
                "assertion cannot run. Use assertions that do not press keys."
            )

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


BrowserRole = Literal["button", "link", "textbox", "checkbox", "radio", "combobox", "tab", "menuitem"]
KeyboardKey = Literal[
    "Tab",
    "Shift+Tab",
    "Enter",
    "Space",
    "Escape",
    "ArrowUp",
    "ArrowDown",
    "ArrowLeft",
    "ArrowRight",
    "Home",
    "End",
]
KEYBOARD_KEYS: frozenset[str] = frozenset({
    "Tab",
    "Shift+Tab",
    "Enter",
    "Space",
    "Escape",
    "ArrowUp",
    "ArrowDown",
    "ArrowLeft",
    "ArrowRight",
    "Home",
    "End",
})


def _reject_control_chars(value: str, message: str) -> str:
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(message)
    return value


class BrowserKeyboardStep(BaseModel):
    """One deterministic keyboard press and expected resulting focus state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: KeyboardKey
    role: BrowserRole | None = Field(default=None, exclude_if=lambda value: value is None)
    expected: str | None = Field(
        default=None, min_length=1, max_length=300, exclude_if=lambda value: value is None,
    )
    expected_pattern: str | None = Field(
        default=None, min_length=1, max_length=200, exclude_if=lambda value: value is None,
    )
    require_in_view: bool = False

    @field_validator("expected", "expected_pattern")
    @classmethod
    def bounded_step_text(cls, value: str | None) -> str | None:
        if value is not None:
            return _reject_control_chars(value, "A keyboard assertion step must not contain control characters.")
        return value

    @model_validator(mode="after")
    def check_step(self) -> BrowserKeyboardStep:
        if self.expected is not None and self.expected_pattern is not None:
            raise ValueError("Specify either expected or expected_pattern, not both.")
        if self.expected is not None and not self.expected.strip():
            raise ValueError("An expected accessible name must not be blank.")
        if self.expected_pattern is not None:
            try:
                re.compile(self.expected_pattern)
            except re.error as error:
                raise ValueError("expected_pattern must be a valid regular expression.") from error
        if (
            self.role is None
            and self.expected is None
            and self.expected_pattern is None
            and not self.require_in_view
        ):
            raise ValueError(
                "A keyboard step must declare an expected role, accessible name, pattern, or in-view focus expectation."
            )
        return self


class BrowserAssertion(BaseModel):
    """One mechanical assertion over an observed page."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[
        "url", "text", "focused", "focus_geometry_in_view", "horizontal_overflow", "keyboard_sequence",
    ]
    expected: str = Field(default="", max_length=2000)
    role: BrowserRole | None = Field(default=None, exclude_if=lambda value: value is None)
    steps: tuple[BrowserKeyboardStep, ...] | None = Field(
        default=None, min_length=1, max_length=16, exclude_if=lambda value: value is None,
    )

    @field_validator("expected")
    @classmethod
    def bounded_expected(cls, value: str) -> str:
        return _reject_control_chars(value, "A browser assertion must not contain control characters.")

    @model_validator(mode="after")
    def check_target(self) -> BrowserAssertion:
        if self.kind == "keyboard_sequence":
            if self.steps is None:
                raise ValueError("A keyboard_sequence assertion requires 1 to 16 steps.")
            if self.role is not None:
                raise ValueError("Only a focus assertion takes a role.")
            return self
        if self.steps is not None:
            raise ValueError("Only a keyboard_sequence assertion takes steps.")
        if not self.expected:
            raise ValueError("A browser assertion requires a non-empty expected value.")
        if self.kind in ("focused", "focus_geometry_in_view"):
            if not self.role or not self.expected.strip() or len(self.expected) > 300:
                raise ValueError("A focus assertion needs a role and an exact accessible name of up to 300 characters.")
        elif self.role is not None:
            raise ValueError("Only a focus assertion takes a role.")
        if self.kind == "horizontal_overflow" and self.expected != "0":
            raise ValueError("A horizontal overflow assertion must require zero pixels of page overflow.")
        return self


def focus_target(assertions: list[BrowserAssertion] | tuple[BrowserAssertion, ...]) -> dict[str, str] | None:
    targets = [item for item in assertions if item.kind in ("focused", "focus_geometry_in_view")]
    if len({(item.role, item.expected) for item in targets}) > 1 or len({item.kind for item in targets}) != len(targets):
        raise ValueError("One browser observation can check only one focused element.")
    if not targets:
        return None
    return {"role": targets[0].role, "name": targets[0].expected}


def keyboard_sequence(
    assertions: list[BrowserAssertion] | tuple[BrowserAssertion, ...],
) -> list[dict[str, object]] | None:
    sequences = [item for item in assertions if item.kind == "keyboard_sequence"]
    if len(sequences) > 1:
        raise ValueError("One browser observation can run only one keyboard sequence.")
    if not sequences or not sequences[0].steps:
        return None
    return [step.model_dump(mode="json") for step in sequences[0].steps]


def assertion_event_identity(session_id: str, viewport_key: str | None = None) -> str:
    """Host event identity for one browser assertion verdict, optionally scoped by viewport."""
    material = f"{session_id}:{viewport_key}" if viewport_key else session_id
    return "browser-assertion:" + hashlib.sha256(material.encode()).hexdigest()


def _evaluate_keyboard_sequence(
    steps: tuple[BrowserKeyboardStep, ...], observed: object,
) -> tuple[bool, list[dict[str, object]]]:
    if not isinstance(observed, list) or len(observed) != len(steps):
        return False, []
    step_results: list[dict[str, object]] = []
    for step, item in zip(steps, observed, strict=True):
        if not isinstance(item, dict):
            step_results.append({**step.model_dump(mode="json"), "observed": None, "passed": False})
            continue
        key_ok = item.get("key") == step.key
        focused_ok = item.get("focused") is True
        role_ok = step.role is None or item.get("role") == step.role
        name = item.get("name")
        if step.expected is not None:
            name_ok = isinstance(name, str) and name == step.expected
        elif step.expected_pattern is not None:
            name_ok = isinstance(name, str) and re.search(step.expected_pattern, name) is not None
        else:
            name_ok = True
        in_view_ok = not step.require_in_view or item.get("focus_geometry_in_view") is True
        step_passed = key_ok and focused_ok and role_ok and name_ok and in_view_ok
        step_results.append({
            **step.model_dump(mode="json"),
            "observed": {
                "focused": item.get("focused"),
                "role": item.get("role"),
                "name": name if isinstance(name, str) else None,
                "focus_geometry_in_view": item.get("focus_geometry_in_view"),
            },
            "passed": step_passed,
        })
    return bool(step_results) and all(entry["passed"] for entry in step_results), step_results


def evaluate_assertions(
    assertions: list[BrowserAssertion], url: str, snapshot: str, *, truncated: bool,
    focused: bool | None = None, focus_geometry_in_view: bool | None = None,
    horizontal_overflow: int | None = None,
    keyboard_results: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    """Evaluate the declared assertions against one observed page.

    A truncated snapshot cannot prove a text assertion, so it is a failure, not
    a silent pass. The caller must not treat a screenshot as a pass either.
    """
    results = []
    for assertion in assertions:
        extra: dict[str, object] = {}
        if assertion.kind == "url":
            passed = url == assertion.expected
        elif assertion.kind == "text":
            passed = not truncated and assertion.expected in snapshot
        elif assertion.kind == "focused":
            passed = focused is True
        elif assertion.kind == "focus_geometry_in_view":
            passed = focused is True and focus_geometry_in_view is True
        elif assertion.kind == "keyboard_sequence":
            passed, step_results = _evaluate_keyboard_sequence(assertion.steps or (), keyboard_results)
            extra["step_results"] = step_results
        else:
            passed = type(horizontal_overflow) is int and horizontal_overflow == 0
        results.append({**assertion.model_dump(mode="json"), **extra, "passed": passed})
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
    viewport: tuple[int, int] | None = None,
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
        required = acceptance.required_viewports()
        allowed_sizes = {(item.width, item.height) for item in required}
        if viewport is not None:
            if viewport not in allowed_sizes:
                raise BrowserNotDispatched("The requested viewport is not in the owner's required viewports.")
            selected_viewport: tuple[int, int] | None = viewport
        elif len(required) == 1:
            selected_viewport = (required[0].width, required[0].height)
        else:
            selected_viewport = None
        origins = list(acceptance.allowed_origins)
        if acceptance.allow_local_preview:
            preview = await active_preview_origin(database, scope.session_id, reference.id, now=now)
            if preview is not None:
                origins.append(preview)
        return prepared(
            reference, scope, origins=tuple(origins), now=now,
            lifetime=660 if starting else 90, mutations=acceptance.allow_mutations,
            viewport=selected_viewport,
        )
    async with database.sessions() as db:
        origins = tuple((await db.scalars(select(SessionLink.url).where(
            SessionLink.session_id == scope.session_id,
            SessionLink.origin_trusted.is_(True),
        ))).all())
    return prepared(reference, scope, origins=origins, now=now, lifetime=660 if starting else 90, viewport=viewport)


def attach(policy: BrowserWorkspacePolicy, command: dict[str, object]) -> dict[str, object]:
    """Validate one command and carry the bounded policy to the guest helper."""
    policy.require_action(command.get("action"))
    if "keyboard_sequence" in command:
        policy.require_keyboard()
    return {**command, "policy": policy.dispatch_view()}
