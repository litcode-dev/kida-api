from app.tasks.dispatch import enqueue
from fastapi import APIRouter, Depends, Query, Request, UploadFile, File, Form
from pydantic import BaseModel, EmailStr
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_
from decimal import Decimal
from app.database import get_db
from app.middleware.auth_middleware import require_admin, require_super_admin, get_redis
from app.middleware.rate_limit import limiter
from app.schemas.user import AdminUserCreate, UserResponse, SuspendRequest
from app.schemas.common import success
from app.schemas.loop import (
    LOOP_SORT_DESCRIPTION, LOOP_STATUSES, LoopAdminResponse, LoopCreate, LoopFilter, LoopOrder,
    LoopUpdate, LoopResponse,
)
from app.routers.stem_pack_management import build_stem_pack_router
from app.schemas.drone_pad import (
    DronePadCategoryCreate,
    DronePadCategoryResponse,
    DronePadCreate,
    DronePadUpdate,
    DroneResponse,
)
from app.schemas.drum_kit import DrumKitCreate, DrumKitFilter, DrumKitResponse, DrumKitUpdate
from app.schemas.producer_analytics import AnalyticsPeriod, AnalyticsParams
from app.schemas.broadcast import (
    BroadcastAlignment,
    BroadcastAudience,
    BroadcastDraftCreate,
    BroadcastDraftPreviewRequest,
    BroadcastDraftUpdate,
    BroadcastFontFamily,
    BroadcastImageLayout,
    BroadcastImagePlacement,
    BroadcastPreviewRequest,
    BroadcastRequest,
    BroadcastResponse,
    BroadcastStatus,
    BroadcastTemplateConfig,
)
from app.schemas.upload import PresignUploadRequest
from app.schemas.mcp_key import (
    McpKeyCreate,
    McpKeyResponse,
    McpKeySecretResponse,
    McpKeyUpdate,
)
from app.schemas.subscription import (
    AdminSubscriptionActivateRequest,
    AdminSubscriptionDeactivateRequest,
)
from app.schemas.loop_request import (
    AdminLoopRequestResponse,
    LoopRequestStatus,
    LoopRequestStatusUpdate,
    LoopRequestType,
)
from app.models.admin_audit_log import AdminAction
from app.models.loop_request import LoopRequest
from app.models.user import ADMIN_ROLES, outranks, User, UserRole
from app.models.loop import Genre, Loop, TempoFeel
from app.models.drone_pad import MusicalKey
from app.exceptions import NotFoundError, AppError, ForbiddenError, parse_model
from redis.asyncio import Redis
from app.services import (
    admin_audit_service, auth_service, broadcast_service, loop_service, drone_service, drum_kit_service, cache_service,
    loop_request_notifications, notification_service, upload_presign_service, mcp_key_service,
)
from app.services.admin_analytics_service import get_platform_analytics
from app.tasks.notification_tasks import (
    NOTIFIED_LOOP_REQUEST_STATUSES,
    send_account_invitation_email,
    send_broadcast_email,
    send_loop_request_status_email,
    send_notification_push,
)
from app.tasks.upload_tasks import process_drone_upload, process_drum_sample_upload, process_loop_upload
import uuid
from datetime import date, datetime, timezone

import structlog

log = structlog.get_logger()

router = APIRouter(prefix="/admin", tags=["admin"])


class EmailTestRequest(BaseModel):
    email: EmailStr


@router.post(
    "/email/test",
    summary="Send a test email",
    description=(
        "Sends a test welcome email to the specified address using the configured email backend. "
        "With `EMAIL_BACKEND=fallback`, Resend is tried first and SMTP is used if Resend fails. "
        "Check worker logs for `email.sent` or `email.failed` to confirm delivery."
    ),
    response_description="Confirmation that the email was dispatched",
    responses={
        200: {"description": "Email dispatched (check logs for actual delivery status)"},
        401: {"description": "Missing or invalid token"},
        403: {"description": "Admin role required"},
        422: {"description": "Invalid email address"},
    },
)
@limiter.limit("5/minute")
async def test_email(request: Request, body: EmailTestRequest, _: User = Depends(require_admin)):
    from app.services.email_service import send_email, registration_html, registration_text
    await send_email(
        to=body.email,
        subject="Kida email test",
        html=registration_html("there"),
        text=registration_text("there"),
    )
    return success(message="Test email dispatched", data={"to": body.email})


def _dump_mcp_key(row) -> dict:
    return McpKeyResponse.from_row(row).model_dump(mode="json")


def _dump_mcp_key_secret(row, raw_key: str) -> dict:
    base = McpKeyResponse.from_row(row).model_dump(mode="python")
    mcp_url, mcp_config = mcp_key_service.build_mcp_connection_info(raw_key)
    return McpKeySecretResponse(
        **base,
        key=raw_key,
        mcp_url=mcp_url,
        mcp_config=mcp_config,
    ).model_dump(mode="json")


@router.get(
    "/mcp-keys",
    summary="List MCP access keys",
    description=(
        "Paginated list of admin-generated MCP access keys (newest first). "
        "Raw secrets are never returned here — only the safe `key_prefix`, status, "
        "and usage metadata."
    ),
    responses={403: {"description": "Admin role required"}},
)
@limiter.limit("60/minute")
async def list_mcp_keys(
    request: Request,
    active: bool | None = Query(None, description="Filter by active (true) or revoked (false)"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    rows, total = await mcp_key_service.list_keys(
        db, active=active, page=page, page_size=page_size
    )
    return success({
        "items": [_dump_mcp_key(r) for r in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": -(-total // page_size),
    })


@router.post(
    "/mcp-keys",
    summary="Generate a new MCP access key",
    description=(
        "Creates a new API key for connecting an AI agent to `/mcp`. "
        "The raw `key` and ready-to-copy `mcp_config` are returned **once** — "
        "store them now because only the SHA-256 hash is persisted."
    ),
    status_code=201,
    responses={
        403: {"description": "Admin role required"},
        422: {"description": "Invalid payload"},
    },
)
@limiter.limit("20/minute")
async def create_mcp_key(
    request: Request,
    body: McpKeyCreate,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    row, raw_key = await mcp_key_service.create_key(db, body, admin)
    log.info("admin.mcp_key_created", admin_id=str(admin.id), key_id=str(row.id), name=row.name)
    return success(
        _dump_mcp_key_secret(row, raw_key),
        "MCP access key generated. Copy it now — it will not be shown again.",
    )


@router.get(
    "/mcp-keys/{key_id}",
    summary="Get an MCP access key",
    responses={
        403: {"description": "Admin role required"},
        404: {"description": "MCP access key not found"},
    },
)
@limiter.limit("60/minute")
async def get_mcp_key(
    request: Request,
    key_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    row = await mcp_key_service.get_key(db, key_id)
    return success(_dump_mcp_key(row))


@router.patch(
    "/mcp-keys/{key_id}",
    summary="Update an MCP access key's metadata",
    description="Rename a key, edit its description, or update/clear its `expires_at`.",
    responses={
        403: {"description": "Admin role required"},
        404: {"description": "MCP access key not found"},
        422: {"description": "Invalid payload"},
    },
)
@limiter.limit("60/minute")
async def update_mcp_key(
    request: Request,
    key_id: uuid.UUID,
    body: McpKeyUpdate,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    row = await mcp_key_service.update_key(db, key_id, body, admin)
    return success(_dump_mcp_key(row), "MCP access key updated")


@router.post(
    "/mcp-keys/{key_id}/revoke",
    summary="Revoke an MCP access key",
    description=(
        "Immediately disables the key so any AI agent using it is rejected with 401. "
        "Keeps the audit row visible in the list; use DELETE to remove the row entirely."
    ),
    responses={
        403: {"description": "Admin role required"},
        404: {"description": "MCP access key not found"},
    },
)
@limiter.limit("30/minute")
async def revoke_mcp_key(
    request: Request,
    key_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    row = await mcp_key_service.revoke_key(db, key_id, admin)
    log.info("admin.mcp_key_revoked", admin_id=str(admin.id), key_id=str(row.id))
    return success(_dump_mcp_key(row), "MCP access key revoked")


@router.post(
    "/mcp-keys/{key_id}/rotate",
    summary="Rotate an active MCP access key",
    description=(
        "Replaces the secret for an active key, immediately invalidating the old secret, "
        "and returns the new raw `key` and `mcp_config` once."
    ),
    responses={
        403: {"description": "Admin role required"},
        404: {"description": "MCP access key not found"},
        409: {"description": "Revoked keys cannot be rotated"},
    },
)
@limiter.limit("20/minute")
async def rotate_mcp_key(
    request: Request,
    key_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    row, raw_key = await mcp_key_service.rotate_key(db, key_id, admin)
    log.info("admin.mcp_key_rotated", admin_id=str(admin.id), key_id=str(row.id))
    return success(
        _dump_mcp_key_secret(row, raw_key),
        "MCP access key rotated. Copy the new key now — it will not be shown again.",
    )


@router.delete(
    "/mcp-keys/{key_id}",
    summary="Delete an MCP access key",
    description="Permanently removes the key row and immediately stops it from authenticating `/mcp`.",
    responses={
        403: {"description": "Admin role required"},
        404: {"description": "MCP access key not found"},
    },
)
@limiter.limit("30/minute")
async def delete_mcp_key(
    request: Request,
    key_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    await mcp_key_service.delete_key(db, key_id, admin)
    log.info("admin.mcp_key_deleted", admin_id=str(admin.id), key_id=str(key_id))
    return success(message="MCP access key deleted")


@router.post(
    "/uploads/presign",
    summary="Get a presigned upload URL for a specific purpose",
    description=(
        "Returns a short-lived (10 min) presigned `PUT` URL so the admin frontend can "
        "upload files directly to object storage.\n\n"
        "Supported `purpose` values:\n"
        "- `broadcast_image` — email broadcast banner (JPEG/PNG/GIF/WebP, max 5 MB, returns `public_url`)\n"
        "- `push_image` — push notification image (JPEG/PNG/GIF/WebP, max 5 MB, returns `public_url`)\n"
        "- `app_cover_image` — app cover image (JPEG/PNG/WebP, max 5 MB, returns `public_url` / `storage_uri`)\n"
        "- `thumbnail` — catalogue thumbnail (JPEG/PNG/WebP, max 5 MB)\n"
        "- `app_installer` — private desktop/mobile installer in R2 (max 1 GB, returns `storage_uri` as `r2://...`)\n\n"
        "Upload by sending an HTTP `PUT` to `upload_url` with the exact `headers` returned "
        "(specifically `Content-Type`), then pass `public_url` (or `storage_uri`) into the target endpoint."
    ),
    responses={
        403: {"description": "Admin role required"},
        413: {"description": "File exceeds the size limit for this purpose"},
        422: {"description": "Unsupported content_type or invalid purpose"},
        503: {"description": "Required storage or CDN URL is not configured"},
    },
)
@limiter.limit("30/minute")
async def presign_upload(
    request: Request,
    body: PresignUploadRequest,
    admin=Depends(require_admin),
):
    result = await upload_presign_service.create_presigned_upload(body)
    log.info(
        "admin.upload_presigned",
        admin_id=str(admin.id),
        purpose=body.purpose.value,
        key=result.s3_key,
    )
    return success(result.model_dump(mode="json"), "Presigned upload URL generated")


@router.get(
    "/email/broadcast/recipients",
    summary="Count broadcast recipients",
    description=(
        "How many addresses a broadcast would reach for the given audience, without "
        "sending anything.\n\n"
        "- `users` — registered accounts\n"
        "- `subscribers` — active newsletter subscribers\n"
        "- `all` — both, deduplicated (default)\n\n"
        "Addresses that unsubscribed from the newsletter are excluded from every "
        "audience, including `users`."
    ),
    responses={403: {"description": "Admin role required"}},
)
@limiter.limit("30/minute")
async def broadcast_recipient_count(
    request: Request,
    audience: BroadcastAudience = BroadcastAudience.all,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    total = await broadcast_service.count_recipients(db, audience)
    return success({"audience": audience.value, "recipients": total})


def _broadcast_extra_kwargs(payload: BroadcastRequest | BroadcastDraftCreate) -> dict:
    """Only pass rich/image/template kwargs when set so simple payloads keep the legacy signature."""
    kwargs: dict = {}
    if payload.image_url:
        kwargs["image_url"] = payload.image_url
    if payload.body_html:
        kwargs["body_html"] = payload.body_html
    if payload.custom_html:
        kwargs["custom_html"] = payload.custom_html
    if payload.images:
        kwargs["images"] = [img.model_dump(mode="json") for img in payload.images]
    if payload.font_family.value != "sans":
        kwargs["font_family"] = payload.font_family.value
    if payload.template is not None:
        kwargs["template"] = payload.template.model_dump(mode="json")
    return kwargs


@router.get(
    "/email/broadcast/template-defaults",
    summary="Get default broadcast template theme and options",
    description=(
        "Returns the default `template` configuration (colors, spacing, typography, "
        "CTA, header, and footer defaults) plus allowed enum values so the admin "
        "customizer UI can initialize its controls from the backend."
    ),
    responses={403: {"description": "Admin role required"}},
)
@limiter.limit("60/minute")
async def get_broadcast_template_defaults(
    request: Request,
    admin=Depends(require_admin),
):
    return success({
        "template": BroadcastTemplateConfig().model_dump(mode="json"),
        "font_families": [f.value for f in BroadcastFontFamily],
        "alignments": [a.value for a in BroadcastAlignment],
        "image_placements": [p.value for p in BroadcastImagePlacement],
        "image_layouts": [l.value for l in BroadcastImageLayout],
        "audiences": [a.value for a in BroadcastAudience],
    })


@router.post(
    "/email/broadcast/render",
    summary="Render a broadcast HTML preview without sending",
    description=(
        "Returns the rendered `html` and plain `text` for live `<iframe srcDoc>` "
        "preview in the admin template customizer. Accepts incomplete drafts; "
        "sends no email and saves nothing."
    ),
    responses={
        403: {"description": "Admin role required"},
        422: {"description": "Invalid payload"},
    },
)
@limiter.limit("60/minute")
async def render_broadcast_preview(
    request: Request,
    body: BroadcastDraftCreate,
    admin=Depends(require_admin),
):
    from app.services.email_service import broadcast_html, broadcast_text

    extra = _broadcast_extra_kwargs(body)
    html = broadcast_html(
        body.subject, body.body, body.heading, body.cta_label, body.cta_url, **extra,
    )
    text = broadcast_text(
        body.subject, body.body, body.heading, body.cta_label, body.cta_url, **extra,
    )
    return success({"html": html, "text": text})


@router.post(
    "/email/broadcast/image",
    summary="Upload a broadcast banner image",
    description=(
        "Uploads a JPEG, PNG, GIF, or WebP image (max 5 MB) to public storage and "
        "returns its `image_url` to pass into `/admin/email/broadcast/preview` and "
        "`/admin/email/broadcast`."
    ),
    responses={
        403: {"description": "Admin role required"},
        413: {"description": "Image exceeds 5 MB limit"},
        422: {"description": "Empty or unsupported image format"},
        503: {"description": "S3_CLOUDFRONT_URL is not configured"},
    },
)
@limiter.limit("20/minute")
async def upload_broadcast_image(
    request: Request,
    file: UploadFile = File(...),
    admin=Depends(require_admin),
):
    result = await broadcast_service.upload_broadcast_image(file)
    log.info("admin.broadcast_image_uploaded", admin_id=str(admin.id), key=result["s3_key"])
    return success(result, "Image uploaded")


@router.post(
    "/email/broadcast/images",
    summary="Upload multiple broadcast images",
    description=(
        "Uploads up to 10 JPEG, PNG, GIF, or WebP images (max 5 MB each) in a single "
        "multipart request and returns their public URLs to arrange in `images`."
    ),
    responses={
        403: {"description": "Admin role required"},
        413: {"description": "An image exceeds 5 MB limit"},
        422: {"description": "Too many files, empty file, or unsupported format"},
        503: {"description": "S3_CLOUDFRONT_URL is not configured"},
    },
)
@limiter.limit("20/minute")
async def upload_broadcast_images(
    request: Request,
    files: list[UploadFile] = File(...),
    admin=Depends(require_admin),
):
    uploaded = await broadcast_service.upload_broadcast_images(files)
    log.info("admin.broadcast_images_uploaded", admin_id=str(admin.id), count=len(uploaded))
    return success({"images": uploaded}, f"{len(uploaded)} image(s) uploaded")


@router.post(
    "/email/broadcast/preview",
    summary="Preview a broadcast",
    description=(
        "Renders the broadcast and sends it to a single address so it can be checked "
        "before going out. Also returns the recipient count the real send would reach. "
        "Nothing is sent to the audience."
    ),
    responses={
        403: {"description": "Admin role required"},
        422: {"description": "Invalid payload"},
    },
)
@limiter.limit("10/minute")
async def preview_broadcast(
    request: Request,
    body: BroadcastPreviewRequest,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    from app.services.email_service import send_email, broadcast_html, broadcast_text

    extra = _broadcast_extra_kwargs(body)
    await send_email(
        to=body.to,
        subject=f"[Preview] {body.subject}",
        html=broadcast_html(
            body.subject, body.body, body.heading, body.cta_label, body.cta_url, **extra,
        ),
        text=broadcast_text(
            body.subject, body.body, body.heading, body.cta_label, body.cta_url, **extra,
        ),
    )
    total = await broadcast_service.count_recipients(db, body.audience)
    return success(
        {"to": body.to, "audience": body.audience.value, "would_reach": total},
        "Preview sent",
    )


@router.post(
    "/email/broadcast",
    summary="Send an email to all users",
    description=(
        "Queues an announcement to every address in the chosen audience. Sending "
        "happens in the background — the response reports how many recipients were "
        "resolved at request time, not how many were delivered; check worker logs "
        "for `broadcast_email.done`.\n\n"
        "Addresses that unsubscribed from the newsletter are always excluded. "
        "Preview first with `/admin/email/broadcast/preview` — a broadcast cannot be "
        "recalled once queued."
    ),
    responses={
        403: {"description": "Admin role required"},
        422: {"description": "Invalid payload"},
    },
)
@limiter.limit("3/minute")
async def send_broadcast(
    request: Request,
    body: BroadcastRequest,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    total = await broadcast_service.count_recipients(db, body.audience)
    if total == 0:
        raise AppError("No recipients for this audience", status_code=422)

    record = await broadcast_service.record_sent_broadcast(db, body, total, admin.id)

    await enqueue(send_broadcast_email,
        body.subject,
        body.body,
        body.audience.value,
        body.heading,
        body.cta_label,
        body.cta_url,
        **_broadcast_extra_kwargs(body),
    )
    log.info(
        "admin.broadcast_queued",
        admin_id=str(admin.id),
        broadcast_id=str(record.id),
        audience=body.audience.value,
        recipients=total,
        subject=body.subject,
    )
    return success(
        {"id": str(record.id), "audience": body.audience.value, "recipients": total},
        f"Broadcast queued to {total} recipient(s)",
    )


def _dump_broadcast(row) -> dict:
    return BroadcastResponse.model_validate(row).model_dump(mode="json")


@router.get(
    "/email/broadcasts",
    summary="List saved broadcast drafts and sent broadcasts",
    description=(
        "Paginated list of email broadcasts, newest updated first. Filter by "
        "`status=draft` for drafts or `status=sent` for sent history."
    ),
    responses={403: {"description": "Admin role required"}},
)
@limiter.limit("60/minute")
async def list_broadcasts(
    request: Request,
    status: BroadcastStatus | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    rows, total = await broadcast_service.list_broadcasts(
        db, status=status, page=page, page_size=page_size
    )
    return success({
        "items": [_dump_broadcast(r) for r in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": -(-total // page_size),
    })


@router.post(
    "/email/broadcasts",
    summary="Save an email broadcast as a draft",
    description=(
        "Creates a draft email broadcast. Fields may be incomplete while editing; "
        "full validation runs when previewing or sending the draft."
    ),
    status_code=201,
    responses={
        403: {"description": "Admin role required"},
        422: {"description": "Invalid payload"},
    },
)
@limiter.limit("30/minute")
async def create_broadcast_draft(
    request: Request,
    body: BroadcastDraftCreate,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    row = await broadcast_service.create_draft(db, body, admin.id)
    return success(_dump_broadcast(row), "Draft saved")


@router.get(
    "/email/broadcasts/{broadcast_id}",
    summary="Get a broadcast draft or sent broadcast",
    responses={
        403: {"description": "Admin role required"},
        404: {"description": "Broadcast not found"},
    },
)
@limiter.limit("60/minute")
async def get_broadcast(
    request: Request,
    broadcast_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    row = await broadcast_service.get_broadcast(db, broadcast_id)
    return success(_dump_broadcast(row))


@router.patch(
    "/email/broadcasts/{broadcast_id}",
    summary="Update a saved broadcast draft",
    description=(
        "Partial update for a draft. Omitted fields remain unchanged; send `null` "
        "to clear optional fields like `image_url`, `heading`, `cta_label`, or `cta_url`."
    ),
    responses={
        403: {"description": "Admin role required"},
        404: {"description": "Broadcast not found"},
        409: {"description": "Sent broadcasts cannot be edited"},
        422: {"description": "Invalid payload"},
    },
)
@limiter.limit("60/minute")
async def update_broadcast_draft(
    request: Request,
    broadcast_id: uuid.UUID,
    body: BroadcastDraftUpdate,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    row = await broadcast_service.update_draft(db, broadcast_id, body)
    return success(_dump_broadcast(row), "Draft updated")


@router.delete(
    "/email/broadcasts/{broadcast_id}",
    summary="Delete a saved broadcast draft",
    responses={
        403: {"description": "Admin role required"},
        404: {"description": "Broadcast not found"},
        409: {"description": "Sent broadcasts cannot be deleted"},
    },
)
@limiter.limit("30/minute")
async def delete_broadcast_draft(
    request: Request,
    broadcast_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    await broadcast_service.delete_draft(db, broadcast_id)
    return success(message="Draft deleted")


@router.post(
    "/email/broadcasts/{broadcast_id}/preview",
    summary="Preview a saved broadcast draft",
    description="Validates the draft and sends a `[Preview]` copy to a single address.",
    responses={
        403: {"description": "Admin role required"},
        404: {"description": "Broadcast not found"},
        422: {"description": "Draft is incomplete or invalid"},
    },
)
@limiter.limit("10/minute")
async def preview_broadcast_draft(
    request: Request,
    broadcast_id: uuid.UUID,
    body: BroadcastDraftPreviewRequest,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    from app.services.email_service import send_email, broadcast_html, broadcast_text

    row = await broadcast_service.get_broadcast(db, broadcast_id)
    payload = broadcast_service.validate_for_send(row)
    extra = _broadcast_extra_kwargs(payload)
    await send_email(
        to=body.to,
        subject=f"[Preview] {payload.subject}",
        html=broadcast_html(
            payload.subject, payload.body, payload.heading, payload.cta_label, payload.cta_url,
            **extra,
        ),
        text=broadcast_text(
            payload.subject, payload.body, payload.heading, payload.cta_label, payload.cta_url,
            **extra,
        ),
    )
    total = await broadcast_service.count_recipients(db, payload.audience)
    return success(
        {"id": str(row.id), "to": body.to, "audience": payload.audience.value, "would_reach": total},
        "Preview sent",
    )


@router.post(
    "/email/broadcasts/{broadcast_id}/send",
    summary="Send a saved broadcast draft",
    description=(
        "Validates the draft, marks it as `sent`, and queues delivery to the "
        "resolved audience. Once sent, the broadcast cannot be edited or re-sent."
    ),
    responses={
        403: {"description": "Admin role required"},
        404: {"description": "Broadcast not found"},
        409: {"description": "Broadcast has already been sent"},
        422: {"description": "Draft is incomplete or has no recipients"},
    },
)
@limiter.limit("3/minute")
async def send_broadcast_draft(
    request: Request,
    broadcast_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    row, payload, total = await broadcast_service.send_draft(db, broadcast_id)
    await enqueue(send_broadcast_email,
        payload.subject,
        payload.body,
        payload.audience.value,
        payload.heading,
        payload.cta_label,
        payload.cta_url,
        **_broadcast_extra_kwargs(payload),
    )
    log.info(
        "admin.broadcast_draft_sent",
        admin_id=str(admin.id),
        broadcast_id=str(row.id),
        audience=payload.audience.value,
        recipients=total,
        subject=payload.subject,
    )
    return success(
        {**_dump_broadcast(row), "recipients": total},
        f"Broadcast queued to {total} recipient(s)",
    )


@router.get(
    "/email/digest",
    summary="Daily digest status",
    description=(
        "Why the daily new-content email did — or did not — go out.\n\n"
        "Reports the schedule, whether the mail backend can actually deliver, what "
        "is queued for the next run, and the last few runs with what each one did. "
        "A run recorded as `not_configured` or `failed` is the answer to \"nobody "
        "received anything\"; no run row at all for a past slot means nothing "
        "triggered it.\n\n"
        "Each run also carries `push_status`: the digest goes out as one push to "
        "every device alongside the mail, and a push that failed leaves the run "
        "itself recorded as `sent`, because the email is what the run succeeds on."
        "\n\n"
        "When `email_enabled` is false the mail half is switched off: runs are "
        "recorded as `push_only`, `recipients`/`sent` are 0, and the push is the "
        "whole announcement — so a push that does not deliver releases the "
        "content back into the next digest instead."
    ),
    responses={403: {"description": "Admin role required"}},
)
@limiter.limit("30/minute")
async def digest_status(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    from datetime import datetime, timezone

    from app.config import get_settings
    from app.services import (
        content_digest_service, digest_run_service, email_service, onesignal_service,
    )

    settings = get_settings()
    now = datetime.now(timezone.utc)
    hour = settings.content_digest_hour_utc
    due = digest_run_service.due_slot(hour, now)

    digest, claim_ids = await content_digest_service.collect(db)
    runs = await digest_run_service.recent(db, limit=10)
    due_run = await digest_run_service.find_by_key(
        db, digest_run_service.slot_key(due)
    )

    return success({
        "enabled": settings.content_digest_enabled,
        "email_enabled": settings.content_digest_email_enabled,
        "hour_utc": hour,
        "in_process_scheduler": settings.content_digest_scheduler_enabled,
        "last_due_run": due.isoformat(),
        "next_due_run": digest_run_service.next_slot(hour, now).isoformat(),
        "last_due_run_status": due_run.status if due_run else "never ran",
        "email_backend": settings.email_backend,
        "delivery_problem": email_service.delivery_problem(settings),
        "push_enabled": settings.content_digest_push_enabled,
        "push_problem": onesignal_service.delivery_problem(settings),
        "queued_items": sum(len(ids) for ids in claim_ids.values()),
        "queued": [
            {"type": key, "title": item.title}
            for key, _label, items in digest.sections()
            for item in items
        ],
        "recipients": await broadcast_service.count_recipients(db, BroadcastAudience.all),
        "runs": [
            {
                "run_key": run.run_key,
                "trigger": run.trigger,
                "status": run.status,
                "started_at": run.started_at.isoformat(),
                "finished_at": run.finished_at.isoformat() if run.finished_at else None,
                "items": run.items,
                "recipients": run.recipients,
                "sent": run.sent,
                "failed": run.failed,
                "push_status": run.push_status,
                "push_detail": run.push_detail,
                "detail": run.detail,
            }
            for run in runs
        ],
    })


@router.post(
    "/email/digest/run",
    summary="Send the daily digest now",
    description=(
        "Runs the digest immediately instead of waiting for the scheduled hour, and "
        "waits for it to finish so the response says what happened.\n\n"
        "It sends one push to every device, and — unless "
        "`CONTENT_DIGEST_EMAIL_ENABLED` is false — real mail to the full audience. "
        "Nothing goes out when there is no new content — check `/admin/email/digest` "
        "first. A manual run gets its own slot, so it never cancels the day's "
        "scheduled digest."
    ),
    responses={
        403: {"description": "Admin role required"},
        422: {"description": "The digest is disabled, or the run was already claimed"},
    },
)
@limiter.limit("2/minute")
async def run_digest_now(
    request: Request,
    admin: User = Depends(require_admin),
):
    from app.config import get_settings
    from app.services.digest_sender import run_digest

    if not get_settings().content_digest_enabled:
        raise AppError(
            "Digest not run — CONTENT_DIGEST_ENABLED is false", status_code=422
        )

    run = await run_digest(trigger="manual", force=True)
    if run is None:
        # A manual key is stamped to the second, so this only happens when two
        # people press the button within the same second.
        raise AppError(
            "Digest not run — another run claimed this moment; try again",
            status_code=422,
        )

    log.info("admin.digest_run", admin_id=str(admin.id), run_key=run.run_key,
             status=run.status, sent=run.sent)
    return success(
        {
            "run_key": run.run_key,
            "status": run.status,
            "items": run.items,
            "recipients": run.recipients,
            "sent": run.sent,
            "failed": run.failed,
            "push_status": run.push_status,
            "push_detail": run.push_detail,
            "detail": run.detail,
        },
        f"Digest run finished: {run.status}",
    )


# --- Loop endpoints ---

@router.delete("/loops/{loop_id}")
@limiter.limit("20/minute")
async def delete_loop(
    request: Request,
    loop_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    await loop_service.delete_loop(db, loop_id, admin)
    return success(message="Loop deleted")


# --- StemPack endpoints ---
# Packs, song parts, stems and arrangements come from the same builder the
# producer router mounts; admins are not held to packs they created.
router.include_router(build_stem_pack_router(require_admin, enforce_ownership=False))


# --- User management endpoints (admin only) ---

async def _list_users_page(
    db: AsyncSession,
    *,
    page: int,
    page_size: int,
    search: str | None,
    roles: tuple[UserRole, ...] | None = None,
) -> dict:
    """One page of accounts, newest first, optionally held to some roles."""
    query = select(User)
    if roles:
        query = query.where(User.role.in_(roles))
    if search and search.strip():
        like = f"%{search.strip()}%"
        query = query.where(or_(User.full_name.ilike(like), User.email.ilike(like)))
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    users = await db.scalars(
        query
        .order_by(User.created_at.desc(), User.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [UserResponse.model_validate(u).model_dump() for u in users.all()],
    }


@router.get("/users")
@limiter.limit("60/minute")
async def list_users(
    request: Request,
    page: int = 1,
    page_size: int = 20,
    search: str | None = Query(
        None, description="Case-insensitive match on the user's name or email"
    ),
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    return success(
        await _list_users_page(db, page=page, page_size=page_size, search=search)
    )


@router.post(
    "/users",
    status_code=201,
    summary="Add a user",
    description=(
        "Creates an account and emails the person an invitation. No password is "
        "set: they choose their own through `/auth/forgot-password`, or sign in "
        "with Google or Apple at the same address. Until then `is_verified` is "
        "false.\n\n"
        "The role must be below the caller's own: admins can add `user` and "
        "`producer`, super admins can also add `admin`.\n\n"
        "The account is kept even if the invitation could not be queued; "
        "`message` says so when that happens."
    ),
    responses={
        403: {"description": "Admin role required, or the role is at or above the caller's"},
        409: {"description": "Email already registered"},
    },
)
@limiter.limit("30/minute")
async def create_user(
    request: Request,
    body: AdminUserCreate,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    if not outranks(admin.role, body.role):
        raise ForbiddenError("Cannot grant a role at or above your own")
    user = await auth_service.create_invited_user(
        db, body.email, body.full_name, body.role, created_by=admin
    )
    log.info(
        "admin.user_created",
        admin_id=str(admin.id), user_id=str(user.id), role=user.role.value,
    )
    message = "User added and invitation sent"
    # The account is committed; a broker outage must not report a failure the
    # admin would retry into a 409.
    try:
        await enqueue(send_account_invitation_email, str(user.id))
    except Exception as exc:  # noqa: BLE001 - the account is already created
        log.error(
            "account_invitation_email.enqueue_failed",
            user_id=str(user.id), error=str(exc),
        )
        message = "User added, but the invitation email could not be sent"
    return success(UserResponse.model_validate(user).model_dump(), message)


@router.get(
    "/admins",
    summary="List admins",
    description=(
        "Accounts holding `admin` or `super_admin`, newest first. Each item's "
        "`role` says which. Suspended accounts are included."
    ),
    responses={403: {"description": "Admin role required"}},
)
@limiter.limit("60/minute")
async def list_admins(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: str | None = Query(
        None, description="Case-insensitive match on the admin's name or email"
    ),
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    return success(
        await _list_users_page(
            db, page=page, page_size=page_size, search=search, roles=ADMIN_ROLES
        )
    )


@router.get(
    "/producers",
    summary="List producers",
    description=(
        "Accounts holding the `producer` role, newest first. Admins can upload "
        "content too but are not listed here. Suspended accounts are included."
    ),
    responses={403: {"description": "Admin role required"}},
)
@limiter.limit("60/minute")
async def list_producers(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: str | None = Query(
        None, description="Case-insensitive match on the producer's name or email"
    ),
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    return success(
        await _list_users_page(
            db, page=page, page_size=page_size, search=search,
            roles=(UserRole.producer,),
        )
    )


@router.put(
    "/users/{user_id}/role",
    summary="Change a user's role",
    description=(
        "Admins can move accounts between `user` and `producer`. Granting or "
        "revoking `admin` or `super_admin`, and changing the role of anyone who "
        "already holds one, requires a super admin.\n\n"
        "A super admin cannot change their own role or another super admin's — "
        "that would let the top role be removed by accident, or by a compromised "
        "session, with no way back."
    ),
    responses={
        403: {"description": "Caller does not outrank the target, or the role is above them"},
        404: {"description": "User not found"},
    },
)
@limiter.limit("30/minute")
async def change_user_role(
    request: Request,
    user_id: uuid.UUID,
    role: UserRole,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    user = await db.get(User, user_id)
    if not user:
        raise NotFoundError("User not found")
    if user.id == admin.id:
        raise ForbiddenError("Cannot change your own role")
    # Both ends matter: you must outrank who they are now, and the role you are
    # handing out — otherwise an admin could promote someone to super admin and
    # inherit that power through them.
    if not outranks(admin.role, user.role):
        raise ForbiddenError("Cannot change the role of an account at or above your own")
    if not outranks(admin.role, role):
        raise ForbiddenError("Cannot grant a role at or above your own")
    if user.role != role:
        admin_audit_service.record(
            db, admin, AdminAction.user_role_changed, target=user,
            **{"from": user.role.value, "to": role.value},
        )
    user.role = role
    await db.commit()
    await db.refresh(user)
    log.info(
        "admin.role_changed",
        admin_id=str(admin.id), user_id=str(user_id), new_role=role.value,
    )
    return success(UserResponse.model_validate(user).model_dump(), "Role updated")


# --- AI administration ---

@router.put("/users/{user_id}/ai-enabled")
@limiter.limit("30/minute")
async def toggle_user_ai(
    request: Request,
    user_id: uuid.UUID,
    enabled: bool,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    user = await db.get(User, user_id)
    if not user:
        raise NotFoundError("User not found")
    if user.ai_enabled != enabled:
        admin_audit_service.record(
            db, admin, AdminAction.user_ai_access_changed, target=user, enabled=enabled
        )
    user.ai_enabled = enabled
    await db.commit()
    return success(
        {"ai_enabled": user.ai_enabled},
        f"AI {'enabled' if enabled else 'disabled'} for user",
    )


@router.put("/users/{user_id}/suspend")
@limiter.limit("10/minute")
async def suspend_user(
    request: Request,
    user_id: uuid.UUID,
    body: SuspendRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    admin=Depends(require_admin),
):
    user = await db.get(User, user_id)
    if not user:
        raise NotFoundError("User not found")
    # A super admin can suspend an admin; nobody can suspend an equal or higher
    # role, which also blocks suspending yourself.
    if not outranks(admin.role, user.role):
        raise ForbiddenError("Cannot suspend an account at or above your own role")
    user.is_suspended = True
    user.suspension_reason = body.reason
    admin_audit_service.record(
        db, admin, AdminAction.user_suspended, target=user, reason=body.reason
    )
    await db.commit()
    await db.refresh(user)
    await redis.set(f"suspended:{user_id}", body.reason)
    from app.services.email_service import send_email, account_suspended_html, account_suspended_text
    await send_email(
        to=user.email,
        subject="Your Kida account has been suspended",
        html=account_suspended_html(user.full_name, body.reason),
        text=account_suspended_text(user.full_name, body.reason),
    )
    return success(UserResponse.model_validate(user).model_dump(), "User suspended")


@router.put("/users/{user_id}/unsuspend")
@limiter.limit("10/minute")
async def unsuspend_user(
    request: Request,
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    admin=Depends(require_admin),
):
    user = await db.get(User, user_id)
    if not user:
        raise NotFoundError("User not found")
    if user.is_suspended:
        admin_audit_service.record(db, admin, AdminAction.user_unsuspended, target=user)
    user.is_suspended = False
    user.suspension_reason = None
    await db.commit()
    await db.refresh(user)
    await redis.delete(f"suspended:{user_id}")
    from app.services.email_service import send_email, account_unsuspended_html, account_unsuspended_text
    await send_email(
        to=user.email,
        subject="Your Kida account has been reinstated",
        html=account_unsuspended_html(user.full_name),
        text=account_unsuspended_text(user.full_name),
    )
    return success(UserResponse.model_validate(user).model_dump(), "User unsuspended")


@router.delete(
    "/users/{user_id}",
    summary="Delete a user",
    description=(
        "Permanently deletes a user's account and all associated data: purchases, "
        "downloads, likes, AI generations, subscriptions and any producer content "
        "they created. The user is emailed a confirmation. This action is "
        "irreversible — use suspend instead to block access reversibly.\n\n"
        "An admin can only delete accounts below their own role: a super admin "
        "can delete an admin, an admin cannot, and nobody can delete a super "
        "admin or themselves."
    ),
    responses={
        403: {"description": "Caller does not outrank the target"},
        404: {"description": "User not found"},
    },
)
@limiter.limit("10/minute")
async def delete_user(
    request: Request,
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    admin=Depends(require_admin),
):
    user = await db.get(User, user_id)
    if not user:
        raise NotFoundError("User not found")
    # Rank comparison covers self-deletion too — nobody outranks themselves.
    if not outranks(admin.role, user.role):
        raise ForbiddenError("Cannot delete an account at or above your own role")

    email = user.email
    admin_audit_service.record(
        db, admin, AdminAction.user_deleted, target=user, role=user.role.value
    )
    await auth_service.delete_user(db, user, redis, None, actor="admin")
    log.info("admin.user_deleted", admin_id=str(admin.id), user_id=str(user_id), email=email)
    return success(message="User deleted")


# --- Audit log ---

@router.get(
    "/audit-logs",
    summary="List audited actions",
    description=(
        "Who did what to which account, MCP key, loop, drone or drum kit, newest "
        "first. Producers' changes to their own content are included; "
        "`actor_role` tells them from admins. Super admins only.\n\n"
        "For content, `target` is its owner and `details` says what changed.\n\n"
        "`actor` and `target` are null once that account is deleted; "
        "`target_deleted` tells that apart from an action with no target. "
        "Filtering by the id of a deleted account still finds its history."
    ),
    responses={403: {"description": "Super admin role required"}},
)
@limiter.limit("60/minute")
async def list_audit_logs(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    action: AdminAction | None = None,
    actor_id: uuid.UUID | None = Query(None, description="The person who acted"),
    target_user_id: uuid.UUID | None = Query(
        None, description="The account acted on, or the owner of the content"
    ),
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_super_admin),
):
    return success(
        await admin_audit_service.list_logs(
            db, page=page, page_size=page_size, action=action,
            actor_id=actor_id, target_user_id=target_user_id,
        )
    )


# --- Subscription administration ---

@router.get(
    "/users/{user_id}/subscription",
    summary="View a user's premium subscription",
    description=(
        "The user's Kiɗa Premium entitlement: whether it is currently active, the "
        "plan (monthly or yearly), when it expires, and whether it came from a store "
        "purchase or an admin grant. Returns `active: false` with null fields when the "
        "user has never subscribed."
    ),
    responses={
        401: {"description": "Missing or invalid token"},
        403: {"description": "Admin role required"},
        404: {"description": "User not found"},
    },
)
@limiter.limit("60/minute")
async def get_user_subscription(
    request: Request,
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    from app.services import iap_subscription_service
    user = await db.get(User, user_id)
    if not user:
        raise NotFoundError("User not found")
    sub = await iap_subscription_service.get_subscription(db, user_id)
    return success(iap_subscription_service.admin_view(user_id, sub))


@router.put(
    "/users/{user_id}/subscription/activate",
    summary="Activate a user's premium subscription",
    description=(
        "Grants Kiɗa Premium on the `monthly` or `yearly` plan without a store purchase — "
        "for comps, support credits and testing. Also used to switch an existing subscriber "
        "between plans, since a user has a single entitlement.\n\n"
        "`expires_at` defaults to 30 days ahead for monthly and 365 for yearly; pass an "
        "explicit future timestamp to set a custom end date. Activating clears an earlier "
        "admin deactivation.\n\n"
        "This grants content entitlement only — the AI generation quota comes from a paid "
        "web subscription and is not affected."
    ),
    responses={
        400: {"description": "expires_at is not in the future"},
        401: {"description": "Missing or invalid token"},
        403: {"description": "Admin role required"},
        404: {"description": "User not found"},
    },
)
@limiter.limit("30/minute")
async def activate_user_subscription(
    request: Request,
    user_id: uuid.UUID,
    body: AdminSubscriptionActivateRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    from app.services import iap_subscription_service
    user = await db.get(User, user_id)
    if not user:
        raise NotFoundError("User not found")
    # Committed by the service along with the change it describes.
    admin_audit_service.record(
        db, admin, AdminAction.user_subscription_activated, target=user,
        plan=body.plan.value,
        expires_at=body.expires_at.isoformat() if body.expires_at else None,
        note=body.note,
    )
    sub = await iap_subscription_service.admin_activate(
        db, user_id, body.plan, expires_at=body.expires_at, note=body.note
    )
    return success(
        iap_subscription_service.admin_view(user_id, sub),
        f"{body.plan.value.capitalize()} subscription activated",
    )


@router.put(
    "/users/{user_id}/subscription/deactivate",
    summary="Deactivate a user's premium subscription",
    description=(
        "Revokes the user's Kiɗa Premium entitlement immediately: free-tier download caps "
        "apply again and any active web subscription (with its AI quota) is expired.\n\n"
        "The entitlement is kept and locked rather than deleted, so the record survives and "
        "the app cannot restore premium by re-posting its store receipt — receipt "
        "verification returns 403 until an admin activates the user again.\n\n"
        "This does not cancel the user's billing with Apple or Google; they must do that "
        "from their own store account, otherwise they keep being charged."
    ),
    responses={
        401: {"description": "Missing or invalid token"},
        403: {"description": "Admin role required"},
        404: {"description": "User not found"},
    },
)
@limiter.limit("30/minute")
async def deactivate_user_subscription(
    request: Request,
    user_id: uuid.UUID,
    body: AdminSubscriptionDeactivateRequest | None = None,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    from app.services import iap_subscription_service, subscription_service
    user = await db.get(User, user_id)
    if not user:
        raise NotFoundError("User not found")

    note = body.note if body else None
    # Committed by whichever service changes something first; dropped if the
    # user had no subscription of either kind.
    admin_audit_service.record(
        db, admin, AdminAction.user_subscription_deactivated, target=user, note=note
    )
    sub = await iap_subscription_service.admin_deactivate(db, user_id, note=note)
    web_sub = await subscription_service.expire_active_subscription(db, user_id)

    data = iap_subscription_service.admin_view(user_id, sub)
    data["web_subscription_expired"] = web_sub is not None
    return success(data, "Subscription deactivated")


@router.get("/ai/generations")
@limiter.limit("60/minute")
async def list_all_generations(
    request: Request,
    page: int = 1,
    page_size: int = 20,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    from app.models.ai_generation import AIGeneration
    from app.schemas.ai_generation import AIGenerationResponse
    offset = (page - 1) * page_size
    total = await db.scalar(select(func.count()).select_from(AIGeneration))
    gens = await db.scalars(
        select(AIGeneration)
        .order_by(AIGeneration.created_at.desc())
        .offset(offset).limit(page_size)
    )
    return success({
        "items": [AIGenerationResponse.model_validate(g).model_dump() for g in gens.all()],
        "total": total or 0,
        "page": page,
        "page_size": page_size,
    })


# --- Drone pad administration ---

@router.delete("/drones/categories/{category_id}")
@limiter.limit("20/minute")
async def delete_drone_category(
    request: Request,
    category_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    import structlog as _structlog
    await drone_service.delete_category(db, category_id)
    try:
        await cache_service.delete("drone:categories")
        await cache_service.delete(f"drone:category:{category_id}")
    except Exception as e:
        _structlog.get_logger().warning("cache_invalidation_failed", endpoint="delete_drone_category", error=str(e))
    return success(message="Category deleted")


@router.delete("/drones/{drone_id}")
@limiter.limit("20/minute")
async def delete_drone(
    request: Request,
    drone_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    await drone_service.delete_drone(db, drone_id, admin)
    import structlog as _structlog
    try:
        await cache_service.delete_pattern("drone:list:*")
    except Exception as e:
        _structlog.get_logger().warning("cache_invalidation_failed", endpoint="delete_drone", error=str(e))
    return success(message="Drone pad deleted")



# --- Drum kit endpoints ---

@router.delete(
    "/drum-kits/{kit_id}",
    summary="Delete drum kit",
    description="Permanently deletes the drum kit and all associated S3 assets (samples, thumbnail). Irreversible.",
    response_description="Deletion confirmation",
    responses={
        401: {"description": "Missing or invalid token"},
        403: {"description": "Admin role required"},
        404: {"description": "Drum kit not found"},
    },
)
@limiter.limit("20/minute")
async def delete_drum_kit(
    request: Request,
    kit_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    import structlog as _structlog
    await drum_kit_service.delete_drum_kit(db, kit_id, admin)
    try:
        await cache_service.delete(f"drum_kit:detail:{kit_id}")
        await cache_service.delete_pattern("drum_kit:list:*")
    except Exception as e:
        _structlog.get_logger().warning("cache_invalidation_failed", endpoint="delete_drum_kit", error=str(e))
    return success(message="Drum kit deleted")



# --- Newsletter endpoints ---

@router.get(
    "/newsletter/subscribers",
    summary="List newsletter subscribers",
    description="Returns paginated newsletter subscribers. Filter by `active=true` for active only or `active=false` for unsubscribed.",
    responses={
        401: {"description": "Missing or invalid token"},
        403: {"description": "Admin role required"},
    },
)
@limiter.limit("60/minute")
async def list_newsletter_subscribers(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    active: bool | None = Query(None, description="Filter by subscription status"),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    from app.models.newsletter import NewsletterSubscriber

    query = select(NewsletterSubscriber)
    count_query = select(func.count()).select_from(NewsletterSubscriber)

    if active is not None:
        query = query.where(NewsletterSubscriber.is_active == active)
        count_query = count_query.where(NewsletterSubscriber.is_active == active)

    total = await db.scalar(count_query)
    subscribers = await db.scalars(
        query.order_by(NewsletterSubscriber.subscribed_at.desc())
             .offset((page - 1) * page_size)
             .limit(page_size)
    )

    data = [
        {
            "email": s.email,
            "is_active": s.is_active,
            "subscribed_at": s.subscribed_at.isoformat(),
            "unsubscribed_at": s.unsubscribed_at.isoformat() if s.unsubscribed_at else None,
        }
        for s in subscribers.all()
    ]

    return success({
        "subscribers": data,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": -(-total // page_size),
    })


# --- Platform analytics ---

@router.get(
    "/analytics",
    summary="Platform analytics (admin)",
    description=(
        "Returns platform-wide revenue, user growth, top-selling content, and top producers "
        "for the specified time window. Defaults to all-time if no period is given."
    ),
    responses={
        401: {"description": "Missing or invalid token"},
        403: {"description": "Admin role required"},
        422: {"description": "Invalid period or mismatched date range"},
    },
)
@limiter.limit("30/minute")
async def platform_analytics(
    request: Request,
    period: AnalyticsPeriod = Query(AnalyticsPeriod.all),
    from_date: date | None = Query(None),
    to_date: date | None = Query(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    params = parse_model(
        AnalyticsParams, period=period, from_date=from_date, to_date=to_date
    )
    data = await get_platform_analytics(db, params)
    return success(data)


# --- Loop upload / management (admin mirror of producer endpoints) ---

@router.get(
    "/loops",
    summary="Every loop, in any state",
    description=(
        "The catalogue as an administrator sees it, `status` included. Unlike "
        "`/loops`, this lists loops that are not browsable: replacing a loop's "
        "audio puts it back into `processing` until the encode job finishes, "
        "and a job that has exhausted its retries leaves it `failed`. Both are "
        "absent from the public listing, which is how a loop being edited can "
        "look as though it were deleted.\n\n"
        "Filters match the public listing; `status` narrows to one of "
        f"{', '.join(f'`{s}`' for s in LOOP_STATUSES)}.\n\n"
        "Each item carries `like_count`, and `sort=most_liked` orders by it. "
        "`sort=custom` follows the order set with `PUT /admin/loops/order`, and "
        "each item's `position` is its place in it (null when unarranged)."
    ),
)
@limiter.limit("60/minute")
async def list_all_loops(
    request: Request,
    search: str | None = Query(None),
    genre: Genre | None = None,
    bpm_min: int | None = None,
    bpm_max: int | None = None,
    key: str | None = None,
    time_signature: list[str] | None = Query(None),
    tempo_feel: TempoFeel | None = None,
    is_free: bool | None = None,
    status: str | None = Query(
        None, description="`ready`, `processing` or `failed`"
    ),
    tags: str | None = Query(None),
    sort: str = Query("newest", description=LOOP_SORT_DESCRIPTION),
    page: int = 1,
    page_size: int = 20,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    filters = parse_model(
        LoopFilter,
        search=search, genre=genre, bpm_min=bpm_min, bpm_max=bpm_max,
        key=key, time_signature=time_signature, tempo_feel=tempo_feel,
        is_free=is_free, status=status, sort=sort,
        tags=[t.strip() for t in tags.split(",") if t.strip()] if tags else None,
        page=page, page_size=page_size,
    )
    loops, total = await loop_service.list_loops(db, filters)
    return success({
        "items": await loop_service.serialize_loops(db, loops, LoopAdminResponse),
        "total": total,
        "page": filters.page,
        "page_size": filters.page_size,
    })


@router.post("/loops")
@limiter.limit("10/minute")
async def upload_loop(
    request: Request,
    file: UploadFile = File(...),
    thumbnail: UploadFile | None = File(None),
    title: str = Form(..., max_length=255),
    genre: Genre = Form(...),
    bpm: int = Form(...),
    time_signature: str = Form("4/4", max_length=16),
    tempo_feel: TempoFeel = Form(...),
    price: Decimal = Form(...),
    is_free: bool = Form(False),
    desired_price_usd: Decimal | None = Form(None),
    tags: str = Form(""),
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    data = parse_model(
        LoopCreate,
        title=title, genre=genre, bpm=bpm,
        time_signature=time_signature, tempo_feel=tempo_feel,
        price=price, is_free=is_free,
        desired_price_usd=desired_price_usd,
        tags=[t.strip() for t in tags.split(",") if t.strip()],
    )
    loop = await loop_service.create_loop(db, file, data, admin, thumbnail=thumbnail)
    await enqueue(process_loop_upload, str(loop.id))
    return success(LoopResponse.model_validate(loop).model_dump(), "Loop upload queued")


@router.get("/loops/{loop_id}/status")
@limiter.limit("60/minute")
async def loop_upload_status(
    request: Request,
    loop_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    loop = await loop_service.get_loop(db, loop_id)
    return success({"id": str(loop.id), "status": loop.status})


# Registered before PUT /loops/{loop_id}: that path would otherwise claim
# "order" as a loop id and refuse it as one.
@router.put(
    "/loops/order",
    summary="Arrange loops",
    description=(
        "Send loop ids in the order they should be shown, e.g. after a "
        "drag-and-drop. Loops already arranged but left out keep their relative "
        "order after the ones listed, so moving one loop to the top needs only "
        "that id. Loops never arranged stay after every arranged loop, newest "
        "first — a new upload shows up without being placed.\n\n"
        "Listings follow this order with `sort=custom`: the public `/loops`, "
        "this admin listing and the producer one. Returns every arranged loop "
        "id, in its new order."
    ),
    responses={404: {"description": "An id is not a known loop"}},
)
@limiter.limit("60/minute")
async def arrange_loops(
    request: Request,
    body: LoopOrder,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    loop_ids = await loop_service.arrange_loops(db, body.loop_ids)
    return success({"loop_ids": [str(i) for i in loop_ids]}, "Loops arranged")


@router.delete(
    "/loops/{loop_id}/position",
    summary="Take a loop out of the arranged order",
    description=(
        "The loop goes back among the unarranged ones, after every arranged "
        "loop, newest first. The other arranged loops keep their order."
    ),
)
@limiter.limit("60/minute")
async def unarrange_loop(
    request: Request,
    loop_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    await loop_service.unarrange_loop(db, loop_id)
    return success(message="Loop removed from the arranged order")


@router.put("/loops/{loop_id}")
@limiter.limit("20/minute")
async def update_loop(
    request: Request,
    loop_id: uuid.UUID,
    thumbnail: UploadFile | None = File(None),
    file: UploadFile | None = File(None),
    title: str | None = Form(None, max_length=255),
    description: str | None = Form(None),
    genre: Genre | None = Form(None),
    bpm: int | None = Form(None),
    time_signature: str | None = Form(None, max_length=16),
    tempo_feel: TempoFeel | None = Form(None),
    tags: str | None = Form(None),
    price: Decimal | None = Form(None),
    is_free: bool | None = Form(None),
    desired_price_usd: Decimal | None = Form(None),
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    tags_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else None
    data = parse_model(
        LoopUpdate,
        title=title,
        description=description,
        genre=genre,
        bpm=bpm,
        time_signature=time_signature,
        tempo_feel=tempo_feel,
        tags=tags_list,
        price=price,
        is_free=is_free,
        desired_price_usd=desired_price_usd,
    )
    loop, should_reprocess = await loop_service.update_loop(
        db, loop_id, data, admin, thumbnail=thumbnail, file=file
    )
    if should_reprocess:
        await enqueue(process_loop_upload, str(loop_id))
    [data] = await loop_service.serialize_loops(db, [loop])
    return success(data, "Loop updated")


# --- Drone pad endpoints (admin mirror) ---

@router.post("/drones/categories")
@limiter.limit("30/minute")
async def create_drone_category(
    request: Request,
    body: DronePadCategoryCreate,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    import structlog as _structlog
    category = await drone_service.create_category(db, body, admin.id)
    data = DronePadCategoryResponse.model_validate(category).model_dump(mode="json")
    try:
        await cache_service.delete("drone:categories")
        await cache_service.set(f"drone:category:{category.id}", data, cache_service.TTL_DRONE_CATEGORIES)
    except Exception as e:
        _structlog.get_logger().warning("cache_invalidation_failed", endpoint="create_drone_category", error=str(e))
    return success(data, "Category created")


@router.get("/drones/categories")
@limiter.limit("60/minute")
async def list_drone_categories(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    categories = await drone_service.list_categories(db)
    return success([DronePadCategoryResponse.model_validate(c).model_dump() for c in categories])


@router.post("/drones")
@limiter.limit("10/minute")
async def upload_drone(
    request: Request,
    file: UploadFile = File(...),
    thumbnail: UploadFile | None = File(None),
    title: str = Form(..., max_length=255),
    description: str | None = Form(None),
    key: MusicalKey = Form(...),
    price: Decimal | None = Form(None),
    is_free: bool = Form(False),
    desired_price_usd: Decimal | None = Form(None),
    category_id: uuid.UUID | None = Form(None),
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    """Refused: a drone goes up as a whole set of keys, not one pad at a time.

    Kept so an old client gets the rule spelled out (422, with the required and
    missing keys in ``data``) rather than a 404 it cannot act on. Use
    /api/v1/admin/drones/bulk instead.
    """
    # Said first, so the answer is the rule itself rather than whichever other
    # field the request also happens to be missing.
    drone_service.ensure_required_keys([key])

    from app.exceptions import AppError
    if not is_free and price is None:
        raise AppError("price is required for paid drone pads", status_code=422)
    data = parse_model(
        DronePadCreate,
        title=title,
        description=description,
        key=key,
        price=price,
        is_free=is_free,
        desired_price_usd=desired_price_usd,
        category_id=category_id,
    )
    drone = await drone_service.create_drone(db, file, data, admin, thumbnail=thumbnail)
    import structlog as _structlog
    try:
        await cache_service.delete_pattern("drone:list:*")
    except Exception as e:
        _structlog.get_logger().warning("cache_invalidation_failed", endpoint="upload_drone", error=str(e))
    for pad in drone.pads:
        await enqueue(process_drone_upload, str(pad.id))
    return success(DroneResponse.model_validate(drone).model_dump(), "Drone pad upload queued")


@router.post("/drones/bulk")
@limiter.limit("5/minute")
async def bulk_upload_drones(
    request: Request,
    files: list[UploadFile] = File(...),
    keys: str = Form(...),
    title: str = Form(..., max_length=255),
    description: str | None = Form(None),
    price: Decimal | None = Form(None),
    is_free: bool = Form(False),
    category_id: uuid.UUID | None = Form(None),
    thumbnail: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    """Upload one drone as a set of pads, one file per key.

    ``keys`` is a comma-separated list lining up with ``files`` in order, and it
    must cover at least C#, E, G, A# — anything beyond that is optional. A set
    that misses one of them is refused with 422 before anything is stored.
    """
    from app.exceptions import AppError

    if not is_free and price is None:
        raise AppError("price is required for paid drone pads", status_code=422)

    parsed_keys = [k.strip() for k in keys.split(",") if k.strip()]
    try:
        validated_keys = [MusicalKey(k) for k in parsed_keys]
    except ValueError as e:
        raise AppError(f"Invalid key value: {e}", status_code=422)

    if len(files) != len(validated_keys):
        raise AppError(
            f"Got {len(files)} file(s) but {len(validated_keys)} key(s); counts must match",
            status_code=422,
        )

    drone, pads = await drone_service.bulk_create_drones(
        db, files, validated_keys, title, price, is_free, category_id, admin,
        thumbnail=thumbnail, description=description
    )
    import structlog as _structlog
    try:
        await cache_service.delete_pattern("drone:list:*")
    except Exception as e:
        _structlog.get_logger().warning("cache_invalidation_failed", endpoint="bulk_upload_drones", error=str(e))
    for pad in pads:
        await enqueue(process_drone_upload, str(pad.id))

    return success(
        DroneResponse.model_validate(drone).model_dump(),
        f"{len(pads)} drone pad(s) upload queued",
    )


@router.get("/drones/bulk/status")
@limiter.limit("60/minute")
async def bulk_drone_upload_status(
    request: Request,
    ids: str,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    from app.exceptions import AppError
    parsed_ids = [i.strip() for i in ids.split(",") if i.strip()]
    try:
        validated_ids = [uuid.UUID(i) for i in parsed_ids]
    except ValueError:
        raise AppError("Invalid UUID in ids", status_code=422)

    drones = await drone_service.get_drones_by_ids(db, validated_ids)
    return success([
        {"id": str(d.id), "drone_id": str(d.drone_id), "key": d.key, "status": d.status}
        for d in drones
    ])


@router.get("/drones/{drone_id}/status")
@limiter.limit("60/minute")
async def drone_upload_status(
    request: Request,
    drone_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    drone = await drone_service.get_drone(db, drone_id)
    return success({
        "id": str(drone.id),
        "status": "ready" if all(p.status == "ready" for p in drone.pads) else "processing",
        "pads": [{"id": str(p.id), "key": p.key, "status": p.status} for p in drone.pads],
    })


@router.put("/drones/{drone_id}")
@limiter.limit("20/minute")
async def update_drone(
    request: Request,
    drone_id: uuid.UUID,
    thumbnail: UploadFile | None = File(None),
    title: str | None = Form(None, max_length=255),
    description: str | None = Form(None),
    price: Decimal | None = Form(None),
    is_free: bool | None = Form(None),
    desired_price_usd: Decimal | None = Form(None),
    category_id: uuid.UUID | None = Form(None),
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    data = parse_model(
        DronePadUpdate,
        title=title,
        description=description,
        price=price,
        is_free=is_free,
        desired_price_usd=desired_price_usd,
        category_id=category_id,
    )
    drone = await drone_service.update_drone(db, drone_id, data, admin, thumbnail=thumbnail)
    import structlog as _structlog
    try:
        await cache_service.delete_pattern("drone:list:*")
    except Exception as e:
        _structlog.get_logger().warning("cache_invalidation_failed", endpoint="update_drone", error=str(e))
    return success(DroneResponse.model_validate(drone).model_dump(), "Drone updated")


@router.patch("/drones/{drone_id}/pads/{pad_id}")
@limiter.limit("20/minute")
async def replace_drone_pad_audio(
    request: Request,
    drone_id: uuid.UUID,
    pad_id: uuid.UUID,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    pad = await drone_service.replace_pad_audio(db, drone_id, pad_id, file, admin)
    import structlog as _structlog
    try:
        await cache_service.delete_pattern("drone:list:*")
    except Exception as e:
        _structlog.get_logger().warning("cache_invalidation_failed", endpoint="replace_drone_pad_audio", error=str(e))
    await enqueue(process_drone_upload, str(pad_id))
    return success({"pad_id": str(pad.id), "status": pad.status}, "Pad audio replacement queued")


# --- Drum kit endpoints (admin mirror) ---

@router.post(
    "/drum-kits",
    summary="Create drum kit",
    description=(
        "Creates a drum kit and uploads all samples in one request. "
        "For paid kits (`is_free=false`), `price` is required — `store_product_id` is auto-generated. "
        "Samples are queued for background processing after upload; their `status` starts as `processing`."
    ),
    response_description="Created drum kit with samples",
    responses={
        401: {"description": "Missing or invalid token"},
        403: {"description": "Admin role required"},
        422: {"description": "Validation error — missing price for paid kit, or sample/label count mismatch"},
    },
    status_code=201,
)
@limiter.limit("10/minute")
async def create_drum_kit(
    request: Request,
    thumbnail: UploadFile | None = File(None),
    title: str = Form(..., max_length=255),
    description: str | None = Form(None),
    tags: str = Form(""),
    is_free: bool = Form(True),
    price: Decimal | None = Form(None),
    desired_price_usd: Decimal | None = Form(None),
    sample_files: list[UploadFile] = File(...),
    sample_labels: str = Form(...),  # comma-separated labels matching sample_files order
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    import structlog as _structlog
    labels = [l.strip() for l in sample_labels.split(",") if l.strip()]
    data = parse_model(
        DrumKitCreate,
        title=title,
        description=description,
        tags=[t.strip() for t in tags.split(",") if t.strip()],
        is_free=is_free,
        price=price,
        desired_price_usd=desired_price_usd,
    )
    kit, sample_ids = await drum_kit_service.create_drum_kit(
        db, data, admin, sample_files, labels, thumbnail=thumbnail
    )
    for sid in sample_ids:
        await enqueue(process_drum_sample_upload, sid)
    try:
        await cache_service.delete_pattern("drum_kit:list:*")
    except Exception as e:
        _structlog.get_logger().warning("cache_invalidation_failed", endpoint="create_drum_kit", error=str(e))
    return success(DrumKitResponse.model_validate(kit).model_dump(), "Drum kit created, samples queued for processing")


@router.get(
    "/drum-kits",
    summary="List drum kits (admin)",
    description="Paginated list of all drum kits with samples. Supports the same filters as the public endpoint.",
    response_description="Paginated drum kit list",
    responses={
        401: {"description": "Missing or invalid token"},
        403: {"description": "Admin role required"},
    },
)
@limiter.limit("60/minute")
async def list_drum_kits_admin(
    request: Request,
    search: str | None = None,
    is_free: bool | None = None,
    tags: str | None = None,
    page: int = 1,
    page_size: int = 20,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    import asyncio as _asyncio
    from app.routers.drum_kits import _kit_to_dict
    filters = DrumKitFilter(
        search=search,
        is_free=is_free,
        tags=[t.strip() for t in tags.split(",") if t.strip()] if tags else None,
        page=page,
        page_size=page_size,
    )
    kits, total = await drum_kit_service.list_drum_kits(db, filters)
    return success({
        "items": list(await _asyncio.gather(*[_kit_to_dict(k) for k in kits])),
        "total": total,
        "page": page,
        "page_size": page_size,
    })


@router.put("/drum-kits/{kit_id}")
@limiter.limit("20/minute")
async def update_drum_kit(
    request: Request,
    kit_id: uuid.UUID,
    thumbnail: UploadFile | None = File(None),
    title: str | None = Form(None, max_length=255),
    description: str | None = Form(None),
    price: Decimal | None = Form(None),
    is_free: bool | None = Form(None),
    desired_price_usd: Decimal | None = Form(None),
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    data = parse_model(
        DrumKitUpdate,
        title=title, description=description, price=price, is_free=is_free,
        desired_price_usd=desired_price_usd,
    )
    kit = await drum_kit_service.update_drum_kit(db, kit_id, data, admin, thumbnail=thumbnail)
    return success(DrumKitResponse.model_validate(kit).model_dump(), "Drum kit updated")


@router.patch("/drum-kits/{kit_id}/samples/{sample_id}")
@limiter.limit("20/minute")
async def replace_drum_sample_audio(
    request: Request,
    kit_id: uuid.UUID,
    sample_id: uuid.UUID,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    sample = await drum_kit_service.replace_sample_audio(db, kit_id, sample_id, file, admin)
    await enqueue(process_drum_sample_upload, str(sample_id))
    return success({"sample_id": str(sample.id), "status": sample.status}, "Sample audio replacement queued")


# --- Loop and stems requests ---

@router.get(
    "/loop-requests",
    summary="List the loop and stems requests users have submitted",
    description=(
        "Returns submitted requests newest first, each with the requester's name "
        "and email. Filter by `status` to work the queue — `new` is everything "
        "nobody has picked up yet — or by `request_type` to separate loop "
        "requests from stems requests."
    ),
    responses={
        401: {"description": "Missing or invalid token"},
        403: {"description": "Admin role required"},
    },
)
@limiter.limit("60/minute")
async def list_loop_requests(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: LoopRequestStatus | None = Query(None, description="Filter by status"),
    request_type: LoopRequestType | None = Query(None, description="Filter by type"),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    # A request its requester withdrew is no longer in the queue.
    filters = [LoopRequest.deleted_at.is_(None)]
    if status is not None:
        filters.append(LoopRequest.status == status)
    if request_type is not None:
        filters.append(LoopRequest.request_type == request_type)

    total = await db.scalar(
        select(func.count()).select_from(LoopRequest).where(*filters)
    )
    # Outer join: a request outlives nothing, but reading it must not depend on
    # the requester still existing.
    rows = await db.execute(
        select(LoopRequest, User.full_name, User.email)
        .outerjoin(User, User.id == LoopRequest.user_id)
        .where(*filters)
        .order_by(LoopRequest.created_at.desc(), LoopRequest.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )

    items = []
    for loop_request, full_name, email in rows.all():
        item = AdminLoopRequestResponse.model_validate(loop_request)
        item.requester_name = full_name
        item.requester_email = email
        items.append(item.model_dump(mode="json"))

    return success({
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": items,
    })


@router.patch(
    "/loop-requests/{loop_request_id}",
    summary="Move a loop or stems request through the queue",
    description=(
        "Sets the request's status: `new`, `in_progress`, `fulfilled` or "
        "`declined`. `status_changed_at` records when it last moved, and stays "
        "null while a request is still untouched.\n\n"
        "Moving a request to `in_progress`, `fulfilled` or `declined` tells the "
        "person who submitted it on every channel: an in-app notification "
        "(stored, and delivered live to their open notification sockets), a "
        "push to their devices, and an email. Re-setting the status it already holds changes "
        "nothing and sends nothing, so the call is safe to repeat.\n\n"
        "`admin_response` is an optional message to the requester, for what the "
        "canned copy cannot say — that the loop is already in the catalogue, or "
        "that someone asked for it last week. It replaces the standard closing "
        "line of the email and stays visible on the request afterwards. Leave "
        "it out to keep the text already there; send it as `null` to clear it. "
        "Changing only the wording saves it without notifying anyone again.\n\n"
        "`loop_id` optionally attaches the catalogue loop that fulfilled a "
        "`loop` request, so the app can open its detail page from the request "
        "and from the notification (the in-app and push data carry `loop_id`). "
        "It is accepted only with `status: \"fulfilled\"`. Like "
        "`admin_response`, leaving it out keeps the loop already attached and "
        "`null` detaches it; attaching one to a request that is already "
        "fulfilled updates the stored notice without notifying again. Moving "
        "the request to any other status detaches the loop."
    ),
    responses={
        401: {"description": "Missing or invalid token"},
        403: {"description": "Admin role required"},
        404: {"description": "Loop request not found"},
        422: {"description": "Unknown status, unknown loop, or a loop sent with a status other than fulfilled"},
    },
)
@limiter.limit("60/minute")
async def update_loop_request_status(
    request: Request,
    loop_request_id: uuid.UUID,
    body: LoopRequestStatusUpdate,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    loop_request = await db.get(LoopRequest, loop_request_id)
    if not loop_request or loop_request.deleted_at is not None:
        raise NotFoundError("Loop request not found")

    # Re-setting the status a request already holds is not a move, so the
    # timestamp keeps pointing at the change that actually happened — and the
    # requester is not emailed the same news twice.
    moved = loop_request.status != body.status

    # Absent from the body means "leave what is there"; sent as null or an
    # empty string means "clear it". Only model_fields_set tells those apart.
    rewritten = (
        "admin_response" in body.model_fields_set
        and body.admin_response != loop_request.admin_response
    )

    # The loop that fulfilled it: same absent/null rule as admin_response.
    if body.loop_id is not None:
        if body.status != "fulfilled":
            raise AppError("A loop can only be attached when marking the request fulfilled", 422)
        if loop_request.request_type != "loop":
            raise AppError("Only a loop request can have a loop attached", 422)
        if body.loop_id != loop_request.loop_id and await db.get(Loop, body.loop_id) is None:
            raise AppError("Loop not found", 422)
    if "loop_id" in body.model_fields_set:
        new_loop_id = body.loop_id
    elif body.status != "fulfilled":
        # A request that is no longer fulfilled is not answered by a loop.
        new_loop_id = None
    else:
        new_loop_id = loop_request.loop_id
    relinked = new_loop_id != loop_request.loop_id

    if moved:
        loop_request.status = body.status
        loop_request.status_changed_at = datetime.now(timezone.utc)
    if rewritten:
        loop_request.admin_response = body.admin_response
    if relinked:
        loop_request.loop_id = new_loop_id

    # Notices follow the move, not the wording: an admin fixing a typo on a
    # request they already answered does not send it again. The in-app row is
    # staged here so it commits with the move — saved together or not at all.
    notification = None
    if moved and body.status in NOTIFIED_LOOP_REQUEST_STATUSES:
        title, text, data = notification_service.loop_request_status_notice(loop_request)
        notification = notification_service.add(
            db, loop_request.user_id, notification_service.TYPE_LOOP_REQUEST_STATUS,
            title, text, data,
        )

    # Notices already stored for this request follow the link, so tapping an
    # older "fulfilled" notice opens the loop attached since.
    relinked_notices = 0
    if relinked:
        relinked_notices = await notification_service.relink_loop_request_notices(
            db, loop_request
        )

    if moved or rewritten or relinked:
        await db.commit()
        await db.refresh(loop_request)

    if relinked_notices and notification is None:
        await notification_service.announce_changed(loop_request.user_id)

    # Only a move changes how many requests are waiting; a reworded response
    # leaves the badge where it was.
    if moved:
        await loop_request_notifications.publish_changed()

    if notification is not None:
        await notification_service.announce(notification)
        # The move is committed; a broker outage must not report it as a
        # failure an admin would repeat. Each channel is enqueued on its own so
        # one failing does not take the other with it.
        for task, args, event in (
            (send_loop_request_status_email, (str(loop_request.id),), "loop_request_status_email"),
            (send_notification_push, (str(notification.id),), "loop_request_status_push"),
        ):
            try:
                await enqueue(task, *args)
            except Exception as exc:  # noqa: BLE001 - the status is already saved
                log.error(
                    f"{event}.enqueue_failed",
                    loop_request_id=str(loop_request.id),
                    error=str(exc),
                )

    requester = await db.get(User, loop_request.user_id)
    item = AdminLoopRequestResponse.model_validate(loop_request)
    if requester:
        item.requester_name = requester.full_name
        item.requester_email = requester.email

    return success(
        data=item.model_dump(mode="json"),
        message=f"Loop request marked {body.status}",
    )


# --- IAP price sync administration ---

@router.get(
    "/price-sync/errors",
    summary="List items whose store price sync failed",
    description=(
        "Returns every sellable item (loop, drum kit, drone group) in "
        "`price_sync_state=error` with the recorded failure message. Re-setting "
        "`desired_price_usd` on an item flips it back to `pending` for retry."
    ),
    responses={
        401: {"description": "Missing or invalid token"},
        403: {"description": "Admin role required"},
    },
)
@limiter.limit("60/minute")
async def list_price_sync_errors(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    from app.services import price_sync_service
    return success(await price_sync_service.list_sync_errors(db))


@router.post(
    "/price-sync/run",
    summary="Trigger a store price sync run now",
    description="Queues the reconcile worker immediately instead of waiting for the next scheduled run.",
    responses={
        401: {"description": "Missing or invalid token"},
        403: {"description": "Admin role required"},
    },
)
@limiter.limit("10/minute")
async def trigger_price_sync(
    request: Request,
    _: User = Depends(require_admin),
):
    from app.tasks.price_sync_tasks import reconcile_store_prices
    await enqueue(reconcile_store_prices)
    return success(message="Price sync run queued")


@router.post(
    "/price-sync/{store_product_id}/retire",
    summary="Retire a store product",
    description=(
        "Sets the Google Play product to inactive and removes the App Store product "
        "from sale. SKUs are never deleted or reused — retiring is the only way to "
        "take an item off the stores."
    ),
    responses={
        401: {"description": "Missing or invalid token"},
        403: {"description": "Admin role required"},
    },
)
@limiter.limit("10/minute")
async def retire_store_product(
    request: Request,
    store_product_id: str,
    _: User = Depends(require_admin),
):
    from app.services import price_sync_service
    await price_sync_service.retire_product(store_product_id)
    return success(message=f"Store product {store_product_id} retired")
