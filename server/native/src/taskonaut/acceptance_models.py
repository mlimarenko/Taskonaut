"""Immutable acceptance provenance, separate from retryable dispatch state."""

from sqlalchemy import DDL, ForeignKey, Integer, String, Table, Text, UniqueConstraint, event
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, now


class AcceptanceSubmission(Base):
    __tablename__ = "taskonaut_acceptance_submissions"
    __table_args__ = (UniqueConstraint("turn_id", "input_id"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("taskonaut_goals.session_id"), index=True)
    turn_id: Mapped[str] = mapped_column(ForeignKey("taskonaut_turns.id"))
    input_id: Mapped[str] = mapped_column(String(200))
    generation: Mapped[int] = mapped_column(Integer)
    object_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[str] = mapped_column(String(40), default=now)


class AcceptanceRecord(Base):
    __tablename__ = "taskonaut_acceptance_records"
    __table_args__ = (UniqueConstraint("submission_id", "kind", "identity"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    submission_id: Mapped[str] = mapped_column(ForeignKey("taskonaut_acceptance_submissions.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))
    identity: Mapped[str] = mapped_column(String(200))
    object_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[str] = mapped_column(String(40), default=now)


class AcceptanceDispatch(Base):
    __tablename__ = "taskonaut_acceptance_dispatch"
    submission_id: Mapped[str] = mapped_column(ForeignKey("taskonaut_acceptance_submissions.id"), primary_key=True)
    reviewer_session_id: Mapped[str | None] = mapped_column(ForeignKey("taskonaut_sessions.id"), unique=True)
    reviewer_turn_id: Mapped[str | None] = mapped_column(ForeignKey("taskonaut_turns.id"), unique=True)
    state: Mapped[str] = mapped_column(String(30), default="pending")
    summary: Mapped[str] = mapped_column(Text, default="{}")


for _table in (AcceptanceSubmission.__table__, AcceptanceRecord.__table__):
    if not isinstance(_table, Table):
        raise TypeError("Acceptance provenance requires a concrete immutable SQL table.")
    for _operation in ("UPDATE", "DELETE"):
        event.listen(_table, "after_create", DDL(
            f"CREATE TRIGGER {_table.name}_{_operation.lower()}_immutable BEFORE {_operation} ON {_table.name} "
            "BEGIN SELECT RAISE(ABORT, 'Acceptance provenance is immutable'); END"
        ).execute_if(dialect="sqlite"))
