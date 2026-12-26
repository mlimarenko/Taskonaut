"""Confirmed native publication receipts, independent of PR attachments.

The GitHub receipt identity and state/date validation preserve the semantics of
app/pr_analytics.py and app/session_pull_requests.py without importing their
runtime, credentials, or database.
"""

import json
from dataclasses import asdict, dataclass
from typing import Any

from fastapi import HTTPException
from sqlalchemy import BigInteger, Integer, String, Text, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, mapped_column

from .analytics import utc
from .contracts import Grant, RunScope
from .models import Base, Effect
from .pull_requests import parse_pr_url

SHARED_CREATIONS = frozenset({"github_create_pull_request", "github_open_pull_request"})
GITLAB_PUBLICATION_OPERATIONS = frozenset({
    "gitlab_create_merge_request", "gitlab_update_merge_request", "gitlab_close_merge_request",
    "gitlab_merge_merge_request",
})
# Effect identities are hexadecimal. This prefix reserves a disjoint namespace
# for GitLab's resource-keyed rows without changing the deployed schema.
GITLAB_PUBLICATION_PREFIX = "gl:"


def is_gitlab_publication(row: PRPublication) -> bool:
    return row.id.startswith(GITLAB_PUBLICATION_PREFIX)


def scoped_creations(connection_id: str) -> frozenset[str]:
    return frozenset({
        f"github_{connection_id[:8]}_create_pull_request",
        f"github_{connection_id[:8]}_open_pull_request",
    })


def matches_creation(grant: Grant, tool_name: str, connection_id: str | None) -> bool:
    if grant.kind != "github":
        return False
    if tool_name in scoped_creations(grant.id):
        return True
    if grant.id != connection_id:
        return False
    return tool_name in SHARED_CREATIONS


class PRPublication(Base):
    __tablename__ = "taskonaut_pr_publications"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # native effect identity
    actor_id: Mapped[str] = mapped_column(String(512), index=True)
    session_id: Mapped[str] = mapped_column(String(36), index=True)
    turn_id: Mapped[str] = mapped_column(String(36), index=True)
    model: Mapped[str] = mapped_column(String(200))
    connection_id: Mapped[str] = mapped_column(String(36))
    connection_revision: Mapped[int] = mapped_column(Integer)
    url_key: Mapped[str] = mapped_column(String(64), index=True)  # private canonical-URL digest
    target: Mapped[str] = mapped_column(Text)  # encrypted URL/repository; never in analytics responses
    number: Mapped[int] = mapped_column(BigInteger)
    github_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    repository_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), index=True)  # confirmed tool receipt time
    github_created_at: Mapped[str | None] = mapped_column(String(40), nullable=True)


@dataclass(frozen=True)
class CreationReceipt:
    connection_id: str
    connection_revision: int
    repository: str
    url: str
    number: int
    github_id: int | None
    repository_id: int | None
    created_at: str
    github_created_at: str | None


def positive_id(value: Any) -> int | None:
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 19:
        value = int(value)
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 2**63 else None


def creation_receipt(
    scope: RunScope, tool_name: str, args: dict[str, Any], result: Any, confirmed_at: str,
    *, connection_id: str | None = None,
) -> CreationReceipt | None:
    """Only a successful exact creation tool and its selected grant can attest creation."""
    selected = [
        grant for grant in scope.grants
        if matches_creation(grant, tool_name, connection_id)
    ]
    if len(selected) != 1 or selected[0].read_only:
        return None
    value = result
    # Pinned Pydantic MCP normally returns structured dicts or JSON text. Do
    # not search arbitrary prose, tool arguments, attachments, or nested bodies.
    for _ in range(3):
        if isinstance(value, str) and len(value) <= 65_536:
            try:
                value = json.loads(value)
            except (ValueError, TypeError):
                return None
        elif isinstance(value, list) and len(value) == 1:
            value = value[0]
        elif isinstance(value, dict) and set(value) == {"result"}:
            value = value["result"]
        else:
            break
    if not isinstance(value, dict) or value.get("isError") or value.get("is_error") or value.get("error"):
        return None
    url = value.get("html_url") or value.get("url")
    if not isinstance(url, str):
        return None
    try:
        pr = parse_pr_url(url)
    except HTTPException:
        return None
    owner, repo = args.get("owner"), args.get("repo")
    if not isinstance(owner, str) or not isinstance(repo, str) or pr.repository.casefold() != f"{owner}/{repo}".casefold():
        return None
    if value.get("number") is not None and positive_id(value["number"]) != pr.number:
        return None
    confirmed = utc(confirmed_at, require_timezone=True)
    if confirmed is None:
        return None
    base = value.get("base")
    repository = base.get("repo") if isinstance(base, dict) else None
    repository = repository if isinstance(repository, dict) else {}
    if repository.get("full_name") and str(repository["full_name"]).casefold() != pr.repository.casefold():
        return None
    created = utc(value.get("created_at"), require_timezone=True)
    grant = selected[0]
    return CreationReceipt(
        grant.id, grant.revision, pr.repository, pr.url, pr.number,
        positive_id(value.get("id")), positive_id(repository.get("id")), confirmed.isoformat(),
        created.isoformat() if created else None,
    )


async def persist_publication(database: Any, scope: RunScope, identity: str, receipt: CreationReceipt) -> None:
    """Project already-confirmed evidence; never authorize or repeat an external write."""
    async with database.sessions.begin() as db:
        effect = await db.get(Effect, identity)
        creation_tools = scoped_creations(receipt.connection_id) | SHARED_CREATIONS
        if (
            effect is None or effect.state != "confirmed" or effect.session_id != scope.session_id
            or effect.actor_id != scope.actor_id or effect.turn_id != scope.turn_id
            or effect.tool_name not in creation_tools
        ):
            raise ValueError("A matching confirmed native effect is required.")
        if effect.tool_name in SHARED_CREATIONS:
            from .product_github_models import ProductGitOperation

            operation = await db.scalar(select(ProductGitOperation).where(
                ProductGitOperation.original_effect_id == identity,
                ProductGitOperation.actor_id == scope.actor_id,
                ProductGitOperation.session_id == scope.session_id,
                ProductGitOperation.turn_id == scope.turn_id,
                ProductGitOperation.kind == effect.tool_name.removeprefix("github_"),
                ProductGitOperation.connection_id == receipt.connection_id,
                ProductGitOperation.connection_revision == receipt.connection_revision,
                ProductGitOperation.repository_id == receipt.repository_id,
            ))
            if operation is None:
                raise ValueError("A shared creation receipt requires its matching GitHub operation.")
        fields = asdict(receipt)
        target = {"url": fields.pop("url"), "repository": fields.pop("repository")}
        await db.execute(publication_insert(database, scope, identity, fields, target, model=scope.model))


def publication_insert(database: Any, scope: RunScope, identity: str, fields: dict[str, Any],
                       target: dict[str, Any], *, model: str):
    insert = postgres_insert if database.settings.postgres_url else sqlite_insert
    return insert(PRPublication).values(
        id=identity, actor_id=scope.actor_id, session_id=scope.session_id, turn_id=scope.turn_id,
        model=model, url_key=database.security.object_id(target["url"].casefold().encode()),
        target=database.security.seal(target), **fields,
    ).on_conflict_do_nothing(index_elements=["id"])


async def persist_gitlab_publication(database: Any, scope: RunScope, grant: Grant, operation: str,
                                     value: dict[str, Any], observed_at: str, *, model: str) -> None:
    """Project an exact ConnectorEffect observation, not tool arguments or a live write."""
    metadata = value.get("_publication")
    project, iid, permanent_id = (positive_id(value.get(key)) for key in ("project_id", "iid", "id"))
    observed = utc(observed_at, require_timezone=True)
    if (operation not in GITLAB_PUBLICATION_OPERATIONS or grant.kind != "gitlab" or grant.read_only
            or not isinstance(metadata, dict) or not project or not iid or not permanent_id or observed is None):
        return
    state = metadata.get("state")
    updated = utc(metadata.get("updated_at"), require_timezone=True)
    if (state not in ("open", "draft", "closed", "merged") or updated is None
            or not all(isinstance(metadata.get(key), str) and metadata[key] for key in ("instance", "url", "repository"))):
        return
    if operation == "gitlab_merge_merge_request" and state != "merged":
        return
    merged = utc(metadata.get("merged_at"), require_timezone=True) if state == "merged" else None
    created = operation == "gitlab_create_merge_request"
    key = json.dumps(["gitlab", metadata["instance"], project, iid], separators=(",", ":"))
    identity = GITLAB_PUBLICATION_PREFIX + database.security.object_id(key.encode())[:61]
    target = {
        "provider": "gitlab", "project_id": project, "url": metadata["url"], "repository": metadata["repository"],
        "state": state, "merged_at": merged.isoformat() if merged else None, "updated_at": updated.isoformat(),
        "created": created, "mr_id": permanent_id,
    }
    fields = {
        "connection_id": grant.id, "connection_revision": grant.revision, "number": iid, "repository_id": project,
        "github_id": None, "created_at": observed.isoformat(), "github_created_at": None,
    }
    async with database.sessions.begin() as db:
        if created or operation == "gitlab_merge_merge_request":
            await db.execute(publication_insert(database, scope, identity, fields, target, model=model))
        row = await db.scalar(select(PRPublication).where(PRPublication.id == identity).with_for_update())
        if row is None:
            return  # An edit alone does not establish a tracked publication.
        prior = json.loads(database.security.unseal(row.target))
        if (prior.get("provider") != "gitlab" or prior.get("mr_id") != permanent_id
                or row.repository_id != project or row.number != iid):
            return
        if created and (not prior["created"] or fields["created_at"] < row.created_at):
            row.actor_id, row.session_id, row.turn_id, row.model = scope.actor_id, scope.session_id, scope.turn_id, model
            row.connection_id, row.connection_revision = grant.id, grant.revision
            row.created_at = fields["created_at"]
        prior["created"] = prior["created"] or created
        if target["updated_at"] >= prior["updated_at"] and (prior["state"] != "merged" or state == "merged"):
            row.url_key = database.security.object_id(target["url"].casefold().encode())
            prior.update(url=target["url"], repository=target["repository"], state=state, updated_at=target["updated_at"])
        if state == "merged":
            prior["state"] = "merged"
            prior["merged_at"] = prior["merged_at"] or target["merged_at"]
        row.target = database.security.seal(prior)


def verified_status(receipt: PRPublication, value: Any) -> dict[str, Any] | None:
    """Validate GitHub identity and aware dates before attributing any merge."""
    if not receipt.github_id and not receipt.repository_id:
        # A mutable repository-name alias alone cannot prove this is still the
        # same historical PR. Creation remains known; current status does not.
        return None
    if not isinstance(value, dict) or positive_id(value.get("number")) != receipt.number:
        return None
    if receipt.github_id and positive_id(value.get("id")) != receipt.github_id:
        return None
    base = value.get("base")
    repository = base.get("repo") if isinstance(base, dict) else None
    if receipt.repository_id and (
        not isinstance(repository, dict) or positive_id(repository.get("id")) != receipt.repository_id
    ):
        return None
    if value.get("state") not in {"open", "closed"} or not isinstance(value.get("draft"), bool):
        return None
    created = utc(value.get("created_at"), require_timezone=True)
    merged = utc(value.get("merged_at"), require_timezone=True)
    if value.get("created_at") and created is None or value.get("merged_at") and merged is None:
        return None
    if "merged" in value and not isinstance(value["merged"], bool):
        return None
    if value.get("merged") is False and merged is not None:
        return None
    is_merged = value.get("merged") is True or merged is not None
    if is_merged and value.get("state") != "closed" or merged and created and merged < created:
        return None
    state = "merged" if is_merged else "draft" if value["state"] == "open" and value["draft"] else value["state"]
    return {"state": state, "created_at": created, "merged_at": merged}
