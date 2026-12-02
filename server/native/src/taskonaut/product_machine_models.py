"""Typed, immutable execution-delegation bindings for machine principals.

The canonical root authority remains ``ProductTurnAuthority``. These rows are
the explicit application-level grant that lets one admitted machine run outlive
its short-lived access token; a revocation row is the only way to raise the
monotonic epoch. Nothing here stores a credential or a token.
"""

from __future__ import annotations

from sqlalchemy import DDL, ForeignKey, Integer, String, Table, Text, event
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, now


class ProductExecutionDelegation(Base):
    __tablename__ = "taskonaut_product_execution_delegations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # Canonical product user ID; validated against the configured machine
    # principal at admission. No native FK: provisioning order is explicit.
    principal_id: Mapped[str] = mapped_column(String(512))
    workflow_id: Mapped[str] = mapped_column(String(100))
    revision: Mapped[int] = mapped_column(Integer)
    targets: Mapped[str] = mapped_column(Text)
    operations: Mapped[str] = mapped_column(Text)
    readership: Mapped[str] = mapped_column(String(20))
    epoch: Mapped[int] = mapped_column(Integer)
    deadline: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[str] = mapped_column(String(40), default=now)


class ProductExecutionDelegationRevocation(Base):
    __tablename__ = "taskonaut_product_execution_delegation_revocations"

    delegation_id: Mapped[str] = mapped_column(
        ForeignKey("taskonaut_product_execution_delegations.id"), primary_key=True,
    )
    epoch: Mapped[int] = mapped_column(Integer, primary_key=True)
    reason: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[str] = mapped_column(String(40), default=now)


for _table in (ProductExecutionDelegation.__table__, ProductExecutionDelegationRevocation.__table__):
    if not isinstance(_table, Table):
        raise TypeError("Machine delegation requires an immutable SQL table.")
    for _operation in ("UPDATE", "DELETE"):
        event.listen(
            _table,
            "after_create",
            DDL(
                f"CREATE TRIGGER {_table.name}_{_operation.lower()}_immutable BEFORE {_operation} "
                f"ON {_table.name} BEGIN SELECT RAISE(ABORT, 'Machine delegation is immutable'); END"
            ).execute_if(dialect="sqlite"),
        )
