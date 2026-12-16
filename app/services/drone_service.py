import uuid
from collections.abc import Iterable

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload
from fastapi import UploadFile

from app.models.admin_audit_log import AdminAction
from app.models.drone_pad import Drone, DronePad, DronePadCategory, MusicalKey
from app.models.purchase import Purchase
from app.models.monthly_download_usage import MonthlyQuotaType
from app.models.user import User
from app.schemas.drone_pad import (
    DronePadCategoryCreate,
    DronePadCreate,
    DronePadFilter,
    DronePadUpdate,
)
from app.exceptions import NotFoundError, EntitlementError
from app.services import (
    admin_audit_service, monthly_quota_service, price_sync_service, readiness, s3_service,
)
from app.utils.audio_validator import validate_wav_upload


# The keys a drone group has to cover before it is worth publishing. A player
# transposes from these four, so a group missing one leaves a hole nothing else
# fills — which is why the set is checked at upload rather than left to whoever
# notices later. Extra keys on top are welcome; only these are compulsory.
REQUIRED_KEYS: tuple[MusicalKey, ...] = (
    MusicalKey.C_sharp,
    MusicalKey.E,
    MusicalKey.G,
    MusicalKey.A_sharp,
)


def ensure_required_keys(keys: Iterable[MusicalKey]) -> None:
    """Refuse a drone whose pads do not cover REQUIRED_KEYS.

    Named in the error both ways round — what is required and what is actually
    missing — because the uploader is looking at a directory of files and needs
    to know which ones to go and render, not just that something is wrong. The
    lists are in ``data`` too, so the upload form can mark the gaps itself.

    One pad can never satisfy four keys, so this is also what closes the
    single-pad upload endpoints: a whole group goes up at once, or not at all.
    """
    present = set(keys)
    missing = [key.value for key in REQUIRED_KEYS if key not in present]
    if not missing:
        return

    from app.exceptions import AppError

    required = ", ".join(key.value for key in REQUIRED_KEYS)
    raise AppError(
        f"A drone must cover at least the keys {required} — "
        f"missing {', '.join(missing)}. Upload the whole set in one request "
        "(POST /drones/bulk, one file per key).",
        status_code=422,
        data={
            "required_keys": [key.value for key in REQUIRED_KEYS],
            "missing_keys": missing,
        },
    )


async def create_category(
    db: AsyncSession,
    data: DronePadCategoryCreate,
    created_by: uuid.UUID,
) -> DronePadCategory:
    existing = await db.scalar(select(DronePadCategory).where(DronePadCategory.name == data.name))
    if existing:
        from app.exceptions import AppError
        raise AppError(f"Category '{data.name}' already exists", status_code=409)
    category = DronePadCategory(name=data.name, description=data.description, created_by=created_by)
    db.add(category)
    await db.commit()
    await db.refresh(category)
    return category


async def get_category(db: AsyncSession, category_id: uuid.UUID) -> DronePadCategory:
    category = await db.get(DronePadCategory, category_id)
    if not category:
        raise NotFoundError(f"Drone pad category {category_id} not found")
    return category


async def list_categories(db: AsyncSession) -> list[DronePadCategory]:
    result = await db.scalars(select(DronePadCategory).order_by(DronePadCategory.name))
    return list(result.all())


async def delete_category(db: AsyncSession, category_id: uuid.UUID) -> None:
    category = await get_category(db, category_id)
    await db.execute(
        Drone.__table__.update()
        .where(Drone.category_id == category_id)
        .values(category_id=None)
    )
    await db.delete(category)
    await db.commit()


def _thumbnail_url_for_key(key: str | None) -> str | None:
    if not key:
        return None
    from app.config import get_settings
    base = get_settings().s3_cloudfront_url.rstrip("/")
    return f"{base}/{key}" if base else key


async def _load_drone(db: AsyncSession, drone_id: uuid.UUID) -> Drone | None:
    return await db.scalar(
        select(Drone)
        .options(
            selectinload(Drone.category),
            selectinload(Drone.pads).selectinload(DronePad.drone),
        )
        .where(Drone.id == drone_id)
    )


async def create_drone(
    db: AsyncSession,
    file: UploadFile,
    data: DronePadCreate,
    created_by: User,
    thumbnail: UploadFile | None = None,
) -> Drone:
    # A one-pad group cannot cover the required keys, so this always refuses.
    # Kept as the one place the rule is written rather than a bespoke "use the
    # bulk endpoint" error the two routers would each have to carry.
    ensure_required_keys([data.key])
    if data.category_id is not None:
        await get_category(db, data.category_id)
    wav_bytes = await validate_wav_upload(file)

    drone_id = str(uuid.uuid4())
    pad_id = str(uuid.uuid4())
    raw_key = s3_service.s3_key_for_raw_drone(pad_id)
    await s3_service.upload_bytes(raw_key, wav_bytes, "audio/wav")

    thumb_url = None
    thumb_key = None
    if thumbnail:
        thumb_bytes = await thumbnail.read()
        content_type = thumbnail.content_type or "image/jpeg"
        ext = content_type.split("/")[-1] if "/" in content_type else "jpg"
        thumb_key = s3_service.s3_key_for_drone_thumbnail(
            drone_id, ext, s3_service.content_digest(thumb_bytes)
        )
        await s3_service.upload_bytes(thumb_key, thumb_bytes, content_type)
        thumb_url = _thumbnail_url_for_key(thumb_key)

    drone = Drone(
        id=uuid.UUID(drone_id),
        title=data.title,
        description=data.description,
        thumbnail_url=thumb_url,
        price=data.price,
        is_free=data.is_free,
        desired_price_usd=data.desired_price_usd,
        category_id=data.category_id,
        created_by=created_by.id,
    )
    if not drone.is_free:
        price_sync_service.ensure_sku(drone, "drone")
    pad = DronePad(
        id=uuid.UUID(pad_id),
        drone_id=drone.id,
        key=data.key,
        duration=0,
        thumbnail_s3_key=thumb_key,
        status="processing",
    )
    db.add(drone)
    admin_audit_service.record_item(db, created_by, AdminAction.drone_created, drone)
    db.add(pad)
    await db.commit()
    loaded = await get_drone(db, drone.id)
    return loaded


async def get_drone(db: AsyncSession, drone_id: uuid.UUID) -> Drone:
    drone = await _load_drone(db, drone_id)
    if not drone:
        raise NotFoundError(f"Drone {drone_id} not found")
    return drone


async def get_drone_pad(db: AsyncSession, pad_id: uuid.UUID) -> DronePad:
    pad = await db.scalar(
        select(DronePad)
        .options(selectinload(DronePad.drone).selectinload(Drone.category))
        .where(DronePad.id == pad_id)
    )
    if not pad:
        raise NotFoundError(f"Drone pad {pad_id} not found")
    return pad


def _search_clause(query: str):
    """Free text over the fields a person would search by.

    Title, description and category name, ORed. A drone filed under "Cinematic"
    should be findable by that word even when its own title never says it. The
    dedicated `category_id` filter still ANDs with this for exact filtering.

    The category is matched with EXISTS rather than a join, so the query does
    not grow a row per category and needs no DISTINCT.
    """
    like = f"%{query}%"
    return or_(
        Drone.title.ilike(like),
        Drone.description.ilike(like),
        Drone.category.has(DronePadCategory.name.ilike(like)),
    )


async def list_drones(db: AsyncSession, filters: DronePadFilter) -> tuple[list[Drone], int]:
    q = select(Drone)
    if filters.ready_only:
        q = q.where(readiness.drone_is_ready())
    if filters.created_by:
        q = q.where(Drone.created_by == filters.created_by)
    if filters.search:
        q = q.where(_search_clause(filters.search))
    if filters.is_free is not None:
        q = q.where(Drone.is_free == filters.is_free)
    if filters.category_id is not None:
        q = q.where(Drone.category_id == filters.category_id)
    if filters.key:
        q = q.where(Drone.id.in_(select(DronePad.drone_id).where(DronePad.key == filters.key)))

    total = await db.scalar(select(func.count()).select_from(q.subquery()))

    q = (
        q.options(
            selectinload(Drone.category),
            selectinload(Drone.pads).selectinload(DronePad.drone),
        )
        .order_by(Drone.created_at.desc())
        .offset((filters.page - 1) * filters.page_size)
        .limit(filters.page_size)
    )
    result = await db.scalars(q)
    return list(result.all()), total or 0


async def get_drones_by_ids(db: AsyncSession, drone_ids: list[uuid.UUID]) -> list[DronePad]:
    result = await db.scalars(
        select(DronePad)
        .options(selectinload(DronePad.drone))
        .where(DronePad.id.in_(drone_ids))
        .order_by(DronePad.key)
    )
    return list(result.all())


async def check_download_entitlement(db: AsyncSession, user: User, pad: DronePad) -> None:
    if pad.drone.is_free:
        return
    purchase = await db.scalar(
        select(Purchase).where(
            Purchase.user_id == user.id,
            (
                (Purchase.drone_pad_id == pad.id)
                | (Purchase.item_id == pad.drone_id)
                | (Purchase.item_id == pad.id)
            ),
        )
    )
    if not purchase:
        raise EntitlementError()


async def bulk_create_drones(
    db: AsyncSession,
    files: list[UploadFile],
    keys: list,
    title: str,
    price,
    is_free: bool,
    category_id: uuid.UUID | None,
    created_by: User,
    thumbnail: UploadFile | None = None,
    description: str | None = None,
) -> tuple[Drone, list[DronePad]]:
    if len(files) != len(keys):
        from app.exceptions import AppError
        raise AppError("Number of files must match number of keys", status_code=422)

    # Before the thumbnail and the pads go to S3: a refused upload should leave
    # nothing behind to clean up.
    ensure_required_keys(keys)

    if category_id is not None:
        await get_category(db, category_id)

    drone_id = str(uuid.uuid4())
    thumb_url = None
    thumb_key = None
    if thumbnail:
        thumb_bytes = await thumbnail.read()
        content_type = thumbnail.content_type or "image/jpeg"
        ext = content_type.split("/")[-1] if "/" in content_type else "jpg"
        thumb_key = s3_service.s3_key_for_drone_thumbnail(
            drone_id, ext, s3_service.content_digest(thumb_bytes)
        )
        await s3_service.upload_bytes(thumb_key, thumb_bytes, content_type)
        thumb_url = _thumbnail_url_for_key(thumb_key)

    drone = Drone(
        id=uuid.UUID(drone_id),
        title=title,
        description=description,
        thumbnail_url=thumb_url,
        price=price,
        is_free=is_free,
        category_id=category_id,
        created_by=created_by.id,
    )
    if not drone.is_free:
        price_sync_service.ensure_sku(drone, "drone")
    db.add(drone)
    admin_audit_service.record_item(db, created_by, AdminAction.drone_created, drone)
    await db.flush()

    pads = []
    for file, key in zip(files, keys):
        wav_bytes = await validate_wav_upload(file)
        pad_id = str(uuid.uuid4())
        raw_key = s3_service.s3_key_for_raw_drone(pad_id)
        await s3_service.upload_bytes(raw_key, wav_bytes, "audio/wav")
        del wav_bytes

        pad = DronePad(
            id=uuid.UUID(pad_id),
            drone_id=drone.id,
            key=key,
            duration=0,
            thumbnail_s3_key=thumb_key,
            status="processing",
        )
        db.add(pad)
        pads.append(pad)

    await db.commit()
    loaded = await get_drone(db, drone.id)
    return loaded, loaded.pads


async def _download_items_for_pads(
    db: AsyncSession, user: User, pads: list[DronePad]
) -> list[dict]:
    results = []
    for pad in pads:
        if pad.status != "ready":
            continue
        try:
            await check_download_entitlement(db, user, pad)
        except EntitlementError:
            continue
        if not pad.file_s3_key:
            continue
        download_url = await s3_service.get_download_url(pad.file_s3_key, expiry_seconds=900)
        pad.drone.download_count += 1
        results.append({
            "drone_id": str(pad.drone_id),
            "drone_pad_id": str(pad.id),
            "title": pad.drone.title,
            "key": pad.key,
            "signed_url": download_url,
            "aes_key": pad.aes_key,
            "aes_iv": pad.aes_iv,
            "expires_in_seconds": 900,
        })
    await db.commit()
    return results


def _pads_for_key(drone: Drone, key: MusicalKey | None) -> list[DronePad]:
    if key is None:
        return list(drone.pads)
    return [p for p in drone.pads if p.key == key]


async def get_drone_downloads(
    db: AsyncSession, user: User, drone_id: uuid.UUID, key: MusicalKey | None = None
) -> list[dict]:
    from app.services import free_tier_service

    drone = await get_drone(db, drone_id)
    pads = _pads_for_key(drone, key)
    if key is not None and not pads:
        raise NotFoundError(f"Drone {drone_id} has no pad in key {key.value}")
    await free_tier_service.enforce_drone_download(db, user, drone, key)
    # One slot per drone group, however many of its pads are taken.
    await monthly_quota_service.enforce(
        db, user, MonthlyQuotaType.drone, str(drone.id)
    )
    return await _download_items_for_pads(db, user, pads)


async def get_title_downloads(
    db: AsyncSession, user: User, title: str, key: MusicalKey | None = None
) -> list[dict]:
    from app.exceptions import FreeTierLimitError, MonthlyDownloadLimitError
    from app.services import free_tier_service

    drones = list(
        await db.scalars(
            select(Drone)
            .options(
                selectinload(Drone.category),
                selectinload(Drone.pads).selectinload(DronePad.drone),
            )
            .where(Drone.title.ilike(title))
            .order_by(Drone.created_at)
        )
    )
    if not drones:
        raise NotFoundError(f"No drones found with title '{title}'")

    items: list[dict] = []
    matched_any = False
    refusal: FreeTierLimitError | MonthlyDownloadLimitError | None = None
    for drone in drones:
        pads = _pads_for_key(drone, key)
        if not pads:
            continue
        matched_any = True
        try:
            await free_tier_service.enforce_drone_download(db, user, drone, key)
            await monthly_quota_service.enforce(
                db, user, MonthlyQuotaType.drone, str(drone.id)
            )
        except (FreeTierLimitError, MonthlyDownloadLimitError) as exc:
            # Serve whatever the allowance still covers; only refuse outright
            # when nothing could be served at all.
            refusal = exc
            continue
        items.extend(await _download_items_for_pads(db, user, pads))
    if key is not None and not matched_any:
        raise NotFoundError(f"No '{title}' pad in key {key.value}")
    if not items and refusal is not None:
        raise refusal
    return items


async def update_drone(
    db: AsyncSession,
    drone_id: uuid.UUID,
    data: DronePadUpdate,
    actor: User,
    thumbnail: UploadFile | None = None,
) -> Drone:
    drone = await get_drone(db, drone_id)
    stale_keys: list[str] = []
    replaced: list[str] = []

    if thumbnail:
        old_thumb_key = drone.pads[0].thumbnail_s3_key if drone.pads else None
        thumb_bytes = await thumbnail.read()
        content_type = thumbnail.content_type or "image/jpeg"
        ext = content_type.split("/")[-1] if "/" in content_type else "jpg"
        new_thumb_key = s3_service.s3_key_for_drone_thumbnail(
            str(drone_id), ext, s3_service.content_digest(thumb_bytes)
        )
        await s3_service.upload_bytes(new_thumb_key, thumb_bytes, content_type)
        # Removed once the row naming the replacement is committed — deleting
        # here and then rolling back leaves the row pointing at nothing.
        if old_thumb_key != new_thumb_key:
            replaced.append("thumbnail")
            if old_thumb_key:
                stale_keys.append(old_thumb_key)
        drone.thumbnail_url = _thumbnail_url_for_key(new_thumb_key)
        for pad in drone.pads:
            pad.thumbnail_s3_key = new_thumb_key

    update_fields = data.model_dump(exclude_none=True)
    new_desired = update_fields.pop("desired_price_usd", None)
    for field, value in update_fields.items():
        setattr(drone, field, value)

    if new_desired is not None and new_desired != drone.desired_price_usd:
        drone.desired_price_usd = new_desired
        price_sync_service.mark_price_dirty(drone)
        if not drone.is_free:
            price_sync_service.ensure_sku(drone, "drone")

    admin_audit_service.record_item_edit(
        db, actor, AdminAction.drone_updated, drone, DronePadUpdate.model_fields, replaced
    )
    await db.commit()
    await s3_service.delete_objects_after_commit(stale_keys)
    return await get_drone(db, drone_id)


async def replace_pad_audio(
    db: AsyncSession,
    drone_id: uuid.UUID,
    pad_id: uuid.UUID,
    file: UploadFile,
    actor: User,
) -> DronePad:
    pad = await get_drone_pad(db, pad_id)
    if pad.drone_id != drone_id:
        raise NotFoundError(f"Pad {pad_id} not found in drone {drone_id}")

    wav_bytes = await validate_wav_upload(file)

    raw_key = s3_service.s3_key_for_raw_drone(str(pad_id))
    await s3_service.upload_bytes(raw_key, wav_bytes, "audio/wav")

    # The encrypted file and the preview keep their keys, which are derived from
    # the pad id, so the job that re-encodes this upload overwrites them in
    # place. Deleting them here frees no storage and leaves a pad whose job
    # never runs with no audio at all.
    pad.file_s3_key = None
    pad.preview_s3_key = None
    pad.status = "processing"
    admin_audit_service.record_item(
        db, actor, AdminAction.drone_updated, pad.drone,
        replaced=["audio"], pad=pad.key.value,
    )
    await db.commit()
    await db.refresh(pad)
    return pad


async def delete_drone(db: AsyncSession, drone_id: uuid.UUID, actor: User) -> None:
    drone = await get_drone(db, drone_id)
    keys_to_delete = [
        key
        for pad in drone.pads
        for key in (pad.file_s3_key, pad.preview_s3_key, pad.thumbnail_s3_key)
        if key
    ]
    admin_audit_service.record_item(db, actor, AdminAction.drone_deleted, drone)
    await db.delete(drone)
    await db.commit()

    # After the row is gone, for the same reason the update path waits: a
    # commit that fails once the objects are deleted leaves a drone the
    # catalogue still lists and nothing can play.
    await s3_service.delete_objects_after_commit(keys_to_delete)
