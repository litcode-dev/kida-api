import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from app.models.purchase import PaymentProvider

AppOS = Literal["macos", "windows", "linux", "android", "ios"]

# Mobile builds are always handed out free, even for a paid app: payment only
# applies to the desktop platforms.
FREE_PLATFORMS = frozenset({"android", "ios"})
AppCurrency = Literal["NGN", "USD"]

# Where an installer may live. Anything else is refused at the admin endpoint
# so a bad value is caught when it is entered, not when a buyer redeems.
FILE_URL_SCHEMES = ("r2://", "s3://", "https://")


class AppDownloadRequestBody(BaseModel):
    email: EmailStr
    os: AppOS
    app_name: str | None = Field(
        default=None,
        max_length=120,
        description=(
            "Name of an app published at /admin/apps. Omit to get the default "
            "Kida installer."
        ),
    )
    provider: PaymentProvider | None = Field(
        default=None,
        description=(
            "Payment gateway for a paid app. Defaults to the first configured "
            "gateway suited to the app's currency."
        ),
    )

    @field_validator("app_name")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None


def _validate_file_url(value: str) -> str:
    value = value.strip()
    if not value.startswith(FILE_URL_SCHEMES):
        raise ValueError("file URLs must start with r2://, s3:// or https://")
    if value.startswith(("r2://", "s3://")):
        bucket, _, key = value[5:].partition("/")
        if not bucket or not key:
            raise ValueError("file URLs must look like r2://<bucket>/<key> or s3://<bucket>/<key>")
    return value


def _validate_platforms(value: dict[str, str]) -> dict[str, str]:
    if not value:
        raise ValueError("at least one platform installer is required")
    return {os: _validate_file_url(url) for os, url in value.items()}


def _clean_description(value: str | None) -> str | None:
    if value is None:
        return None
    return value.strip() or None


def _clean_cover_image_url(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    return _validate_file_url(value)


def _validate_images(value: list[str] | None) -> list[str]:
    if not value:
        return []
    cleaned: list[str] = []
    for raw in value:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("image URLs must not be blank")
        if len(raw.strip()) > 1024:
            raise ValueError("each image URL must be at most 1024 characters")
        cleaned.append(_validate_file_url(raw))
    return cleaned


_IMAGES_DESCRIPTION = (
    "Ordered gallery/screenshot images (up to 12) for the app detail page. "
    "Each item accepts `r2://<bucket>/<key>`, `s3://<bucket>/<key>` (served via "
    "presigned URL), or a plain `https://` URL."
)

_FEATURES_DESCRIPTION = (
    "Ordered list of dynamic app features (up to 20) shown on the app detail page. "
    "Each item is `{title, description?, icon?}` — plain strings are also accepted "
    "and stored as `{title, description: null, icon: null}`."
)


class AppFeature(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    icon: str | None = Field(default=None, max_length=60)

    @model_validator(mode="before")
    @classmethod
    def _accept_plain_string(cls, value):
        if isinstance(value, str):
            return {"title": value}
        return value

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("feature title must not be blank")
        return value

    @field_validator("description", "icon", mode="before")
    @classmethod
    def _strip_optional(cls, value):
        if isinstance(value, str):
            return value.strip() or None
        return value


_COVER_IMAGE_DESCRIPTION = (
    "Optional cover image: `r2://<bucket>/<key>` or `s3://<bucket>/<key>` for a "
    "private object (shown through a presigned URL), or a plain `https://` URL. "
    "`null` means no cover image."
)


def _check_pricing(is_paid: bool, price: Decimal | None, currency: str | None) -> None:
    if is_paid and (price is None or currency is None):
        raise ValueError("price and currency are required for a paid app")


_PLATFORMS_DESCRIPTION = (
    "Installer location per OS, e.g. "
    '`{"macos": "r2://installers/toniq.dmg", "windows": "r2://installers/toniq.exe", '
    '"linux": "https://cdn.example.com/toniq.AppImage", "android": "r2://installers/toniq.apk", '
    '"ios": "https://apps.apple.com/app/id000000000"}`. Android and iOS are always free, '
    "even when the app is paid. "
    "r2://<bucket>/<key> and s3://<bucket>/<key> are private objects served through a "
    "short-lived presigned URL; https:// URLs are redirected to as-is."
)


class DesktopAppCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=5000)
    cover_image_url: str | None = Field(
        default=None, max_length=1024, description=_COVER_IMAGE_DESCRIPTION
    )
    images: list[str] = Field(
        default_factory=list, max_length=12, description=_IMAGES_DESCRIPTION
    )
    features: list[AppFeature] = Field(
        default_factory=list, max_length=20, description=_FEATURES_DESCRIPTION
    )
    platforms: dict[AppOS, str] = Field(description=_PLATFORMS_DESCRIPTION)
    is_paid: bool = False
    price: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    currency: AppCurrency | None = None
    is_active: bool = True

    _platforms = field_validator("platforms")(_validate_platforms)
    _description = field_validator("description")(_clean_description)
    _cover_image_url = field_validator("cover_image_url")(_clean_cover_image_url)
    _images = field_validator("images")(_validate_images)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("name must not be blank")
        return value

    @model_validator(mode="after")
    def _pricing(self) -> "DesktopAppCreate":
        _check_pricing(self.is_paid, self.price, self.currency)
        if not self.is_paid:
            self.price = None
            self.currency = None
        return self


class DesktopAppUpdate(BaseModel):
    """Partial update; the merged result is re-checked by the service.

    ``platforms`` is merged into the existing map: a URL adds or replaces that
    OS's installer, and ``null`` removes it. ``cover_image_url`` set to
    ``null`` removes the cover image.
    """

    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=5000)
    cover_image_url: str | None = Field(
        default=None, max_length=1024, description=_COVER_IMAGE_DESCRIPTION
    )
    images: list[str] | None = Field(
        default=None, max_length=12, description=_IMAGES_DESCRIPTION
    )
    features: list[AppFeature] | None = Field(
        default=None, max_length=20, description=_FEATURES_DESCRIPTION
    )
    platforms: dict[AppOS, str | None] | None = None
    is_paid: bool | None = None
    price: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    currency: AppCurrency | None = None
    is_active: bool | None = None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("name must not be blank")
        return value


class DesktopAppPublic(BaseModel):
    """What anyone may see about a published app.

    Desktop installer locations are never exposed. Android and iOS are free,
    so their links are listed directly under ``links`` when the app has them.
    """

    id: uuid.UUID
    name: str
    description: str | None = None
    #: A viewable URL for the cover image, or ``None`` when the app has none.
    cover_image_url: str | None = None
    #: Viewable URLs for the app's gallery/screenshot images, in display order.
    images: list[str] = Field(default_factory=list)
    #: Dynamic features highlighted on the app detail page, in display order.
    features: list[AppFeature] = Field(default_factory=list)
    available_os: list[str]
    #: The platforms that need payment: the desktop ones, when the app is paid.
    paid_os: list[str]
    #: Direct download links for the free mobile builds, keyed by OS.
    links: dict[str, str] = Field(default_factory=dict)
    is_paid: bool
    price: Decimal | None = None
    currency: str | None = None

    @classmethod
    def from_app(
        cls,
        app,
        links: dict[str, str] | None = None,
        cover_image_url: str | None = None,
        images: list[str] | None = None,
    ) -> "DesktopAppPublic":
        return cls(
            links=links or {},
            cover_image_url=cover_image_url,
            images=images or [],
            features=[AppFeature.model_validate(f) for f in (app.features or [])],
            id=app.id, name=app.name, description=app.description,
            available_os=sorted(app.platforms or {}),
            paid_os=sorted(
                os for os in (app.platforms or {}) if app.is_paid and os not in FREE_PLATFORMS
            ),
            is_paid=app.is_paid, price=app.price, currency=app.currency,
        )


class DesktopAppOrder(BaseModel):
    app_ids: list[uuid.UUID] = Field(
        min_length=1,
        description=(
            "App ids in the order they should be shown. Apps left out keep their "
            "relative order after the ones listed."
        ),
    )

    @field_validator("app_ids")
    @classmethod
    def _no_duplicates(cls, value: list[uuid.UUID]) -> list[uuid.UUID]:
        if len(set(value)) != len(value):
            raise ValueError("app_ids must not repeat an id")
        return value


class DesktopAppAdmin(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None = None
    cover_image_url: str | None = None
    images: list[str] = Field(default_factory=list)
    features: list[AppFeature] = Field(default_factory=list)
    platforms: dict[str, str]
    is_paid: bool
    price: Decimal | None = None
    currency: str | None = None
    is_active: bool
    position: int
    #: Times an installer of this app was served through a download link.
    download_count: int = 0
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
