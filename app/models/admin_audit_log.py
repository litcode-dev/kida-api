"""What staff did to accounts, access keys and content, and who did it.

Append-only: nothing in the API edits or removes a row. People are referenced
twice. The ids are for showing names while the accounts exist, and go null when
an account is deleted. The hashes (``account_deletion_service.subject_hash``)
stay, so the history of a deleted account can still be found by someone who
already holds its id, without the table naming anyone who has left.
"""
import enum
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class AdminAction(str, enum.Enum):
    """Stored as plain text, so a new action needs no migration."""

    user_created = "user.created"
    user_role_changed = "user.role_changed"
    user_suspended = "user.suspended"
    user_unsuspended = "user.unsuspended"
    user_deleted = "user.deleted"
    user_ai_access_changed = "user.ai_access_changed"
    user_subscription_activated = "user.subscription_activated"
    user_subscription_deactivated = "user.subscription_deactivated"
    mcp_key_created = "mcp_key.created"
    mcp_key_updated = "mcp_key.updated"
    mcp_key_rotated = "mcp_key.rotated"
    mcp_key_revoked = "mcp_key.revoked"
    mcp_key_deleted = "mcp_key.deleted"
    loop_created = "loop.created"
    loop_updated = "loop.updated"
    loop_deleted = "loop.deleted"
    drone_created = "drone.created"
    drone_updated = "drone.updated"
    drone_deleted = "drone.deleted"
    drum_kit_created = "drum_kit.created"
    drum_kit_updated = "drum_kit.updated"
    drum_kit_deleted = "drum_kit.deleted"


class AdminAuditLog(Base):
    __tablename__ = "admin_audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    action: Mapped[str] = mapped_column(String(50), nullable=False)

    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    actor_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # The role held at the time, which may not be the one held now.
    actor_role: Mapped[str] = mapped_column(String(20), nullable=False)

    # The account acted on, or the owner of the content acted on. Both null when
    # the action was about neither.
    target_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    target_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Never a name or an email: see admin_audit_service.record.
    details: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
