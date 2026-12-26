"""Resolve a GitLab commit from files already materialized in the session workspace.

The model edits repository files with the native file tools and names their
workspace paths in the commit. The host reads the bounded UTF-8 content here,
before connector authorization and dispatch, so the model never has to repeat
whole file bodies in one response.
"""

import json
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import app.integrations.gitlab as gitlab_schema
from app.integrations.gitlab import (
    COMMIT_SIZE_ERRORS,
    MATERIALIZED_COMMIT_BYTES,
    MATERIALIZED_FILE_BYTES,
    CreateCommit,
)

if TYPE_CHECKING:
    from ..contracts import Grant, RunScope
    from ..product_connections import ProductConnections

# Host-resolved workspace files share the connector's materialized bounds:
# a full 1 MiB file and a 2 MiB commit fit the provider readback budget.
MAX_WORKSPACE_COMMIT_BYTES = MATERIALIZED_FILE_BYTES
MAX_WORKSPACE_COMMIT_TOTAL_BYTES = MATERIALIZED_COMMIT_BYTES
COMMIT_SIZE_CODES = frozenset(COMMIT_SIZE_ERRORS)
COMMIT_DRAFT_PREFIX = "commit-draft-"
MAX_COMMIT_DRAFT_BYTES = 256 * 1024


class WorkspaceCommitLimit(ValueError):
    """A bounded workspace commit refused before any provider dispatch."""

    def __init__(self, code: str, message: str, *, detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.detail = detail or {}


def _file_limit() -> int:
    return min(MAX_WORKSPACE_COMMIT_BYTES, MATERIALIZED_FILE_BYTES, gitlab_schema.MATERIALIZED_FILE_BYTES)


def _total_limit() -> int:
    return min(MAX_WORKSPACE_COMMIT_TOTAL_BYTES, MATERIALIZED_COMMIT_BYTES,
               gitlab_schema.MATERIALIZED_COMMIT_BYTES)


async def resolve_workspace_commit(
    request: CreateCommit, read_file: Callable[[str], Awaitable[bytes]],
) -> dict[str, Any]:
    """Return the exact provider request with every workspace path resolved.

    ``read_file`` is supplied by the native runner adapter. It receives a
    repository-relative path and must return the file bytes from the same
    session workspace. Resolved workspace bodies use the materialized file and
    commit bounds; inline model content keeps its smaller wire cap. Verified
    line-range exact edits already carry their replacement and stay inline.
    """

    file_limit = _file_limit()
    total_limit = _total_limit()
    actions: list[dict[str, Any]] = []
    materialized = False
    total_bytes = 0
    for action in request.actions:
        value = action.model_dump(mode="json", exclude_none=True)
        if action.workspace_path is not None:
            materialized = True
            raw = await read_file(action.workspace_path)
            if len(raw) > file_limit:
                detail = {
                    "file_path": action.file_path,
                    "workspace_path": action.workspace_path,
                    "bytes": len(raw),
                    "file_limit_bytes": file_limit,
                    "commit_bytes": total_bytes + len(raw),
                    "commit_limit_bytes": total_limit,
                }
                raise WorkspaceCommitLimit(
                    "commit_file_size_limit",
                    "A workspace commit file exceeds the bounded content size. "
                    + COMMIT_SIZE_ERRORS["commit_file_size_limit"],
                    detail=detail,
                )
            try:
                content = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise ValueError("A workspace commit file is not valid UTF-8 text.") from None
            value.pop("workspace_path", None)
            value["content"] = content
            action_bytes = len(raw)
            total_bytes += action_bytes
        else:
            action_bytes = len(action.content.encode("utf-8")) if action.content is not None else 0
            total_bytes += action_bytes
        if total_bytes > total_limit:
            detail = {
                "file_path": action.file_path,
                "workspace_path": action.workspace_path,
                "bytes": action_bytes,
                "commit_bytes": total_bytes,
                "commit_limit_bytes": total_limit,
            }
            raise WorkspaceCommitLimit(
                "commit_size_limit",
                "The workspace commit exceeds the bounded content size. "
                + COMMIT_SIZE_ERRORS["commit_size_limit"],
                detail=detail,
            )
        actions.append(value)
    resolved: dict[str, Any] = {
        **request.model_dump(mode="json", exclude_none=True, exclude={"host_materialized"}),
        "actions": actions,
    }
    if materialized:
        resolved["host_materialized"] = True
    checked = CreateCommit.model_validate(resolved)
    return checked.model_dump(
        mode="json", exclude_none=True,
        exclude=None if materialized else {"host_materialized"},
    )


class WorkspaceCommits:
    connections: ProductConnections

    async def _workspace_commit_reader(self, scope: RunScope):
        """Read bounded text files from the exact prepared session workspace."""
        import base64

        from ..contracts import WORKSPACE_REF
        from ..models import Session
        from ..runner_contracts import RunnerScope
        from ..runner_workspace import RunnerBackend

        database = self.connections.database
        async with database.sessions() as db:
            session = await db.get(Session, scope.session_id)
            if (session is None or session.workspace_scope != scope.workspace_key
                    or not session.workspace):
                raise PermissionError("The workspace commit has no prepared session workspace.")
            try:
                reference = WORKSPACE_REF.validate_json(session.workspace)
            except ValueError:
                raise PermissionError("The workspace commit reference is invalid.") from None
        backend = RunnerBackend(
            database.settings,
            scope=RunnerScope(actor_id=scope.actor_id, workspace_key=scope.workspace_key),
            ref=reference, database=database, session_id=scope.session_id,
        )
        from app.integrations.gitlab import MATERIALIZED_FILE_BYTES

        script = (
            "import base64,os,stat,sys; p=os.path.realpath(sys.argv[1]); root='/workspace'; "
            "assert p.startswith(root+os.sep); "
            "fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK); "
            "assert stat.S_ISREG(os.fstat(fd).st_mode); "
            f"data=os.read(fd,{MATERIALIZED_FILE_BYTES + 1}); os.close(fd); "
            "sys.stdout.write(base64.b64encode(data).decode())"
        )

        async def read(path: str) -> bytes:
            result = await backend.run(
                ["python3", "-I", "-c", script, f"/workspace/{path}"], timeout=30,
            )
            if result.exit_code != 0:
                raise PermissionError("The workspace commit file is unavailable.")
            try:
                return base64.b64decode(result.stdout, validate=True)
            except ValueError:
                raise PermissionError("The workspace commit file result is invalid.") from None

        return read

    def _commit_draft_bytes(self, arguments: dict[str, Any], resolved: dict[str, Any] | None, *,
                            reason: str, detail: dict[str, Any] | None,
                            credentials: dict[str, Any] | None) -> bytes:
        """Build one bounded, redacted draft for a refused oversized commit."""
        import hashlib

        from ..presentation import redact
        from ..settings import gateway_secret_values
        from ..source_captures import credential_secrets

        database = self.connections.database
        secrets = [*gateway_secret_values(database.settings), *credential_secrets(credentials or {})]
        actions = arguments.get("actions") if isinstance(arguments, dict) else []
        if not isinstance(actions, list):
            actions = []
        resolved_actions = resolved.get("actions") if isinstance(resolved, dict) else None
        if not isinstance(resolved_actions, list):
            resolved_actions = []
        files = []
        total_bytes = 0
        for index, action in enumerate(actions):
            if not isinstance(action, dict):
                continue
            current = (
                resolved_actions[index]
                if index < len(resolved_actions) and isinstance(resolved_actions[index], dict)
                else action
            )
            content = current.get("content")
            if not isinstance(content, str):
                content = None
            exact = action.get("replace_exact")
            if not isinstance(exact, dict):
                exact = current.get("replace_exact")
            replacement = exact.get("replacement") if isinstance(exact, dict) else None
            if not isinstance(replacement, str):
                replacement = None
            entry: dict[str, Any] = {"action": action.get("action"), "file_path": action.get("file_path")}
            if action.get("workspace_path") is not None:
                entry["workspace_path"] = action["workspace_path"]
            if isinstance(exact, dict):
                for key in ("start_line", "end_line", "range_sha256", "file_sha256"):
                    value = exact.get(key)
                    if isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool)):
                        entry[key] = value
            if isinstance(content, str):
                encoded = content.encode("utf-8")
                entry["content_bytes"] = len(encoded)
                entry["content_sha256"] = hashlib.sha256(encoded).hexdigest()
                total_bytes += len(encoded)
                entry["preview"] = redact(content, secrets)[:1024]
            elif isinstance(replacement, str):
                encoded = replacement.encode("utf-8")
                entry["replacement_bytes"] = len(encoded)
                entry["replacement_sha256"] = hashlib.sha256(encoded).hexdigest()
                total_bytes += len(encoded)
                entry["preview"] = redact(replacement, secrets)[:1024]
            if isinstance(action.get("last_commit_id"), str):
                entry["last_commit_id"] = action["last_commit_id"]
            files.append(entry)
        if detail:
            if isinstance(detail.get("bytes"), int):
                total_bytes = max(total_bytes, detail.get("commit_bytes") or detail["bytes"])
            offending = None
            for index, entry in enumerate(files):
                if (detail.get("file_path") is not None and entry.get("file_path") == detail.get("file_path")
                        and (detail.get("workspace_path") is None
                             or entry.get("workspace_path") == detail.get("workspace_path"))):
                    if isinstance(detail.get("bytes"), int):
                        entry["workspace_bytes"] = detail["bytes"]
                        entry["bytes"] = detail["bytes"]
                    offending = index
            if offending is not None and offending > 0:
                files.insert(0, files.pop(offending))
        payload: dict[str, Any] = {"kind": "taskonaut.commit-draft", "reason": reason,
                                   "total_bytes": total_bytes, "files": files}
        if isinstance(arguments, dict):
            for key in ("project_id", "start_sha", "branch", "commit_message"):
                if arguments.get(key) is not None:
                    payload[key] = arguments[key]
        if detail:
            payload["limit"] = {
                key: detail.get(key) for key in (
                    "file_path", "workspace_path", "bytes", "file_limit_bytes",
                    "commit_bytes", "commit_limit_bytes",
                ) if detail.get(key) is not None
            }
        payload = redact(payload, secrets)

        def encode(value: dict[str, Any]) -> bytes:
            return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()

        encoded = encode(payload)
        if len(encoded) > MAX_COMMIT_DRAFT_BYTES:
            for entry in payload.get("files", []):
                entry.pop("preview", None)
            encoded = encode(payload)
        if len(encoded) > MAX_COMMIT_DRAFT_BYTES and isinstance(payload.get("commit_message"), str):
            payload["commit_message"] = payload["commit_message"][:max(0, 32 + len(payload["commit_message"]) - (
                len(encoded) - MAX_COMMIT_DRAFT_BYTES
            ))]
            encoded = encode(payload)
        if len(encoded) > MAX_COMMIT_DRAFT_BYTES:
            entries = payload.get("files", [])
            payload["files"] = []
            kept = 0
            for entry in entries:
                payload["files"].append(entry)
                if len(encode(payload)) > MAX_COMMIT_DRAFT_BYTES:
                    payload["files"].pop()
                    break
                kept += 1
            if kept < len(entries):
                payload["omitted_files"] = len(entries) - kept
            encoded = encode(payload)
        if len(encoded) > MAX_COMMIT_DRAFT_BYTES:
            payload.pop("commit_message", None)
            encoded = encode(payload)
        return encoded

    async def _preserve_commit_draft(self, scope: RunScope, grant: Grant, arguments: dict[str, Any],
                                     resolved: dict[str, Any] | None, *, reason: str,
                                     credentials: dict[str, Any] | None = None,
                                     detail: dict[str, Any] | None = None) -> str | None:
        from uuid import NAMESPACE_OID, uuid5

        from sqlalchemy import select

        from ..artifacts import retained_artifact
        from ..models import Artifact
        from ..storage import ObjectStore

        database = self.connections.database
        payload = self._commit_draft_bytes(
            arguments, resolved, reason=reason, detail=detail, credentials=credentials,
        )
        objects = ObjectStore(database.settings, database.security)
        digest = await objects.put(payload)
        name = f"{COMMIT_DRAFT_PREFIX}{reason}-{digest[:16]}.json"
        artifact_id = str(uuid5(NAMESPACE_OID, f"commit-draft:{scope.turn_id}:{digest}"))
        async with database.sessions.begin() as db:
            existing = await db.scalar(select(Artifact).where(
                Artifact.turn_id == scope.turn_id, Artifact.name == name, Artifact.digest == digest,
            ))
            if existing is not None:
                return existing.id
            artifact = retained_artifact(
                artifact_id=artifact_id, session_id=scope.session_id, turn_id=scope.turn_id,
                name=name, digest=digest, content=payload,
            )
            db.add(artifact)
            return artifact.id

    async def _preserve_commit_draft_safely(self, scope: RunScope, grant: Grant,
                                            arguments: dict[str, Any], resolved: dict[str, Any] | None,
                                            *, reason: str,
                                            credentials: dict[str, Any] | None = None,
                                            detail: dict[str, Any] | None = None) -> None:
        try:
            await self._preserve_commit_draft(
                scope, grant, arguments, resolved, reason=reason, credentials=credentials, detail=detail,
            )
        except Exception:  # noqa: BLE001 - draft storage must not replace the refusal
            from ..structured_logging import log_event

            log_event(
                "connector.commit_draft_unavailable",
                "The commit draft artifact could not be preserved",
                level="warn", provider="gitlab", operation="gitlab_create_commit", reason=reason,
            )
