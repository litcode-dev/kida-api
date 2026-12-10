from app.tasks.dispatch import enqueue
import uuid
from datetime import datetime, timezone

import structlog
from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import NotFoundError
from app.middleware.auth_middleware import get_current_user
from app.models.loop_request import LoopRequest
from app.models.user import User
from app.schemas.common import success
from app.schemas.loop_request import (
    LoopRequestCreate,
    LoopRequestResponse,
    LoopRequestStatus,
    LoopRequestType,
)
from app.services import (
    loop_request_notifications, loop_request_quota_service, notification_service,
)
from app.tasks.notification_tasks import send_loop_request_admin_notification

log = structlog.get_logger()

router = APIRouter(prefix="/loop-requests", tags=["loop-requests"])


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Request a loop based on an existing song",
    description=(
        "Saves a request for a loop inspired by a reference track. Include an artist, "
        "song title, request type (`loop` or `stems`), and—when available—a link to "
        "the reference. The Kida team inbox is notified by email.\n\n"
        "A free account may submit one request per UTC calendar month, loops and "
        "stems counted together; Kiɗa Premium may submit as many as it likes. "
        "Past the allowance this answers 403 with `error: \"loop_request_limit\"`, "
        "the `limit`, and the `resets_at` instant the next month begins. "
        "GET /loop-requests/quota reports the same numbers before the form is sent."
    ),
    responses={
        201: {"description": "Loop request created"},
        401: {"description": "Authentication required"},
        403: {"description": "This month's free-tier request allowance is spent"},
        422: {"description": "Invalid or incomplete request"},
    },
)
async def create_loop_request(
    body: LoopRequestCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # Checked inside the request's own transaction: the advisory lock this
    # takes is held until the insert below commits, so two submissions arriving
    # at once cannot both be counted against an empty month.
    await loop_request_quota_service.enforce(db, user)

    loop_request = LoopRequest(
        user_id=user.id,
        request_type=body.request_type,
        artist_name=body.artist_name,
        song_title=body.song_title,
        reference_link=str(body.reference_link) if body.reference_link else None,
        notes=body.notes,
    )
    db.add(loop_request)
    await db.commit()
    await db.refresh(loop_request)

    # The request is saved; a broker outage must not report that as a failure
    # the user would retry — it would only duplicate the row.
    try:
        await enqueue(send_loop_request_admin_notification, str(loop_request.id))
    except Exception as exc:  # noqa: BLE001 - the request is already stored
        log.error(
            "loop_request_admin_email.enqueue_failed",
            loop_request_id=str(loop_request.id),
            error=str(exc),
        )

    # Admin dashboards with the notifications socket open hear about it now.
    await loop_request_notifications.publish_created(loop_request.id)

    return success(
        data=LoopRequestResponse.model_validate(loop_request).model_dump(mode="json"),
        message="Loop request submitted",
    )


@router.get(
    "/quota",
    summary="Your loop request allowance for this month",
    description=(
        "How many of this month's loop and stems requests the caller has used, "
        "with the UTC instant the allowance resets.\n\n"
        "Loops and stems are counted together, and a request counts from the "
        "moment it is submitted — it is not given back if an admin declines it.\n\n"
        "A subscriber, or a deployment with the cap turned off, reports `limit` "
        "and `remaining` as the string `\"unlimited\"`; branch on the `unlimited` "
        "boolean rather than comparing strings."
    ),
    responses={
        200: {"description": "The caller's allowance"},
        401: {"description": "Authentication required"},
    },
)
async def get_loop_request_quota(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return success(await loop_request_quota_service.summary(db, user.id))


@router.get(
    "",
    summary="List your own loop and stems requests",
    description=(
        "Returns the requests the caller has submitted, newest first, so the app "
        "can show what was already asked for and where each request stands "
        "instead of the user submitting it again."
    ),
    responses={
        200: {"description": "The caller's requests"},
        401: {"description": "Authentication required"},
    },
)
async def list_my_loop_requests(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    request_type: LoopRequestType | None = Query(None, description="Filter by type"),
    status_filter: LoopRequestStatus | None = Query(
        None, alias="status", description="Filter by status"
    ),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    filters = [LoopRequest.user_id == user.id, LoopRequest.deleted_at.is_(None)]
    if request_type is not None:
        filters.append(LoopRequest.request_type == request_type)
    if status_filter is not None:
        filters.append(LoopRequest.status == status_filter)

    total = await db.scalar(
        select(func.count()).select_from(LoopRequest).where(*filters)
    )
    rows = await db.scalars(
        select(LoopRequest)
        .where(*filters)
        .order_by(LoopRequest.created_at.desc(), LoopRequest.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )

    return success({
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [
            LoopRequestResponse.model_validate(row).model_dump(mode="json")
            for row in rows.all()
        ],
    })


@router.delete(
    "/{loop_request_id}",
    summary="Delete one of your loop or stems requests",
    description=(
        "Withdraws a request the caller submitted, in any status. It disappears "
        "from GET /loop-requests and from the admin queue, and the in-app "
        "notifications about it are removed with it.\n\n"
        "Deleting does **not** give back this month's allowance: a request "
        "counts from the moment it is submitted, so GET /loop-requests/quota "
        "reports the same `used` before and after.\n\n"
        "Answers 404 for a request that does not exist, belongs to someone "
        "else, or was already deleted."
    ),
    responses={
        200: {"description": "Request deleted"},
        401: {"description": "Authentication required"},
        404: {"description": "No such request for this user"},
    },
)
async def delete_my_loop_request(
    loop_request_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    loop_request = await db.get(LoopRequest, loop_request_id)
    # Someone else's request reads exactly like a missing one, so ids cannot be
    # probed for.
    if (
        loop_request is None
        or loop_request.user_id != user.id
        or loop_request.deleted_at is not None
    ):
        raise NotFoundError("Loop request not found")

    was_waiting = loop_request.status == "new"
    loop_request.deleted_at = datetime.now(timezone.utc)
    removed = await notification_service.remove_for_loop_request(
        db, user.id, loop_request.id
    )
    await db.commit()

    # Only a request still in "new" was counted on the admin badge.
    if was_waiting:
        await loop_request_notifications.publish_changed()
    if removed:
        await notification_service.announce_changed(user.id)

    log.info(
        "loop_request.deleted_by_requester",
        loop_request_id=str(loop_request_id),
        status=loop_request.status,
    )
    return success(data={"id": str(loop_request_id)}, message="Loop request deleted")
