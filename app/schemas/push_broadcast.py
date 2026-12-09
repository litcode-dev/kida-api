import enum
import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator


def _normalize_image_url(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        if not value.startswith(("https://", "http://")):
            raise ValueError("image_url must be an http:// or https:// URL")
    return value


class PushBroadcastStatusEnum(str, enum.Enum):
    draft = "draft"
    sent = "sent"


class PushTargetTypeEnum(str, enum.Enum):
    broadcast = "broadcast"
    segment = "segment"
    user = "user"
    users = "users"


class PushDraftCreate(BaseModel):
    """Save a push notification as a draft. Fields may be incomplete until sent."""

    target_type: PushTargetTypeEnum = PushTargetTypeEnum.broadcast
    title: str = Field(default="", max_length=200)
    message: str = Field(default="", max_length=2000)
    image_url: str | None = Field(default=None, max_length=1000)
    data: dict[str, Any] | None = None
    segment: str | None = Field(default=None, max_length=120)
    user_ids: list[str] = Field(default_factory=list, max_length=1000)

    @field_validator("image_url", mode="before")
    @classmethod
    def validate_image_url(cls, value):
        return _normalize_image_url(value)


class PushDraftUpdate(BaseModel):
    """Partial update to a saved push draft. Omitted fields stay as-is; null clears optional fields."""

    target_type: PushTargetTypeEnum | None = None
    title: str | None = Field(default=None, max_length=200)
    message: str | None = Field(default=None, max_length=2000)
    image_url: str | None = Field(default=None, max_length=1000)
    data: dict[str, Any] | None = None
    segment: str | None = Field(default=None, max_length=120)
    user_ids: list[str] | None = Field(default=None, max_length=1000)

    @field_validator("image_url", mode="before")
    @classmethod
    def validate_image_url(cls, value):
        return _normalize_image_url(value)


class PushBroadcastResponse(BaseModel):
    id: uuid.UUID
    status: PushBroadcastStatusEnum
    target_type: PushTargetTypeEnum
    title: str
    message: str
    image_url: str | None = None
    data: dict[str, Any] | None = None
    segment: str | None = None
    user_ids: list[str] = Field(default_factory=list)
    recipients_count: int | None = None
    onesignal_response: dict[str, Any] | list[Any] | None = None
    created_by: uuid.UUID | None = None
    sent_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
