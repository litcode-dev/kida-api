import uuid as _uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.database import get_db
from app.middleware.auth_middleware import get_current_user, require_admin
from app.models.push_broadcast import PushTargetType
from app.models.user import User
from app.schemas.common import success
from app.schemas.push_broadcast import (
    PushBroadcastResponse,
    PushBroadcastStatusEnum,
    PushDraftCreate,
    PushDraftUpdate,
)
from app.services import onesignal_service, push_broadcast_service

router = APIRouter(prefix="/push", tags=["push-notifications"])


# ── Schemas ───────────────────────────────────────────────────────────────────

class RegisterDeviceRequest(BaseModel):
    player_id: str = Field(
        ...,
        description=(
            "OneSignal push subscription ID (the v5 SDK's "
            "`OneSignal.User.pushSubscription.id`; older SDKs call it the player ID)"
        ),
    )


class SendToUserRequest(BaseModel):
    user_id: str = Field(..., description="Target user UUID")
    title: str
    message: str
    data: dict | None = None
    image_url: str | None = None


class BroadcastRequest(BaseModel):
    title: str
    message: str
    data: dict | None = None
    image_url: str | None = None


class SendToSegmentRequest(BaseModel):
    segment: str = Field(..., description="OneSignal segment name, e.g. 'Active Users'")
    title: str
    message: str
    data: dict | None = None
    image_url: str | None = None


# ── User endpoints ────────────────────────────────────────────────────────────

@router.post(
    "/register-device",
    summary="Register device for push notifications",
    description=(
        "Pushes are addressed to the user's external ID, which the app sets with "
        "`OneSignal.login(<user id>)` after sign-in. The ID saved here is only a "
        "fallback for a user OneSignal does not know by external ID yet."
    ),
)
async def register_device(
    body: RegisterDeviceRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    current_user.onesignal_player_id = body.player_id
    await db.commit()
    return success(message="Device registered for push notifications")


@router.delete(
    "/register-device",
    summary="Unregister device from push notifications",
    description="Removes the OneSignal player ID for the authenticated user.",
)
async def unregister_device(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    current_user.onesignal_player_id = None
    await db.commit()
    return success(message="Device unregistered from push notifications")


# ── Admin endpoints ───────────────────────────────────────────────────────────

@router.post(
    "/send/user",
    summary="Send push notification to a specific user",
    description="Admin only. Sends a push notification to a single user by their user ID.",
    responses={
        404: {"description": "User not found, or OneSignal has no device for them"},
        403: {"description": "Admin role required"},
    },
)
async def send_to_user(
    body: SendToUserRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    user = await db.get(User, _uuid.UUID(body.user_id))
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    await db.commit()
    result = await onesignal_service.send_to_user(
        str(user.id),
        title=body.title,
        message=body.message,
        data=body.data,
        image_url=body.image_url,
        subscription_id=user.onesignal_player_id,
    )
    if result["unreachable"]:
        raise HTTPException(status_code=404, detail="User has no device subscribed to push")
    onesignal_bodies = [r["body"] for r in result["responses"]]
    record = await push_broadcast_service.record_sent_push(
        db,
        target_type=PushTargetType.user,
        title=body.title,
        message=body.message,
        data=body.data,
        image_url=body.image_url,
        user_ids=[str(user.id)],
        recipients_count=1,
        onesignal_response=onesignal_bodies,
        admin_id=admin.id,
    )
    return success(
        data={"id": str(record.id), "onesignal_response": onesignal_bodies},
        message="Notification sent",
    )


@router.post(
    "/send/broadcast",
    summary="Broadcast push notification to all users",
    description="Admin only. Sends a push notification to all subscribed devices via OneSignal's 'All' segment.",
    responses={403: {"description": "Admin role required"}},
)
async def broadcast(
    body: BroadcastRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    await db.commit()
    result = await onesignal_service.send_to_all(
        title=body.title,
        message=body.message,
        data=body.data,
        image_url=body.image_url,
    )
    record = await push_broadcast_service.record_sent_push(
        db,
        target_type=PushTargetType.broadcast,
        title=body.title,
        message=body.message,
        data=body.data,
        image_url=body.image_url,
        onesignal_response=result["body"],
        admin_id=admin.id,
    )
    return success(
        data={"id": str(record.id), "onesignal_response": result["body"]},
        message="Broadcast notification queued",
    )


@router.post(
    "/send/segment",
    summary="Send push notification to a OneSignal segment",
    description="Admin only. Sends to a named OneSignal segment (e.g. 'Active Users', 'Inactive Users').",
    responses={403: {"description": "Admin role required"}},
)
async def send_to_segment(
    body: SendToSegmentRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    await db.commit()
    result = await onesignal_service.send_to_segment(
        segment=body.segment,
        title=body.title,
        message=body.message,
        data=body.data,
        image_url=body.image_url,
    )
    record = await push_broadcast_service.record_sent_push(
        db,
        target_type=PushTargetType.segment,
        title=body.title,
        message=body.message,
        data=body.data,
        image_url=body.image_url,
        segment=body.segment,
        onesignal_response=result["body"],
        admin_id=admin.id,
    )
    return success(
        data={"id": str(record.id), "onesignal_response": result["body"]},
        message=f"Notification sent to segment '{body.segment}'",
    )


@router.post(
    "/send/users",
    summary="Send push notification to multiple users",
    description="Admin only. Sends to a list of user IDs. Skips users OneSignal has no device for.",
    responses={403: {"description": "Admin role required"}},
)
async def send_to_users(
    body: BroadcastRequest,
    user_ids: list[str] = Query(..., description="List of target user UUIDs"),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    valid_ids = []
    for uid in user_ids:
        try:
            valid_ids.append(_uuid.UUID(uid))
        except ValueError:
            pass

    users = (await db.execute(
        select(User.id, User.onesignal_player_id).where(User.id.in_(valid_ids))
    )).all()
    if not users:
        raise HTTPException(status_code=404, detail="None of the specified users exist")

    await db.commit()
    result = await onesignal_service.send_to_external_ids(
        [str(uid) for uid, _ in users],
        title=body.title,
        message=body.message,
        data=body.data,
        image_url=body.image_url,
        fallback_subscription_ids={str(uid): sub for uid, sub in users if sub},
    )
    recipients = len(users) - len(result["unreachable"])
    if not recipients:
        raise HTTPException(
            status_code=404, detail="None of the specified users have a device subscribed to push"
        )
    onesignal_bodies = [r["body"] for r in result["responses"]]
    record = await push_broadcast_service.record_sent_push(
        db,
        target_type=PushTargetType.users,
        title=body.title,
        message=body.message,
        data=body.data,
        image_url=body.image_url,
        user_ids=[str(uid) for uid, _ in users],
        recipients_count=recipients,
        onesignal_response=onesignal_bodies,
        admin_id=admin.id,
    )
    return success(
        data={
            "id": str(record.id),
            "recipients": recipients,
            "unreachable_user_ids": result["unreachable"],
            "onesignal_response": onesignal_bodies,
        },
        message=f"Notification sent to {recipients} user(s)",
    )


# ── Admin push drafts & history ──────────────────────────────────────────────

def _dump_push_broadcast(row) -> dict:
    return PushBroadcastResponse.model_validate(row).model_dump(mode="json")


@router.get(
    "/broadcasts",
    summary="List saved push notification drafts and sent history",
    description=(
        "Admin only. Paginated list of push notifications, newest updated first. "
        "Filter by `status=draft` or `status=sent`."
    ),
    responses={403: {"description": "Admin role required"}},
)
async def list_push_broadcasts(
    status: PushBroadcastStatusEnum | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    rows, total = await push_broadcast_service.list_broadcasts(
        db, status=status, page=page, page_size=page_size
    )
    return success({
        "items": [_dump_push_broadcast(r) for r in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": -(-total // page_size),
    })


@router.post(
    "/broadcasts",
    summary="Save a push notification as a draft",
    description=(
        "Admin only. Creates a draft push notification (`target_type`: `broadcast`, "
        "`segment`, `user`, or `users`). Fields may be incomplete while editing; "
        "full validation runs when sending."
    ),
    status_code=201,
    responses={
        403: {"description": "Admin role required"},
        422: {"description": "Invalid payload"},
    },
)
async def create_push_draft(
    body: PushDraftCreate,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    row = await push_broadcast_service.create_draft(db, body, admin.id)
    return success(_dump_push_broadcast(row), "Push draft saved")


@router.get(
    "/broadcasts/{broadcast_id}",
    summary="Get a push notification draft or sent record",
    responses={
        403: {"description": "Admin role required"},
        404: {"description": "Push broadcast not found"},
    },
)
async def get_push_broadcast(
    broadcast_id: _uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    row = await push_broadcast_service.get_broadcast(db, broadcast_id)
    return success(_dump_push_broadcast(row))


@router.patch(
    "/broadcasts/{broadcast_id}",
    summary="Update a saved push notification draft",
    description=(
        "Admin only. Partial update for a draft. Omitted fields remain unchanged; "
        "send `null` to clear optional fields (`image_url`, `data`, `segment`)."
    ),
    responses={
        403: {"description": "Admin role required"},
        404: {"description": "Push broadcast not found"},
        409: {"description": "Sent push notifications cannot be edited"},
        422: {"description": "Invalid payload"},
    },
)
async def update_push_draft(
    broadcast_id: _uuid.UUID,
    body: PushDraftUpdate,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    row = await push_broadcast_service.update_draft(db, broadcast_id, body)
    return success(_dump_push_broadcast(row), "Push draft updated")


@router.delete(
    "/broadcasts/{broadcast_id}",
    summary="Delete a saved push notification draft",
    responses={
        403: {"description": "Admin role required"},
        404: {"description": "Push broadcast not found"},
        409: {"description": "Sent push notifications cannot be deleted"},
    },
)
async def delete_push_draft(
    broadcast_id: _uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    await push_broadcast_service.delete_draft(db, broadcast_id)
    return success(message="Push draft deleted")


@router.post(
    "/broadcasts/{broadcast_id}/send",
    summary="Send a saved push notification draft",
    description=(
        "Admin only. Validates the draft, sends it through OneSignal according to "
        "`target_type`, and marks it `sent`. Once sent, it cannot be edited or re-sent."
    ),
    responses={
        403: {"description": "Admin role required"},
        404: {"description": "Push broadcast or target user(s)/device not found"},
        409: {"description": "Push notification has already been sent"},
        422: {"description": "Draft is incomplete or invalid"},
    },
)
async def send_push_draft(
    broadcast_id: _uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    row, unreachable = await push_broadcast_service.send_draft(db, broadcast_id)
    payload = _dump_push_broadcast(row)
    if unreachable:
        payload["unreachable_user_ids"] = unreachable
    return success(payload, "Push notification sent")
