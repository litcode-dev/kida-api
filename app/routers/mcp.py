"""Remote Streamable HTTP MCP server endpoint (`/mcp`).

Share `https://<your-api-host>/mcp` with any MCP-compatible AI agent (Claude,
Cursor, ChatGPT, Codex, Antigravity, etc.) along with either:
- `Authorization: Bearer <MCP_API_KEY>` (or `X-MCP-API-Key: <MCP_API_KEY>`), or
- `Authorization: Bearer <admin_access_token>` (admin / super_admin JWT).

Implements the stateless JSON-RPC 2.0 Streamable HTTP transport (`POST /mcp`).
"""
import secrets
import uuid

import structlog
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.exceptions import AppError, UnauthorizedError
from app.middleware.auth_middleware import authenticate_token, get_redis
from app.middleware.rate_limit import limiter
from app.models.user import ADMIN_ROLES
from app.services import mcp_broadcast_service, mcp_key_service

log = structlog.get_logger()

router = APIRouter(tags=["mcp"])


async def _authenticate_mcp(
    request: Request,
    db: AsyncSession,
    redis: Redis,
) -> uuid.UUID | None:
    """Validate MCP caller credentials. Returns admin user_id (or None for static MCP_API_KEY)."""
    token: str | None = None
    auth_header = request.headers.get("authorization", "")
    scheme, _, credentials = auth_header.partition(" ")
    if scheme.lower() == "bearer" and credentials.strip():
        token = credentials.strip()
    elif request.headers.get("x-mcp-api-key", "").strip():
        token = request.headers["x-mcp-api-key"].strip()

    if not token:
        raise UnauthorizedError("Missing MCP credentials")

    configured_key = (get_settings().mcp_api_key or "").strip()
    if configured_key and secrets.compare_digest(token, configured_key):
        return None

    # Check admin-generated database MCP access keys (tracks usage & enforces revoke/expiry).
    db_key = await mcp_key_service.authenticate_key(db, token)
    if db_key is not None:
        return db_key.created_by

    # Fall back to standard admin JWT authentication.
    user = await authenticate_token(token, db, redis)
    if user.role not in ADMIN_ROLES:
        raise UnauthorizedError("Admin access required for MCP server")
    return user.id


@router.post(
    "/mcp",
    summary="Kida Email Broadcast MCP Server (Streamable HTTP)",
    description=(
        "Remote Model Context Protocol (MCP) JSON-RPC 2.0 endpoint for AI agents "
        "to design, preview, and save customized Kida email broadcast drafts, and to "
        "draft, test, and send push notifications (sending requires `confirm: true`).\n\n"
        "Authenticate with `Authorization: Bearer <MCP_API_KEY>` (or `X-MCP-API-Key`) "
        "or an admin JWT (`Authorization: Bearer <access_token>`)."
    ),
    responses={
        200: {"description": "JSON-RPC 2.0 response"},
        202: {"description": "JSON-RPC 2.0 notification accepted"},
        401: {"description": "Missing or invalid MCP credentials"},
    },
)
@limiter.limit("120/minute")
async def mcp_endpoint(
    request: Request,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    try:
        admin_id = await _authenticate_mcp(request, db, redis)
    except AppError as exc:
        return JSONResponse(
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": exc.message}},
        )

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
        )

    if isinstance(payload, list):
        if not payload:
            return JSONResponse(
                status_code=400,
                content={"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
            )
        responses = []
        for item in payload:
            resp = await mcp_broadcast_service.handle_jsonrpc_message(item, db, admin_id)
            if resp is not None:
                responses.append(resp)
        if not responses:
            return Response(status_code=202)
        return JSONResponse(content=responses)

    resp = await mcp_broadcast_service.handle_jsonrpc_message(payload, db, admin_id)
    if resp is None:
        return Response(status_code=202)
    return JSONResponse(content=resp)


@router.get("/mcp", include_in_schema=False)
async def mcp_get_not_allowed():
    """Stateless Streamable HTTP server — clients use POST /mcp."""
    return Response(status_code=405, headers={"Allow": "POST, DELETE"})


@router.delete("/mcp", include_in_schema=False)
async def mcp_delete_session():
    """Accept session-teardown requests cleanly per MCP Streamable HTTP spec."""
    return Response(status_code=204)
