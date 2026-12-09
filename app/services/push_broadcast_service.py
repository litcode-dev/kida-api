"""CRUD, validation, sending, and sent-history recording for admin push notifications."""
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import AppError, ConflictError, NotFoundError
from app.models.push_broadcast import PushBroadcast, PushBroadcastStatus, PushTargetType
from app.models.user import User
from app.schemas.push_broadcast import (
    PushBroadcastStatusEnum,
    PushDraftCreate,
    PushDraftUpdate,
)
from app.services import onesignal_service


def _extract_recipients_count(body: Any) -> int | None:
    if isinstance(body, dict) and isinstance(body.get("recipients"), int):
        return body["recipients"]
    return None


async def create_draft(
    db: AsyncSession, data: PushDraftCreate, admin_id: uuid.UUID | None
) -> PushBroadcast:
    row = PushBroadcast(
        status=PushBroadcastStatus.draft,
        target_type=data.target_type.value,
        title=data.title,
        message=data.message,
        image_url=data.image_url,
        data=data.data,
        segment=data.segment,
        user_ids=list(data.user_ids),
        created_by=admin_id,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def list_broadcasts(
    db: AsyncSession,
    *,
    status: PushBroadcastStatusEnum | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[PushBroadcast], int]:
    query = select(PushBroadcast)
    count_query = select(func.count()).select_from(PushBroadcast)
    if status is not None:
        query = query.where(PushBroadcast.status == status.value)
        count_query = count_query.where(PushBroadcast.status == status.value)

    total = int(await db.scalar(count_query) or 0)
    rows = (
        await db.scalars(
            query.order_by(PushBroadcast.updated_at.desc(), PushBroadcast.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return list(rows), total


async def get_broadcast(
    db: AsyncSession, broadcast_id: uuid.UUID, *, for_update: bool = False
) -> PushBroadcast:
    stmt = select(PushBroadcast).where(PushBroadcast.id == broadcast_id)
    if for_update:
        stmt = stmt.with_for_update()
    row = await db.scalar(stmt)
    if row is None:
        raise NotFoundError("Push broadcast not found")
    return row


async def update_draft(
    db: AsyncSession, broadcast_id: uuid.UUID, data: PushDraftUpdate
) -> PushBroadcast:
    row = await get_broadcast(db, broadcast_id)
    if row.status != PushBroadcastStatus.draft:
        raise ConflictError("Sent push notifications cannot be edited")

    fields = data.model_fields_set
    if "target_type" in fields and data.target_type is not None:
        row.target_type = data.target_type.value
    if "title" in fields:
        row.title = data.title or ""
    if "message" in fields:
        row.message = data.message or ""
    if "image_url" in fields:
        row.image_url = data.image_url
    if "data" in fields:
        row.data = data.data
    if "segment" in fields:
        row.segment = data.segment
    if "user_ids" in fields:
        row.user_ids = list(data.user_ids or [])

    row.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(row)
    return row


async def delete_draft(db: AsyncSession, broadcast_id: uuid.UUID) -> None:
    row = await get_broadcast(db, broadcast_id)
    if row.status != PushBroadcastStatus.draft:
        raise ConflictError("Sent push notifications cannot be deleted")
    await db.delete(row)
    await db.commit()


def _validate_draft_for_send(row: PushBroadcast) -> list[uuid.UUID]:
    if not (row.title or "").strip():
        raise AppError("Draft is not ready to send: title is required", status_code=422)
    if not (row.message or "").strip():
        raise AppError("Draft is not ready to send: message is required", status_code=422)

    if row.target_type == PushTargetType.segment:
        if not (row.segment or "").strip():
            raise AppError("Draft is not ready to send: segment is required", status_code=422)
        return []

    if row.target_type in (PushTargetType.user, PushTargetType.users):
        parsed: list[uuid.UUID] = []
        for raw_id in row.user_ids or []:
            try:
                parsed.append(uuid.UUID(str(raw_id)))
            except ValueError:
                raise AppError(f"Draft contains invalid user_id: {raw_id}", status_code=422)
        if not parsed:
            raise AppError(
                "Draft is not ready to send: at least one user_id is required",
                status_code=422,
            )
        if row.target_type == PushTargetType.user and len(parsed) != 1:
            raise AppError(
                "Draft with target_type 'user' must specify exactly one user_id",
                status_code=422,
            )
        return parsed

    return []


async def send_draft(
    db: AsyncSession, broadcast_id: uuid.UUID
) -> tuple[PushBroadcast, list[str]]:
    """Lock, validate, dispatch via OneSignal, and mark a push draft as sent."""
    row = await get_broadcast(db, broadcast_id, for_update=True)
    if row.status != PushBroadcastStatus.draft:
        raise ConflictError("Push notification has already been sent")

    parsed_user_ids = _validate_draft_for_send(row)
    unreachable: list[str] = []
    recipients_count: int | None = None
    onesignal_resp: dict | list | None = None

    if row.target_type == PushTargetType.broadcast:
        result = await onesignal_service.send_to_all(
            title=row.title,
            message=row.message,
            data=row.data,
            image_url=row.image_url,
        )
        onesignal_resp = result["body"]
        recipients_count = _extract_recipients_count(result["body"])

    elif row.target_type == PushTargetType.segment:
        result = await onesignal_service.send_to_segment(
            segment=row.segment.strip(),
            title=row.title,
            message=row.message,
            data=row.data,
            image_url=row.image_url,
        )
        onesignal_resp = result["body"]
        recipients_count = _extract_recipients_count(result["body"])

    elif row.target_type == PushTargetType.user:
        user = await db.get(User, parsed_user_ids[0])
        if not user:
            raise NotFoundError("User not found")
        result = await onesignal_service.send_to_user(
            str(user.id),
            title=row.title,
            message=row.message,
            data=row.data,
            image_url=row.image_url,
            subscription_id=user.onesignal_player_id,
        )
        if result["unreachable"]:
            raise NotFoundError("User has no device subscribed to push")
        onesignal_resp = [r["body"] for r in result["responses"]]
        recipients_count = 1

    elif row.target_type == PushTargetType.users:
        users = (
            await db.execute(
                select(User.id, User.onesignal_player_id).where(User.id.in_(parsed_user_ids))
            )
        ).all()
        if not users:
            raise NotFoundError("None of the specified users exist")
        result = await onesignal_service.send_to_external_ids(
            [str(uid) for uid, _ in users],
            title=row.title,
            message=row.message,
            data=row.data,
            image_url=row.image_url,
            fallback_subscription_ids={str(uid): sub for uid, sub in users if sub},
        )
        unreachable = list(result["unreachable"])
        recipients_count = len(users) - len(unreachable)
        if not recipients_count:
            raise NotFoundError("None of the specified users have a device subscribed to push")
        onesignal_resp = [r["body"] for r in result["responses"]]

    now = datetime.now(timezone.utc)
    row.status = PushBroadcastStatus.sent
    row.sent_at = now
    row.updated_at = now
    row.recipients_count = recipients_count
    row.onesignal_response = onesignal_resp
    await db.commit()
    await db.refresh(row)
    return row, unreachable


async def record_sent_push(
    db: AsyncSession,
    *,
    target_type: str,
    title: str,
    message: str,
    admin_id: uuid.UUID,
    data: dict | None = None,
    image_url: str | None = None,
    segment: str | None = None,
    user_ids: list[str] | None = None,
    recipients_count: int | None = None,
    onesignal_response: dict | list | None = None,
) -> PushBroadcast:
    """Persist a direct push send so it appears in sent history alongside sent drafts."""
    now = datetime.now(timezone.utc)
    row = PushBroadcast(
        status=PushBroadcastStatus.sent,
        target_type=target_type,
        title=title,
        message=message,
        image_url=image_url,
        data=data,
        segment=segment,
        user_ids=list(user_ids or []),
        recipients_count=(
            recipients_count
            if recipients_count is not None
            else _extract_recipients_count(onesignal_response)
        ),
        onesignal_response=onesignal_response,
        created_by=admin_id,
        sent_at=now,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row
