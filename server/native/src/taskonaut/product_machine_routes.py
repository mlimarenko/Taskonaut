"""Administrator-owned execution delegations for the machine principal."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from .models import User
from .product_identity import ProductIdentityAdapter
from .product_machine import create, revoke


class DelegationCreate(BaseModel):
    principal_id: str = Field(pattern=r"^machine:[0-9a-f]{64}$")
    workflow_id: str = Field(min_length=1, max_length=100)
    revision: int = Field(ge=0)
    targets: list[str] = Field(min_length=1, max_length=32)
    operations: list[Literal["create", "resume", "read", "notify"]] = Field(min_length=1)
    readership: Literal["none", "outputs"]
    deadline: datetime


class DelegationRevoke(BaseModel):
    reason: str = Field(default="revoked", max_length=200)


class DelegationResult(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    id: str
    principal_id: str
    workflow_id: str
    revision: int
    readership: str
    epoch: int
    deadline: str


class RevocationResult(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    id: str
    epoch: int


def routes(identity: ProductIdentityAdapter, actor) -> APIRouter:
    router = APIRouter()

    async def administrator(request: Request, user: User = Depends(actor)) -> User:
        principal = getattr(request.state, "product_principal", None)
        if principal is None or principal.role != "admin" or principal.machine:
            raise HTTPException(403, "An organization administrator must manage execution delegations.")
        return user

    @router.post(
        "/api/admin/machine-delegations", operation_id="createMachineDelegation",
        response_model=DelegationResult,
    )
    async def create_delegation(
        body: DelegationCreate, user: User = Depends(administrator),
    ) -> DelegationResult:
        try:
            principal = await identity.current(body.principal_id)
        except HTTPException:
            raise HTTPException(422, "Provision the machine account before delegating to it.") from None
        if not principal.machine or principal.id != body.principal_id:
            raise HTTPException(422, "The execution delegation requires a machine principal.")
        async with AsyncSession(bind=identity.native_engine, expire_on_commit=False) as db:
            try:
                async with db.begin():
                    delegation = await create(
                        db, principal_id=principal.id, workflow_id=body.workflow_id,
                        revision=body.revision, targets=tuple(body.targets),
                        operations=frozenset(body.operations), readership=body.readership,
                        deadline=body.deadline,
                    )
                return DelegationResult(
                    id=delegation.id, principal_id=delegation.principal_id,
                    workflow_id=delegation.workflow_id, revision=delegation.revision,
                    readership=delegation.readership, epoch=delegation.epoch,
                    deadline=delegation.deadline.isoformat(),
                )
            except ValueError as error:
                raise HTTPException(422, str(error)) from None

    @router.post(
        "/api/admin/machine-delegations/{delegation_id}/revoke",
        operation_id="revokeMachineDelegation", response_model=RevocationResult,
    )
    async def revoke_delegation(
        delegation_id: str, body: DelegationRevoke, user: User = Depends(administrator),
    ) -> RevocationResult:
        if not delegation_id or len(delegation_id) > 64:
            raise HTTPException(422, "Invalid execution delegation.")
        async with AsyncSession(bind=identity.native_engine, expire_on_commit=False) as db:
            try:
                async with db.begin():
                    epoch = await revoke(db, delegation_id, reason=body.reason)
                return RevocationResult(id=delegation_id, epoch=epoch)
            except ValueError as error:
                raise HTTPException(404, str(error)) from None

    return router
