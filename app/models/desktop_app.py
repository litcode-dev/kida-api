import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import Boolean, DateTime, Index, Integer, Numeric, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class DesktopApp(Base):
    """An app an admin has published for download, with one installer per OS.

    ``platforms`` maps an OS (``macos``, ``windows``, ``linux``) to where its
    installer lives: ``r2://<bucket>/<key>`` and ``s3://<bucket>/<key>`` are
    private objects handed out through a short-lived presigned URL, while an
    ``https://`` URL is redirected to as-is. The price covers whichever
    platform the buyer asks for.
    """

    __tablename__ = "desktop_apps"
    __table_args__ = (
        Index("uq_desktop_apps_name", text("lower(name)"), unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Optional cover image, in the same forms as an installer location
    #: (``r2://``, ``s3://`` or ``https://``); ``None`` when the app has none.
    cover_image_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    #: Ordered gallery/screenshot images for the app detail page (same URL forms).
    images: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    #: Ordered list of dynamic app features ({title, description, icon}) shown on the detail page.
    features: Mapped[list[dict]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    platforms: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    is_paid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    #: Display order, lowest first; set by PUT /admin/apps/order.
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    #: Times an installer of this app was served through a download link.
    download_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
