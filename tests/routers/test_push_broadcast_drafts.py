"""Tests for admin push notification drafts, sent history, and MCP push draft tools."""
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.user import User, UserRole
from app.services.auth_service import create_access_token, hash_password

PUSH_BROADCASTS = "/api/v1/push/broadcasts"


async def _make_user(db, role=UserRole.user, player_id=None):
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4().hex}@test.com",
        password_hash=await hash_password("pass"),
        full_name="Tester",
        role=role,
        onesignal_player_id=player_id,
        is_verified=True,
    )
    db.add(user)
    await db.commit()
    return user


def _headers(user):
    return {"Authorization": f"Bearer {create_access_token(str(user.id), user.role.value)}"}


@pytest.mark.asyncio
async def test_push_drafts_require_admin(client, db_session):
    assert (await client.get(PUSH_BROADCASTS)).status_code == 403
    assert (await client.post(PUSH_BROADCASTS, json={"title": "Hi"})).status_code == 403

    producer = await _make_user(db_session, role=UserRole.producer)
    assert (await client.get(PUSH_BROADCASTS, headers=_headers(producer))).status_code == 403
    assert (
        await client.post(PUSH_BROADCASTS, json={"title": "Hi"}, headers=_headers(producer))
    ).status_code == 403


@pytest.mark.asyncio
async def test_push_draft_crud_lifecycle(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    headers = _headers(admin)

    # Save an incomplete draft (title only, no message yet).
    created = await client.post(
        PUSH_BROADCASTS,
        json={
            "title": "Weekend Drop",
            "image_url": "https://cdn.kida.test/push/images/drop.png",
            "data": {"screen": "stem_packs"},
        },
        headers=headers,
    )
    assert created.status_code == 201
    draft = created.json()["data"]
    assert draft["status"] == "draft"
    assert draft["target_type"] == "broadcast"
    assert draft["title"] == "Weekend Drop"
    assert draft["message"] == ""
    assert draft["image_url"] == "https://cdn.kida.test/push/images/drop.png"
    assert draft["data"] == {"screen": "stem_packs"}
    draft_id = draft["id"]

    # Fetch single draft.
    fetched = await client.get(f"{PUSH_BROADCASTS}/{draft_id}", headers=headers)
    assert fetched.status_code == 200
    assert fetched.json()["data"]["id"] == draft_id

    # Partial update: set message, clear image_url with null, keep title and data intact.
    updated = await client.patch(
        f"{PUSH_BROADCASTS}/{draft_id}",
        json={"message": "40% off stem packs!", "image_url": None},
        headers=headers,
    )
    assert updated.status_code == 200
    data = updated.json()["data"]
    assert data["title"] == "Weekend Drop"
    assert data["message"] == "40% off stem packs!"
    assert data["image_url"] is None
    assert data["data"] == {"screen": "stem_packs"}

    # List drafts.
    listed = await client.get(f"{PUSH_BROADCASTS}?status=draft", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["data"]["total"] == 1
    assert listed.json()["data"]["items"][0]["id"] == draft_id

    # Delete draft.
    deleted = await client.delete(f"{PUSH_BROADCASTS}/{draft_id}", headers=headers)
    assert deleted.status_code == 200
    assert (await client.get(f"{PUSH_BROADCASTS}/{draft_id}", headers=headers)).status_code == 404


@pytest.mark.asyncio
async def test_incomplete_push_draft_cannot_be_sent(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    headers = _headers(admin)

    # Missing message
    d1 = (await client.post(PUSH_BROADCASTS, json={"title": "Only title"}, headers=headers)).json()["data"]["id"]
    assert (await client.post(f"{PUSH_BROADCASTS}/{d1}/send", headers=headers)).status_code == 422

    # Segment target without segment name
    d2 = (
        await client.post(
            PUSH_BROADCASTS,
            json={"target_type": "segment", "title": "Hi", "message": "Body"},
            headers=headers,
        )
    ).json()["data"]["id"]
    assert (await client.post(f"{PUSH_BROADCASTS}/{d2}/send", headers=headers)).status_code == 422

    # User target without user_ids
    d3 = (
        await client.post(
            PUSH_BROADCASTS,
            json={"target_type": "user", "title": "Hi", "message": "Body"},
            headers=headers,
        )
    ).json()["data"]["id"]
    assert (await client.post(f"{PUSH_BROADCASTS}/{d3}/send", headers=headers)).status_code == 422


@pytest.mark.asyncio
async def test_send_broadcast_push_draft_locks_as_sent(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    headers = _headers(admin)

    created = await client.post(
        PUSH_BROADCASTS,
        json={
            "target_type": "broadcast",
            "title": "New Stems",
            "message": "Check out the fresh Afrobeat pack.",
            "image_url": "https://cdn.kida.test/push/images/pack.jpg",
            "data": {"pack_id": "abc"},
        },
        headers=headers,
    )
    draft_id = created.json()["data"]["id"]

    mock_send = AsyncMock(return_value={"status_code": 200, "body": {"id": "os-1", "recipients": 42}})
    with patch("app.services.onesignal_service.send_to_all", new=mock_send):
        sent = await client.post(f"{PUSH_BROADCASTS}/{draft_id}/send", headers=headers)

    assert sent.status_code == 200
    data = sent.json()["data"]
    assert data["status"] == "sent"
    assert data["recipients_count"] == 42
    assert data["sent_at"] is not None
    assert data["onesignal_response"] == {"id": "os-1", "recipients": 42}
    mock_send.assert_awaited_once_with(
        title="New Stems",
        message="Check out the fresh Afrobeat pack.",
        data={"pack_id": "abc"},
        image_url="https://cdn.kida.test/push/images/pack.jpg",
    )

    # Once sent: cannot re-send, edit, or delete.
    assert (await client.post(f"{PUSH_BROADCASTS}/{draft_id}/send", headers=headers)).status_code == 409
    assert (
        await client.patch(f"{PUSH_BROADCASTS}/{draft_id}", json={"title": "Edited"}, headers=headers)
    ).status_code == 409
    assert (await client.delete(f"{PUSH_BROADCASTS}/{draft_id}", headers=headers)).status_code == 409

    # Appears in sent history, not drafts.
    assert (await client.get(f"{PUSH_BROADCASTS}?status=draft", headers=headers)).json()["data"]["total"] == 0
    sent_list = (await client.get(f"{PUSH_BROADCASTS}?status=sent", headers=headers)).json()["data"]
    assert sent_list["total"] == 1
    assert sent_list["items"][0]["id"] == draft_id


@pytest.mark.asyncio
async def test_send_segment_and_user_push_drafts(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    target = await _make_user(db_session, role=UserRole.user, player_id="sub-99")
    headers = _headers(admin)

    # Segment draft
    seg_id = (
        await client.post(
            PUSH_BROADCASTS,
            json={
                "target_type": "segment",
                "segment": "Active Users",
                "title": "Hey",
                "message": "Special offer",
            },
            headers=headers,
        )
    ).json()["data"]["id"]
    with patch(
        "app.services.onesignal_service.send_to_segment",
        new=AsyncMock(return_value={"status_code": 200, "body": {"id": "os-seg", "recipients": 15}}),
    ) as seg_send:
        resp = await client.post(f"{PUSH_BROADCASTS}/{seg_id}/send", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["data"]["recipients_count"] == 15
    seg_send.assert_awaited_once()

    # Single user draft
    usr_id = (
        await client.post(
            PUSH_BROADCASTS,
            json={
                "target_type": "user",
                "user_ids": [str(target.id)],
                "title": "Personal",
                "message": "Your loop is ready",
            },
            headers=headers,
        )
    ).json()["data"]["id"]
    with patch(
        "app.services.onesignal_service.send_to_user",
        new=AsyncMock(return_value={
            "responses": [{"status_code": 200, "body": {"id": "os-u1"}}],
            "by_external_id": 1,
            "by_subscription_id": 0,
            "unreachable": [],
        }),
    ):
        resp = await client.post(f"{PUSH_BROADCASTS}/{usr_id}/send", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["data"]["recipients_count"] == 1


@pytest.mark.asyncio
async def test_direct_push_broadcast_is_recorded_in_sent_history(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    headers = _headers(admin)

    with patch(
        "app.services.onesignal_service.send_to_all",
        new=AsyncMock(return_value={"status_code": 200, "body": {"id": "os-direct", "recipients": 7}}),
    ):
        resp = await client.post(
            "/api/v1/push/send/broadcast",
            json={"title": "Direct", "message": "Sent straight away"},
            headers=headers,
        )
    assert resp.status_code == 200
    push_id = resp.json()["data"]["id"]

    sent_list = (await client.get(f"{PUSH_BROADCASTS}?status=sent", headers=headers)).json()["data"]
    assert sent_list["total"] == 1
    assert sent_list["items"][0]["id"] == push_id
    assert sent_list["items"][0]["recipients_count"] == 7


@pytest.mark.asyncio
async def test_mcp_can_create_update_list_and_delete_push_drafts(client, db_session, monkeypatch):
    monkeypatch.setattr("app.routers.mcp.get_settings", lambda: MagicMock(mcp_api_key="mcp-push-key"))
    mcp_headers = {"Authorization": "Bearer mcp-push-key"}

    async def call_tool(name: str, arguments: dict):
        resp = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
            headers=mcp_headers,
        )
        assert resp.status_code == 200
        return resp.json()["result"]

    tools = await client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=mcp_headers
    )
    names = {t["name"] for t in tools.json()["result"]["tools"]}
    assert {"create_push_draft", "send_push_test", "send_push_draft"} <= names

    created = await call_tool(
        "create_push_draft",
        {"title": "AI Push", "message": "New drop just landed!", "target_type": "broadcast"},
    )
    assert created["isError"] is False
    draft_id = created["structuredContent"]["draft"]["id"]

    updated = await call_tool("update_push_draft", {"draft_id": draft_id, "title": "AI Push v2"})
    assert updated["structuredContent"]["draft"]["title"] == "AI Push v2"

    listed = await call_tool("list_push_drafts", {"status": "draft"})
    assert listed["structuredContent"]["total"] == 1

    deleted = await call_tool("delete_push_draft", {"draft_id": draft_id})
    assert deleted["structuredContent"]["deleted"] is True


def _mcp_tool_caller(client, monkeypatch):
    monkeypatch.setattr("app.routers.mcp.get_settings", lambda: MagicMock(mcp_api_key="mcp-push-key"))
    mcp_headers = {"Authorization": "Bearer mcp-push-key"}

    async def call_tool(name: str, arguments: dict):
        resp = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
            headers=mcp_headers,
        )
        assert resp.status_code == 200
        return resp.json()["result"]

    return call_tool


@pytest.mark.asyncio
async def test_mcp_send_push_draft_requires_confirm_then_sends_once(client, db_session, monkeypatch):
    call_tool = _mcp_tool_caller(client, monkeypatch)
    created = await call_tool(
        "create_push_draft",
        {"title": "AI Push", "message": "New drop just landed!", "target_type": "broadcast"},
    )
    draft_id = created["structuredContent"]["draft"]["id"]

    mock_send = AsyncMock(return_value={"status_code": 200, "body": {"id": "os-9", "recipients": 7}})
    with patch("app.services.onesignal_service.send_to_all", new=mock_send):
        unconfirmed = await call_tool("send_push_draft", {"draft_id": draft_id})
        assert unconfirmed["isError"] is True
        assert "confirm" in unconfirmed["content"][0]["text"]
        mock_send.assert_not_awaited()

        sent = await call_tool("send_push_draft", {"draft_id": draft_id, "confirm": True})
        assert sent["isError"] is False
        broadcast = sent["structuredContent"]["broadcast"]
        assert broadcast["status"] == "sent"
        assert broadcast["recipients_count"] == 7
        mock_send.assert_awaited_once()

        again = await call_tool("send_push_draft", {"draft_id": draft_id, "confirm": True})
        assert again["isError"] is True
        assert mock_send.await_count == 1


@pytest.mark.asyncio
async def test_mcp_send_push_test_targets_one_user_and_leaves_draft_unsent(client, db_session, monkeypatch):
    call_tool = _mcp_tool_caller(client, monkeypatch)
    target = await _make_user(db_session, role=UserRole.user, player_id="sub-1")
    created = await call_tool(
        "create_push_draft",
        {"title": "AI Push", "message": "New drop just landed!", "target_type": "broadcast"},
    )
    draft_id = created["structuredContent"]["draft"]["id"]

    mock_send = AsyncMock(return_value={"responses": [{"body": {"id": "os-t"}}], "unreachable": []})
    with patch("app.services.onesignal_service.send_to_user", new=mock_send):
        res = await call_tool("send_push_test", {"user_id": str(target.id), "draft_id": draft_id})

    assert res["isError"] is False
    mock_send.assert_awaited_once()
    assert mock_send.await_args.args == (str(target.id),)
    assert mock_send.await_args.kwargs["title"] == "[Test] AI Push"
    assert mock_send.await_args.kwargs["subscription_id"] == "sub-1"

    fetched = await call_tool("get_push_broadcast", {"broadcast_id": draft_id})
    assert fetched["structuredContent"]["broadcast"]["status"] == "draft"

    missing = await call_tool("send_push_test", {"user_id": str(target.id)})
    assert missing["isError"] is True
