"""Saved admin email broadcasts — both drafts in progress and sent history."""
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class EmailBroadcastStatus(str):
    draft = "draft"
    sent = "sent"


class EmailBroadcast(Base):
    __tablename__ = "email_broadcasts"
    __table_args__ = (
        Index("ix_email_broadcasts_status_updated_at", "status", "updated_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=EmailBroadcastStatus.draft, server_default="draft"
    )
    subject: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    heading: Mapped[str | None] = mapped_column(String(120), nullable=True)
    body: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    body_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    custom_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    font_family: Mapped[str] = mapped_column(
        String(24), nullable=False, default="sans", server_default="sans"
    )
    template: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    image_url: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    images: Mapped[list[dict]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    cta_label: Mapped[str | None] = mapped_column(String(60), nullable=True)
    cta_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    audience: Mapped[str] = mapped_column(
        String(24), nullable=False, default="all", server_default="all"
    )
    recipients_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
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
