"""Registered notification destinations; the intent itself stays in Delivery.

No runtime imports or schema side effects. A destination is an authorization
record, not a second notification store: intents and their retry schedule reuse
``taskonaut_deliveries`` and ``taskonaut_delivery_schedule``. The signing secret
is stored sealed by the application's existing record cipher and is returned
once, at creation.
"""

from sqlalchemy import Boolean, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, now


class NotificationDestination(Base):
    """An owner-registered HTTPS callback with its own sealed signing secret."""

    __tablename__ = "taskonaut_notification_destinations"
    __table_args__ = (UniqueConstraint("owner_id", "url", name="notification_destination_url"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("taskonaut_users.id"))
    kind: Mapped[str] = mapped_column(String(20), default="callback")
    url: Mapped[str] = mapped_column(Text)
    secret: Mapped[str] = mapped_column(Text)
    # The product authority that registered the callback; delivery rechecks it.
    authority_version: Mapped[str] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[str] = mapped_column(String(40), default=now)
    updated_at: Mapped[str] = mapped_column(String(40), default=now)
