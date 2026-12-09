"""Recipient resolution for admin broadcast emails.

Kept separate from the sending task so the audience rules can be tested — and
read — without a mail backend.

Unsubscribes are honoured for every audience. A registered user who unsubscribed
from the newsletter is excluded even from the ``users`` audience: they asked not
to receive marketing, and having an account is not consent to it. Transactional
mail (verification, receipts, deletion notices) does not come through here and is
unaffected.
"""
import uuid
from datetime import datetime, timezone

from fastapi import UploadFile
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.exceptions import AppError, ConflictError, NotFoundError
from app.models.email_broadcast import EmailBroadcast, EmailBroadcastStatus
from app.models.newsletter import NewsletterSubscriber
from app.models.user import User
from app.schemas.broadcast import (
    BroadcastAudience,
    BroadcastDraftCreate,
    BroadcastDraftUpdate,
    BroadcastRequest,
    BroadcastStatus,
)
from app.services import s3_service

MAX_BROADCAST_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_BROADCAST_IMAGES_PER_REQUEST = 10


def _detect_image_format(data: bytes) -> tuple[str, str] | None:
    """Sniff (content_type, ext) from magic bytes.

    SVG is deliberately excluded: email clients block it and it can carry
    embedded scripts.
    """
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


async def upload_broadcast_image(file: UploadFile) -> dict:
    """Validate and upload a broadcast banner image, returning its public URL."""
    base = (get_settings().s3_cloudfront_url or "").rstrip("/")
    if not base:
        raise AppError(
            "Broadcast image uploads require S3_CLOUDFRONT_URL to be configured",
            status_code=503,
        )

    data = await file.read(MAX_BROADCAST_IMAGE_BYTES + 1)
    if not data:
        raise AppError("Image file is empty", status_code=422)
    if len(data) > MAX_BROADCAST_IMAGE_BYTES:
        raise AppError("Image exceeds 5 MB limit", status_code=413)

    detected = _detect_image_format(data)
    if detected is None:
        raise AppError(
            "Unsupported image format — upload a JPEG, PNG, GIF, or WebP image",
            status_code=422,
        )

    content_type, ext = detected
    key = s3_service.s3_key_for_broadcast_image(
        str(uuid.uuid4()), ext, s3_service.content_digest(data)
    )
    await s3_service.upload_bytes(key, data, content_type)
    return {
        "image_url": f"{base}/{key}",
        "s3_key": key,
        "content_type": content_type,
        "size": len(data),
    }


async def upload_broadcast_images(files: list[UploadFile]) -> list[dict]:
    """Validate and upload multiple broadcast images (up to 10 per request)."""
    if not files:
        raise AppError("At least one image file is required", status_code=422)
    if len(files) > MAX_BROADCAST_IMAGES_PER_REQUEST:
        raise AppError(
            f"At most {MAX_BROADCAST_IMAGES_PER_REQUEST} images can be uploaded at once",
            status_code=422,
        )

    base = (get_settings().s3_cloudfront_url or "").rstrip("/")
    if not base:
        raise AppError(
            "Broadcast image uploads require S3_CLOUDFRONT_URL to be configured",
            status_code=503,
        )

    prepared: list[tuple[bytes, str, str]] = []
    for file in files:
        data = await file.read(MAX_BROADCAST_IMAGE_BYTES + 1)
        if not data:
            raise AppError("One of the image files is empty", status_code=422)
        if len(data) > MAX_BROADCAST_IMAGE_BYTES:
            raise AppError("Image exceeds 5 MB limit", status_code=413)
        detected = _detect_image_format(data)
        if detected is None:
            raise AppError(
                "Unsupported image format — upload JPEG, PNG, GIF, or WebP images",
                status_code=422,
            )
        prepared.append((data, detected[0], detected[1]))

    results: list[dict] = []
    for data, content_type, ext in prepared:
        key = s3_service.s3_key_for_broadcast_image(
            str(uuid.uuid4()), ext, s3_service.content_digest(data)
        )
        await s3_service.upload_bytes(key, data, content_type)
        results.append({
            "image_url": f"{base}/{key}",
            "s3_key": key,
            "content_type": content_type,
            "size": len(data),
        })
    return results


async def _unsubscribed_emails(db: AsyncSession) -> set[str]:
    rows = await db.scalars(
        select(NewsletterSubscriber.email).where(NewsletterSubscriber.is_active.is_(False))
    )
    return {e.lower() for e in rows}


async def resolve_recipients(db: AsyncSession, audience: BroadcastAudience) -> list[str]:
    """The deduplicated address list a broadcast should go to, sorted for stable output."""
    emails: set[str] = set()

    if audience in (BroadcastAudience.users, BroadcastAudience.all):
        emails |= {e.lower() for e in await db.scalars(select(User.email))}

    if audience in (BroadcastAudience.subscribers, BroadcastAudience.all):
        emails |= {
            e.lower()
            for e in await db.scalars(
                select(NewsletterSubscriber.email).where(
                    NewsletterSubscriber.is_active.is_(True)
                )
            )
        }

    return sorted(emails - await _unsubscribed_emails(db))


async def count_recipients(db: AsyncSession, audience: BroadcastAudience) -> int:
    return len(await resolve_recipients(db, audience))


async def create_draft(
    db: AsyncSession, data: BroadcastDraftCreate, admin_id: uuid.UUID | None
) -> EmailBroadcast:
    row = EmailBroadcast(
        status=EmailBroadcastStatus.draft,
        subject=data.subject,
        heading=data.heading,
        body=data.body,
        body_html=data.body_html,
        custom_html=data.custom_html,
        font_family=data.font_family.value,
        template=data.template.model_dump(mode="json") if data.template else {},
        image_url=data.image_url,
        images=[img.model_dump(mode="json") for img in data.images],
        cta_label=data.cta_label,
        cta_url=data.cta_url,
        audience=data.audience.value,
        created_by=admin_id,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def list_broadcasts(
    db: AsyncSession,
    status: BroadcastStatus | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[EmailBroadcast], int]:
    query = select(EmailBroadcast)
    count_query = select(func.count()).select_from(EmailBroadcast)
    if status is not None:
        query = query.where(EmailBroadcast.status == status.value)
        count_query = count_query.where(EmailBroadcast.status == status.value)

    total = int(await db.scalar(count_query) or 0)
    rows = (
        await db.scalars(
            query.order_by(EmailBroadcast.updated_at.desc(), EmailBroadcast.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return list(rows), total


async def get_broadcast(
    db: AsyncSession, broadcast_id: uuid.UUID, *, for_update: bool = False
) -> EmailBroadcast:
    stmt = select(EmailBroadcast).where(EmailBroadcast.id == broadcast_id)
    if for_update:
        stmt = stmt.with_for_update()
    row = await db.scalar(stmt)
    if row is None:
        raise NotFoundError("Broadcast not found")
    return row


async def update_draft(
    db: AsyncSession, broadcast_id: uuid.UUID, data: BroadcastDraftUpdate
) -> EmailBroadcast:
    row = await get_broadcast(db, broadcast_id)
    if row.status != EmailBroadcastStatus.draft:
        raise ConflictError("Sent broadcasts cannot be edited")

    fields = data.model_fields_set
    if "subject" in fields:
        row.subject = data.subject or ""
    if "body" in fields:
        row.body = data.body or ""
    if "body_html" in fields:
        row.body_html = data.body_html
    if "custom_html" in fields:
        row.custom_html = data.custom_html
    if "font_family" in fields and data.font_family is not None:
        row.font_family = data.font_family.value
    if "template" in fields:
        row.template = data.template.model_dump(mode="json") if data.template else {}
    if "heading" in fields:
        row.heading = data.heading
    if "image_url" in fields:
        row.image_url = data.image_url
    if "images" in fields:
        row.images = [img.model_dump(mode="json") for img in (data.images or [])]
    if "cta_label" in fields:
        row.cta_label = data.cta_label
    if "cta_url" in fields:
        row.cta_url = data.cta_url
    if "audience" in fields and data.audience is not None:
        row.audience = data.audience.value

    row.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(row)
    return row


async def delete_draft(db: AsyncSession, broadcast_id: uuid.UUID) -> None:
    row = await get_broadcast(db, broadcast_id)
    if row.status != EmailBroadcastStatus.draft:
        raise ConflictError("Sent broadcasts cannot be deleted")
    await db.delete(row)
    await db.commit()


def validate_for_send(row: EmailBroadcast) -> BroadcastRequest:
    """Validate a saved draft against the full send rules before previewing or sending."""
    try:
        return BroadcastRequest(
            subject=row.subject,
            heading=row.heading,
            body=row.body,
            body_html=row.body_html,
            custom_html=row.custom_html,
            font_family=row.font_family or "sans",
            template=row.template or None,
            image_url=row.image_url,
            images=row.images or [],
            cta_label=row.cta_label,
            cta_url=row.cta_url,
            audience=BroadcastAudience(row.audience),
        )
    except (ValidationError, ValueError) as exc:
        if isinstance(exc, ValidationError):
            detail = "; ".join(
                f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" if e.get("loc") else e["msg"]
                for e in exc.errors()
            )
        else:
            detail = str(exc)
        raise AppError(f"Draft is not ready to send: {detail}", status_code=422)


async def send_draft(
    db: AsyncSession, broadcast_id: uuid.UUID
) -> tuple[EmailBroadcast, BroadcastRequest, int]:
    """Lock, validate, and mark a draft as sent. Caller queues the Celery task."""
    row = await get_broadcast(db, broadcast_id, for_update=True)
    if row.status != EmailBroadcastStatus.draft:
        raise ConflictError("Broadcast has already been sent")

    payload = validate_for_send(row)
    total = await count_recipients(db, payload.audience)
    if total == 0:
        raise AppError("No recipients for this audience", status_code=422)

    now = datetime.now(timezone.utc)
    row.status = EmailBroadcastStatus.sent
    row.sent_at = now
    row.updated_at = now
    row.recipients_count = total
    await db.commit()
    await db.refresh(row)
    return row, payload, total


async def record_sent_broadcast(
    db: AsyncSession,
    payload: BroadcastRequest,
    recipients_count: int,
    admin_id: uuid.UUID,
) -> EmailBroadcast:
    """Persist a broadcast sent directly (without saving a draft first) so it appears in history."""
    now = datetime.now(timezone.utc)
    row = EmailBroadcast(
        status=EmailBroadcastStatus.sent,
        subject=payload.subject,
        heading=payload.heading,
        body=payload.body,
        body_html=payload.body_html,
        custom_html=payload.custom_html,
        font_family=payload.font_family.value,
        template=payload.template.model_dump(mode="json") if payload.template else {},
        image_url=payload.image_url,
        images=[img.model_dump(mode="json") for img in payload.images],
        cta_label=payload.cta_label,
        cta_url=payload.cta_url,
        audience=payload.audience.value,
        recipients_count=recipients_count,
        created_by=admin_id,
        sent_at=now,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row
