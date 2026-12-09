"""Purpose-scoped presigned upload URL endpoint tests."""
import uuid
from unittest.mock import MagicMock

import pytest

from app.models.user import User, UserRole
from app.services.auth_service import create_access_token, hash_password

PRESIGN = "/api/v1/admin/uploads/presign"


async def _make_user(db, role=UserRole.admin):
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4().hex}@test.com",
        password_hash=await hash_password("x"),
        full_name="Tester",
        role=role,
        is_verified=True,
    )
    db.add(user)
    await db.commit()
    return user


def _headers(user):
    return {"Authorization": f"Bearer {create_access_token(str(user.id), user.role.value)}"}


def _fake_settings(**over):
    defaults = dict(
        s3_bucket_name="kida-content",
        s3_cloudfront_url="https://cdn.kida.test/",
        r2_endpoint_url="https://acct.r2.cloudflarestorage.com",
        r2_bucket_name="kida-installers",
    )
    defaults.update(over)
    return MagicMock(**defaults)


@pytest.mark.asyncio
async def test_presign_requires_admin(client, db_session):
    assert (
        await client.post(PRESIGN, json={"purpose": "broadcast_image", "content_type": "image/png"})
    ).status_code == 403

    producer = await _make_user(db_session, role=UserRole.producer)
    resp = await client.post(
        PRESIGN,
        json={"purpose": "broadcast_image", "content_type": "image/png"},
        headers=_headers(producer),
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_presign_broadcast_image_success(client, db_session, monkeypatch):
    admin = await _make_user(db_session, role=UserRole.admin)
    calls = []

    async def _fake_presign(key, content_type, expiry_seconds=600, *, use_r2=False, bucket=None):
        calls.append((key, content_type, expiry_seconds, use_r2, bucket))
        return f"https://storage.signed.test/{bucket}/{key}?sig=abc"

    monkeypatch.setattr("app.services.s3_service.generate_presigned_upload_url", _fake_presign)
    monkeypatch.setattr("app.services.upload_presign_service.get_settings", _fake_settings)

    resp = await client.post(
        PRESIGN,
        json={
            "purpose": "broadcast_image",
            "content_type": "image/jpeg",
            "filename": "promo banner.jpg",
            "file_size": 1024 * 500,
        },
        headers=_headers(admin),
    )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["purpose"] == "broadcast_image"
    assert data["method"] == "PUT"
    assert data["headers"] == {"Content-Type": "image/jpeg"}
    assert data["expires_in"] == 600
    assert data["s3_key"].startswith("broadcasts/images/")
    assert data["s3_key"].endswith(".jpg")
    assert data["storage_uri"] == f"s3://kida-content/{data['s3_key']}"
    assert data["public_url"] == f"https://cdn.kida.test/{data['s3_key']}"
    assert data["upload_url"].startswith("https://storage.signed.test/kida-content/")
    assert calls[0][3] is False  # use_r2=False


@pytest.mark.asyncio
async def test_presign_app_installer_uses_r2_and_sanitizes_filename(client, db_session, monkeypatch):
    admin = await _make_user(db_session, role=UserRole.admin)
    calls = []

    async def _fake_presign(key, content_type, expiry_seconds=600, *, use_r2=False, bucket=None):
        calls.append((key, content_type, use_r2, bucket))
        return f"https://r2.signed.test/{bucket}/{key}?sig=xyz"

    monkeypatch.setattr("app.services.s3_service.generate_presigned_upload_url", _fake_presign)
    monkeypatch.setattr("app.services.upload_presign_service.get_settings", _fake_settings)

    resp = await client.post(
        PRESIGN,
        json={
            "purpose": "app_installer",
            "content_type": "application/x-apple-diskimage",
            "filename": "../../Kida Studio 2.0 (arm64).dmg",
            "file_size": 50 * 1024 * 1024,
        },
        headers=_headers(admin),
    )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["public_url"] is None
    assert data["s3_key"].startswith("apps/installers/")
    assert data["s3_key"].endswith("/Kida-Studio-2.0-arm64-.dmg") or data["s3_key"].endswith(".dmg")
    assert ".." not in data["s3_key"]
    assert data["storage_uri"] == f"r2://kida-installers/{data['s3_key']}"
    assert calls[0][2] is True  # use_r2=True
    assert calls[0][3] == "kida-installers"


@pytest.mark.asyncio
async def test_presign_rejects_disallowed_content_type_and_oversized(client, db_session, monkeypatch):
    admin = await _make_user(db_session, role=UserRole.admin)
    monkeypatch.setattr("app.services.upload_presign_service.get_settings", _fake_settings)

    bad_type = await client.post(
        PRESIGN,
        json={"purpose": "broadcast_image", "content_type": "image/svg+xml"},
        headers=_headers(admin),
    )
    assert bad_type.status_code == 422

    bad_purpose = await client.post(
        PRESIGN,
        json={"purpose": "unknown_thing", "content_type": "image/png"},
        headers=_headers(admin),
    )
    assert bad_purpose.status_code == 422

    too_big = await client.post(
        PRESIGN,
        json={
            "purpose": "broadcast_image",
            "content_type": "image/png",
            "file_size": 6 * 1024 * 1024,
        },
        headers=_headers(admin),
    )
    assert too_big.status_code == 413


@pytest.mark.asyncio
async def test_presign_returns_503_when_storage_unconfigured(client, db_session, monkeypatch):
    admin = await _make_user(db_session, role=UserRole.admin)

    monkeypatch.setattr(
        "app.services.upload_presign_service.get_settings",
        lambda: _fake_settings(s3_cloudfront_url=""),
    )
    no_cdn = await client.post(
        PRESIGN,
        json={"purpose": "broadcast_image", "content_type": "image/png"},
        headers=_headers(admin),
    )
    assert no_cdn.status_code == 503

    monkeypatch.setattr(
        "app.services.upload_presign_service.get_settings",
        lambda: _fake_settings(r2_endpoint_url="", r2_bucket_name=""),
    )
    no_r2 = await client.post(
        PRESIGN,
        json={"purpose": "app_installer", "content_type": "application/zip"},
        headers=_headers(admin),
    )
    assert no_r2.status_code == 503
