import enum
import uuid
from datetime import datetime

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator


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


class BroadcastAudience(str, enum.Enum):
    """Who a broadcast goes to.

    ``users`` and ``all`` never include an address that explicitly unsubscribed
    from the newsletter — see broadcast_service.resolve_recipients.
    """

    users = "users"              # registered accounts
    subscribers = "subscribers"  # active newsletter subscribers
    all = "all"                  # both, deduplicated


class BroadcastStatus(str, enum.Enum):
    draft = "draft"
    sent = "sent"


class BroadcastRequest(BaseModel):
    subject: str = Field(min_length=1, max_length=200)
    # Short line above the body, e.g. "NEW DROP". Falls back to the subject.
    heading: str | None = Field(default=None, max_length=120)
    body: str = Field(min_length=1, max_length=5000)
    image_url: str | None = Field(default=None, max_length=1000)
    cta_label: str | None = Field(default=None, max_length=60)
    cta_url: str | None = Field(default=None, max_length=500)
    audience: BroadcastAudience = BroadcastAudience.all

    @field_validator("image_url", mode="before")
    @classmethod
    def validate_image_url(cls, value):
        return _normalize_image_url(value)

    @model_validator(mode="after")
    def cta_needs_both_parts(self) -> "BroadcastRequest":
        if bool(self.cta_label) != bool(self.cta_url):
            raise ValueError("cta_label and cta_url must be provided together")
        return self


class BroadcastPreviewRequest(BroadcastRequest):
    """A broadcast sent to one address instead of the audience."""

    to: EmailStr


class BroadcastDraftCreate(BaseModel):
    """Save a work-in-progress broadcast. Fields may be incomplete until send."""

    subject: str = Field(default="", max_length=200)
    heading: str | None = Field(default=None, max_length=120)
    body: str = Field(default="", max_length=5000)
    image_url: str | None = Field(default=None, max_length=1000)
    cta_label: str | None = Field(default=None, max_length=60)
    cta_url: str | None = Field(default=None, max_length=500)
    audience: BroadcastAudience = BroadcastAudience.all

    @field_validator("image_url", mode="before")
    @classmethod
    def validate_image_url(cls, value):
        return _normalize_image_url(value)


class BroadcastDraftUpdate(BaseModel):
    """Partial update to a saved draft. Omitted fields stay as-is; null clears optional fields."""

    subject: str | None = Field(default=None, max_length=200)
    heading: str | None = Field(default=None, max_length=120)
    body: str | None = Field(default=None, max_length=5000)
    image_url: str | None = Field(default=None, max_length=1000)
    cta_label: str | None = Field(default=None, max_length=60)
    cta_url: str | None = Field(default=None, max_length=500)
    audience: BroadcastAudience | None = None

    @field_validator("image_url", mode="before")
    @classmethod
    def validate_image_url(cls, value):
        return _normalize_image_url(value)


class BroadcastDraftPreviewRequest(BaseModel):
    """Send a preview of a saved draft to one address."""

    to: EmailStr


class BroadcastResponse(BaseModel):
    id: uuid.UUID
    status: BroadcastStatus
    subject: str
    heading: str | None = None
    body: str
    image_url: str | None = None
    cta_label: str | None = None
    cta_url: str | None = None
    audience: BroadcastAudience
    recipients_count: int | None = None
    created_by: uuid.UUID | None = None
    sent_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
