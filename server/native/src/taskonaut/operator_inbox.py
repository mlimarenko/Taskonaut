"""Connector-agnostic Mission Control Inbox aggregating durable operator attention items."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select

from .database import _session_list_query
from .failed_action_attempts import failed_action_attempt
from .models import Effect, Event, Session, SessionLink, Turn, User, now
from .pr_publications import PRPublication
from .product_automation_models import ProductAutomationBinding, ProductAutomationOccurrence
from .product_requester import can_answer
from .questions import pending_questions
from .settings_models import SettingAutomation, SettingAutomationRun

_REVIEW_WINDOW_DAYS = 7
_REVIEW_LIMIT = 50
_ALERT_LIMIT = 50
_QUESTION_TOOLS = {
    "ask_user_question": "question",
    "credentials_request": "credentials",
    "request_browser_login": "browser_login",
}


class InboxQuestionItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    kind: Literal["question", "credentials", "browser_login"]
    session_id: str
    session_title: str
    turn_id: str
    tool_call_id: str
    tool_name: str
    prompt: str = ""
    required: bool = True
    deadline: str | None = None
    created_at: str


class InboxApprovalItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    session_id: str
    session_title: str
    turn_id: str
    tool_call_id: str
    tool_name: str
    summary: str = ""
    created_at: str


class InboxEffectItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    session_id: str
    session_title: str
    turn_id: str
    tool_name: str
    created_at: str


class InboxReviewItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    session_id: str
    session_title: str
    turn_id: str | None = None
    url: str
    title: str
    provider_label: str
    state: str | None = None
    completed_at: str


class InboxAutomationAlert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    source: Literal["binding", "occurrence", "automation", "run"]
    automation_id: str
    name: str
    status: str
    detail: str = ""
    session_id: str | None = None
    created_at: str


class OperatorInboxSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    questions: int = 0
    approvals: int = 0
    pending_effects: int = 0
    completed_reviews: int = 0
    automation_alerts: int = 0
    attention_count: int = 0


class OperatorInboxResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    generated_at: str
    summary: OperatorInboxSummary
    questions: list[InboxQuestionItem] = Field(default_factory=list)
    approvals: list[InboxApprovalItem] = Field(default_factory=list)
    pending_effects: list[InboxEffectItem] = Field(default_factory=list)
    completed_reviews: list[InboxReviewItem] = Field(default_factory=list)
    automation_alerts: list[InboxAutomationAlert] = Field(default_factory=list)


def _canonical_url(raw: str) -> str:
    parsed = urlsplit(raw.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if parsed.port and not ((scheme == "https" and parsed.port == 443) or (scheme == "http" and parsed.port == 80)):
        netloc = f"{host}:{parsed.port}"
    else:
        netloc = host
    path = parsed.path.rstrip("/") or "/"
    return urlunsplit((scheme, netloc, path, parsed.query, ""))


def _provider_label(url: str, declared: Any = None) -> str:
    if isinstance(declared, str) and declared.strip():
        return declared.strip()
    try:
        host = (urlsplit(url).hostname or "").strip().lower()
    except ValueError:
        return "external"
    return host or "external"


def _extract_question_prompt(call: Any) -> str:
    args = getattr(call, "args", None)
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return ""
    if not isinstance(args, dict):
        return ""
    questions = args.get("questions")
    if isinstance(questions, list) and questions:
        first = questions[0]
        if isinstance(first, dict):
            for key in ("question", "header", "label", "prompt"):
                value = first.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()[:240]
    for key in ("reason", "message", "prompt", "label", "title", "service", "url"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:240]
    return ""


async def _visible_sessions(runtime: Any, user: User) -> dict[str, Session]:
    async with runtime.database.sessions() as db:
        query = _session_list_query(user, archived=False, deleted=False).order_by(Session.updated_at.desc()).limit(200)
        sessions = list(await db.scalars(query))
        if not sessions:
            return {}
        ids = [row.id for row in sessions]
        readable = await runtime.database.machine_readable(db, user, ids)
        candidates = [row for row in sessions if row.id in readable]
    await runtime.database.prefetch_session_audiences(user, [row.id for row in candidates], deleted=False)
    visible: dict[str, Session] = {}
    async with runtime.database.sessions() as db:
        for row in candidates:
            try:
                await runtime.database.allowed_session(db, row.id, user, metadata_only=True)
            except HTTPException as error:
                if error.status_code != 404:
                    raise
            else:
                visible[row.id] = row
    return visible


async def _collect_questions_and_approvals(
    runtime: Any,
    user: User,
    visible: dict[str, Session],
) -> tuple[list[InboxQuestionItem], list[InboxApprovalItem]]:
    waiting = [row for row in visible.values() if row.status == "waiting" and row.active_turn]
    if not waiting:
        return [], []
    turn_ids = [row.active_turn for row in waiting if row.active_turn]
    async with runtime.database.sessions() as db:
        turns = {
            turn.id: turn
            for turn in await db.scalars(
                select(Turn).where(Turn.id.in_(turn_ids), Turn.status == "waiting"),
            )
        }
        deadline_identities = [f"optional-question:{turn_id}" for turn_id in turns]
        deadlines: dict[str, str] = {}
        if deadline_identities:
            for event in await db.scalars(select(Event).where(Event.identity.in_(deadline_identities))):
                try:
                    payload = json.loads(runtime.security.unseal(event.content))
                except InvalidToken, ValueError:
                    continue
                if isinstance(payload, dict) and isinstance(payload.get("deadline"), str):
                    deadlines[event.turn_id] = payload["deadline"]

    questions: list[InboxQuestionItem] = []
    approvals: list[InboxApprovalItem] = []
    for session in waiting:
        turn = turns.get(session.active_turn or "")
        if turn is None:
            continue
        if not await can_answer(runtime, user, turn):
            continue
        try:
            pending = pending_questions(runtime.database, turn)
        except InvalidToken, ValueError:
            continue
        if pending is None:
            continue
        metadata = pending.metadata or {}
        for call in pending.calls or ():
            kind = _QUESTION_TOOLS.get(call.tool_name, "question")
            meta = metadata.get(call.tool_call_id) or {}
            required = meta.get("taskonaut_question_required") is not False
            questions.append(InboxQuestionItem(
                id=f"{turn.id}:{call.tool_call_id}",
                kind=kind,  # type: ignore[arg-type]
                session_id=session.id,
                session_title=session.title,
                turn_id=turn.id,
                tool_call_id=call.tool_call_id,
                tool_name=call.tool_name,
                prompt=_extract_question_prompt(call),
                required=required,
                deadline=deadlines.get(turn.id),
                created_at=turn.created_at,
            ))
        for approval in pending.approvals or ():
            approvals.append(InboxApprovalItem(
                id=f"{turn.id}:{approval.tool_call_id}",
                session_id=session.id,
                session_title=session.title,
                turn_id=turn.id,
                tool_call_id=approval.tool_call_id,
                tool_name=approval.tool_name,
                summary=_extract_question_prompt(approval),
                created_at=turn.created_at,
            ))
    return questions, approvals


async def _collect_pending_effects(
    runtime: Any,
    user: User,
    visible: dict[str, Session],
) -> list[InboxEffectItem]:
    if not visible:
        return []
    async with runtime.database.sessions() as db:
        rows = list(await db.scalars(
            select(Effect).where(
                Effect.session_id.in_(list(visible)),
                Effect.state == "pending",
                ~failed_action_attempt(),
            ).order_by(Effect.created_at.desc()).limit(_ALERT_LIMIT),
        ))
        items: list[InboxEffectItem] = []
        for effect in rows:
            if not await runtime.database.same_person(db, user, effect.actor_id):
                continue
            session = visible.get(effect.session_id)
            if session is None:
                continue
            items.append(InboxEffectItem(
                id=effect.id,
                session_id=effect.session_id,
                session_title=session.title,
                turn_id=effect.turn_id,
                tool_name=effect.tool_name,
                created_at=effect.created_at,
            ))
        return items


async def _collect_completed_reviews(
    runtime: Any,
    visible: dict[str, Session],
) -> list[InboxReviewItem]:
    if not visible:
        return []
    cutoff = (datetime.now(UTC) - timedelta(days=_REVIEW_WINDOW_DAYS)).isoformat()
    session_ids = list(visible)
    async with runtime.database.sessions() as db:
        turns = list(await db.scalars(
            select(Turn).where(
                Turn.session_id.in_(session_ids),
                Turn.status == "completed",
                Turn.finished_at.is_not(None),
                Turn.finished_at >= cutoff,
            ).order_by(Turn.finished_at.desc()).limit(_REVIEW_LIMIT),
        ))
        if not turns:
            return []
        turn_by_id = {turn.id: turn for turn in turns}
        turn_session_ids = sorted({turn.session_id for turn in turns})
        publications = list(await db.scalars(
            select(PRPublication).where(
                or_(
                    PRPublication.turn_id.in_(list(turn_by_id)),
                    PRPublication.session_id.in_(turn_session_ids),
                ),
            ).order_by(PRPublication.created_at.desc()).limit(_REVIEW_LIMIT * 2),
        ))
        links = list(await db.scalars(
            select(SessionLink).where(
                SessionLink.session_id.in_(turn_session_ids),
                SessionLink.kind.in_(("pull_request", "output")),
                SessionLink.created_at >= cutoff,
            ).order_by(SessionLink.created_at.desc()).limit(_REVIEW_LIMIT * 2),
        ))

    seen: set[str] = set()
    items: list[InboxReviewItem] = []

    for pub in publications:
        session = visible.get(pub.session_id)
        if session is None:
            continue
        try:
            target = json.loads(runtime.security.unseal(pub.target))
        except InvalidToken, ValueError:
            continue
        url = target.get("url") if isinstance(target, dict) else None
        if not isinstance(url, str) or not url.strip():
            continue
        key = _canonical_url(url)
        if key in seen:
            continue
        seen.add(key)
        turn = turn_by_id.get(pub.turn_id)
        repo = target.get("repository")
        title = f"{repo} #{pub.number}" if isinstance(repo, str) and repo.strip() and pub.number else url
        items.append(InboxReviewItem(
            id=f"pub:{pub.id}",
            session_id=session.id,
            session_title=session.title,
            turn_id=pub.turn_id,
            url=url.strip(),
            title=title,
            provider_label=_provider_label(url, target.get("provider")),
            state=target.get("state") if isinstance(target.get("state"), str) else None,
            completed_at=(turn.finished_at if turn and turn.finished_at else pub.created_at),
        ))
        if len(items) >= _REVIEW_LIMIT:
            return items

    for link in links:
        session = visible.get(link.session_id)
        if session is None or not link.url.strip():
            continue
        key = _canonical_url(link.url)
        if key in seen:
            continue
        seen.add(key)
        items.append(InboxReviewItem(
            id=f"link:{link.id}",
            session_id=session.id,
            session_title=session.title,
            turn_id=None,
            url=link.url.strip(),
            title=link.title or link.url.strip(),
            provider_label=_provider_label(link.url),
            state=None,
            completed_at=link.created_at,
        ))
        if len(items) >= _REVIEW_LIMIT:
            break

    return items


async def _collect_automation_alerts(runtime: Any, user: User) -> list[InboxAutomationAlert]:
    cutoff = (datetime.now(UTC) - timedelta(days=_REVIEW_WINDOW_DAYS)).isoformat()
    is_admin = user.role == "admin"
    alerts: list[InboxAutomationAlert] = []
    async with runtime.database.sessions() as db:
        if getattr(runtime, "product_automations", None) is not None:
            binding_query = select(ProductAutomationBinding).where(
                or_(
                    ProductAutomationBinding.sync_state == "blocked",
                    ProductAutomationBinding.last_error != "",
                ),
            ).order_by(ProductAutomationBinding.updated_at.desc()).limit(_ALERT_LIMIT)
            if not is_admin:
                binding_query = binding_query.where(ProductAutomationBinding.owner_id == user.id)
            for binding in await db.scalars(binding_query):
                alerts.append(InboxAutomationAlert(
                    id=f"binding:{binding.id}",
                    source="binding",
                    automation_id=binding.id,
                    name=binding.id,
                    status=binding.sync_state,
                    detail=binding.last_error,
                    created_at=binding.updated_at,
                ))
            occ_query = select(ProductAutomationOccurrence).where(
                ProductAutomationOccurrence.status.in_(("failed", "blocked", "skipped")),
                ProductAutomationOccurrence.created_at >= cutoff,
            ).order_by(ProductAutomationOccurrence.created_at.desc()).limit(_ALERT_LIMIT)
            if not is_admin:
                occ_query = occ_query.where(ProductAutomationOccurrence.owner_id == user.id)
            for occ in await db.scalars(occ_query):
                alerts.append(InboxAutomationAlert(
                    id=f"occ:{occ.occurrence}",
                    source="occurrence",
                    automation_id=occ.automation_id,
                    name=occ.automation_id,
                    status=occ.status,
                    detail=occ.detail,
                    session_id=occ.session_id,
                    created_at=occ.created_at,
                ))
        else:
            auto_query = select(SettingAutomation).where(
                SettingAutomation.state.in_(("denied", "failed", "error")),
            ).order_by(SettingAutomation.updated_at.desc()).limit(_ALERT_LIMIT)
            if not is_admin:
                auto_query = auto_query.where(SettingAutomation.owner_id == user.id)
            for auto in await db.scalars(auto_query):
                alerts.append(InboxAutomationAlert(
                    id=f"auto:{auto.id}",
                    source="automation",
                    automation_id=auto.id,
                    name=auto.name,
                    status=auto.state,
                    session_id=auto.session_id,
                    created_at=auto.updated_at,
                ))
            run_query = (
                select(SettingAutomationRun, SettingAutomation)
                .join(SettingAutomation, SettingAutomation.id == SettingAutomationRun.automation_id)
                .where(
                    SettingAutomationRun.status.in_(("denied", "failed")),
                    SettingAutomationRun.created_at >= cutoff,
                )
                .order_by(SettingAutomationRun.created_at.desc())
                .limit(_ALERT_LIMIT)
            )
            if not is_admin:
                run_query = run_query.where(SettingAutomation.owner_id == user.id)
            for run, auto in (await db.execute(run_query)).all():
                alerts.append(InboxAutomationAlert(
                    id=f"run:{run.id}",
                    source="run",
                    automation_id=auto.id,
                    name=auto.name,
                    status=run.status,
                    session_id=auto.session_id,
                    created_at=run.created_at,
                ))
    alerts.sort(key=lambda item: item.created_at, reverse=True)
    return alerts[:_ALERT_LIMIT]


async def build_operator_inbox(runtime: Any, user: User) -> OperatorInboxResponse:
    """Aggregate all four durable operator inbox buckets without live external calls."""
    visible = await _visible_sessions(runtime, user)
    questions, approvals = await _collect_questions_and_approvals(runtime, user, visible)
    pending_effects = await _collect_pending_effects(runtime, user, visible)
    completed_reviews = await _collect_completed_reviews(runtime, visible)
    automation_alerts = await _collect_automation_alerts(runtime, user)
    summary = OperatorInboxSummary(
        questions=len(questions),
        approvals=len(approvals),
        pending_effects=len(pending_effects),
        completed_reviews=len(completed_reviews),
        automation_alerts=len(automation_alerts),
        attention_count=len(questions) + len(approvals) + len(pending_effects) + len(automation_alerts),
    )
    return OperatorInboxResponse(
        generated_at=now(),
        summary=summary,
        questions=questions,
        approvals=approvals,
        pending_effects=pending_effects,
        completed_reviews=completed_reviews,
        automation_alerts=automation_alerts,
    )


def routes(runtime: Any, actor: Any) -> APIRouter:
    router = APIRouter()

    @router.get("/api/operator/inbox", operation_id="getOperatorInbox")
    async def get_operator_inbox(user: User = Depends(actor)) -> OperatorInboxResponse:
        return await build_operator_inbox(runtime, user)

    return router
