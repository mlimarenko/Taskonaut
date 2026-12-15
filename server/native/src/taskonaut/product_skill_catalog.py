"""Read, invoke and edit the canonical skill library."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any, Literal
from uuid import UUID, uuid4

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import bindparam, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .models import now
from .product_identity import ProductGrant, ProductIdentityAdapter, ProductPrincipal
from .product_mcp_library import mcp_product_principal

NOTE = "Select a skill with / in chat. The original library, revisions and supporting files are retained."
METADATA = ("id", "name", "description", "scope", "icon", "revision", "archived", "created_at", "updated_at")
MAX_SUPPORTING_FILES = 50
MAX_SUPPORTING_BYTES = 262_144
# Pagination offsets must round-trip through the browser as exact integers.
MAX_SKILL_OFFSET = 2**53 - 1
MAX_SKILL_QUERY = 200


def skill_search_term(q: str, offset: int, limit: int) -> str:
    if not 1 <= limit <= 100 or not 0 <= offset <= MAX_SKILL_OFFSET:
        raise HTTPException(422, "Use a bounded skill page.")
    if len(q) > MAX_SKILL_QUERY:
        raise HTTPException(422, f"Search text must contain at most {MAX_SKILL_QUERY} characters.")
    return q.strip().lower()


def validate_supporting_path(path: str) -> None:
    if (
        not isinstance(path, str) or len(path) > 200 or not re.fullmatch(r"[A-Za-z0-9_.\-/]+", path)
        or any(not part or part.startswith(".") for part in path.split("/"))
    ):
        raise ValueError("Use safe relative supporting-file paths.")


def validate_supporting_files(files: dict[str, str] | None) -> None:
    if files is None:
        return
    size = 0
    for path, value in files.items():
        validate_supporting_path(path)
        if not isinstance(value, str) or "\x00" in value:
            raise ValueError("Supporting files must be text without null bytes.")
        size += len(value.encode())
        if len(files) > MAX_SUPPORTING_FILES or size > MAX_SUPPORTING_BYTES:
            raise ValueError("Use at most 50 supporting files and 256 KiB of UTF-8 content.")


class ProductSkillResponse(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)


class ProductSkillCapabilities(ProductSkillResponse):
    read: bool
    create: bool
    update: bool
    delete: bool
    load: bool


class ProductSkillSummary(ProductSkillResponse):
    id: str
    name: str
    description: str
    scope: str
    icon: str
    revision: int
    archived: bool
    created_at: str
    updated_at: str
    reference: str
    can_manage: bool
    source: Literal["canonical"]


class ProductSkillLibrary(ProductSkillResponse):
    skills: list[ProductSkillSummary]
    can_publish: bool
    can_create_personal: bool
    capabilities: ProductSkillCapabilities
    source: Literal["canonical"]
    note: str
    has_more: bool
    next_offset: int | None


class ProductSkillFile(ProductSkillResponse):
    path: str
    size: int
    characters: int
    sha256: str


class ProductSkillDetail(ProductSkillSummary):
    instructions: str
    files: list[ProductSkillFile]
    capabilities: ProductSkillCapabilities
    note: str


class ProductSkillContent(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    description: str = Field(min_length=1, max_length=1024)
    instructions: str = Field(min_length=1, max_length=65_536)

    @model_validator(mode="after")
    def valid_content(self):
        if any(not value.strip() or "\x00" in value for value in (self.description, self.instructions)):
            raise ValueError("Description and instructions must be nonblank text without null bytes.")
        return self


class ProductSkillCreate(ProductSkillContent):
    name: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=64)
    scope: Literal["personal", "organization"]
    request_key: UUID
    files: dict[str, str] | None = Field(
        default=None, description="Relative paths to UTF-8 text. Omit for a skill without supporting files.",
    )

    @model_validator(mode="after")
    def valid_files(self):
        validate_supporting_files(self.files)
        return self


class ProductSkillFileChanges(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    added: dict[str, str] = Field(
        default_factory=dict, description="New or replacement relative paths to UTF-8 text.",
    )
    removed: list[str] = Field(default_factory=list, description="Current relative paths to remove.")

    @model_validator(mode="after")
    def valid_changes(self):
        validate_supporting_files(self.added)
        if len(set(self.removed)) != len(self.removed):
            raise ValueError("List each removed supporting file once.")
        for path in self.removed:
            validate_supporting_path(path)
        if set(self.added) & set(self.removed):
            raise ValueError("Add and remove different supporting files.")
        return self


class ProductSkillUpdate(ProductSkillContent):
    expected_revision: int = Field(strict=True, ge=1)
    file_changes: ProductSkillFileChanges | None = Field(
        default=None, description="Omit to retain existing files; remove the last path to store an empty set.",
    )


class ProductSkillArchive(BaseModel):
    model_config = ConfigDict(extra="forbid")
    archived: bool = Field(strict=True)
    expected_revision: int = Field(strict=True, ge=1)


class ProductSkillMutation(ProductSkillResponse):
    id: str
    revision: int
    archived: bool
    source: Literal["canonical"]


class ProductSkillCatalog:
    """Canonical product skills and revision-checked writes shared by Settings and chat tools."""

    def __init__(self, identity: ProductIdentityAdapter):
        self.identity = identity

    def _table(self, name: str) -> str:
        return self.identity._table(name)

    @staticmethod
    def can_create(scope: str, principal: ProductPrincipal) -> bool:
        return not principal.machine and (
            (scope == "organization" and principal.role == "admin") or (scope == "personal" and principal.individual)
        )

    @classmethod
    def can_manage(cls, row: dict[str, Any], principal: ProductPrincipal) -> bool:
        return cls.can_create(row["scope"], principal) and (
            row["scope"] == "organization" or row["owner_id"] == principal.id
        )

    @classmethod
    def _capabilities(cls, principal: ProductPrincipal, *, can_manage: bool | None = None) -> dict[str, bool]:
        writable = cls.can_create("organization", principal) or cls.can_create("personal", principal)
        editable = writable if can_manage is None else can_manage
        return {"read": True, "create": writable, "update": editable, "delete": editable, "load": True}

    async def write(
        self, db: AsyncSession, principal: ProductPrincipal, *,
        action: Literal["skill_create", "skill_update", "skill_delete", "skill_archive", "skill_restore"],
        skill_id: str | None = None, revision: int | None = None,
        name: str | None = None, description: str | None = None,
        instructions: str | None = None, scope: str | None = None,
        archived: bool | None = None, client_id: str | None = None,
        files: dict[str, str] | None = None, audit_action: str | None = None,
        chat_visibility: str | None = None, file_changes: ProductSkillFileChanges | None = None,
    ) -> dict[str, Any]:
        def permits_context(value: str) -> bool:
            return chat_visibility is None or chat_visibility == ("shared" if value == "organization" else "private")

        stamp = now()
        if action == "skill_create":
            if scope is None or not self.can_create(scope, principal) or not permits_context(scope):
                raise HTTPException(403, "You cannot create skills in this scope.")
            skill_id = uuid4().hex
            revision = 1
            archived = False
            await db.execute(text(
                f"INSERT INTO {self._table('skills')} "
                "(id,name,description,encrypted,scope,owner_id,namespace,revision,archived,"
                "created_at,updated_at,client_id,icon) "
                "VALUES (:id,:name,:description,:encrypted,:scope,:owner,:namespace,1,0,:stamp,:stamp,:client,'auto')"
            ), {"id": skill_id, "name": name, "description": description,
                "encrypted": self.identity.legacy_security.encrypt(instructions),
                "scope": scope, "owner": principal.id,
                "namespace": "organization" if scope == "organization" else principal.id,
                "stamp": stamp, "client": client_id})
        else:
            row = (await db.execute(text(
                f"SELECT * FROM {self._table('skills')} WHERE id=:id FOR UPDATE"
            ), {"id": skill_id})).mappings().first()
            if (row is None or not self._visible(dict(row), principal)
                    or (row["scope"] == "personal" and not permits_context("personal"))):
                raise HTTPException(404, "Skill not found.")
            if not self.can_manage(dict(row), principal) or not permits_context(row["scope"]):
                raise HTTPException(403, "You cannot manage this skill.")
            if row["revision"] != revision:
                raise HTTPException(409, "The skill changed. Read its current revision before editing.")
            if file_changes is not None and files is not None:
                raise HTTPException(422, "Send supporting files as one change set.")
            if file_changes is not None and (file_changes.added or file_changes.removed):
                _, current = await self._stored_bundle(db, skill_id, row["revision"])
                files = self._changed_files(current, file_changes)
            revision += 1
            if archived is None:
                archived = bool(row["archived"])
            content = ""
            values = {"id": skill_id, "revision": revision, "archived": int(archived), "stamp": stamp}
            if instructions is not None:
                content = ",description=:description,encrypted=:encrypted"
                values.update(description=description, encrypted=self.identity.legacy_security.encrypt(instructions))
                if name is not None:
                    content += ",name=:name"
                    values["name"] = name
            await db.execute(text(
                f"UPDATE {self._table('skills')} SET revision=:revision,archived=:archived,updated_at=:stamp"
                f"{content} WHERE id=:id"
            ), values)
        if files is not None:
            manifest = [{"path": path, "size": len(value.encode()), "characters": len(value),
                         "sha256": hashlib.sha256(value.encode()).hexdigest()}
                        for path, value in sorted(files.items())]
            await db.execute(text(
                f"INSERT INTO {self._table('skill_bundles')} (skill_id,revision,encrypted,manifest) "
                "VALUES (:id,:revision,:encrypted,:manifest)"
            ), {"id": skill_id, "revision": revision,
                "encrypted": self.identity.legacy_security.encrypt(json.dumps(files, ensure_ascii=False)),
                "manifest": json.dumps(manifest)})
        await db.execute(text(
            f"INSERT INTO {self._table('skill_audit')} (skill_id,actor_id,action,created_at) "
            "VALUES (:id,:actor,:action,:stamp)"
        ), {"id": skill_id, "actor": principal.id, "action": audit_action or action, "stamp": stamp})
        return {"id": skill_id, "revision": revision, "archived": archived, "source": "canonical"}

    @staticmethod
    def _visible(row: dict[str, Any], principal: ProductPrincipal) -> bool:
        return row["scope"] == "organization" or (
            row["scope"] == "personal" and row["owner_id"] == principal.id
        )

    @staticmethod
    def _metadata(row: dict[str, Any], principal: ProductPrincipal | None = None) -> dict[str, Any]:
        return {
            **{key: row[key] for key in METADATA},
            "archived": bool(row["archived"]),
            "reference": ("org:" if row["scope"] == "organization" else "personal:") + row["name"],
            "can_manage": bool(principal and ProductSkillCatalog.can_manage(row, principal)),
            "source": "canonical",
        }

    async def _row(self, grant: ProductGrant, skill_id: str) -> tuple[ProductPrincipal, dict[str, Any]]:
        if not re.fullmatch(r"[0-9a-f]{32}", skill_id):
            raise HTTPException(404, "Skill not found.")
        principal = await self.identity.require_current(grant)
        try:
            async with self.identity._reader(self.identity.source_engine) as db:
                row = (await db.execute(text(
                    f"SELECT * FROM {self._table('skills')} WHERE id=:id"
                ), {"id": skill_id})).mappings().first()
        except SQLAlchemyError:
            raise HTTPException(503, "The canonical skill library is unavailable.") from None
        if row is None or not self._visible(dict(row), principal):
            raise HTTPException(404, "Skill not found.")
        return principal, dict(row)

    async def _release(self, grant: ProductGrant, original: dict[str, Any]) -> None:
        _, fresh = await self._row(grant, original["id"])
        if any(fresh[key] != original[key] for key in (*METADATA, "owner_id", "encrypted")):
            raise HTTPException(409, "The skill changed while it was being read. Refresh its revision.")

    async def creation_id(self, db: AsyncSession, owner: str, client_id: str) -> str | None:
        return (await db.execute(text(
            f"SELECT id FROM {self._table('skills')} WHERE owner_id=:owner AND client_id=:client"
        ), {"owner": owner, "client": client_id})).scalar_one_or_none()

    @staticmethod
    def _escape_like(value: str) -> str:
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    async def listing(
        self, grant: ProductGrant, *, archived: bool = False, offset: int = 0, limit: int = 100,
        shared: bool = False, name: str | None = None, q: str = "",
        scope: Literal["all", "personal", "organization"] = "all", order_by_name: bool = False,
    ) -> dict[str, Any]:
        term = skill_search_term(q, offset, limit)
        principal = await self.identity.require_current(grant)
        active = "" if archived else "AND archived=0"
        effective_scope = "organization" if shared else scope
        scope_filter = (
            " AND scope='organization'" if effective_scope == "organization"
            else " AND scope='personal' AND owner_id=:owner" if effective_scope == "personal"
            else ""
        )
        name_filter = " AND name=:name" if name else ""
        search_filter = ""
        ordering = "name,scope,id" if order_by_name else "scope,name,id"
        params: dict[str, Any] = {
            "owner": principal.id, "limit": limit + 1, "offset": offset, "name": name,
        }
        if term:
            # Fold the query's case pairs before locale-sensitive lower() (e.g. I in Turkish).
            postgres = self.identity.source_engine.dialect.name == "postgresql"
            if postgres:
                pairs = {c.upper(): c for c in term if c.islower() and len(c.upper()) == 1 and c.upper().lower() == c}
                params["upper_chars"] = "".join(pairs)
                params["lower_chars"] = "".join(pairs.values())

            def lower(expression: str) -> str:
                if postgres:
                    expression = f"translate({expression}, :upper_chars, :lower_chars)"
                return f"LOWER({expression})"

            skill_name = lower("name")
            reference = lower("(CASE WHEN scope='organization' THEN 'org:' ELSE 'personal:' END) || name")
            search_filter = " AND (" + " OR ".join(
                f"{field} LIKE :pattern ESCAPE '\\'" for field in (skill_name, reference, lower("description"))
            ) + ")"
            ordering = f"CASE WHEN :exact IN ({skill_name},{reference}) THEN 0 ELSE 1 END, {ordering}"
            params["pattern"] = f"%{self._escape_like(term)}%"
            params["exact"] = term
        try:
            async with self.identity._reader(self.identity.source_engine) as db:
                rows = [dict(row) for row in (await db.execute(text(
                    f"SELECT * FROM {self._table('skills')} WHERE "
                    "(scope='organization' OR (scope='personal' AND owner_id=:owner)) "
                    f"{active}{scope_filter}{name_filter}{search_filter} ORDER BY {ordering} LIMIT :limit OFFSET :offset"
                ), params)).mappings()]
            principal = await self.identity.require_current(grant)
            # Scope/archive changes during an await must not release stale metadata.
            async with self.identity._reader(self.identity.source_engine) as db:
                fresh = {
                    row["id"]: dict(row) for row in (await db.execute(text(
                        f"SELECT * FROM {self._table('skills')} WHERE id IN :ids"
                    ).bindparams(bindparam("ids", expanding=True)), {"ids": [row["id"] for row in rows[:limit]]}
                    )).mappings()
                } if rows else {}
            selected = [
                self._metadata(row, principal) for row in rows[:limit]
                if row["id"] in fresh and fresh[row["id"]] == row
                and self._visible(row, principal) and (archived or not row["archived"])
                and (effective_scope == "all" or row["scope"] == effective_scope)
            ]
        except SQLAlchemyError:
            raise HTTPException(503, "The canonical skill library is unavailable.") from None
        await self.identity.require_current(grant)
        return {
            "skills": selected, "can_publish": self.can_create("organization", principal),
            "can_create_personal": self.can_create("personal", principal),
            "capabilities": self._capabilities(principal),
            "source": "canonical", "note": NOTE, "has_more": len(rows) > limit,
            "next_offset": offset + limit if len(rows) > limit else None,
        }

    async def invocation(self, grant: ProductGrant, reference: str, *, shared: bool) -> dict[str, Any]:
        """Resolve a short or scoped name, then recheck the complete revision before release."""
        name = reference.split(":", 1)[-1]
        listing = await self.listing(grant, shared=shared, name=name)
        matches = [row for row in listing["skills"] if ":" not in reference or row["reference"] == reference]
        if len(matches) != 1:
            message = "Choose a scoped skill from the / picker." if matches else "Choose an available skill from the / picker."
            raise HTTPException(422, f"Cannot invoke /{reference}. {message}")
        _, row = await self._row(grant, matches[0]["id"])
        if any(row[key] != matches[0][key] for key in METADATA):
            raise HTTPException(409, "The selected skill changed. Select it again.")
        if row["archived"] or (shared and row["scope"] != "organization"):
            raise HTTPException(403, "This skill is not available in this conversation.")
        instructions = self._decrypt(row["encrypted"])
        _, files = await self._bundle(row)
        await self._release(grant, row)
        return {**self._metadata(row), "instructions": instructions, "supporting_files": files}

    def _decrypt(self, encrypted: str) -> str:
        try:
            return self.identity.legacy_security.decrypt(encrypted)
        except (InvalidToken, ValueError, TypeError):
            # No native-codec fallback; source format is explicit.
            raise HTTPException(503, "This canonical skill could not be decoded with the configured source key.") from None

    async def _stored_bundle(
        self, db: AsyncSession, skill_id: str, revision: int,
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        bundle = (await db.execute(text(
            f"SELECT * FROM {self._table('skill_bundles')} "
            "WHERE skill_id=:id AND revision<=:revision ORDER BY revision DESC LIMIT 1"
        ), {"id": skill_id, "revision": revision})).mappings().first()
        if bundle is None:
            return [], {}
        try:
            files = json.loads(self._decrypt(bundle["encrypted"]))
            manifest = json.loads(bundle["manifest"])
            if not isinstance(files, dict) or not isinstance(manifest, list):
                raise TypeError()
            expected = []
            for path, content in sorted(files.items()):
                validate_supporting_path(path)
                if not isinstance(content, str) or "\x00" in content:
                    raise ValueError()
                expected.append({
                    "path": path, "size": len(content.encode()), "characters": len(content),
                    "sha256": hashlib.sha256(content.encode()).hexdigest(),
                })
            if manifest != expected:
                raise ValueError()
        except (ValueError, TypeError, KeyError):
            raise HTTPException(409, "The canonical supporting-file manifest requires review.") from None
        return manifest, files

    @staticmethod
    def _changed_files(current: dict[str, str], changes: ProductSkillFileChanges) -> dict[str, str]:
        files = dict(current)
        for path in changes.removed:
            if path not in files:
                raise HTTPException(422, "A supporting file to remove is not in the current revision.")
            del files[path]
        for path, value in changes.added.items():
            files[path] = value
        try:
            validate_supporting_files(files)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        return files

    async def _bundle(self, row: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, str]]:
        try:
            async with self.identity._reader(self.identity.source_engine) as db:
                return await self._stored_bundle(db, row["id"], row["revision"])
        except SQLAlchemyError:
            raise HTTPException(503, "The canonical supporting-file library is unavailable.") from None

    async def detail(
        self, grant: ProductGrant, skill_id: str, *, revision: int | None = None,
    ) -> dict[str, Any]:
        principal, row = await self._row(grant, skill_id)
        if revision is not None and revision != row["revision"]:
            raise HTTPException(409, "The skill revision changed.")
        instructions = self._decrypt(row["encrypted"])
        manifest, _ = await self._bundle(row)
        await self._release(grant, row)
        return {
            **self._metadata(row, principal), "instructions": instructions, "files": manifest,
            "capabilities": self._capabilities(principal, can_manage=self.can_manage(row, principal)),
            "note": NOTE,
        }

    async def file(
        self, grant: ProductGrant, skill_id: str, path: str, *, revision: int | None = None,
    ) -> str:
        try:
            validate_supporting_path(path)
        except ValueError:
            raise HTTPException(404, "Supporting file not found.") from None
        _, row = await self._row(grant, skill_id)
        if revision is not None and revision != row["revision"]:
            raise HTTPException(409, "The skill revision changed.")
        _, files = await self._bundle(row)
        if path not in files:
            raise HTTPException(404, "Supporting file not found.")
        await self._release(grant, row)
        return files[path]


def routes(catalog: ProductSkillCatalog, database: Any) -> APIRouter:
    router = APIRouter(prefix="/api/product/skills")

    def creation_key(request_key: UUID) -> str:
        return f"settings:{request_key}"

    async def mutate(request: Request, body: ProductSkillCreate | ProductSkillUpdate | ProductSkillArchive,
                     skill_id: str | None = None) -> ProductSkillMutation:
        actor = await mcp_product_principal(request, catalog.identity, mutation=True)
        if actor.machine:
            raise HTTPException(403, "A user sign-in is required.")
        try:
            async with database.sessions.begin() as db:
                await db.execute(text(
                    "SELECT pg_advisory_xact_lock(726941, CAST(to_regnamespace(:schema) AS oid)::int)"
                ), {"schema": catalog.identity.schema})
                principal = await catalog.identity.authorize_admission(db, actor.grant)
                await catalog.identity.project_native_user(db, principal)
                if isinstance(body, ProductSkillCreate):
                    if not catalog.can_create(body.scope, principal):
                        raise HTTPException(403, "You cannot create skills in this scope.")
                    client_id = creation_key(body.request_key)
                    # Accepted requests without files keep their original fingerprint: the
                    # files field is appended only when the request actually carries a set.
                    fingerprint_source = body.model_dump_json(exclude={"files"})
                    if body.files is not None:
                        fingerprint_source += ":" + json.dumps(
                            body.files, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                    fingerprint = hmac.new(
                        catalog.identity.legacy_security.secret.encode(),
                        fingerprint_source.encode(), hashlib.sha256,
                    ).hexdigest()
                    audit_action = f"settings_create:{fingerprint}"
                    existing = await catalog.creation_id(db, principal.id, client_id)
                    if existing:
                        matched = await db.scalar(text(
                            f"SELECT 1 FROM {catalog._table('skill_audit')} "
                            "WHERE skill_id=:id AND actor_id=:owner AND action=:action"
                        ), {"id": existing, "owner": principal.id, "action": audit_action})
                        if not matched:
                            raise HTTPException(409, "This request key was already used for different input.")
                        return ProductSkillMutation(id=existing, revision=1, archived=False, source="canonical")
                    result = await catalog.write(
                        db, principal, action="skill_create", name=body.name, description=body.description,
                        instructions=body.instructions, scope=body.scope, client_id=client_id,
                        files=body.files, audit_action=audit_action,
                    )
                else:
                    if not skill_id or not re.fullmatch(r"[0-9a-f]{32}", skill_id):
                        raise HTTPException(404, "Skill not found.")
                    result = await catalog.write(
                        db, principal,
                        action=("skill_archive" if body.archived else "skill_restore")
                        if isinstance(body, ProductSkillArchive) else "skill_update",
                        skill_id=skill_id, revision=body.expected_revision,
                        archived=body.archived if isinstance(body, ProductSkillArchive) else None,
                        description=body.description if isinstance(body, ProductSkillUpdate) else None,
                        instructions=body.instructions if isinstance(body, ProductSkillUpdate) else None,
                        file_changes=body.file_changes if isinstance(body, ProductSkillUpdate) else None,
                    )
                return ProductSkillMutation.model_validate(result)
        except IntegrityError:
            raise HTTPException(409, "A skill with this name already exists in that scope.") from None
        except SQLAlchemyError:
            raise HTTPException(503, "The canonical skill library is unavailable.") from None

    @router.post("", operation_id="createProductSkill", status_code=201)
    async def create_skill(body: ProductSkillCreate, request: Request) -> ProductSkillMutation:
        return await mutate(request, body)

    @router.get("/creations/{request_key}", operation_id="getCreatedProductSkill")
    async def created_skill(request_key: UUID, request: Request, response: Response) -> ProductSkillDetail:
        principal = await mcp_product_principal(request, catalog.identity)
        if principal.machine:
            raise HTTPException(403, "A user sign-in is required.")
        try:
            async with catalog.identity._reader(catalog.identity.source_engine) as db:
                skill_id = await catalog.creation_id(db, principal.id, creation_key(request_key))
        except SQLAlchemyError:
            raise HTTPException(503, "The canonical skill library is unavailable.") from None
        if skill_id is None:
            raise HTTPException(404, "Skill not found.")
        response.headers["Cache-Control"] = "no-store"
        return ProductSkillDetail.model_validate(await catalog.detail(principal.grant, skill_id))

    @router.patch("/{skill_id}", operation_id="updateProductSkill")
    async def update_skill(skill_id: str, body: ProductSkillUpdate, request: Request) -> ProductSkillMutation:
        return await mutate(request, body, skill_id)

    @router.patch("/{skill_id}/archive", operation_id="setProductSkillArchive")
    async def archive_skill(skill_id: str, body: ProductSkillArchive, request: Request) -> ProductSkillMutation:
        return await mutate(request, body, skill_id)

    @router.get("", operation_id="listProductSkills")
    async def listing(
        request: Request, archived: bool = False,
        offset: int = Query(0, ge=0, le=MAX_SKILL_OFFSET), limit: int = Query(100, ge=1, le=100),
        q: str = Query("", max_length=MAX_SKILL_QUERY),
        scope: Literal["all", "personal", "organization"] = "all",
    ) -> ProductSkillLibrary:
        principal = await mcp_product_principal(request, catalog.identity)
        return ProductSkillLibrary.model_validate(
            await catalog.listing(principal.grant, archived=archived, offset=offset, limit=limit, q=q, scope=scope),
        )

    @router.get("/{skill_id}", operation_id="getProductSkill")
    async def detail(skill_id: str, request: Request, revision: int | None = Query(None, ge=1)) -> ProductSkillDetail:
        principal = await mcp_product_principal(request, catalog.identity)
        return ProductSkillDetail.model_validate(await catalog.detail(principal.grant, skill_id, revision=revision))

    @router.get("/{skill_id}/files/{path:path}")
    async def file(skill_id: str, path: str, request: Request, revision: int | None = Query(None, ge=1)):
        principal = await catalog.identity.authenticate(request)
        content = await catalog.file(principal.grant, skill_id, path, revision=revision)
        return Response(content, media_type="text/plain", headers={
            "Content-Disposition": "attachment", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        })

    return router
