"""Tests for admin MCP access key generation, usage tracking, rotation, revocation, and deletion."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.user import User, UserRole
from app.services.auth_service import create_access_token, hash_password

KEYS_URL = "/api/v1/admin/mcp-keys"
MCP_URL = "/mcp"


async def _make_user(db, role=UserRole.admin):
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4().hex}@test.com",
        password_hash=await hash_password("x"),
        full_name="Admin",
        role=role,
        is_verified=True,
    )
    db.add(user)
    await db.commit()
    return user


def _headers(user):
    return {"Authorization": f"Bearer {create_access_token(str(user.id), user.role.value)}"}


def _mcp_ping(raw_key: str) -> tuple[dict, dict]:
    return (
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"Authorization": f"Bearer {raw_key}"},
    )


@pytest.mark.asyncio
async def test_mcp_keys_require_admin(client, db_session):
    assert (await client.get(KEYS_URL)).status_code == 403
    assert (await client.post(KEYS_URL, json={"name": "Nope"})).status_code == 403

    producer = await _make_user(db_session, role=UserRole.producer)
    assert (await client.get(KEYS_URL, headers=_headers(producer))).status_code == 403
    assert (
        await client.post(KEYS_URL, json={"name": "Nope"}, headers=_headers(producer))
    ).status_code == 403


@pytest.mark.asyncio
async def test_generate_use_list_update_rotate_revoke_and_delete_mcp_key(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    headers = _headers(admin)

    # 1. Generate a key
    created = await client.post(
        KEYS_URL,
        json={"name": "Claude Desktop", "description": "Marketing team", "expires_in_days": 30},
        headers=headers,
    )
    assert created.status_code == 201
    data = created.json()["data"]
    raw_key = data["key"]
    key_id = data["id"]
    assert raw_key.startswith("kida_mcp_")
    assert data["key_prefix"] == raw_key[:17]
    assert data["status"] == "active"
    assert data["is_active"] is True
    assert data["expires_at"] is not None
    assert data["mcp_url"].endswith("/mcp")
    assert data["mcp_config"]["mcpServers"]["kida-email"]["headers"]["Authorization"] == f"Bearer {raw_key}"

    # 2. List & get never expose the raw secret or hash
    listed = await client.get(KEYS_URL, headers=headers)
    assert listed.status_code == 200
    assert listed.json()["data"]["total"] == 1
    item = listed.json()["data"]["items"][0]
    assert item["id"] == key_id
    assert "key" not in item
    assert "key_hash" not in item

    # 3. Authenticate /mcp with the generated key & verify usage tracking + draft attribution
    ping_body, mcp_headers = _mcp_ping(raw_key)
    ping = await client.post(MCP_URL, json=ping_body, headers=mcp_headers)
    assert ping.status_code == 200
    assert ping.json() == {"jsonrpc": "2.0", "id": 1, "result": {}}

    # Create a draft via MCP using this key — created_by should be the admin who created the key
    draft_resp = await client.post(
        MCP_URL,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "create_broadcast_draft",
                "arguments": {"subject": "Via DB MCP Key", "body": "Hello!"},
            },
        },
        headers=mcp_headers,
    )
    assert draft_resp.status_code == 200
    assert draft_resp.json()["result"]["structuredContent"]["draft"]["created_by"] == str(admin.id)

    inspected = (await client.get(f"{KEYS_URL}/{key_id}", headers=headers)).json()["data"]
    assert inspected["usage_count"] == 2
    assert inspected["last_used_at"] is not None

    # 4. Update metadata (name, description)
    updated = await client.patch(
        f"{KEYS_URL}/{key_id}",
        json={"name": "Claude Marketing", "description": None},
        headers=headers,
    )
    assert updated.status_code == 200
    assert updated.json()["data"]["name"] == "Claude Marketing"
    assert updated.json()["data"]["description"] is None

    # 5. Rotate key — old secret stops working immediately, new secret works
    rotated = await client.post(f"{KEYS_URL}/{key_id}/rotate", headers=headers)
    assert rotated.status_code == 200
    new_key = rotated.json()["data"]["key"]
    assert new_key != raw_key
    assert new_key.startswith("kida_mcp_")

    old_body, old_hdrs = _mcp_ping(raw_key)
    assert (await client.post(MCP_URL, json=old_body, headers=old_hdrs)).status_code == 401
    new_body, new_hdrs = _mcp_ping(new_key)
    assert (await client.post(MCP_URL, json=new_body, headers=new_hdrs)).status_code == 200

    # 6. Revoke key — immediately rejected with clear error; cannot rotate a revoked key
    revoked = await client.post(f"{KEYS_URL}/{key_id}/revoke", headers=headers)
    assert revoked.status_code == 200
    assert revoked.json()["data"]["status"] == "revoked"
    assert revoked.json()["data"]["is_active"] is False
    assert revoked.json()["data"]["revoked_at"] is not None

    blocked = await client.post(MCP_URL, json=new_body, headers=new_hdrs)
    assert blocked.status_code == 401
    assert "revoked" in blocked.json()["error"]["message"].lower()

    assert (await client.post(f"{KEYS_URL}/{key_id}/rotate", headers=headers)).status_code == 409

    # Filtering by active=true / active=false works
    assert (await client.get(f"{KEYS_URL}?active=true", headers=headers)).json()["data"]["total"] == 0
    assert (await client.get(f"{KEYS_URL}?active=false", headers=headers)).json()["data"]["total"] == 1

    # 7. Delete key permanently
    deleted = await client.delete(f"{KEYS_URL}/{key_id}", headers=headers)
    assert deleted.status_code == 200
    assert (await client.get(f"{KEYS_URL}/{key_id}", headers=headers)).status_code == 404


@pytest.mark.asyncio
async def test_expired_mcp_key_is_rejected_and_reported_as_expired(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    headers = _headers(admin)

    created = await client.post(KEYS_URL, json={"name": "Short-lived"}, headers=headers)
    key_id = created.json()["data"]["id"]
    raw_key = created.json()["data"]["key"]

    # Set expires_at in the past
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    patched = await client.patch(
        f"{KEYS_URL}/{key_id}", json={"expires_at": past}, headers=headers
    )
    assert patched.status_code == 200
    assert patched.json()["data"]["status"] == "expired"

    body, mcp_headers = _mcp_ping(raw_key)
    resp = await client.post(MCP_URL, json=body, headers=mcp_headers)
    assert resp.status_code == 401
    assert "expired" in resp.json()["error"]["message"].lower()
