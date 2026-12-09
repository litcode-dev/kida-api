import uuid

import pytest

from app.models.user import User, UserRole
from app.services.auth_service import create_access_token, hash_password


async def _create_user(db, role=UserRole.admin):
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4()}@test.com",
        password_hash=await hash_password("pass"),
        full_name="Admin",
        role=role,
    )
    db.add(user)
    await db.commit()
    return user


def _auth(user):
    return {"Authorization": f"Bearer {create_access_token(str(user.id), user.role.value)}"}


PAID_APP = {
    "name": "Toniq",
    "platforms": {
        "macos": "r2://installers/toniq.dmg",
        "windows": "s3://installers/toniq.exe",
        "linux": "https://cdn.example.com/toniq.AppImage",
        "android": "r2://installers/toniq.apk",
        "ios": "https://apps.apple.com/app/id123456789",
    },
    "is_paid": True,
    "price": "15000.00",
    "currency": "NGN",
}


@pytest.mark.asyncio
async def test_admin_creates_and_lists_paid_app(client, db_session):
    admin = await _create_user(db_session)
    resp = await client.post("/api/v1/admin/apps", json=PAID_APP, headers=_auth(admin))
    assert resp.status_code == 201, resp.text
    data = resp.json()["data"]
    assert data["name"] == "Toniq"
    assert data["is_paid"] is True
    assert data["price"] == "15000.00"
    assert data["currency"] == "NGN"
    assert data["platforms"] == PAID_APP["platforms"]

    listed = await client.get("/api/v1/admin/apps", headers=_auth(admin))
    assert [a["id"] for a in listed.json()["data"]] == [data["id"]]


@pytest.mark.asyncio
async def test_non_admin_cannot_create_app(client, db_session):
    user = await _create_user(db_session, role=UserRole.user)
    resp = await client.post("/api/v1/admin/apps", json=PAID_APP, headers=_auth(user))
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_paid_app_requires_price_and_currency(client, db_session):
    admin = await _create_user(db_session)
    body = {**PAID_APP, "price": None}
    resp = await client.post("/api/v1/admin/apps", json=body, headers=_auth(admin))
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_free_app_drops_price(client, db_session):
    admin = await _create_user(db_session)
    body = {**PAID_APP, "is_paid": False}
    resp = await client.post("/api/v1/admin/apps", json=body, headers=_auth(admin))
    assert resp.status_code == 201
    assert resp.json()["data"]["price"] is None
    assert resp.json()["data"]["currency"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("platforms", [
    {"macos": "ftp://x/y"},
    {"macos": "r2://bucket-only"},
    {"windows": "kida.exe"},
    {"freebsd": "https://x/y"},
    {},
])
async def test_bad_platforms_are_rejected(client, db_session, platforms):
    admin = await _create_user(db_session)
    body = {**PAID_APP, "platforms": platforms}
    resp = await client.post("/api/v1/admin/apps", json=body, headers=_auth(admin))
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_unsupported_currency_is_rejected(client, db_session):
    admin = await _create_user(db_session)
    body = {**PAID_APP, "currency": "EUR"}
    resp = await client.post("/api/v1/admin/apps", json=body, headers=_auth(admin))
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_duplicate_name_conflicts_case_insensitively(client, db_session):
    admin = await _create_user(db_session)
    first = await client.post("/api/v1/admin/apps", json=PAID_APP, headers=_auth(admin))
    assert first.status_code == 201
    dup = await client.post(
        "/api/v1/admin/apps", json={**PAID_APP, "name": "TONIQ"}, headers=_auth(admin)
    )
    assert dup.status_code == 409


@pytest.mark.asyncio
async def test_update_merges_platforms(client, db_session):
    admin = await _create_user(db_session)
    created = await client.post("/api/v1/admin/apps", json=PAID_APP, headers=_auth(admin))
    app_id = created.json()["data"]["id"]

    resp = await client.patch(
        f"/api/v1/admin/apps/{app_id}",
        json={"platforms": {"linux": None, "windows": "r2://installers/toniq-2.exe"}},
        headers=_auth(admin),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["platforms"] == {
        "macos": "r2://installers/toniq.dmg",
        "windows": "r2://installers/toniq-2.exe",
        "android": "r2://installers/toniq.apk",
        "ios": "https://apps.apple.com/app/id123456789",
    }

    # Removing every platform would leave nothing to download.
    empty = await client.patch(
        f"/api/v1/admin/apps/{app_id}",
        json={"platforms": {"macos": None, "windows": None, "android": None, "ios": None}},
        headers=_auth(admin),
    )
    assert empty.status_code == 422


@pytest.mark.asyncio
async def test_update_app_rechecks_merged_state(client, db_session):
    admin = await _create_user(db_session)
    created = await client.post(
        "/api/v1/admin/apps", json={**PAID_APP, "is_paid": False}, headers=_auth(admin)
    )
    app_id = created.json()["data"]["id"]

    # Flipping to paid without a price is refused.
    bad = await client.patch(
        f"/api/v1/admin/apps/{app_id}", json={"is_paid": True}, headers=_auth(admin)
    )
    assert bad.status_code == 422

    good = await client.patch(
        f"/api/v1/admin/apps/{app_id}",
        json={"is_paid": True, "price": "20", "currency": "USD"},
        headers=_auth(admin),
    )
    assert good.status_code == 200, good.text
    assert good.json()["data"]["currency"] == "USD"
    assert good.json()["data"]["price"] == "20.00"


@pytest.mark.asyncio
async def test_delete_app(client, db_session):
    admin = await _create_user(db_session)
    created = await client.post("/api/v1/admin/apps", json=PAID_APP, headers=_auth(admin))
    app_id = created.json()["data"]["id"]
    resp = await client.delete(f"/api/v1/admin/apps/{app_id}", headers=_auth(admin))
    assert resp.status_code == 200
    missing = await client.get(f"/api/v1/admin/apps/{app_id}", headers=_auth(admin))
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_description_is_saved_returned_and_clearable(client, db_session, monkeypatch):
    from unittest.mock import AsyncMock
    from app.services import s3_service
    monkeypatch.setattr(
        s3_service, "generate_r2_presigned_url", AsyncMock(return_value="https://r2/x")
    )
    admin = await _create_user(db_session)
    body = {**PAID_APP, "description": "  A beat-making studio for producers.  "}
    created = await client.post("/api/v1/admin/apps", json=body, headers=_auth(admin))
    assert created.status_code == 201, created.text
    app_id = created.json()["data"]["id"]
    assert created.json()["data"]["description"] == "A beat-making studio for producers."

    fetched = await client.get(f"/api/v1/admin/apps/{app_id}", headers=_auth(admin))
    assert fetched.json()["data"]["description"] == "A beat-making studio for producers."

    public = await client.get("/api/v1/app/apps")
    assert public.json()["data"][0]["description"] == "A beat-making studio for producers."

    # Other updates leave it alone; null clears it.
    renamed = await client.patch(
        f"/api/v1/admin/apps/{app_id}", json={"name": "Toniq 2"}, headers=_auth(admin)
    )
    assert renamed.json()["data"]["description"] == "A beat-making studio for producers."
    cleared = await client.patch(
        f"/api/v1/admin/apps/{app_id}", json={"description": None}, headers=_auth(admin)
    )
    assert cleared.json()["data"]["description"] is None


@pytest.mark.asyncio
async def test_cover_image_is_optional_saved_and_clearable(client, db_session, monkeypatch):
    from unittest.mock import AsyncMock
    from app.services import s3_service
    monkeypatch.setattr(
        s3_service, "generate_r2_presigned_url", AsyncMock(return_value="https://r2/signed")
    )
    admin = await _create_user(db_session)

    # No cover image by default.
    created = await client.post("/api/v1/admin/apps", json=PAID_APP, headers=_auth(admin))
    assert created.status_code == 201, created.text
    app_id = created.json()["data"]["id"]
    assert created.json()["data"]["cover_image_url"] is None
    public = await client.get("/api/v1/app/apps")
    assert public.json()["data"][0]["cover_image_url"] is None

    # An https:// cover is shown as-is.
    updated = await client.patch(
        f"/api/v1/admin/apps/{app_id}",
        json={"cover_image_url": "https://cdn.example.com/toniq.png"},
        headers=_auth(admin),
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["cover_image_url"] == "https://cdn.example.com/toniq.png"
    public = await client.get("/api/v1/app/apps")
    assert public.json()["data"][0]["cover_image_url"] == "https://cdn.example.com/toniq.png"

    # A private R2 cover is stored raw for admins and presigned for the public.
    updated = await client.patch(
        f"/api/v1/admin/apps/{app_id}",
        json={"cover_image_url": "r2://covers/toniq.png"},
        headers=_auth(admin),
    )
    assert updated.json()["data"]["cover_image_url"] == "r2://covers/toniq.png"
    public = await client.get("/api/v1/app/apps")
    assert public.json()["data"][0]["cover_image_url"] == "https://r2/signed"

    # Other updates leave it alone; null clears it.
    renamed = await client.patch(
        f"/api/v1/admin/apps/{app_id}", json={"name": "Toniq 2"}, headers=_auth(admin)
    )
    assert renamed.json()["data"]["cover_image_url"] == "r2://covers/toniq.png"
    cleared = await client.patch(
        f"/api/v1/admin/apps/{app_id}", json={"cover_image_url": None}, headers=_auth(admin)
    )
    assert cleared.json()["data"]["cover_image_url"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cover", ["ftp://x/y.png", "r2://bucket-only", "/local.png"])
async def test_bad_cover_image_url_is_rejected(client, db_session, cover):
    admin = await _create_user(db_session)
    body = {**PAID_APP, "cover_image_url": cover}
    resp = await client.post("/api/v1/admin/apps", json=body, headers=_auth(admin))
    assert resp.status_code == 422


async def _create_named(client, admin, name):
    resp = await client.post(
        "/api/v1/admin/apps",
        json={"name": name, "platforms": {"windows": f"r2://installers/{name}.exe"}},
        headers=_auth(admin),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["data"]["id"]


@pytest.mark.asyncio
async def test_new_apps_are_appended_and_can_be_reordered(client, db_session):
    admin = await _create_user(db_session)
    a = await _create_named(client, admin, "Zeta")
    b = await _create_named(client, admin, "Alpha")
    c = await _create_named(client, admin, "Mid")

    # Creation order, not alphabetical.
    listed = await client.get("/api/v1/admin/apps", headers=_auth(admin))
    assert [x["id"] for x in listed.json()["data"]] == [a, b, c]

    resp = await client.put(
        "/api/v1/admin/apps/order", json={"app_ids": [c, a, b]}, headers=_auth(admin)
    )
    assert resp.status_code == 200, resp.text
    assert [x["id"] for x in resp.json()["data"]] == [c, a, b]
    assert [x["position"] for x in resp.json()["data"]] == [0, 1, 2]

    public = await client.get("/api/v1/app/apps")
    assert [x["id"] for x in public.json()["data"]] == [c, a, b]

    # A partial list moves those apps to the front; the rest keep their order.
    partial = await client.put(
        "/api/v1/admin/apps/order", json={"app_ids": [b]}, headers=_auth(admin)
    )
    assert [x["id"] for x in partial.json()["data"]] == [b, c, a]


@pytest.mark.asyncio
async def test_reorder_rejects_unknown_and_duplicate_ids(client, db_session):
    admin = await _create_user(db_session)
    a = await _create_named(client, admin, "One")

    unknown = await client.put(
        "/api/v1/admin/apps/order",
        json={"app_ids": [a, str(uuid.uuid4())]},
        headers=_auth(admin),
    )
    assert unknown.status_code == 404

    dup = await client.put(
        "/api/v1/admin/apps/order", json={"app_ids": [a, a]}, headers=_auth(admin)
    )
    assert dup.status_code == 422


@pytest.mark.asyncio
async def test_non_admin_cannot_reorder(client, db_session):
    user = await _create_user(db_session, role=UserRole.user)
    resp = await client.put(
        "/api/v1/admin/apps/order", json={"app_ids": [str(uuid.uuid4())]}, headers=_auth(user)
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_app_multiple_images_and_public_detail_endpoint(client, db_session, monkeypatch):
    admin = await _create_user(db_session)
    headers = _auth(admin)

    gallery = [
        "https://cdn.kida.test/apps/images/shot1.png",
        "r2://installers/screenshots/shot2.png",
        "s3://kida-content/apps/images/shot3.webp",
    ]
    created = await client.post(
        "/api/v1/admin/apps",
        json={
            "name": "Toniq Studio",
            "description": "Live pad player for Mac and Windows.",
            "cover_image_url": "https://cdn.kida.test/apps/covers/toniq.png",
            "images": gallery,
            "platforms": {"macos": "r2://installers/toniq.dmg", "android": "https://play.google.com/toniq"},
            "is_paid": True,
            "price": "15000.00",
            "currency": "NGN",
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    app_data = created.json()["data"]
    app_id = app_data["id"]
    assert app_data["images"] == gallery

    # Mock presigned URLs for r2:// and s3:// resolution on public endpoints.
    async def _fake_r2(key, expiry_seconds=900, bucket=None):
        return f"https://signed-r2.test/{bucket}/{key}"

    async def _fake_s3(key, expiry_seconds=900, bucket=None):
        return f"https://signed-s3.test/{bucket}/{key}"

    monkeypatch.setattr("app.services.s3_service.generate_r2_presigned_url", _fake_r2)
    monkeypatch.setattr("app.services.s3_service.generate_presigned_url", _fake_s3)

    expected_resolved = [
        "https://cdn.kida.test/apps/images/shot1.png",
        "https://signed-r2.test/installers/screenshots/shot2.png",
        "https://signed-s3.test/kida-content/apps/images/shot3.webp",
    ]

    # Public detail by UUID
    by_id = await client.get(f"/api/v1/app/apps/{app_id}")
    assert by_id.status_code == 200
    detail = by_id.json()["data"]
    assert detail["id"] == app_id
    assert detail["name"] == "Toniq Studio"
    assert detail["description"] == "Live pad player for Mac and Windows."
    assert detail["cover_image_url"] == "https://cdn.kida.test/apps/covers/toniq.png"
    assert detail["images"] == expected_resolved
    assert detail["links"] == {"android": "https://play.google.com/toniq"}
    assert "platforms" not in detail  # private desktop installer URLs stay hidden

    # Public detail by case-insensitive name
    by_name = await client.get("/api/v1/app/apps/toniq studio")
    assert by_name.status_code == 200
    assert by_name.json()["data"]["id"] == app_id

    # Public list also carries resolved images
    listed = await client.get("/api/v1/app/apps")
    assert listed.status_code == 200
    assert listed.json()["data"][0]["images"] == expected_resolved

    # Partial PATCH without images preserves existing images; PATCH with new order updates them
    keep = await client.patch(
        f"/api/v1/admin/apps/{app_id}",
        json={"description": "Updated description"},
        headers=headers,
    )
    assert keep.status_code == 200
    assert keep.json()["data"]["images"] == gallery

    reordered = await client.patch(
        f"/api/v1/admin/apps/{app_id}",
        json={"images": [gallery[2], gallery[0]]},
        headers=headers,
    )
    assert reordered.status_code == 200
    assert reordered.json()["data"]["images"] == [gallery[2], gallery[0]]

    # Deactivating hides app from public detail (404)
    await client.patch(
        f"/api/v1/admin/apps/{app_id}",
        json={"is_active": False},
        headers=headers,
    )
    assert (await client.get(f"/api/v1/app/apps/{app_id}")).status_code == 404
    assert (await client.get("/api/v1/app/apps/Toniq Studio")).status_code == 404


@pytest.mark.asyncio
async def test_app_images_validation_rejects_bad_urls_and_excess_count(client, db_session):
    admin = await _create_user(db_session)
    headers = _auth(admin)

    bad_scheme = await client.post(
        "/api/v1/admin/apps",
        json={
            "name": "BadImgApp",
            "platforms": {"windows": "r2://installers/a.exe"},
            "images": ["javascript:alert(1)"],
        },
        headers=headers,
    )
    assert bad_scheme.status_code == 422

    too_many = await client.post(
        "/api/v1/admin/apps",
        json={
            "name": "TooManyImgs",
            "platforms": {"windows": "r2://installers/a.exe"},
            "images": [f"https://cdn.kida.test/{i}.png" for i in range(13)],
        },
        headers=headers,
    )
    assert too_many.status_code == 422


@pytest.mark.asyncio
async def test_app_dynamic_features_crud_and_public_exposure(client, db_session):
    admin = await _create_user(db_session)
    headers = _auth(admin)

    # Mix structured feature objects and plain string shorthand
    created = await client.post(
        "/api/v1/admin/apps",
        json={
            "name": "FeaturePad",
            "platforms": {"macos": "r2://installers/featurepad.dmg"},
            "features": [
                {
                    "title": "Offline Playback",
                    "description": "Runs reliably on stage without internet.",
                    "icon": "wifi-off",
                },
                "MIDI Controller Support",
            ],
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    app_data = created.json()["data"]
    app_id = app_data["id"]
    expected = [
        {
            "title": "Offline Playback",
            "description": "Runs reliably on stage without internet.",
            "icon": "wifi-off",
        },
        {
            "title": "MIDI Controller Support",
            "description": None,
            "icon": None,
        },
    ]
    assert app_data["features"] == expected

    # Public detail and list both expose features in order
    detail = await client.get(f"/api/v1/app/apps/{app_id}")
    assert detail.status_code == 200
    assert detail.json()["data"]["features"] == expected

    listed = await client.get("/api/v1/app/apps")
    assert listed.json()["data"][0]["features"] == expected

    # Partial PATCH without features preserves them; PATCH with new list updates; null clears
    keep = await client.patch(
        f"/api/v1/admin/apps/{app_id}",
        json={"description": "Still has features"},
        headers=headers,
    )
    assert keep.status_code == 200
    assert keep.json()["data"]["features"] == expected

    updated = await client.patch(
        f"/api/v1/admin/apps/{app_id}",
        json={"features": [{"title": "Zero Latency", "icon": "zap"}]},
        headers=headers,
    )
    assert updated.status_code == 200
    assert updated.json()["data"]["features"] == [
        {"title": "Zero Latency", "description": None, "icon": "zap"}
    ]

    cleared = await client.patch(
        f"/api/v1/admin/apps/{app_id}",
        json={"features": None},
        headers=headers,
    )
    assert cleared.status_code == 200
    assert cleared.json()["data"]["features"] == []

    # Validation: blank title and >20 items rejected
    assert (
        await client.patch(
            f"/api/v1/admin/apps/{app_id}",
            json={"features": [{"title": "   "}]},
            headers=headers,
        )
    ).status_code == 422
    assert (
        await client.patch(
            f"/api/v1/admin/apps/{app_id}",
            json={"features": [f"Feat {i}" for i in range(21)]},
            headers=headers,
        )
    ).status_code == 422


