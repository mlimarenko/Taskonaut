"""Persist the exact installation for Slack sessions and authored turns."""

from sqlalchemy import Boolean, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, SlackThread, now


class ProductSlackBinding(Base):
    __tablename__ = "taskonaut_product_slack_bindings"

    session_id: Mapped[str] = mapped_column(ForeignKey("taskonaut_sessions.id"), primary_key=True)
    source_run_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    requester_id: Mapped[str] = mapped_column(String(512))
    instance_id: Mapped[str] = mapped_column(String(64))
    team_id: Mapped[str] = mapped_column(String(100))
    channel_id: Mapped[str] = mapped_column(String(100))
    thread_ts: Mapped[str] = mapped_column(String(50))
    started_ts: Mapped[str] = mapped_column(String(50))
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    connection_authority: Mapped[str] = mapped_column(String(64))
    delivery_after: Mapped[str] = mapped_column(String(40), default=now)
    created_at: Mapped[str] = mapped_column(String(40), default=now)

    def matches_installation(self, installed: dict) -> bool:
        return (
            self.instance_id == installed["instance_id"]
            and self.team_id == installed["team_id"]
            and self.connection_authority == installed["authority"]
        )

    def matches_thread(self, thread: SlackThread) -> bool:
        return (self.session_id, self.instance_id, self.team_id, self.channel_id, self.thread_ts) == (
            thread.session_id, thread.instance_id, thread.team_id, thread.channel_id, thread.thread_ts,
        )


class SlackTurnSource(Base):
    __tablename__ = "taskonaut_slack_turn_sources"

    turn_id: Mapped[str] = mapped_column(ForeignKey("taskonaut_turns.id"), primary_key=True)
    instance_id: Mapped[str] = mapped_column(String(64))
    team_id: Mapped[str] = mapped_column(String(100))
    channel_id: Mapped[str] = mapped_column(String(100))
    thread_ts: Mapped[str] = mapped_column(String(50))
    message_ts: Mapped[str] = mapped_column(String(50))
    user_id: Mapped[str] = mapped_column(String(100))
