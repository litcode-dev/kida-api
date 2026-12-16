"""Create, list, rotate, revoke, delete, and verify admin-managed MCP access keys."""
import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.exceptions import ConflictError, NotFoundError, UnauthorizedError
from app.models.admin_audit_log import AdminAction
from app.models.mcp_access_key import McpAccessKey
from app.models.user import User
from app.schemas.mcp_key import McpKeyCreate, McpKeyUpdate
from app.services import admin_audit_service

KEY_PREFIX_TAG = "kida_mcp_"
DISPLAY_PREFIX_LEN = 17  # e.g. "kida_mcp_a1b2c3d4"


def _generate_raw_key() -> tuple[str, str, str]:
    """Return ``(raw_key, display_prefix, sha256_hex)``."""
    raw = f"{KEY_PREFIX_TAG}{secrets.token_hex(24)}"
    return raw, raw[:DISPLAY_PREFIX_LEN], hash_key(raw)


def hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def build_mcp_connection_info(raw_key: str) -> tuple[str, dict]:
    base = (get_settings().api_base_url or "").rstrip("/")
    mcp_url = f"{base}/mcp" if base else "/mcp"
    mcp_config = {
        "mcpServers": {
            "kida-email": {
                "url": mcp_url,
                "headers": {"Authorization": f"Bearer {raw_key}"},
            }
        }
    }
    return mcp_url, mcp_config


def _audit(db: AsyncSession, admin: User, action: AdminAction, row: McpAccessKey) -> None:
    admin_audit_service.record(db, admin, action, key_id=str(row.id), name=row.name)


async def create_key(
    db: AsyncSession, data: McpKeyCreate, admin: User
) -> tuple[McpAccessKey, str]:
    raw_key, prefix, digest = _generate_raw_key()
    expires_at = (
        datetime.now(timezone.utc) + timedelta(days=data.expires_in_days)
        if data.expires_in_days is not None
        else None
    )
    row = McpAccessKey(
        id=uuid.uuid4(),
        name=data.name,
        description=data.description,
        key_prefix=prefix,
        key_hash=digest,
        is_active=True,
        expires_at=expires_at,
        created_by=admin.id,
    )
    db.add(row)
    _audit(db, admin, AdminAction.mcp_key_created, row)
    await db.commit()
    await db.refresh(row)
    return row, raw_key


async def list_keys(
    db: AsyncSession,
    *,
    active: bool | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[McpAccessKey], int]:
    query = select(McpAccessKey)
    count_query = select(func.count()).select_from(McpAccessKey)
    if active is not None:
        query = query.where(McpAccessKey.is_active.is_(active))
        count_query = count_query.where(McpAccessKey.is_active.is_(active))

    total = int(await db.scalar(count_query) or 0)
    rows = (
        await db.scalars(
            query.order_by(McpAccessKey.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return list(rows), total


async def get_key(db: AsyncSession, key_id: uuid.UUID) -> McpAccessKey:
    row = await db.scalar(select(McpAccessKey).where(McpAccessKey.id == key_id))
    if row is None:
        raise NotFoundError("MCP access key not found")
    return row


async def update_key(
    db: AsyncSession, key_id: uuid.UUID, data: McpKeyUpdate, admin: User
) -> McpAccessKey:
    row = await get_key(db, key_id)
    fields = data.model_fields_set
    if "name" in fields and data.name is not None:
        row.name = data.name
    if "description" in fields:
        row.description = data.description
    if "expires_at" in fields:
        row.expires_at = data.expires_at
    row.updated_at = datetime.now(timezone.utc)
    _audit(db, admin, AdminAction.mcp_key_updated, row)
    await db.commit()
    await db.refresh(row)
    return row


async def revoke_key(db: AsyncSession, key_id: uuid.UUID, admin: User) -> McpAccessKey:
    row = await get_key(db, key_id)
    if row.is_active:
        now = datetime.now(timezone.utc)
        row.is_active = False
        row.revoked_at = now
        row.updated_at = now
        _audit(db, admin, AdminAction.mcp_key_revoked, row)
        await db.commit()
        await db.refresh(row)
    return row


async def rotate_key(
    db: AsyncSession, key_id: uuid.UUID, admin: User
) -> tuple[McpAccessKey, str]:
    row = await get_key(db, key_id)
    if not row.is_active or row.revoked_at is not None:
        raise ConflictError("Revoked MCP access keys cannot be rotated; generate a new key instead")
    raw_key, prefix, digest = _generate_raw_key()
    row.key_prefix = prefix
    row.key_hash = digest
    row.updated_at = datetime.now(timezone.utc)
    _audit(db, admin, AdminAction.mcp_key_rotated, row)
    await db.commit()
    await db.refresh(row)
    return row, raw_key


async def delete_key(db: AsyncSession, key_id: uuid.UUID, admin: User) -> None:
    row = await get_key(db, key_id)
    _audit(db, admin, AdminAction.mcp_key_deleted, row)
    await db.delete(row)
    await db.commit()


async def authenticate_key(db: AsyncSession, raw_key: str) -> McpAccessKey | None:
    """Look up a database-managed MCP key, enforcing active & expiry checks.

    Returns ``None`` if no key matches (so the caller can fall through to JWT
    auth). Raises :class:`UnauthorizedError` if a matching key was revoked or
    expired.
    """
    digest = hash_key(raw_key)
    row = await db.scalar(select(McpAccessKey).where(McpAccessKey.key_hash == digest))
    if row is None:
        return None

    now = datetime.now(timezone.utc)
    if not row.is_active or row.revoked_at is not None:
        raise UnauthorizedError("MCP access key has been revoked")
    if row.expires_at is not None and row.expires_at <= now:
        raise UnauthorizedError("MCP access key has expired")

    row.last_used_at = now
    row.usage_count = (row.usage_count or 0) + 1
    await db.commit()
    return row
