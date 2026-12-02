"""One durable fencing claim per canonical engineering target."""

from sqlalchemy import ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, now


class TargetClaim(Base):
    __tablename__ = "taskonaut_target_claims"
    target: Mapped[str] = mapped_column(String(550), primary_key=True)
    epoch: Mapped[int] = mapped_column(Integer)
    actor_id: Mapped[str] = mapped_column(String(512), ForeignKey("taskonaut_users.id"))
    session_id: Mapped[str] = mapped_column(String(36), ForeignKey("taskonaut_sessions.id"))
    turn_id: Mapped[str] = mapped_column(String(36), ForeignKey("taskonaut_turns.id"))
    intent: Mapped[str] = mapped_column(String(200))
    effect: Mapped[str] = mapped_column(String(20))
    digests: Mapped[str] = mapped_column(Text)
    policy_generation: Mapped[int] = mapped_column(Integer)
    policy_key: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(20))
    expires_at: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[str] = mapped_column(String(40), default=now)
    settled_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
