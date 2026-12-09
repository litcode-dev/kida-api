import enum
import re
import uuid
from datetime import datetime

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _normalize_hex_color(value: str, field_name: str) -> str:
    if isinstance(value, str):
        value = value.strip()
    if not isinstance(value, str) or not _HEX_COLOR_RE.match(value):
        raise ValueError(f"{field_name} must be a valid hex color like #0a0a0a")
    return value


def _normalize_http_url(value, field_name: str = "url"):
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        if not value.startswith(("https://", "http://")):
            raise ValueError(f"{field_name} must be an http:// or https:// URL")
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


class BroadcastFontFamily(str, enum.Enum):
    """Overall typography style for the email template."""

    sans = "sans"
    serif = "serif"
    mono = "mono"


class BroadcastAlignment(str, enum.Enum):
    left = "left"
    center = "center"
    right = "right"


class BroadcastTemplateConfig(BaseModel):
    """Full visual customization for the broadcast email shell.

    Every field defaults to the standard Kida theme, so admins can override as
    little or as much as they want.
    """

    # Hidden inbox preview text shown next to the subject in Gmail/Apple Mail.
    preheader: str | None = Field(default=None, max_length=180)

    # Container
    max_width: int = Field(default=520, ge=420, le=720)
    border_radius: int = Field(default=8, ge=0, le=24)
    outer_bg_color: str = Field(default="#e8e3d9")

    # Header & hero
    show_header: bool = True
    brand_name: str = Field(default="KIDA", max_length=40)
    header_badge: str = Field(default="NEWS", max_length=40)
    header_logo_url: str | None = Field(default=None, max_length=1000)
    eyebrow: str | None = Field(default=None, max_length=80)
    # None uses the default Kida strip; "" hides the subtitle strip completely.
    subtitle: str | None = Field(default=None, max_length=160)
    header_bg_color: str = Field(default="#0a0a0a")
    header_text_color: str = Field(default="#ffffff")
    accent_color: str = Field(default="#1FBF62")
    header_align: BroadcastAlignment = BroadcastAlignment.left
    heading_size: int = Field(default=34, ge=20, le=56)

    # Body
    body_bg_color: str = Field(default="#f2ede4")
    body_text_color: str = Field(default="#333333")
    body_align: BroadcastAlignment = BroadcastAlignment.left
    font_size: int = Field(default=15, ge=12, le=22)

    # CTA button
    cta_bg_color: str = Field(default="#0a0a0a")
    cta_text_color: str = Field(default="#ffffff")
    cta_border_radius: int = Field(default=4, ge=0, le=32)
    cta_align: BroadcastAlignment = BroadcastAlignment.left
    cta_full_width: bool = False

    # Footer (unsubscribe link is always kept even if show_footer is False)
    show_footer: bool = True
    footer_bg_color: str = Field(default="#0a0a0a")
    footer_text_color: str = Field(default="#aaaaaa")
    footer_tagline: str | None = Field(default=None, max_length=120)
    footer_note: str | None = Field(default=None, max_length=500)

    @field_validator("header_logo_url", mode="before")
    @classmethod
    def validate_header_logo_url(cls, value):
        return _normalize_http_url(value, "header_logo_url")

    @field_validator(
        "outer_bg_color",
        "header_bg_color",
        "header_text_color",
        "accent_color",
        "body_bg_color",
        "body_text_color",
        "cta_bg_color",
        "cta_text_color",
        "footer_bg_color",
        "footer_text_color",
    )
    @classmethod
    def validate_hex_colors(cls, value: str, info):
        return _normalize_hex_color(value, info.field_name)


class BroadcastImagePlacement(str, enum.Enum):
    """Where an image appears in the email template."""

    hero = "hero"                        # inside the dark header below the heading
    top = "top"                          # top of the body, above the copy
    bottom = "bottom"                    # bottom of the body, above the CTA
    after_paragraph = "after_paragraph"  # inserted after the Nth paragraph (1-based)


class BroadcastImageLayout(str, enum.Enum):
    """How an image is sized within its placement section."""

    full = "full"  # full-width banner
    grid = "grid"  # 2-column side-by-side pair with adjacent grid images


class BroadcastImage(BaseModel):
    url: str = Field(max_length=1000)
    alt: str | None = Field(default=None, max_length=200)
    caption: str | None = Field(default=None, max_length=300)
    link_url: str | None = Field(default=None, max_length=500)
    placement: BroadcastImagePlacement = BroadcastImagePlacement.top
    after_paragraph: int | None = Field(default=None, ge=1, le=50)
    layout: BroadcastImageLayout = BroadcastImageLayout.full
    position: int = Field(default=0, ge=0, le=100)

    @field_validator("url", mode="before")
    @classmethod
    def validate_url(cls, value):
        normalized = _normalize_http_url(value, "url")
        if not normalized:
            raise ValueError("url is required")
        return normalized

    @field_validator("link_url", mode="before")
    @classmethod
    def validate_link_url(cls, value):
        return _normalize_http_url(value, "link_url")

    @model_validator(mode="after")
    def require_paragraph_index_when_needed(self) -> "BroadcastImage":
        if self.placement == BroadcastImagePlacement.after_paragraph and self.after_paragraph is None:
            raise ValueError("after_paragraph is required when placement is 'after_paragraph'")
        return self


class BroadcastRequest(BaseModel):
    subject: str = Field(min_length=1, max_length=200)
    # Short line above the body, e.g. "NEW DROP". Falls back to the subject.
    heading: str | None = Field(default=None, max_length=120)
    # Plain-text body (optional when body_html is provided; auto-derived from body_html if omitted).
    body: str = Field(default="", max_length=5000)
    # Sanitized rich HTML body (bold, italic, underline, font styles, lists, links, inline images).
    body_html: str | None = Field(default=None, max_length=50000)
    # Optional full custom HTML template (bypasses the Kida shell; sanitized before sending).
    custom_html: str | None = Field(default=None, max_length=100000)
    font_family: BroadcastFontFamily = BroadcastFontFamily.sans
    template: BroadcastTemplateConfig | None = None
    # Legacy single-image shortcut; kept for backward compatibility.
    image_url: str | None = Field(default=None, max_length=1000)
    # Ordered list of images with placement (hero, top, bottom, after_paragraph) and layout (full, grid).
    images: list[BroadcastImage] = Field(default_factory=list, max_length=12)
    cta_label: str | None = Field(default=None, max_length=60)
    cta_url: str | None = Field(default=None, max_length=500)
    audience: BroadcastAudience = BroadcastAudience.all

    @field_validator("image_url", mode="before")
    @classmethod
    def validate_image_url(cls, value):
        return _normalize_http_url(value, "image_url")

    @model_validator(mode="after")
    def validate_content_and_cta(self) -> "BroadcastRequest":
        if bool(self.cta_label) != bool(self.cta_url):
            raise ValueError("cta_label and cta_url must be provided together")
        has_plain = bool(self.body.strip())
        has_html = bool((self.body_html or "").strip())
        has_custom = bool((self.custom_html or "").strip())
        if not has_plain and not has_html and not has_custom:
            raise ValueError("Either body, body_html, or custom_html must be provided")
        return self


class BroadcastPreviewRequest(BroadcastRequest):
    """A broadcast sent to one address instead of the audience."""

    to: EmailStr


class BroadcastDraftCreate(BaseModel):
    """Save a work-in-progress broadcast. Fields may be incomplete until send."""

    subject: str = Field(default="", max_length=200)
    heading: str | None = Field(default=None, max_length=120)
    body: str = Field(default="", max_length=5000)
    body_html: str | None = Field(default=None, max_length=50000)
    custom_html: str | None = Field(default=None, max_length=100000)
    font_family: BroadcastFontFamily = BroadcastFontFamily.sans
    template: BroadcastTemplateConfig | None = None
    image_url: str | None = Field(default=None, max_length=1000)
    images: list[BroadcastImage] = Field(default_factory=list, max_length=12)
    cta_label: str | None = Field(default=None, max_length=60)
    cta_url: str | None = Field(default=None, max_length=500)
    audience: BroadcastAudience = BroadcastAudience.all

    @field_validator("image_url", mode="before")
    @classmethod
    def validate_image_url(cls, value):
        return _normalize_http_url(value, "image_url")


class BroadcastDraftUpdate(BaseModel):
    """Partial update to a saved draft. Omitted fields stay as-is; null clears optional fields."""

    subject: str | None = Field(default=None, max_length=200)
    heading: str | None = Field(default=None, max_length=120)
    body: str | None = Field(default=None, max_length=5000)
    body_html: str | None = Field(default=None, max_length=50000)
    custom_html: str | None = Field(default=None, max_length=100000)
    font_family: BroadcastFontFamily | None = None
    template: BroadcastTemplateConfig | None = None
    image_url: str | None = Field(default=None, max_length=1000)
    images: list[BroadcastImage] | None = Field(default=None, max_length=12)
    cta_label: str | None = Field(default=None, max_length=60)
    cta_url: str | None = Field(default=None, max_length=500)
    audience: BroadcastAudience | None = None

    @field_validator("image_url", mode="before")
    @classmethod
    def validate_image_url(cls, value):
        return _normalize_http_url(value, "image_url")


class BroadcastDraftPreviewRequest(BaseModel):
    """Send a preview of a saved draft to one address."""

    to: EmailStr


class BroadcastResponse(BaseModel):
    id: uuid.UUID
    status: BroadcastStatus
    subject: str
    heading: str | None = None
    body: str
    body_html: str | None = None
    custom_html: str | None = None
    font_family: BroadcastFontFamily = BroadcastFontFamily.sans
    template: BroadcastTemplateConfig | None = None
    image_url: str | None = None
    images: list[BroadcastImage] = Field(default_factory=list)
    cta_label: str | None = None
    cta_url: str | None = None
    audience: BroadcastAudience
    recipients_count: int | None = None
    created_by: uuid.UUID | None = None
    sent_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}

    @field_validator("template", mode="before")
    @classmethod
    def empty_template_dict_as_none(cls, value):
        if isinstance(value, dict) and not value:
            return None
        return value
