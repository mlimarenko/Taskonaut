"""Durable graph configuration, immutable admitted manifests and serial cursors."""

from sqlalchemy import DDL, ForeignKey, Integer, String, Table, Text, UniqueConstraint, event
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, now


class AgentGraphDraft(Base):
    __tablename__ = "taskonaut_agent_graph_drafts"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(Integer)
    definition: Mapped[str] = mapped_column(Text)
    published_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)


class AgentGraphRevision(Base):
    __tablename__ = "taskonaut_agent_graph_revisions"
    graph_id: Mapped[str] = mapped_column(ForeignKey("taskonaut_agent_graph_drafts.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    definition: Mapped[str] = mapped_column(Text)
    digest: Mapped[str] = mapped_column(String(64))
    author_id: Mapped[str] = mapped_column(String(512))
    created_at: Mapped[str] = mapped_column(String(40), default=now)


class AgentGraphDefault(Base):
    __tablename__ = "taskonaut_agent_graph_defaults"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    graph_id: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(Integer)
    # Durable session entry model/effort; the workspace default leaves it null.
    selection: Mapped[str | None] = mapped_column(Text, nullable=True)


class AgentGraphAdmission(Base):
    __tablename__ = "taskonaut_agent_graph_admissions"
    turn_id: Mapped[str] = mapped_column(ForeignKey("taskonaut_turns.id"), primary_key=True)
    root_turn_id: Mapped[str] = mapped_column(ForeignKey("taskonaut_turns.id"))
    graph_id: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(Integer)
    revision_digest: Mapped[str] = mapped_column(String(64))
    manifest: Mapped[str] = mapped_column(Text)
    routes: Mapped[str] = mapped_column(Text)
    manifest_digest: Mapped[str] = mapped_column(String(64))
    deadline: Mapped[str] = mapped_column(String(40))


class AgentGraphRun(Base):
    __tablename__ = "taskonaut_agent_graph_runs"
    turn_id: Mapped[str] = mapped_column(ForeignKey("taskonaut_agent_graph_admissions.turn_id"), primary_key=True)
    node_id: Mapped[str] = mapped_column(String(64))
    visit: Mapped[int] = mapped_column(Integer)
    transitions: Mapped[int] = mapped_column(Integer, default=0)
    state: Mapped[str] = mapped_column(String(30), default="active")


class AgentGraphVisit(Base):
    __tablename__ = "taskonaut_agent_graph_visits"
    turn_id: Mapped[str] = mapped_column(ForeignKey("taskonaut_agent_graph_runs.turn_id"), primary_key=True)
    ordinal: Mapped[int] = mapped_column(Integer, primary_key=True)
    node_id: Mapped[str] = mapped_column(String(64))
    started_at: Mapped[str] = mapped_column(String(40), default=now)
    output_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    output: Mapped[str | None] = mapped_column(Text, nullable=True)
    conversation_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    next_visit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    invocation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    authority_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    plan: Mapped[str | None] = mapped_column(Text, nullable=True)
    plan_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)


class AgentGraphClosure(Base):
    """Immutable pinned dependency of one original root admission."""

    __tablename__ = "taskonaut_agent_graph_closures"
    turn_id: Mapped[str] = mapped_column(ForeignKey("taskonaut_agent_graph_admissions.turn_id"), primary_key=True)
    graph_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision_digest: Mapped[str] = mapped_column(String(64))
    definition_digest: Mapped[str] = mapped_column(String(64))
    depth: Mapped[int] = mapped_column(Integer)
    definition: Mapped[str] = mapped_column(Text)
    routes: Mapped[str] = mapped_column(Text)
    closure_digest: Mapped[str] = mapped_column(String(64))


class AgentGraphInvocation(Base):
    """One durable child invocation under the original root accounting."""

    __tablename__ = "taskonaut_agent_graph_invocations"
    __table_args__ = (UniqueConstraint("root_turn_id", "parent_visit", "item_ordinal"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    root_turn_id: Mapped[str] = mapped_column(ForeignKey("taskonaut_agent_graph_runs.turn_id"))
    parent_visit: Mapped[int] = mapped_column(Integer)
    node_id: Mapped[str] = mapped_column(String(64))
    item_ordinal: Mapped[int] = mapped_column(Integer)
    graph_id: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(Integer)
    authority_id: Mapped[str] = mapped_column(String(64))
    inputs: Mapped[str] = mapped_column(Text)
    input_fingerprint: Mapped[str] = mapped_column(String(64))
    deadline: Mapped[str] = mapped_column(String(40))
    cursor: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(20), default="queued")
    terminal_edge: Mapped[str | None] = mapped_column(String(64), nullable=True)
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(200), nullable=True)



class AgentGraphInstallation(Base):
    __tablename__ = "taskonaut_agent_graph_installations"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    manifest_digest: Mapped[str] = mapped_column(String(64))
    actor_id: Mapped[str] = mapped_column(String(512))
    result: Mapped[str] = mapped_column(Text)


class AgentGraphReservation(Base):
    __tablename__ = "taskonaut_agent_graph_reservations"
    __table_args__ = (UniqueConstraint("turn_id", "kind", "identity"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    turn_id: Mapped[str] = mapped_column(ForeignKey("taskonaut_agent_graph_runs.turn_id"))
    visit: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(20))
    identity: Mapped[str] = mapped_column(String(64))
    authority_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reserved_units: Mapped[int | None] = mapped_column(Integer, nullable=True)
    settled_units: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)


class AgentGraphAuthority(Base):
    __tablename__ = "taskonaut_agent_graph_authorities"
    __table_args__ = (UniqueConstraint("root_turn_id", "parent_id", "child_key"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    root_turn_id: Mapped[str] = mapped_column(ForeignKey("taskonaut_agent_graph_runs.turn_id"))
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("taskonaut_agent_graph_authorities.id"), nullable=True)
    child_key: Mapped[str] = mapped_column(String(64))
    scope_digest: Mapped[str] = mapped_column(String(64))
    manifest_digest: Mapped[str] = mapped_column(String(64))
    policy: Mapped[str] = mapped_column(Text)


for _table in (AgentGraphRevision.__table__, AgentGraphAdmission.__table__, AgentGraphInstallation.__table__,
               AgentGraphAuthority.__table__, AgentGraphClosure.__table__):
    if not isinstance(_table, Table):
        raise TypeError("Graph authority requires an immutable SQL table.")
    for _operation in ("UPDATE", "DELETE"):
        event.listen(
            _table,
            "after_create",
            DDL(
                f"CREATE TRIGGER {_table.name}_{_operation.lower()}_immutable BEFORE {_operation} ON {_table.name} "
                "BEGIN SELECT RAISE(ABORT, 'Agent graph authority is immutable'); END"
            ).execute_if(dialect="sqlite"),
        )
