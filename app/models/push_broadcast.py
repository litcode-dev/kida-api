"""Saved admin push notifications — drafts in progress and sent history."""
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class PushBroadcastStatus(str):
    draft = "draft"
    sent = "sent"


class PushTargetType(str):
    broadcast = "broadcast"  # all subscribed devices
    segment = "segment"      # named OneSignal segment
    user = "user"            # single user UUID
    users = "users"          # list of user UUIDs


class PushBroadcast(Base):
    __tablename__ = "push_broadcasts"
    __table_args__ = (
        Index("ix_push_broadcasts_status_updated_at", "status", "updated_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=PushBroadcastStatus.draft, server_default="draft"
    )
    target_type: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=PushTargetType.broadcast,
        server_default="broadcast",
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    message: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    image_url: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    data: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    segment: Mapped[str | None] = mapped_column(String(120), nullable=True)
    user_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    recipients_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    onesignal_response: Mapped[dict | list | None] = mapped_column(JSONB, nullable=True)
    dispatch_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    dispatch_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
