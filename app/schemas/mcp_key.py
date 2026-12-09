import uuid
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class McpKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    expires_in_days: int | None = Field(
        default=None,
        ge=1,
        le=3650,
        description="Optional lifetime in days (omit or null for a non-expiring key).",
    )

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("description", mode="before")
    @classmethod
    def strip_description(cls, value):
        if isinstance(value, str):
            return value.strip() or None
        return value


class McpKeyUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    expires_at: datetime | None = None

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, value):
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("description", mode="before")
    @classmethod
    def strip_description(cls, value):
        if isinstance(value, str):
            return value.strip() or None
        return value


class McpKeyResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None = None
    key_prefix: str
    is_active: bool
    status: Literal["active", "revoked", "expired"]
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    usage_count: int
    revoked_at: datetime | None = None
    created_by: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_row(cls, row, *, now: datetime | None = None) -> "McpKeyResponse":
        now = now or datetime.now(timezone.utc)
        if not row.is_active or row.revoked_at is not None:
            status: Literal["active", "revoked", "expired"] = "revoked"
        elif row.expires_at is not None and row.expires_at <= now:
            status = "expired"
        else:
            status = "active"
        return cls(
            id=row.id,
            name=row.name,
            description=row.description,
            key_prefix=row.key_prefix,
            is_active=row.is_active,
            status=status,
            expires_at=row.expires_at,
            last_used_at=row.last_used_at,
            usage_count=row.usage_count,
            revoked_at=row.revoked_at,
            created_by=row.created_by,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


class McpKeySecretResponse(McpKeyResponse):
    """Returned once on key creation or rotation — contains the raw secret key."""

    key: str
    mcp_url: str
    mcp_config: dict
