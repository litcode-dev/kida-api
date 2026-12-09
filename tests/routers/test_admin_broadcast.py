import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.newsletter import NewsletterSubscriber
from app.models.user import User, UserRole
from app.schemas.broadcast import BroadcastAudience
from app.services import broadcast_service
from app.services.auth_service import create_access_token, hash_password

BROADCAST = "/api/v1/admin/email/broadcast"


async def _make_user(db, email=None, role=UserRole.user):
    user = User(
        id=uuid.uuid4(),
        email=email or f"{uuid.uuid4().hex}@test.com",
        password_hash=await hash_password("x"),
        full_name="Test User",
        role=role,
    )
    db.add(user)
    await db.commit()
    return user


async def _subscribe(db, email, active=True):
    db.add(NewsletterSubscriber(
        email=email,
        is_active=active,
        unsubscribed_at=None if active else datetime.now(timezone.utc),
    ))
    await db.commit()


def _headers(user):
    return {"Authorization": f"Bearer {create_access_token(str(user.id), user.role.value)}"}


def _payload(**over):
    body = {"subject": "New drop", "body": "We shipped something."}
    body.update(over)
    return body


# ── Audience resolution ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_users_audience_is_registered_accounts(db_session):
    await _make_user(db_session, email="a@test.com")
    await _make_user(db_session, email="b@test.com")
    await _subscribe(db_session, "newsletter-only@test.com")

    emails = await broadcast_service.resolve_recipients(db_session, BroadcastAudience.users)

    assert emails == ["a@test.com", "b@test.com"]


@pytest.mark.asyncio
async def test_subscribers_audience_is_active_newsletter_only(db_session):
    await _make_user(db_session, email="account@test.com")
    await _subscribe(db_session, "active@test.com")
    await _subscribe(db_session, "gone@test.com", active=False)

    emails = await broadcast_service.resolve_recipients(db_session, BroadcastAudience.subscribers)

    assert emails == ["active@test.com"]


@pytest.mark.asyncio
async def test_all_audience_is_the_deduplicated_union(db_session):
    await _make_user(db_session, email="both@test.com")
    await _subscribe(db_session, "both@test.com")
    await _make_user(db_session, email="account@test.com")
    await _subscribe(db_session, "subscriber@test.com")

    emails = await broadcast_service.resolve_recipients(db_session, BroadcastAudience.all)

    assert emails == ["account@test.com", "both@test.com", "subscriber@test.com"]


@pytest.mark.asyncio
async def test_unsubscribed_user_is_excluded_even_from_the_users_audience(db_session):
    """Holding an account is not consent to marketing."""
    await _make_user(db_session, email="optout@test.com")
    await _make_user(db_session, email="fine@test.com")
    await _subscribe(db_session, "optout@test.com", active=False)

    for audience in BroadcastAudience:
        emails = await broadcast_service.resolve_recipients(db_session, audience)
        assert "optout@test.com" not in emails

    assert await broadcast_service.resolve_recipients(
        db_session, BroadcastAudience.users
    ) == ["fine@test.com"]


@pytest.mark.asyncio
async def test_addresses_are_matched_case_insensitively(db_session):
    await _make_user(db_session, email="Mixed@Test.com")
    await _subscribe(db_session, "mixed@test.com", active=False)

    emails = await broadcast_service.resolve_recipients(db_session, BroadcastAudience.all)

    assert emails == []


# ── Access control ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_broadcast_requires_authentication(client):
    resp = await client.post(BROADCAST, json=_payload())
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_non_admin_cannot_broadcast(client, db_session):
    caller = await _make_user(db_session, role=UserRole.producer)
    resp = await client.post(BROADCAST, json=_payload(), headers=_headers(caller))
    assert resp.status_code == 403


# ── Sending ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_broadcast_queues_the_task_with_the_payload(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    await _make_user(db_session, email="reader@test.com")

    with patch("app.routers.admin.send_broadcast_email") as task:
        resp = await client.post(
            BROADCAST,
            json=_payload(heading="Big news", cta_label="Browse", cta_url="https://kida.example"),
            headers=_headers(admin),
        )

    assert resp.status_code == 200
    assert resp.json()["data"]["recipients"] == 2  # admin + reader
    task.delay.assert_called_once_with(
        "New drop", "We shipped something.", "all", "Big news", "Browse", "https://kida.example",
    )


@pytest.mark.asyncio
async def test_broadcast_with_no_recipients_is_rejected(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    await _subscribe(db_session, admin.email, active=False)

    with patch("app.routers.admin.send_broadcast_email") as task:
        resp = await client.post(
            BROADCAST, json=_payload(audience="all"), headers=_headers(admin)
        )

    assert resp.status_code == 422
    task.delay.assert_not_called()


@pytest.mark.asyncio
async def test_cta_label_without_url_is_rejected(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    resp = await client.post(
        BROADCAST, json=_payload(cta_label="Browse"), headers=_headers(admin)
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_empty_subject_is_rejected(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    resp = await client.post(BROADCAST, json=_payload(subject=""), headers=_headers(admin))
    assert resp.status_code == 422


# ── Recipient count and preview ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_recipient_count_sends_nothing(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    await _make_user(db_session, email="reader@test.com")

    with patch("app.services.email_service.send_email", new=AsyncMock()) as sender:
        resp = await client.get(
            "/api/v1/admin/email/broadcast/recipients?audience=users",
            headers=_headers(admin),
        )

    assert resp.status_code == 200
    assert resp.json()["data"] == {"audience": "users", "recipients": 2}
    sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_preview_sends_only_to_the_given_address(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    await _make_user(db_session, email="reader@test.com")

    sent = []

    async def _capture(**kw):
        sent.append(kw)

    with patch("app.services.email_service.send_email", new=_capture), \
         patch("app.routers.admin.send_broadcast_email") as task:
        resp = await client.post(
            "/api/v1/admin/email/broadcast/preview",
            json=_payload(to="check@test.com"),
            headers=_headers(admin),
        )

    assert resp.status_code == 200
    assert resp.json()["data"]["would_reach"] == 2
    assert [s["to"] for s in sent] == ["check@test.com"]
    assert sent[0]["subject"].startswith("[Preview]")
    task.delay.assert_not_called()


# ── The task itself ──────────────────────────────────────────────────────────
#
# Plain sync tests: the Celery task calls asyncio.run, which cannot nest inside
# the loop pytest-asyncio runs async tests on.

def _run_task(monkeypatch, recipients, image_url=None):
    from app.tasks import notification_tasks

    monkeypatch.setattr(
        "app.services.broadcast_service.resolve_recipients",
        AsyncMock(return_value=recipients),
    )
    sent = []

    async def _capture(**kw):
        sent.append(kw)

    monkeypatch.setattr("app.services.email_service.send_email", _capture)
    # The task opens its own session; nothing here should reach a database.
    monkeypatch.setattr("app.database.AsyncSessionLocal", MagicMock(return_value=AsyncMock()))

    notification_tasks.send_broadcast_email(
        "Subject", "Body line.", "all", "Heading", image_url=image_url
    )
    return sent


def test_task_sends_to_every_resolved_recipient(monkeypatch):
    recipients = ["a@test.com", "b@test.com", "c@test.com"]
    sent = _run_task(monkeypatch, recipients)

    assert [s["to"] for s in sent] == recipients
    assert {s["subject"] for s in sent} == {"Subject"}
    # The rendered body is identical for everyone — built once, not per address.
    assert len({s["html"] for s in sent}) == 1
    assert "Body line." in sent[0]["text"]
    assert "Heading" in sent[0]["html"]
    assert 'width="456"' not in sent[0]["html"]


def test_task_embeds_banner_image_when_provided(monkeypatch):
    url = "https://cdn.kida.test/broadcasts/images/banner.png"
    sent = _run_task(monkeypatch, ["a@test.com"], image_url=url)

    assert len(sent) == 1
    assert f'<img src="{url}"' in sent[0]["html"]


def test_task_with_no_recipients_sends_nothing(monkeypatch):
    assert _run_task(monkeypatch, []) == []


# ── Image upload & embedding ─────────────────────────────────────────────────

IMAGE_UPLOAD = "/api/v1/admin/email/broadcast/image"
TINY_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
TINY_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 24


@pytest.mark.asyncio
async def test_broadcast_image_upload_requires_admin(client, db_session):
    caller = await _make_user(db_session, role=UserRole.producer)
    resp = await client.post(
        IMAGE_UPLOAD,
        files={"file": ("banner.png", TINY_PNG, "image/png")},
        headers=_headers(caller),
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_broadcast_image_upload_returns_public_url(client, db_session, monkeypatch):
    admin = await _make_user(db_session, role=UserRole.admin)
    uploaded = []

    async def _fake_upload(key, data, content_type):
        uploaded.append((key, data, content_type))
        return key

    monkeypatch.setattr("app.services.s3_service.upload_bytes", _fake_upload)
    monkeypatch.setattr(
        "app.services.broadcast_service.get_settings",
        lambda: MagicMock(s3_cloudfront_url="https://cdn.kida.test/"),
    )

    resp = await client.post(
        IMAGE_UPLOAD,
        files={"file": ("promo.jpg", TINY_JPEG, "image/jpeg")},
        headers=_headers(admin),
    )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["s3_key"].startswith("broadcasts/images/")
    assert data["s3_key"].endswith(".jpg")
    assert data["image_url"] == f"https://cdn.kida.test/{data['s3_key']}"
    assert data["content_type"] == "image/jpeg"
    assert data["size"] == len(TINY_JPEG)
    assert len(uploaded) == 1 and uploaded[0][2] == "image/jpeg"


@pytest.mark.asyncio
async def test_broadcast_image_upload_rejects_unsupported_and_svg(client, db_session, monkeypatch):
    admin = await _make_user(db_session, role=UserRole.admin)
    monkeypatch.setattr(
        "app.services.broadcast_service.get_settings",
        lambda: MagicMock(s3_cloudfront_url="https://cdn.kida.test"),
    )

    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    resp = await client.post(
        IMAGE_UPLOAD,
        files={"file": ("bad.svg", svg, "image/svg+xml")},
        headers=_headers(admin),
    )
    assert resp.status_code == 422

    empty = await client.post(
        IMAGE_UPLOAD,
        files={"file": ("empty.png", b"", "image/png")},
        headers=_headers(admin),
    )
    assert empty.status_code == 422


@pytest.mark.asyncio
async def test_broadcast_image_upload_rejects_oversized_file(client, db_session, monkeypatch):
    admin = await _make_user(db_session, role=UserRole.admin)
    monkeypatch.setattr(
        "app.services.broadcast_service.get_settings",
        lambda: MagicMock(s3_cloudfront_url="https://cdn.kida.test"),
    )
    too_big = TINY_PNG + (b"\x00" * broadcast_service.MAX_BROADCAST_IMAGE_BYTES)

    resp = await client.post(
        IMAGE_UPLOAD,
        files={"file": ("huge.png", too_big, "image/png")},
        headers=_headers(admin),
    )
    assert resp.status_code == 413


@pytest.mark.asyncio
async def test_broadcast_image_upload_requires_cloudfront_url(client, db_session, monkeypatch):
    admin = await _make_user(db_session, role=UserRole.admin)
    monkeypatch.setattr(
        "app.services.broadcast_service.get_settings",
        lambda: MagicMock(s3_cloudfront_url=""),
    )

    resp = await client.post(
        IMAGE_UPLOAD,
        files={"file": ("banner.png", TINY_PNG, "image/png")},
        headers=_headers(admin),
    )
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_broadcast_and_preview_accept_image_url_and_reject_bad_scheme(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    url = "https://cdn.kida.test/broadcasts/images/flyer.png"

    bad = await client.post(
        BROADCAST, json=_payload(image_url="javascript:alert(1)"), headers=_headers(admin)
    )
    assert bad.status_code == 422

    sent = []

    async def _capture(**kw):
        sent.append(kw)

    with patch("app.services.email_service.send_email", new=_capture):
        preview = await client.post(
            "/api/v1/admin/email/broadcast/preview",
            json=_payload(to="check@test.com", image_url=url),
            headers=_headers(admin),
        )
    assert preview.status_code == 200
    assert f'<img src="{url}"' in sent[0]["html"]

    with patch("app.routers.admin.send_broadcast_email") as task:
        queued = await client.post(
            BROADCAST,
            json=_payload(image_url=url),
            headers=_headers(admin),
        )
    assert queued.status_code == 200
    task.delay.assert_called_once_with(
        "New drop", "We shipped something.", "all", None, None, None, image_url=url,
    )


# ── Drafts & sent history ────────────────────────────────────────────────────

BROADCASTS = "/api/v1/admin/email/broadcasts"


@pytest.mark.asyncio
async def test_draft_crud_lifecycle(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    headers = _headers(admin)

    # Save an incomplete draft (subject only, no body yet).
    created = await client.post(
        BROADCASTS,
        json={"subject": "WIP announcement", "image_url": "https://cdn.kida.test/a.png"},
        headers=headers,
    )
    assert created.status_code == 201
    draft = created.json()["data"]
    assert draft["status"] == "draft"
    assert draft["subject"] == "WIP announcement"
    assert draft["body"] == ""
    assert draft["image_url"] == "https://cdn.kida.test/a.png"
    draft_id = draft["id"]

    # Fetch single draft.
    fetched = await client.get(f"{BROADCASTS}/{draft_id}", headers=headers)
    assert fetched.status_code == 200
    assert fetched.json()["data"]["id"] == draft_id

    # Partial update: set body & clear image_url with null, leaving subject intact.
    updated = await client.patch(
        f"{BROADCASTS}/{draft_id}",
        json={"body": "Finished copy.", "image_url": None},
        headers=headers,
    )
    assert updated.status_code == 200
    data = updated.json()["data"]
    assert data["subject"] == "WIP announcement"
    assert data["body"] == "Finished copy."
    assert data["image_url"] is None

    # List drafts.
    listed = await client.get(f"{BROADCASTS}?status=draft", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["data"]["total"] == 1
    assert listed.json()["data"]["items"][0]["id"] == draft_id

    # Delete draft.
    deleted = await client.delete(f"{BROADCASTS}/{draft_id}", headers=headers)
    assert deleted.status_code == 200
    assert (await client.get(f"{BROADCASTS}/{draft_id}", headers=headers)).status_code == 404


@pytest.mark.asyncio
async def test_incomplete_draft_cannot_be_previewed_or_sent(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    headers = _headers(admin)

    created = await client.post(
        BROADCASTS,
        json={"subject": "No body yet", "cta_label": "Only label"},
        headers=headers,
    )
    draft_id = created.json()["data"]["id"]

    preview = await client.post(
        f"{BROADCASTS}/{draft_id}/preview",
        json={"to": "check@test.com"},
        headers=headers,
    )
    assert preview.status_code == 422

    with patch("app.routers.admin.send_broadcast_email") as task:
        sent = await client.post(f"{BROADCASTS}/{draft_id}/send", headers=headers)
    assert sent.status_code == 422
    task.delay.assert_not_called()


@pytest.mark.asyncio
async def test_preview_and_send_draft_locks_it_as_sent(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    await _make_user(db_session, email="reader@test.com")
    headers = _headers(admin)
    img = "https://cdn.kida.test/broadcasts/images/launch.png"

    created = await client.post(
        BROADCASTS,
        json={
            "subject": "Launch Day",
            "heading": "WE ARE LIVE",
            "body": "Come check out the new pack.",
            "image_url": img,
            "cta_label": "Explore",
            "cta_url": "https://kida.example/packs",
            "audience": "users",
        },
        headers=headers,
    )
    draft_id = created.json()["data"]["id"]

    # Preview the saved draft.
    previews = []

    async def _capture(**kw):
        previews.append(kw)

    with patch("app.services.email_service.send_email", new=_capture):
        preview = await client.post(
            f"{BROADCASTS}/{draft_id}/preview",
            json={"to": "admin@test.com"},
            headers=headers,
        )
    assert preview.status_code == 200
    assert preview.json()["data"]["would_reach"] == 2
    assert previews[0]["subject"] == "[Preview] Launch Day"
    assert f'<img src="{img}"' in previews[0]["html"]

    # Send the saved draft.
    with patch("app.routers.admin.send_broadcast_email") as task:
        sent = await client.post(f"{BROADCASTS}/{draft_id}/send", headers=headers)
    assert sent.status_code == 200
    sent_data = sent.json()["data"]
    assert sent_data["status"] == "sent"
    assert sent_data["recipients_count"] == 2
    assert sent_data["sent_at"] is not None
    task.delay.assert_called_once_with(
        "Launch Day",
        "Come check out the new pack.",
        "users",
        "WE ARE LIVE",
        "Explore",
        "https://kida.example/packs",
        image_url=img,
    )

    # Once sent, cannot re-send, edit, or delete.
    assert (await client.post(f"{BROADCASTS}/{draft_id}/send", headers=headers)).status_code == 409
    assert (
        await client.patch(f"{BROADCASTS}/{draft_id}", json={"subject": "Edit"}, headers=headers)
    ).status_code == 409
    assert (await client.delete(f"{BROADCASTS}/{draft_id}", headers=headers)).status_code == 409

    # Appears under sent history, not drafts.
    assert (await client.get(f"{BROADCASTS}?status=draft", headers=headers)).json()["data"]["total"] == 0
    sent_list = (await client.get(f"{BROADCASTS}?status=sent", headers=headers)).json()["data"]
    assert sent_list["total"] == 1
    assert sent_list["items"][0]["id"] == draft_id


@pytest.mark.asyncio
async def test_direct_broadcast_is_recorded_in_sent_history(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    headers = _headers(admin)

    with patch("app.routers.admin.send_broadcast_email"):
        resp = await client.post(BROADCAST, json=_payload(), headers=headers)
    assert resp.status_code == 200
    broadcast_id = resp.json()["data"]["id"]

    sent_list = (await client.get(f"{BROADCASTS}?status=sent", headers=headers)).json()["data"]
    assert sent_list["total"] == 1
    assert sent_list["items"][0]["id"] == broadcast_id
    assert sent_list["items"][0]["status"] == "sent"
    assert sent_list["items"][0]["recipients_count"] == 1


# ── Multiple images, placement/layout, and rich formatting ───────────────────

MULTI_IMAGE_UPLOAD = "/api/v1/admin/email/broadcast/images"


@pytest.mark.asyncio
async def test_multi_image_upload_uploads_all_or_rejects_bad_batch(client, db_session, monkeypatch):
    admin = await _make_user(db_session, role=UserRole.admin)
    uploaded = []

    async def _fake_upload(key, data, content_type):
        uploaded.append((key, content_type))
        return key

    monkeypatch.setattr("app.services.s3_service.upload_bytes", _fake_upload)
    monkeypatch.setattr(
        "app.services.broadcast_service.get_settings",
        lambda: MagicMock(s3_cloudfront_url="https://cdn.kida.test"),
    )

    resp = await client.post(
        MULTI_IMAGE_UPLOAD,
        files=[
            ("files", ("one.png", TINY_PNG, "image/png")),
            ("files", ("two.jpg", TINY_JPEG, "image/jpeg")),
        ],
        headers=_headers(admin),
    )
    assert resp.status_code == 200
    imgs = resp.json()["data"]["images"]
    assert len(imgs) == 2
    assert imgs[0]["content_type"] == "image/png"
    assert imgs[1]["content_type"] == "image/jpeg"
    assert len(uploaded) == 2

    # If one file in the batch is invalid, reject with 422 before uploading any of them.
    uploaded.clear()
    bad = await client.post(
        MULTI_IMAGE_UPLOAD,
        files=[
            ("files", ("good.png", TINY_PNG, "image/png")),
            ("files", ("bad.svg", b"<svg></svg>", "image/svg+xml")),
        ],
        headers=_headers(admin),
    )
    assert bad.status_code == 422
    assert uploaded == []


@pytest.mark.asyncio
async def test_rich_html_font_family_and_image_placements_render_in_order(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    headers = _headers(admin)

    images = [
        {
            "url": "https://cdn.kida.test/hero.png",
            "placement": "hero",
            "caption": "Hero banner",
            "position": 0,
        },
        {
            "url": "https://cdn.kida.test/top-second.png",
            "placement": "top",
            "layout": "grid",
            "position": 2,
        },
        {
            "url": "https://cdn.kida.test/top-first.png",
            "placement": "top",
            "layout": "grid",
            "position": 1,
        },
        {
            "url": "https://cdn.kida.test/mid.png",
            "placement": "after_paragraph",
            "after_paragraph": 1,
            "link_url": "https://kida.app/pack",
            "position": 0,
        },
        {
            "url": "https://cdn.kida.test/bottom.png",
            "placement": "bottom",
            "position": 0,
        },
    ]

    sent = []

    async def _capture(**kw):
        sent.append(kw)

    payload = {
        "to": "preview@test.com",
        "subject": "Rich Newsletter",
        "body_html": (
            "<p>Paragraph <strong>one</strong> with <em>style</em>.</p>"
            "<p>Paragraph <u>two</u>.</p>"
            "<script>alert(1)</script>"
        ),
        "font_family": "serif",
        "images": images,
        "cta_label": "Listen",
        "cta_url": "https://kida.app",
    }

    with patch("app.services.email_service.send_email", new=_capture):
        resp = await client.post(
            "/api/v1/admin/email/broadcast/preview", json=payload, headers=headers
        )

    assert resp.status_code == 200
    html = sent[0]["html"]
    text = sent[0]["text"]

    # Font style applied and rich formatting preserved while script stripped.
    assert "Georgia,'Times New Roman'" in html
    assert "<strong>one</strong>" in html
    assert "<em>style</em>" in html
    assert "<u>two</u>" in html
    assert "<script>" not in html
    # Plain text auto-derived from body_html when plain body is omitted.
    assert "Paragraph one with style." in text
    assert "Paragraph two." in text

    # Hero image is inside HERO (before <!-- BODY -->).
    assert html.index("hero.png") < html.index("<!-- BODY -->")
    assert "Hero banner" in html

    # Grid images ordered by `position` (top-first before top-second) and paired in 2-col table.
    assert html.index("top-first.png") < html.index("top-second.png") < html.index("Paragraph")
    assert 'width="49%"' in html

    # after_paragraph=1 image sits between paragraph 1 and paragraph 2, wrapped in link_url.
    assert html.index("<strong>one</strong>") < html.index("mid.png") < html.index("<u>two</u>")
    assert 'href="https://kida.app/pack"' in html

    # bottom image sits after paragraph 2 and before CTA.
    assert html.index("<u>two</u>") < html.index("bottom.png") < html.index("Listen &rarr;")


@pytest.mark.asyncio
async def test_draft_persists_rich_html_font_and_arranged_images(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    headers = _headers(admin)

    created = await client.post(
        BROADCASTS,
        json={
            "subject": "Styled Draft",
            "body_html": "<p><strong>Bold</strong> intro</p>",
            "font_family": "mono",
            "images": [
                {"url": "https://cdn.kida.test/1.png", "placement": "top", "layout": "grid", "position": 0},
                {"url": "https://cdn.kida.test/2.png", "placement": "top", "layout": "grid", "position": 1},
            ],
        },
        headers=headers,
    )
    assert created.status_code == 201
    draft = created.json()["data"]
    assert draft["font_family"] == "mono"
    assert draft["body_html"] == "<p><strong>Bold</strong> intro</p>"
    assert len(draft["images"]) == 2

    # Send the rich draft and verify task receives rich fields.
    with patch("app.routers.admin.send_broadcast_email") as task:
        sent = await client.post(f"{BROADCASTS}/{draft['id']}/send", headers=headers)
    assert sent.status_code == 200
    call_kwargs = task.delay.call_args.kwargs
    assert call_kwargs["body_html"] == "<p><strong>Bold</strong> intro</p>"
    assert call_kwargs["font_family"] == "mono"
    assert len(call_kwargs["images"]) == 2


@pytest.mark.asyncio
async def test_after_paragraph_image_requires_paragraph_number(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    resp = await client.post(
        BROADCAST,
        json=_payload(images=[{"url": "https://cdn.kida.test/a.png", "placement": "after_paragraph"}]),
        headers=_headers(admin),
    )
    assert resp.status_code == 422


# ── Full template customization, custom HTML, & live render ──────────────────

@pytest.mark.asyncio
async def test_template_defaults_endpoint_returns_theme_and_options(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    resp = await client.get(
        "/api/v1/admin/email/broadcast/template-defaults", headers=_headers(admin)
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["template"]["header_bg_color"] == "#0a0a0a"
    assert data["template"]["accent_color"] == "#1FBF62"
    assert set(data["font_families"]) == {"sans", "serif", "mono"}
    assert set(data["image_placements"]) == {"hero", "top", "bottom", "after_paragraph"}


@pytest.mark.asyncio
async def test_render_endpoint_applies_full_template_customization(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    headers = _headers(admin)

    # Invalid hex color is rejected.
    bad_color = await client.post(
        "/api/v1/admin/email/broadcast/render",
        json={"subject": "Bad", "template": {"accent_color": "not-a-color"}},
        headers=headers,
    )
    assert bad_color.status_code == 422

    resp = await client.post(
        "/api/v1/admin/email/broadcast/render",
        json={
            "subject": "Black Friday",
            "heading": "50% OFF EVERYTHING",
            "body": "Use code KIDA50 at checkout.",
            "cta_label": "Claim Deal",
            "cta_url": "https://kida.app/deals",
            "template": {
                "preheader": "24 hours only — don't miss out",
                "max_width": 600,
                "outer_bg_color": "#111111",
                "brand_name": "KIDA STUDIO",
                "header_badge": "PROMO",
                "header_logo_url": "https://cdn.kida.test/logo.png",
                "eyebrow": "FLASH SALE",
                "subtitle": "ENDS MIDNIGHT WAT",
                "header_bg_color": "#1a1a2e",
                "header_text_color": "#f5f5f5",
                "accent_color": "#ff4d6d",
                "header_align": "center",
                "heading_size": 42,
                "body_bg_color": "#ffffff",
                "body_text_color": "#222222",
                "body_align": "center",
                "font_size": 17,
                "cta_bg_color": "#ff4d6d",
                "cta_text_color": "#ffffff",
                "cta_border_radius": 24,
                "cta_align": "center",
                "cta_full_width": True,
                "footer_bg_color": "#1a1a2e",
                "footer_tagline": "Sounds for modern producers",
                "footer_note": "Offer valid on stem packs only.",
            },
        },
        headers=headers,
    )
    assert resp.status_code == 200
    html = resp.json()["data"]["html"]
    assert "24 hours only" in html
    assert 'width="600"' in html
    assert "#1a1a2e" in html
    assert "#ff4d6d" in html
    assert "PROMO" in html
    assert "FLASH SALE" in html
    assert "ENDS MIDNIGHT WAT" in html
    assert 'src="https://cdn.kida.test/logo.png"' in html
    assert "font-size:42px" in html
    assert "border-radius:24px" in html
    assert "width:100%;box-sizing:border-box" in html
    assert "Sounds for modern producers" in html
    assert "Offer valid on stem packs only." in html


@pytest.mark.asyncio
async def test_render_hiding_header_and_footer_still_keeps_unsubscribe(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    resp = await client.post(
        "/api/v1/admin/email/broadcast/render",
        json={
            "subject": "Minimal",
            "body": "Just a quick note.",
            "template": {"show_header": False, "show_footer": False},
        },
        headers=_headers(admin),
    )
    assert resp.status_code == 200
    html = resp.json()["data"]["html"]
    assert "<!-- HEADER -->" not in html
    assert "<!-- BRAND FOOTER -->" not in html
    assert "Unsubscribe" in html


@pytest.mark.asyncio
async def test_custom_html_mode_sanitizes_and_saves_on_draft_and_send(client, db_session):
    admin = await _make_user(db_session, role=UserRole.admin)
    headers = _headers(admin)

    raw_custom = (
        '<table width="600" cellpadding="0" cellspacing="0" bgcolor="#101010">'
        '<tr><td style="padding:24px;color:#ffffff;">'
        '<h1 style="font-size:30px;color:#1FBF62;">Custom Campaign</h1>'
        '<p>Built from scratch.</p>'
        '<script>alert("xss")</script>'
        '<a href="{{unsubscribe_url}}">Opt out</a>'
        '</td></tr></table>'
    )

    # Render live preview.
    rendered = await client.post(
        "/api/v1/admin/email/broadcast/render",
        json={"subject": "Custom", "custom_html": raw_custom},
        headers=headers,
    )
    assert rendered.status_code == 200
    html = rendered.json()["data"]["html"]
    text = rendered.json()["data"]["text"]
    assert '<table width="600"' in html
    assert "Custom Campaign" in html
    assert "<script" not in html
    assert "{{unsubscribe_url}}" not in html
    assert "mailto:support@litcode.com.ng?subject=Unsubscribe" in html
    assert "Custom Campaign" in text

    # Save as draft and send without needing plain `body`.
    created = await client.post(
        BROADCASTS,
        json={
            "subject": "Custom Draft",
            "custom_html": raw_custom,
            "template": {"preheader": "Custom preview"},
        },
        headers=headers,
    )
    assert created.status_code == 201
    draft = created.json()["data"]
    assert draft["custom_html"] == raw_custom
    assert draft["template"]["preheader"] == "Custom preview"

    with patch("app.routers.admin.send_broadcast_email") as task:
        sent = await client.post(f"{BROADCASTS}/{draft['id']}/send", headers=headers)
    assert sent.status_code == 200
    assert task.delay.call_args.kwargs["custom_html"] == raw_custom
    assert task.delay.call_args.kwargs["template"]["preheader"] == "Custom preview"
