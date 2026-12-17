"""MCP (Model Context Protocol) JSON-RPC 2.0 handler for designing Kida email broadcasts.

Exposes tools, resources, and a prompt so any MCP-compatible AI agent (Claude,
Cursor, ChatGPT, Codex, Antigravity, etc.) can:
- Read Kida's brand guidelines, theme presets, and exact template schema
- Design fully customized email broadcasts (visual Kida theme OR raw custom HTML)
- Arrange multiple images (hero, top, after_paragraph, bottom, 2-column grid)
- Render & inspect live sanitized HTML + plain-text previews
- Save, update, list, and delete drafts that immediately appear in the Admin UI
- Send a single-address ``[Preview]`` test email
- Save push notification drafts, send a test push to one user, and send a saved
  push draft to its audience (``send_push_draft``, which requires ``confirm: true``)

Email broadcasts are never mass-sent from here: an AI agent prepares drafts and
previews, and a human admin approves and clicks Send in the admin dashboard.
"""
import json
import uuid
from typing import Any

from pydantic import BaseModel, EmailStr, Field, ValidationError, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import AppError, NotFoundError
from app.schemas.broadcast import (
    BroadcastAlignment,
    BroadcastAudience,
    BroadcastDraftCreate,
    BroadcastDraftUpdate,
    BroadcastFontFamily,
    BroadcastImageLayout,
    BroadcastImagePlacement,
    BroadcastPreviewRequest,
    BroadcastResponse,
    BroadcastStatus,
    BroadcastTemplateConfig,
)
from app.schemas.push_broadcast import (
    PushBroadcastResponse,
    PushBroadcastStatusEnum,
    PushDraftCreate,
    PushDraftUpdate,
    _normalize_image_url,
)
from app.models.user import User
from app.schemas.upload import PresignUploadRequest, UploadPurpose
from app.services import (
    broadcast_service,
    email_service,
    onesignal_service,
    push_broadcast_service,
    upload_presign_service,
)

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "kida-email-broadcast-mcp", "version": "1.0.0"}
SERVER_INSTRUCTIONS = (
    "You are connected to Kida's Email Broadcast Studio MCP server. "
    "Read `kida://email/brand-guidelines` and call `get_template_defaults` to see "
    "Kida's visual identity and theme presets. Use `render_email_preview` to inspect "
    "your generated HTML before saving. Save finished designs with `create_broadcast_draft` "
    "(or refine existing ones with `update_broadcast_draft`) so the admin can review and "
    "send them from the Kida Admin dashboard. Never claim an email broadcast has been sent "
    "to all users — for email this server only creates drafts and single-address test previews. "
    "Push notifications can be sent: save a draft with `create_push_draft`, optionally check it "
    "on one device with `send_push_test`, then call `send_push_draft` with `confirm: true` "
    "only after the user has explicitly approved sending that draft to its audience. "
    "A sent push cannot be recalled, edited, or re-sent."
)

THEME_PRESETS: dict[str, dict[str, Any]] = {
    "kida_dark": BroadcastTemplateConfig().model_dump(mode="json"),
    "minimal_light": BroadcastTemplateConfig(
        outer_bg_color="#f5f5f5",
        header_bg_color="#ffffff",
        header_text_color="#0a0a0a",
        accent_color="#1FBF62",
        body_bg_color="#ffffff",
        body_text_color="#222222",
        cta_bg_color="#0a0a0a",
        cta_text_color="#ffffff",
        footer_bg_color="#f0f0f0",
        footer_text_color="#555555",
    ).model_dump(mode="json"),
    "bold_promo": BroadcastTemplateConfig(
        outer_bg_color="#111111",
        header_bg_color="#0a0a0a",
        header_text_color="#ffffff",
        accent_color="#1FBF62",
        header_badge="PROMO",
        header_align=BroadcastAlignment.center,
        heading_size=40,
        body_bg_color="#ffffff",
        body_text_color="#1a1a1a",
        body_align=BroadcastAlignment.center,
        cta_bg_color="#1FBF62",
        cta_text_color="#0a0a0a",
        cta_border_radius=24,
        cta_align=BroadcastAlignment.center,
        cta_full_width=True,
        footer_bg_color="#0a0a0a",
    ).model_dump(mode="json"),
    "editorial_serif": BroadcastTemplateConfig(
        max_width=560,
        outer_bg_color="#ebe6dc",
        header_bg_color="#1c1917",
        header_text_color="#faf7f2",
        accent_color="#d97706",
        header_badge="DISPATCH",
        heading_size=36,
        body_bg_color="#faf7f2",
        body_text_color="#292524",
        font_size=16,
        cta_bg_color="#1c1917",
        cta_text_color="#faf7f2",
        footer_bg_color="#1c1917",
    ).model_dump(mode="json"),
}

BRAND_GUIDELINES_MD = """# Kida Email Broadcast Brand Guidelines

## Brand Identity
- **Brand**: Kida (by Litcode) — Professional Music Production Samples (loops, stem packs, drum kits, drone pads) for Afrobeat, Amapiano, Gospel, Worship, Trap, and global music producers.
- **Core Palette**:
  - Obsidian Black: `#0a0a0a` (signature dark header, CTA, footer)
  - Kida Green (Accent): `#1FBF62` (eyebrows, highlights, links, promo CTAs)
  - Warm Cream Surface: `#f2ede4` (body card background)
  - Sand Canvas: `#e8e3d9` (outer email background)
  - Ink Charcoal: `#333333` (body copy)
- **Tone**: Crisp, energetic, producer-first, no fluff. Lead with what dropped or what the offer is.

## Design Options
1. **Customizable Kida Shell (recommended for most campaigns)**:
   - Use `template` to customize colors, width (`420..720`), corner radius, `show_header`, `brand_name`, `header_badge`, `header_logo_url`, `eyebrow`, `subtitle`, `header_align`, `heading_size`, body colors/alignment/`font_size`, CTA styling/full-width, `show_footer`, `footer_tagline`, `footer_note`, and `preheader`.
   - Use `font_family`: `"sans"`, `"serif"`, or `"mono"`.
   - Write rich copy in `body_html` (`<strong>`, `<em>`, `<u>`, `<s>`, `<h1>`-`<h4>`, `<ul>`, `<ol>`, `<li>`, `<blockquote>`, `<a>`, `<span>` with safe inline styles).
   - Attach up to 12 `images` with `placement` (`hero`, `top`, `after_paragraph`, `bottom`), `layout` (`full` or `grid` for 2-column rows), `position`, `caption`, and `link_url`.
2. **Full Custom HTML Mode (`custom_html`)**:
   - For bespoke table-based HTML layouts that bypass the default shell.
   - Use inline CSS and `<table>` layouts (Gmail & Outlook strip `<style>` blocks and flexbox/grid).
   - Include `<a href="{{unsubscribe_url}}">Unsubscribe</a>` (or one will be appended automatically).
   - No `<script>`, `<iframe>`, `<svg>`, `data:` URIs, or JS event handlers — the backend sanitizes all HTML before delivery.

## Recommended Workflow
1. Call `get_template_defaults` to inspect defaults and presets (`kida_dark`, `minimal_light`, `bold_promo`, `editorial_serif`).
2. Call `render_email_preview` to verify your sanitized HTML and auto-generated plain text.
3. Call `create_broadcast_draft` (or `update_broadcast_draft`) to save the design directly to Kida's Admin Drafts.
4. Optionally call `send_broadcast_test_email` if the user gives you their email address for an inbox check.
"""


# ── Tool argument schemas ────────────────────────────────────────────────────

class _EmptyArgs(BaseModel):
    pass


class _UpdateDraftArgs(BroadcastDraftUpdate):
    draft_id: uuid.UUID = Field(description="UUID of the draft broadcast to update.")


class _ListBroadcastsArgs(BaseModel):
    status: BroadcastStatus | None = Field(
        default=BroadcastStatus.draft,
        description="Filter by 'draft' or 'sent'. Omit or pass null for both.",
    )
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=50)


class _BroadcastIdArgs(BaseModel):
    broadcast_id: uuid.UUID = Field(description="UUID of the broadcast.")


class _DeleteDraftArgs(BaseModel):
    draft_id: uuid.UUID = Field(description="UUID of the draft broadcast to delete.")


class _CountRecipientsArgs(BaseModel):
    audience: BroadcastAudience = Field(
        default=BroadcastAudience.all,
        description="'all', 'users', or 'subscribers'.",
    )


class _SendTestEmailArgs(BaseModel):
    to: EmailStr = Field(description="Single destination email address for the [Preview] test email.")
    draft_id: uuid.UUID | None = Field(
        default=None,
        description="Optional saved draft UUID to preview. If omitted, provide subject + body/body_html/custom_html.",
    )
    subject: str | None = Field(default=None, max_length=200)
    heading: str | None = Field(default=None, max_length=120)
    body: str = Field(default="", max_length=5000)
    body_html: str | None = Field(default=None, max_length=50000)
    custom_html: str | None = Field(default=None, max_length=100000)
    font_family: BroadcastFontFamily = BroadcastFontFamily.sans
    template: BroadcastTemplateConfig | None = None
    image_url: str | None = Field(default=None, max_length=1000)
    images: list[dict] = Field(default_factory=list, max_length=12)
    cta_label: str | None = Field(default=None, max_length=60)
    cta_url: str | None = Field(default=None, max_length=500)
    audience: BroadcastAudience = BroadcastAudience.all


class _PresignImageArgs(BaseModel):
    content_type: str = Field(
        description="Image MIME type: image/jpeg, image/png, image/gif, or image/webp."
    )
    filename: str | None = Field(default=None, max_length=255)
    file_size: int | None = Field(default=None, ge=1, description="Optional size in bytes (max 5 MB).")


class _UpdatePushDraftArgs(PushDraftUpdate):
    draft_id: uuid.UUID = Field(description="UUID of the push notification draft to update.")


class _ListPushBroadcastsArgs(BaseModel):
    status: PushBroadcastStatusEnum | None = Field(
        default=PushBroadcastStatusEnum.draft,
        description="Filter by 'draft' or 'sent'. Omit or pass null for both.",
    )
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=50)


class _PushBroadcastIdArgs(BaseModel):
    broadcast_id: uuid.UUID = Field(description="UUID of the push broadcast.")


class _DeletePushDraftArgs(BaseModel):
    draft_id: uuid.UUID = Field(description="UUID of the push draft to delete.")


class _SendPushDraftArgs(BaseModel):
    draft_id: uuid.UUID = Field(description="UUID of the saved push notification draft to send.")
    confirm: bool = Field(
        default=False,
        description=(
            "Must be true. Set it only after the user has explicitly approved sending this "
            "draft to its full audience; a sent push cannot be recalled or re-sent."
        ),
    )


class _SendPushTestArgs(BaseModel):
    user_id: uuid.UUID = Field(description="UUID of the single Kida user whose devices receive the test push.")
    draft_id: uuid.UUID | None = Field(
        default=None,
        description="Optional saved push draft UUID to preview. If omitted, provide title + message.",
    )
    title: str | None = Field(default=None, max_length=200)
    message: str | None = Field(default=None, max_length=2000)
    image_url: str | None = Field(default=None, max_length=1000)
    data: dict[str, Any] | None = None

    @field_validator("image_url", mode="before")
    @classmethod
    def validate_image_url(cls, value):
        return _normalize_image_url(value)


def _tool_spec(name: str, description: str, model: type[BaseModel]) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": model.model_json_schema(),
    }


TOOLS: list[dict] = [
    _tool_spec(
        "get_template_defaults",
        "Get Kida's default broadcast template theme, named theme presets (kida_dark, minimal_light, bold_promo, editorial_serif), and allowed enum values.",
        _EmptyArgs,
    ),
    _tool_spec(
        "render_email_preview",
        "Render a broadcast design (Kida template or custom_html) into sanitized HTML and plain text without sending any email or saving to the database.",
        BroadcastDraftCreate,
    ),
    _tool_spec(
        "create_broadcast_draft",
        "Save a new customized email broadcast as a draft in Kida so an admin can review and send it from the Admin dashboard.",
        BroadcastDraftCreate,
    ),
    _tool_spec(
        "update_broadcast_draft",
        "Update an existing saved email broadcast draft (partial update; pass null to clear optional fields). Cannot edit already-sent broadcasts.",
        _UpdateDraftArgs,
    ),
    _tool_spec(
        "list_broadcast_drafts",
        "List saved broadcast drafts (or sent broadcast history) ordered newest updated first.",
        _ListBroadcastsArgs,
    ),
    _tool_spec(
        "get_broadcast",
        "Fetch the full details (copy, template config, images, custom_html) of a single saved draft or sent broadcast.",
        _BroadcastIdArgs,
    ),
    _tool_spec(
        "delete_broadcast_draft",
        "Delete an unwanted broadcast draft. Already-sent broadcasts cannot be deleted.",
        _DeleteDraftArgs,
    ),
    _tool_spec(
        "send_broadcast_test_email",
        "Send a single [Preview] test email to one address, either from a saved draft_id or an ad-hoc broadcast payload. Never sends to the full audience.",
        _SendTestEmailArgs,
    ),
    _tool_spec(
        "count_broadcast_recipients",
        "Count how many active recipients a broadcast audience ('all', 'users', or 'subscribers') would reach without sending anything.",
        _CountRecipientsArgs,
    ),
    _tool_spec(
        "presign_broadcast_image_upload",
        "Generate a 10-minute presigned PUT URL to upload a broadcast banner/inline image (JPEG, PNG, GIF, WebP; max 5 MB) and obtain its permanent public_url.",
        _PresignImageArgs,
    ),
    _tool_spec(
        "create_push_draft",
        "Save a new push notification as a draft in Kida Admin (target_type: broadcast, segment, user, or users) so an admin can review and send it.",
        PushDraftCreate,
    ),
    _tool_spec(
        "update_push_draft",
        "Update an existing saved push notification draft (partial update). Cannot edit already-sent push notifications.",
        _UpdatePushDraftArgs,
    ),
    _tool_spec(
        "list_push_drafts",
        "List saved push notification drafts (or sent push history), newest updated first.",
        _ListPushBroadcastsArgs,
    ),
    _tool_spec(
        "get_push_broadcast",
        "Fetch full details of a single push notification draft or sent record.",
        _PushBroadcastIdArgs,
    ),
    _tool_spec(
        "delete_push_draft",
        "Delete an unwanted push notification draft. Already-sent push notifications cannot be deleted.",
        _DeletePushDraftArgs,
    ),
    _tool_spec(
        "send_push_test",
        "Send a single test push notification to one user's devices (from a saved draft_id or an ad-hoc "
        "title + message). Does not mark any draft as sent and never reaches other users.",
        _SendPushTestArgs,
    ),
    _tool_spec(
        "send_push_draft",
        "Send a saved push notification draft to its audience via OneSignal (target_type broadcast = every "
        "subscribed device, segment, user, or users) and mark it sent. Requires confirm: true, which you "
        "may set only after the user explicitly approves this send. Irreversible: a sent push cannot be "
        "recalled, edited, or re-sent.",
        _SendPushDraftArgs,
    ),
]

RESOURCES: list[dict] = [
    {
        "uri": "kida://email/brand-guidelines",
        "name": "Kida Email Brand Guidelines",
        "description": "Kida's colors, typography, voice, template customization rules, and email HTML best practices.",
        "mimeType": "text/markdown",
    },
    {
        "uri": "kida://email/template-schema",
        "name": "Broadcast Template JSON Schema",
        "description": "Exact JSON Schema for BroadcastDraftCreate, BroadcastTemplateConfig, and BroadcastImage.",
        "mimeType": "application/json",
    },
]

PROMPTS: list[dict] = [
    {
        "name": "design_email_broadcast",
        "description": "Design a customized Kida email broadcast template and save it as a draft for admin review.",
        "arguments": [
            {
                "name": "campaign_goal",
                "description": "What this email is announcing or promoting (e.g. '40% weekend sale on Afrobeat stem packs').",
                "required": True,
            },
            {
                "name": "style",
                "description": "Optional visual direction or preset (kida_dark, minimal_light, bold_promo, editorial_serif, or custom).",
                "required": False,
            },
            {
                "name": "audience",
                "description": "Target audience: all, users, or subscribers (default: all).",
                "required": False,
            },
        ],
    }
]


# ── Helpers ──────────────────────────────────────────────────────────────────

def _dump_broadcast(row) -> dict:
    return BroadcastResponse.model_validate(row).model_dump(mode="json")


def _dump_push_broadcast(row) -> dict:
    return PushBroadcastResponse.model_validate(row).model_dump(mode="json")


def _render_from_payload(payload: BroadcastDraftCreate | BroadcastPreviewRequest) -> dict:
    kwargs: dict[str, Any] = {
        "image_url": payload.image_url,
        "body_html": payload.body_html,
        "custom_html": payload.custom_html,
        "images": [img.model_dump(mode="json") for img in payload.images] or None,
        "font_family": payload.font_family.value,
        "template": payload.template.model_dump(mode="json") if payload.template else None,
    }
    html = email_service.broadcast_html(
        payload.subject, payload.body, payload.heading, payload.cta_label, payload.cta_url,
        **kwargs,
    )
    text = email_service.broadcast_text(
        payload.subject, payload.body, payload.heading, payload.cta_label, payload.cta_url,
        **kwargs,
    )
    return {"html": html, "text": text}


def _format_validation_error(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ()))
        parts.append(f"{loc}: {err['msg']}" if loc else err["msg"])
    return "; ".join(parts)


async def _execute_tool(
    name: str,
    arguments: dict[str, Any],
    db: AsyncSession,
    admin_id: uuid.UUID | None,
) -> dict[str, Any]:
    if name == "get_template_defaults":
        return {
            "defaults": BroadcastTemplateConfig().model_dump(mode="json"),
            "presets": THEME_PRESETS,
            "font_families": [f.value for f in BroadcastFontFamily],
            "alignments": [a.value for a in BroadcastAlignment],
            "image_placements": [p.value for p in BroadcastImagePlacement],
            "image_layouts": [l.value for l in BroadcastImageLayout],
            "audiences": [a.value for a in BroadcastAudience],
        }

    if name == "render_email_preview":
        payload = BroadcastDraftCreate.model_validate(arguments)
        return _render_from_payload(payload)

    if name == "create_broadcast_draft":
        payload = BroadcastDraftCreate.model_validate(arguments)
        row = await broadcast_service.create_draft(db, payload, admin_id)
        return {"draft": _dump_broadcast(row), "message": "Draft saved to Kida Admin"}

    if name == "update_broadcast_draft":
        raw = dict(arguments)
        draft_id_raw = raw.pop("draft_id", None)
        if not draft_id_raw:
            raise AppError("draft_id is required", status_code=422)
        try:
            draft_id = uuid.UUID(str(draft_id_raw))
        except ValueError:
            raise AppError("draft_id must be a valid UUID", status_code=422)
        update = BroadcastDraftUpdate.model_validate(raw)
        row = await broadcast_service.update_draft(db, draft_id, update)
        return {"draft": _dump_broadcast(row), "message": "Draft updated"}

    if name == "list_broadcast_drafts":
        args = _ListBroadcastsArgs.model_validate(arguments)
        rows, total = await broadcast_service.list_broadcasts(
            db, status=args.status, page=args.page, page_size=args.page_size
        )
        return {
            "items": [_dump_broadcast(r) for r in rows],
            "total": total,
            "page": args.page,
            "page_size": args.page_size,
        }

    if name == "get_broadcast":
        args = _BroadcastIdArgs.model_validate(arguments)
        row = await broadcast_service.get_broadcast(db, args.broadcast_id)
        return {"broadcast": _dump_broadcast(row)}

    if name == "delete_broadcast_draft":
        args = _DeleteDraftArgs.model_validate(arguments)
        await broadcast_service.delete_draft(db, args.draft_id)
        return {"deleted": True, "draft_id": str(args.draft_id)}

    if name == "count_broadcast_recipients":
        args = _CountRecipientsArgs.model_validate(arguments)
        total = await broadcast_service.count_recipients(db, args.audience)
        return {"audience": args.audience.value, "recipients": total}

    if name == "presign_broadcast_image_upload":
        args = _PresignImageArgs.model_validate(arguments)
        res = await upload_presign_service.create_presigned_upload(
            PresignUploadRequest(
                purpose=UploadPurpose.broadcast_image,
                content_type=args.content_type,
                filename=args.filename,
                file_size=args.file_size,
            )
        )
        return res.model_dump(mode="json")

    if name == "send_broadcast_test_email":
        args = _SendTestEmailArgs.model_validate(arguments)
        if args.draft_id is not None:
            row = await broadcast_service.get_broadcast(db, args.draft_id)
            validated = broadcast_service.validate_for_send(row)
            preview = BroadcastPreviewRequest(
                to=args.to, **validated.model_dump(mode="python")
            )
        else:
            raw = args.model_dump(exclude={"draft_id"}, mode="python")
            preview = BroadcastPreviewRequest.model_validate(raw)

        rendered = _render_from_payload(preview)
        await email_service.send_email(
            to=preview.to,
            subject=f"[Preview] {preview.subject}",
            html=rendered["html"],
            text=rendered["text"],
        )
        total = await broadcast_service.count_recipients(db, preview.audience)
        return {
            "sent_to": preview.to,
            "subject": f"[Preview] {preview.subject}",
            "audience": preview.audience.value,
            "would_reach": total,
        }

    if name == "create_push_draft":
        payload = PushDraftCreate.model_validate(arguments)
        row = await push_broadcast_service.create_draft(db, payload, admin_id)
        return {"draft": _dump_push_broadcast(row), "message": "Push draft saved to Kida Admin"}

    if name == "update_push_draft":
        raw = dict(arguments)
        draft_id_raw = raw.pop("draft_id", None)
        if not draft_id_raw:
            raise AppError("draft_id is required", status_code=422)
        try:
            draft_id = uuid.UUID(str(draft_id_raw))
        except ValueError:
            raise AppError("draft_id must be a valid UUID", status_code=422)
        update = PushDraftUpdate.model_validate(raw)
        row = await push_broadcast_service.update_draft(db, draft_id, update)
        return {"draft": _dump_push_broadcast(row), "message": "Push draft updated"}

    if name == "list_push_drafts":
        args = _ListPushBroadcastsArgs.model_validate(arguments)
        rows, total = await push_broadcast_service.list_broadcasts(
            db, status=args.status, page=args.page, page_size=args.page_size
        )
        return {
            "items": [_dump_push_broadcast(r) for r in rows],
            "total": total,
            "page": args.page,
            "page_size": args.page_size,
        }

    if name == "get_push_broadcast":
        args = _PushBroadcastIdArgs.model_validate(arguments)
        row = await push_broadcast_service.get_broadcast(db, args.broadcast_id)
        return {"broadcast": _dump_push_broadcast(row)}

    if name == "delete_push_draft":
        args = _DeletePushDraftArgs.model_validate(arguments)
        await push_broadcast_service.delete_draft(db, args.draft_id)
        return {"deleted": True, "draft_id": str(args.draft_id)}

    if name == "send_push_test":
        args = _SendPushTestArgs.model_validate(arguments)
        if args.draft_id is not None:
            draft = await push_broadcast_service.get_broadcast(db, args.draft_id)
            title, message = draft.title, draft.message
            image_url, data = draft.image_url, draft.data
        else:
            title, message = args.title, args.message
            image_url, data = args.image_url, args.data
        if not (title or "").strip() or not (message or "").strip():
            raise AppError("title and message are required for a test push", status_code=422)

        user = await db.get(User, args.user_id)
        if user is None:
            raise NotFoundError("User not found")
        subscription_id = user.onesignal_player_id
        # Release the DB connection before the network call to OneSignal.
        await db.commit()
        result = await onesignal_service.send_to_user(
            str(user.id),
            title=f"[Test] {title}",
            message=message,
            data=data,
            image_url=image_url,
            subscription_id=subscription_id,
        )
        if result["unreachable"]:
            raise NotFoundError("User has no device subscribed to push")
        return {
            "sent_to_user_id": str(args.user_id),
            "title": f"[Test] {title}",
            "message": message,
            "draft_id": str(args.draft_id) if args.draft_id else None,
        }

    if name == "send_push_draft":
        args = _SendPushDraftArgs.model_validate(arguments)
        if not args.confirm:
            raise AppError(
                "Sending a push notification is irreversible. Ask the user to approve sending this "
                "draft, then call send_push_draft again with confirm: true.",
                status_code=422,
            )
        row, unreachable = await push_broadcast_service.send_draft(db, args.draft_id)
        result: dict[str, Any] = {
            "broadcast": _dump_push_broadcast(row),
            "message": "Push notification sent",
        }
        if unreachable:
            result["unreachable_user_ids"] = unreachable
        return result

    raise KeyError(name)


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


async def handle_jsonrpc_message(
    msg: Any,
    db: AsyncSession,
    admin_id: uuid.UUID | None,
) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 request/notification. Returns None for notifications."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _jsonrpc_error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")

    method: str = msg["method"]
    params = msg.get("params") or {}
    is_notification = "id" not in msg
    req_id = msg.get("id")

    if is_notification:
        # e.g. notifications/initialized, notifications/cancelled
        return None

    if not isinstance(params, dict):
        return _jsonrpc_error(req_id, -32602, "Params must be a JSON object")

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = (
            requested
            if requested in SUPPORTED_PROTOCOL_VERSIONS
            else SUPPORTED_PROTOCOL_VERSIONS[0]
        )
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                "serverInfo": SERVER_INFO,
                "instructions": SERVER_INSTRUCTIONS,
            },
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": TOOLS})

    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(tool_name, str) or not isinstance(arguments, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: 'name' (string) and 'arguments' (object) required")
        try:
            data = await _execute_tool(tool_name, arguments, db, admin_id)
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps(data, indent=2)}],
                    "structuredContent": data,
                    "isError": False,
                },
            )
        except KeyError:
            return _jsonrpc_error(req_id, -32602, f"Unknown tool: {tool_name}")
        except ValidationError as exc:
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": f"Validation error: {_format_validation_error(exc)}"}],
                    "isError": True,
                },
            )
        except AppError as exc:
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": exc.message}],
                    "isError": True,
                },
            )

    if method == "resources/list":
        return _jsonrpc_result(req_id, {"resources": RESOURCES})

    if method == "resources/read":
        uri = params.get("uri")
        if uri == "kida://email/brand-guidelines":
            return _jsonrpc_result(
                req_id,
                {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": "text/markdown",
                            "text": BRAND_GUIDELINES_MD,
                        }
                    ]
                },
            )
        if uri == "kida://email/template-schema":
            schema_doc = {
                "BroadcastDraftCreate": BroadcastDraftCreate.model_json_schema(),
                "BroadcastTemplateConfig": BroadcastTemplateConfig.model_json_schema(),
            }
            return _jsonrpc_result(
                req_id,
                {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": "application/json",
                            "text": json.dumps(schema_doc, indent=2),
                        }
                    ]
                },
            )
        return _jsonrpc_error(req_id, -32002, f"Resource not found: {uri}")

    if method == "prompts/list":
        return _jsonrpc_result(req_id, {"prompts": PROMPTS})

    if method == "prompts/get":
        prompt_name = params.get("name")
        if prompt_name != "design_email_broadcast":
            return _jsonrpc_error(req_id, -32602, f"Unknown prompt: {prompt_name}")
        p_args = params.get("arguments") or {}
        goal = p_args.get("campaign_goal") or "an announcement to Kida users"
        style = p_args.get("style") or "kida_dark"
        audience = p_args.get("audience") or "all"
        prompt_text = (
            f"Design a polished, customized Kida email broadcast for: {goal}.\n"
            f"- Visual style/preset preference: {style}\n"
            f"- Target audience: {audience}\n\n"
            "Steps:\n"
            "1. Read `kida://email/brand-guidelines` and call `get_template_defaults`.\n"
            "2. Craft a compelling subject, preheader, heading, eyebrow/badge, rich `body_html` "
            "(using bold, italic, lists, and clear hierarchy), CTA button, and customized `template` theme.\n"
            "3. Call `render_email_preview` to inspect the sanitized HTML and plain-text output.\n"
            "4. Call `create_broadcast_draft` to save the finished email as a draft in Kida Admin, "
            "and report back the draft ID and summary so the admin can review and send it."
        )
        return _jsonrpc_result(
            req_id,
            {
                "description": PROMPTS[0]["description"],
                "messages": [
                    {
                        "role": "user",
                        "content": {"type": "text", "text": prompt_text},
                    }
                ],
            },
        )

    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")
