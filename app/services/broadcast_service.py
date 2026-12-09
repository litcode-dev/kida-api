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

from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.exceptions import AppError
from app.models.newsletter import NewsletterSubscriber
from app.models.user import User
from app.schemas.broadcast import BroadcastAudience
from app.services import s3_service

MAX_BROADCAST_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB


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
