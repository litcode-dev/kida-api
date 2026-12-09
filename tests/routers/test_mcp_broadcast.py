"""Tests for the remote Streamable HTTP MCP server (/mcp) for email broadcast design."""
import uuid
from unittest.mock import MagicMock, patch

import pytest

from app.models.user import User, UserRole
from app.services.auth_service import create_access_token, hash_password

MCP_URL = "/mcp"
TEST_MCP_KEY = "test-mcp-secret-key-0123456789"


async def _make_user(db, role=UserRole.admin, email=None):
    user = User(
        id=uuid.uuid4(),
        email=email or f"{uuid.uuid4().hex}@test.com",
        password_hash=await hash_password("x"),
        full_name="Admin",
        role=role,
        is_verified=True,
    )
    db.add(user)
    await db.commit()
    return user


def _jwt_headers(user):
    return {"Authorization": f"Bearer {create_access_token(str(user.id), user.role.value)}"}


def _key_headers(key=TEST_MCP_KEY):
    return {"Authorization": f"Bearer {key}"}


def _rpc(method: str, params: dict | None = None, req_id: int | None = 1) -> dict:
    msg: dict = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    if req_id is not None:
        msg["id"] = req_id
    return msg


# ── Authentication ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_mcp_rejects_missing_invalid_and_non_admin_credentials(client, db_session, monkeypatch):
    monkeypatch.setattr("app.routers.mcp.get_settings", lambda: MagicMock(mcp_api_key=TEST_MCP_KEY))

    assert (await client.post(MCP_URL, json=_rpc("ping"))).status_code == 401
    assert (
        await client.post(MCP_URL, json=_rpc("ping"), headers=_key_headers("wrong-key"))
    ).status_code == 401

    producer = await _make_user(db_session, role=UserRole.producer)
    assert (
        await client.post(MCP_URL, json=_rpc("ping"), headers=_jwt_headers(producer))
    ).status_code == 401


@pytest.mark.asyncio
async def test_mcp_accepts_static_key_x_header_and_admin_jwt(client, db_session, monkeypatch):
    monkeypatch.setattr("app.routers.mcp.get_settings", lambda: MagicMock(mcp_api_key=TEST_MCP_KEY))
    admin = await _make_user(db_session, role=UserRole.admin)

    r1 = await client.post(MCP_URL, json=_rpc("ping"), headers=_key_headers())
    assert r1.status_code == 200 and r1.json() == {"jsonrpc": "2.0", "id": 1, "result": {}}

    r2 = await client.post(MCP_URL, json=_rpc("ping"), headers={"X-MCP-API-Key": TEST_MCP_KEY})
    assert r2.status_code == 200

    r3 = await client.post(MCP_URL, json=_rpc("ping"), headers=_jwt_headers(admin))
    assert r3.status_code == 200


# ── Protocol handshake, notifications, resources, prompts ────────────────────

@pytest.mark.asyncio
async def test_mcp_protocol_lifecycle_resources_and_prompts(client, monkeypatch):
    monkeypatch.setattr("app.routers.mcp.get_settings", lambda: MagicMock(mcp_api_key=TEST_MCP_KEY))
    headers = _key_headers()

    # Initialize handshake
    init = await client.post(
        MCP_URL,
        json=_rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}}),
        headers=headers,
    )
    assert init.status_code == 200
    result = init.json()["result"]
    assert result["protocolVersion"] == "2025-03-26"
    assert result["serverInfo"]["name"] == "kida-email-broadcast-mcp"
    assert set(result["capabilities"]) == {"tools", "resources", "prompts"}

    # Notification returns 202 with empty body
    notif = await client.post(
        MCP_URL,
        json=_rpc("notifications/initialized", req_id=None),
        headers=headers,
    )
    assert notif.status_code == 202
    assert notif.content == b""

    # GET returns 405, DELETE returns 204
    assert (await client.get(MCP_URL)).status_code == 405
    assert (await client.delete(MCP_URL)).status_code == 204

    # Tools list deliberately does NOT expose a mass-send tool
    tools_resp = await client.post(MCP_URL, json=_rpc("tools/list"), headers=headers)
    tool_names = {t["name"] for t in tools_resp.json()["result"]["tools"]}
    assert "create_broadcast_draft" in tool_names
    assert "render_email_preview" in tool_names
    assert "send_broadcast_test_email" in tool_names
    assert "send_broadcast" not in tool_names
    assert "send_broadcast_draft" not in tool_names

    # Resources
    res_list = await client.post(MCP_URL, json=_rpc("resources/list"), headers=headers)
    uris = {r["uri"] for r in res_list.json()["result"]["resources"]}
    assert uris == {"kida://email/brand-guidelines", "kida://email/template-schema"}

    guide = await client.post(
        MCP_URL,
        json=_rpc("resources/read", {"uri": "kida://email/brand-guidelines"}),
        headers=headers,
    )
    assert "#1FBF62" in guide.json()["result"]["contents"][0]["text"]

    schema = await client.post(
        MCP_URL,
        json=_rpc("resources/read", {"uri": "kida://email/template-schema"}),
        headers=headers,
    )
    assert "BroadcastTemplateConfig" in schema.json()["result"]["contents"][0]["text"]

    # Prompts
    prompts_list = await client.post(MCP_URL, json=_rpc("prompts/list"), headers=headers)
    assert prompts_list.json()["result"]["prompts"][0]["name"] == "design_email_broadcast"

    prompt_get = await client.post(
        MCP_URL,
        json=_rpc("prompts/get", {
            "name": "design_email_broadcast",
            "arguments": {"campaign_goal": "Afrobeat drum kit drop", "style": "bold_promo"},
        }),
        headers=headers,
    )
    msg_text = prompt_get.json()["result"]["messages"][0]["content"]["text"]
    assert "Afrobeat drum kit drop" in msg_text
    assert "bold_promo" in msg_text


# ── End-to-end AI agent design workflow ──────────────────────────────────────

@pytest.mark.asyncio
async def test_mcp_agent_can_design_render_save_update_and_preview_draft(client, db_session, monkeypatch):
    monkeypatch.setattr("app.routers.mcp.get_settings", lambda: MagicMock(mcp_api_key=TEST_MCP_KEY))
    admin = await _make_user(db_session, role=UserRole.admin, email="admin@test.com")
    headers = _key_headers()

    async def call_tool(name: str, arguments: dict):
        resp = await client.post(
            MCP_URL,
            json=_rpc("tools/call", {"name": name, "arguments": arguments}),
            headers=headers,
        )
        assert resp.status_code == 200
        return resp.json()["result"]

    # 1. Inspect defaults & presets
    defaults = await call_tool("get_template_defaults", {})
    assert defaults["isError"] is False
    assert "bold_promo" in defaults["structuredContent"]["presets"]

    # 2. Check audience count
    count = await call_tool("count_broadcast_recipients", {"audience": "users"})
    assert count["structuredContent"] == {"audience": "users", "recipients": 1}

    # 3. Render live preview first
    design = {
        "subject": "New Gospel Stems Out Now",
        "heading": "FRESH GOSPEL STEMS",
        "body_html": "<p><strong>10 brand-new stems</strong> ready for Sunday.</p>",
        "font_family": "serif",
        "template": {
            "eyebrow": "NEW RELEASE",
            "accent_color": "#1FBF62",
            "cta_bg_color": "#1FBF62",
            "cta_text_color": "#0a0a0a",
            "cta_full_width": True,
        },
        "images": [
            {"url": "https://cdn.kida.test/stems.jpg", "placement": "hero", "position": 0}
        ],
        "cta_label": "Listen Now",
        "cta_url": "https://kida.app/stem-packs",
        "audience": "all",
    }
    rendered = await call_tool("render_email_preview", design)
    assert rendered["isError"] is False
    assert "FRESH GOSPEL STEMS" in rendered["structuredContent"]["html"]
    assert "NEW RELEASE" in rendered["structuredContent"]["html"]
    assert "10 brand-new stems" in rendered["structuredContent"]["text"]

    # 4. Save as draft via MCP
    created = await call_tool("create_broadcast_draft", design)
    assert created["isError"] is False
    draft_id = created["structuredContent"]["draft"]["id"]
    assert created["structuredContent"]["draft"]["status"] == "draft"

    # Draft immediately appears in the Admin REST API drafts list!
    admin_drafts = await client.get(
        "/api/v1/admin/email/broadcasts?status=draft", headers=_jwt_headers(admin)
    )
    assert admin_drafts.status_code == 200
    assert admin_drafts.json()["data"]["items"][0]["id"] == draft_id

    # 5. Refine draft via MCP update_broadcast_draft
    updated = await call_tool(
        "update_broadcast_draft",
        {"draft_id": draft_id, "heading": "SUNDAY STEMS DROP"},
    )
    assert updated["isError"] is False
    assert updated["structuredContent"]["draft"]["heading"] == "SUNDAY STEMS DROP"

    # 6. Send a single-address test preview email
    sent = []

    async def _capture(**kw):
        sent.append(kw)

    with patch("app.services.email_service.send_email", new=_capture):
        preview = await call_tool(
            "send_broadcast_test_email",
            {"draft_id": draft_id, "to": "reviewer@test.com"},
        )
    assert preview["isError"] is False
    assert preview["structuredContent"]["sent_to"] == "reviewer@test.com"
    assert len(sent) == 1
    assert sent[0]["to"] == "reviewer@test.com"
    assert "SUNDAY STEMS DROP" in sent[0]["html"]

    # 7. Validation errors return isError=True so the AI agent can self-correct
    bad = await call_tool(
        "create_broadcast_draft",
        {"subject": "Bad", "template": {"accent_color": "not-hex"}},
    )
    assert bad["isError"] is True
    assert "hex color" in bad["content"][0]["text"]

    # 8. Delete draft via MCP
    deleted = await call_tool("delete_broadcast_draft", {"draft_id": draft_id})
    assert deleted["isError"] is False
    assert deleted["structuredContent"]["deleted"] is True


@pytest.mark.asyncio
async def test_mcp_presign_broadcast_image_tool(client, monkeypatch):
    monkeypatch.setattr("app.routers.mcp.get_settings", lambda: MagicMock(mcp_api_key=TEST_MCP_KEY))
    monkeypatch.setattr(
        "app.services.upload_presign_service.get_settings",
        lambda: MagicMock(
            s3_bucket_name="kida-content",
            s3_cloudfront_url="https://cdn.kida.test",
            r2_endpoint_url="",
            r2_bucket_name="",
        ),
    )

    async def _fake_presign(key, content_type, expiry_seconds=600, *, use_r2=False, bucket=None):
        return f"https://signed.test/{bucket}/{key}"

    monkeypatch.setattr("app.services.s3_service.generate_presigned_upload_url", _fake_presign)

    resp = await client.post(
        MCP_URL,
        json=_rpc("tools/call", {
            "name": "presign_broadcast_image_upload",
            "arguments": {"content_type": "image/png", "file_size": 100_000},
        }),
        headers=_key_headers(),
    )
    assert resp.status_code == 200
    data = resp.json()["result"]["structuredContent"]
    assert data["purpose"] == "broadcast_image"
    assert data["public_url"].startswith("https://cdn.kida.test/broadcasts/images/")
