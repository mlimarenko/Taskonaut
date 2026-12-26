"""Tests for safe MCP write helpers and non-leaking audit field formatting."""

import hashlib
import json
import unittest
from types import SimpleNamespace

from cryptography.fernet import Fernet
from fastapi import HTTPException
from pydantic_ai import Conversation, ConversationTypeAdapter, DeferredToolRequests, ToolCallPart
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.browser_login import TOOL_NAME as BROWSER_LOGIN_TOOL
from taskonaut.mcp_write_helpers import (
    AnswerQuestionsInput,
    StartSessionRunInput,
    StartSessionRunReceipt,
    answer_session_questions,
    format_mcp_audit_fields,
    start_session_run,
)
from taskonaut.models import Base, Session, Turn, User
from taskonaut.security import Security


def _seal_pending(security: Security, pending: DeferredToolRequests) -> str:
    conv = Conversation(messages=[], deferred_tool_requests=pending)
    return security.seal(ConversationTypeAdapter.dump_json(conv))


def _ask_call(call_id: str, header: str, question: str) -> ToolCallPart:
    return ToolCallPart(
        tool_name="ask_user_question",
        args={
            "questions": [
                {
                    "header": header,
                    "question": question,
                    "options": [{"label": "Yes"}, {"label": "No"}],
                    "multi_select": False,
                },
            ],
        },
        tool_call_id=call_id,
    )


class McpWriteHelpersTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.security = Security(Fernet.generate_key())
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

        self.owner = User(id="owner-1", username="owner", display_name="Owner", password="scrypt:x:y", role="member")
        self.other = User(id="other-2", username="other", display_name="Other", password="scrypt:x:y", role="member")
        self.resumed_calls: list[dict] = []
        self.seen_requests: dict[tuple[str, str, str], tuple[str, Turn]] = {}

        async def allowed_session(db, session_id: str, user: User):
            sess = await db.get(Session, session_id)
            if sess is None or sess.owner_id != user.id:
                raise HTTPException(403, "Forbidden")
            return sess

        async def resume(actor: User, session_id: str, previous_id: str, request_key: str, results: dict, **kwargs):
            fp = hashlib.sha256(
                json.dumps({"previous": previous_id, "results": results}, sort_keys=True).encode()
            ).hexdigest()
            key = (session_id, actor.id, request_key)
            if key in self.seen_requests:
                existing_fp, existing_turn = self.seen_requests[key]
                if existing_fp == fp:
                    return existing_turn
                raise HTTPException(409, "Conflicting request_key")
            self.resumed_calls.append({
                "actor_id": actor.id,
                "session_id": session_id,
                "previous_id": previous_id,
                "request_key": request_key,
                "results": results,
            })
            resumed = Turn(
                id="turn-resumed-1",
                session_id=session_id,
                actor_id=actor.id,
                request_key=request_key,
                request_fingerprint=fp,
                prompt="",
                model="m",
                status="queued",
                workflow_id=f"wf-resumed-{len(self.resumed_calls)}",
            )
            self.seen_requests[key] = (fp, resumed)
            return resumed

        self.created_sessions: list = []
        self.submitted_messages: list = []

        async def create_session(actor: User, body):
            sess = Session(
                id="sess-new-1",
                owner_id=actor.id,
                title=body.title,
                visibility=body.visibility,
                model=body.model or "",
            )
            self.created_sessions.append((actor.id, body))
            return sess

        async def submit(actor: User, session_id: str, body):
            self.submitted_messages.append((actor.id, session_id, body))
            return Turn(
                id="turn-new-1",
                session_id=session_id,
                actor_id=actor.id,
                request_key=body.request_key,
                request_fingerprint="b" * 64,
                prompt=body.prompt,
                model="m",
                status="queued",
                workflow_id="wf-new-1",
            )

        self.runtime = SimpleNamespace(
            security=self.security,
            product=None,
            database=SimpleNamespace(
                sessions=self.sessions,
                product_authority_enabled=False,
                allowed_session=allowed_session,
                resume=resume,
                create_session=create_session,
                submit=submit,
            ),
        )

        async with self.sessions.begin() as db:
            db.add_all([
                self.owner,
                self.other,
                Session(id="sess-1", owner_id="owner-1", title="Q", visibility="private", model="m"),
            ])

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    async def _save_turn(self, turn_id: str, pending: DeferredToolRequests, *, actor_id: str = "owner-1") -> None:
        async with self.sessions.begin() as db:
            db.add(Turn(
                id=turn_id,
                session_id="sess-1",
                actor_id=actor_id,
                request_key=f"rk-{turn_id}",
                request_fingerprint="c" * 64,
                prompt="task",
                model="m",
                status="waiting",
                conversation=_seal_pending(self.security, pending),
                workflow_id=f"wf-{turn_id}",
            ))

    async def test_multi_question_answer_success_and_idempotency(self) -> None:
        pending = DeferredToolRequests(calls=[
            _ask_call("q1", "Scope", "Include docs?"),
            _ask_call("q2", "Deploy", "Run smoke test?"),
        ])
        await self._save_turn("turn-q", pending)

        body = AnswerQuestionsInput(
            turn_id="turn-q",
            request_key="ans-1",
            answers={
                "q1": {"answers": [{"header": "Scope", "selected": ["Yes"]}]},
                "q2": {"answers": [{"header": "Deploy", "custom_answer": "Run minimal check"}]},
            },
        )
        resumed = await answer_session_questions(self.runtime, self.owner, "sess-1", body)
        self.assertEqual(resumed.id, "turn-resumed-1")
        self.assertEqual(len(self.resumed_calls), 1)
        self.assertEqual(set(self.resumed_calls[0]["results"]["calls"].keys()), {"q1", "q2"})

        # Exact idempotent replay returns the same resumed turn without duplicate resume.
        replayed = await answer_session_questions(self.runtime, self.owner, "sess-1", body)
        self.assertEqual(replayed.id, resumed.id)
        self.assertEqual(len(self.resumed_calls), 1)

        # Same request_key with changed answer raises 409 Conflict.
        conflict = AnswerQuestionsInput(
            turn_id="turn-q",
            request_key="ans-1",
            answers={
                "q1": {"answers": [{"header": "Scope", "selected": ["No"]}]},
                "q2": {"answers": [{"header": "Deploy", "custom_answer": "Run minimal check"}]},
            },
        )
        with self.assertRaises(HTTPException) as ctx:
            await answer_session_questions(self.runtime, self.owner, "sess-1", conflict)
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_incomplete_answers_rejected(self) -> None:
        pending = DeferredToolRequests(calls=[
            _ask_call("q1", "Scope", "Include docs?"),
            _ask_call("q2", "Deploy", "Run smoke test?"),
        ])
        await self._save_turn("turn-inc", pending)

        body = AnswerQuestionsInput(
            turn_id="turn-inc",
            request_key="ans-inc",
            answers={"q1": {"answers": [{"header": "Scope", "selected": ["Yes"]}]}},
        )
        with self.assertRaises(HTTPException) as ctx:
            await answer_session_questions(self.runtime, self.owner, "sess-1", body)
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(self.resumed_calls, [])

    async def test_refuses_pending_tool_approvals(self) -> None:
        pending = DeferredToolRequests(
            approvals=[ToolCallPart(tool_name="dangerous_tool", args={}, tool_call_id="ap-1")],
        )
        await self._save_turn("turn-ap", pending)

        body = AnswerQuestionsInput(
            turn_id="turn-ap",
            request_key="ans-ap",
            answers={"ap-1": {"answers": [{"header": "Approve", "selected": ["Yes"]}]}},
        )
        with self.assertRaises(HTTPException) as ctx:
            await answer_session_questions(self.runtime, self.owner, "sess-1", body)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(self.resumed_calls, [])

    async def test_refuses_pending_browser_logins(self) -> None:
        pending = DeferredToolRequests(
            calls=[ToolCallPart(tool_name=BROWSER_LOGIN_TOOL, args={"url": "https://example.invalid"}, tool_call_id="bl-1")],
        )
        await self._save_turn("turn-bl", pending)

        body = AnswerQuestionsInput(
            turn_id="turn-bl",
            request_key="ans-bl",
            answers={"bl-1": {"answers": [{"header": "Login", "selected": ["Yes"]}]}},
        )
        with self.assertRaises(HTTPException) as ctx:
            await answer_session_questions(self.runtime, self.owner, "sess-1", body)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(self.resumed_calls, [])

    async def test_refuses_non_owner(self) -> None:
        pending = DeferredToolRequests(calls=[_ask_call("q1", "Scope", "Include docs?")])
        await self._save_turn("turn-own", pending, actor_id="owner-1")

        body = AnswerQuestionsInput(
            turn_id="turn-own",
            request_key="ans-own",
            answers={"q1": {"answers": [{"header": "Scope", "selected": ["Yes"]}]}},
        )
        with self.assertRaises(HTTPException) as ctx:
            await answer_session_questions(self.runtime, self.other, "sess-1", body)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(self.resumed_calls, [])

    async def test_start_session_run_creates_and_submits(self) -> None:
        body = StartSessionRunInput(
            title="New Task",
            visibility="private",
            prompt="Analyze repository",
            request_key="start-1",
            mode="asap",
        )
        receipt = await start_session_run(self.runtime, self.owner, body)
        self.assertIsInstance(receipt, StartSessionRunReceipt)
        self.assertEqual(receipt.session_id, "sess-new-1")
        self.assertEqual(receipt.turn_id, "turn-new-1")
        self.assertEqual(receipt.status, "queued")
        self.assertEqual(len(self.created_sessions), 1)
        self.assertEqual(len(self.submitted_messages), 1)
        self.assertEqual(self.submitted_messages[0][2].prompt, "Analyze repository")

    async def test_format_mcp_audit_fields_never_leaks_secrets_or_bodies(self) -> None:
        secret = "sk-super-secret-value-999"
        prompt = "Confidential user prompt content"
        args = {
            "session_id": "sess-42",
            "body": {
                "graph_id": "graph-7",
                "prompt": prompt,
                "answers": {"q1": secret},
                "token": secret,
                "authorization": f"Bearer {secret}",
            },
        }
        receipt = StartSessionRunReceipt(session_id="sess-42", turn_id="turn-99", status="queued")
        fields = format_mcp_audit_fields("start_session_run", args, receipt)
        self.assertEqual(
            fields,
            {
                "action": "start_session_run",
                "session_id": "sess-42",
                "graph_id": "graph-7",
                "turn_id": "turn-99",
                "outcome": "ok",
            },
        )
        serialized = json.dumps(fields)
        self.assertNotIn(secret, serialized)
        self.assertNotIn(prompt, serialized)

        # Exceptions record only status code or exception type, never message text.
        err_fields = format_mcp_audit_fields(
            "answer_questions",
            {"session_id": "sess-42", "turn_id": "turn-99", "answers": {"q1": secret}},
            HTTPException(403, f"Denied with {secret}"),
        )
        self.assertEqual(err_fields["outcome"], "error:http_403")
        self.assertNotIn(secret, json.dumps(err_fields))

        generic_err_fields = format_mcp_audit_fields(
            "answer_questions",
            {"identity": "req-1"},
            RuntimeError(f"boom {secret}"),
        )
        self.assertEqual(generic_err_fields["outcome"], "error:RuntimeError")
        self.assertEqual(generic_err_fields["identity"], "req-1")
        self.assertNotIn(secret, json.dumps(generic_err_fields))


if __name__ == "__main__":
    unittest.main()
