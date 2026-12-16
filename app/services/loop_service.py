import uuid
import re
import structlog
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import and_, case, func, or_, select, tuple_, update
from app.models.admin_audit_log import AdminAction
from app.models.like import Like
from app.models.loop import Genre, Loop
from app.models.purchase import Purchase
from app.models.user import User
from app.schemas.loop import (
    TIME_SIGNATURE_RE, LoopCreate, LoopUpdate, LoopFilter, LoopResponse,
    equivalent_time_signatures,
)
from app.exceptions import AppError, NotFoundError, EntitlementError
from app.services import admin_audit_service, price_sync_service, s3_service
from app.utils.audio_validator import validate_wav_upload
from fastapi import UploadFile

log = structlog.get_logger()


def _slugify(title: str, uid: str) -> str:
    slug = re.sub(r"[^\w\s-]", "", title.lower())
    slug = re.sub(r"[\s_-]+", "-", slug).strip("-")
    return f"{slug}-{uid[:8]}"


async def create_loop(
    db: AsyncSession,
    file: UploadFile,
    data: LoopCreate,
    created_by: User,
    thumbnail: UploadFile | None = None,
) -> Loop:
    wav_bytes = await validate_wav_upload(file)

    loop_id = str(uuid.uuid4())
    raw_key = s3_service.s3_key_for_raw_loop(loop_id)
    await s3_service.upload_bytes(raw_key, wav_bytes, "audio/wav")

    thumb_key = None
    if thumbnail:
        thumb_bytes = await thumbnail.read()
        content_type = thumbnail.content_type or "image/jpeg"
        ext = content_type.split("/")[-1] if "/" in content_type else "jpg"
        thumb_key = s3_service.s3_key_for_loop_thumbnail(
            loop_id, ext, s3_service.content_digest(thumb_bytes)
        )
        await s3_service.upload_bytes(thumb_key, thumb_bytes, content_type)

    loop = Loop(
        id=uuid.UUID(loop_id),
        title=data.title,
        slug=_slugify(data.title, loop_id),
        genre=data.genre,
        bpm=data.bpm,
        time_signature=data.time_signature,
        duration=0,
        tempo_feel=data.tempo_feel,
        tags=data.tags,
        price=data.price,
        is_free=data.is_free,
        is_paid=not data.is_free,
        desired_price_usd=data.desired_price_usd,
        thumbnail_s3_key=thumb_key,
        created_by=created_by.id,
        status="processing",
        position=await _top_of_arrangement(db),
    )
    if not loop.is_free:
        price_sync_service.ensure_sku(loop, "loop")
    db.add(loop)
    admin_audit_service.record_item(db, created_by, AdminAction.loop_created, loop)
    await db.commit()
    await db.refresh(loop)
    return loop


async def _top_of_arrangement(db: AsyncSession) -> int | None:
    """Where a new upload goes in the arranged order: above every arranged loop.

    Unarranged loops are listed after all arranged ones, so once anything is
    arranged a new upload left unarranged would land at the bottom of the
    catalogue users browse — on a page nobody reaches. Putting it first is
    where newest-first would have shown it, and an admin can move it from
    there. With nothing arranged it stays unarranged, which already lists it
    first. Positions below 0 are fine: the next arrange renumbers from 0.
    """
    top = await db.scalar(select(func.min(Loop.position)))
    return None if top is None else top - 1


async def get_loop(db: AsyncSession, loop_id: uuid.UUID) -> Loop:
    loop = await db.get(Loop, loop_id)
    if not loop:
        raise NotFoundError(f"Loop {loop_id} not found")
    return loop


def _searched_time_signature(query: str) -> str | None:
    """The search term as a time signature, or None if it is not one.

    Shared by the WHERE and the ORDER BY so the two can never disagree about
    what counts as a signature search.
    """
    signature = query.strip()
    return signature if TIME_SIGNATURE_RE.fullmatch(signature) else None


def _search_clause(query: str):
    """Free text over the fields a person would search by.

    Title, description, genre and time signature, ORed — searching "worship"
    should surface a worship-genre loop whose title never says the word, and a
    loop whose description mentions it. The dedicated `genre` and
    `time_signature` parameters still exist for exact filtering and AND with
    this.

    Genre is matched by resolving the term to enum members first, so the
    comparison runs against the display value ("Afrobeat Worship") rather than
    the stored label, and against an indexed equality rather than a cast.

    Time signature joins only when the whole term parses as one. Anything
    looser would be worse than not matching: "6" alone would drag in 6/8 and
    6/4 alongside every title with a 6 in it, and the column is exact enough
    that a partial match has no sensible meaning. The term is widened to every
    spelling of the same bar length, so searching 3/4 also surfaces the 6/8
    loops the same producers would have filed either way. Searching is the
    forgiving half of the pair — the `time_signature` filter stays exact.
    """
    like = f"%{query}%"
    clauses = [Loop.title.ilike(like), Loop.description.ilike(like)]
    genres = Genre.matching(query)
    if genres:
        clauses.append(Loop.genre.in_(genres))
    signature = _searched_time_signature(query)
    if signature:
        clauses.append(
            Loop.time_signature.in_(equivalent_time_signatures(signature))
        )
    return or_(*clauses)


async def list_loops(db: AsyncSession, filters: LoopFilter) -> tuple[list[Loop], int]:
    q = select(Loop)
    if filters.ready_only:
        # A loop is browsable only once its audio is on S3. Before that,
        # preview and download both refuse it with a 409, so listing it puts
        # something in the catalogue that cannot be played or bought.
        q = q.where(Loop.status == "ready")
    if filters.status:
        q = q.where(Loop.status == filters.status)
    if filters.created_by:
        q = q.where(Loop.created_by == filters.created_by)
    if filters.search:
        q = q.where(_search_clause(filters.search))
    if filters.genre:
        q = q.where(Loop.genre == filters.genre)
    if filters.bpm_min is not None:
        q = q.where(Loop.bpm >= filters.bpm_min)
    if filters.bpm_max is not None:
        q = q.where(Loop.bpm <= filters.bpm_max)
    if filters.key:
        q = q.where(Loop.key.ilike(f"%{filters.key}%"))
    if filters.time_signature:
        q = q.where(Loop.time_signature.in_(filters.time_signature))
    if filters.tempo_feel:
        q = q.where(Loop.tempo_feel == filters.tempo_feel)
    if filters.is_free is not None:
        q = q.where(Loop.is_free == filters.is_free)
    if filters.tags:
        q = q.where(Loop.tags.overlap(filters.tags))

    count_q = select(func.count()).select_from(q.subquery())
    total = await db.scalar(count_q)

    # Aggregate likes once for ranking the catalogue, instead of executing a
    # correlated count for every candidate row before the LIMIT is applied.
    liked_order = None
    if filters.sort == "most_liked":
        likes = (
            select(Like.loop_id, func.count(Like.id).label("count"))
            .where(Like.loop_id.is_not(None)).group_by(Like.loop_id).subquery()
        )
        q = q.outerjoin(likes, likes.c.loop_id == Loop.id)
        liked_order = func.coalesce(likes.c.count, 0).desc()

    if filters.after is not None:
        marker = (await db.execute(select(
            Loop.id, Loop.position, Loop.created_at, Loop.time_signature,
            Loop.download_count, Loop.play_count,
        ).where(Loop.id == filters.after))).one_or_none()
        if marker is None:
            raise NotFoundError("Pagination cursor loop not found")
        older = tuple_(Loop.created_at, Loop.id) < tuple_(
            marker.created_at, marker.id,
            types=(Loop.created_at.type, Loop.id.type),
        )
        if filters.sort == "custom":
            if marker.position is None:
                after = and_(Loop.position.is_(None), older)
            else:
                after = or_(
                    Loop.position.is_(None), Loop.position > marker.position,
                    and_(Loop.position == marker.position, older),
                )
        elif filters.sort in ("most_downloaded", "most_played", "most_liked"):
            if filters.sort == "most_liked":
                value = await db.scalar(select(func.count(Like.id)).where(Like.loop_id == marker.id))
                metric = func.coalesce(likes.c.count, 0)
            elif filters.sort == "most_downloaded":
                value, metric = marker.download_count, Loop.download_count
            else:
                value, metric = marker.play_count, Loop.play_count
            after = or_(metric < value, and_(metric == value, Loop.id < marker.id))
        else:
            after = older
        searched = _searched_time_signature(filters.search) if filters.search else None
        if searched:
            rank = case((Loop.time_signature == searched, 0), else_=1)
            marker_rank = 0 if marker.time_signature == searched else 1
            after = or_(rank > marker_rank, and_(rank == marker_rank, after))
        q = q.where(after)

    sort_map = {
        "newest": [Loop.created_at.desc()],
        "most_downloaded": [Loop.download_count.desc()],
        "most_played": [Loop.play_count.desc()],
        "most_liked": [liked_order],
        # Arranged loops first, in the order an admin put them; the rest after,
        # newest first, so an upload nobody has placed yet is still listed.
        "custom": [Loop.position.asc().nulls_last(), Loop.created_at.desc()],
    }
    order_by = []
    if filters.search:
        searched = _searched_time_signature(filters.search)
        if searched:
            # Widening 6/8 to take in 3/4 must not bury what was actually
            # asked for: the loops in the searched signature lead, the ones
            # merely equivalent to it follow. Only a tiebreak — `sort` still
            # orders within each group, so an explicit most_downloaded is
            # honoured, just downloads-within-relevance.
            order_by.append(case((Loop.time_signature == searched, 0), else_=1))
    order_by.extend(sort_map.get(filters.sort, sort_map["newest"]))
    # Counts tie constantly (every unliked loop has 0), and Postgres may order
    # tied rows differently per query — so without a final key a loop could
    # show on two pages, or none.
    order_by.append(Loop.id.desc())
    q = q.order_by(*order_by)
    q = q.offset((filters.page - 1) * filters.page_size).limit(filters.page_size)
    result = await db.scalars(q)
    return list(result.all()), total or 0


async def arrange_loops(db: AsyncSession, loop_ids: list[uuid.UUID]) -> list[uuid.UUID]:
    """Put the given loops first in the arranged order, in this order.

    Loops already arranged but not listed keep their relative order after the
    ones listed, so moving one loop only needs that loop (and whatever should
    sit above it) sent, not the whole arrangement. Loops never arranged stay
    unarranged. Returns every arranged loop's id, in its new order.
    """
    found = set(await db.scalars(select(Loop.id).where(Loop.id.in_(loop_ids))))
    unknown = [str(loop_id) for loop_id in loop_ids if loop_id not in found]
    if unknown:
        raise NotFoundError(f"Unknown loop id(s): {', '.join(unknown)}")

    listed = set(loop_ids)
    already_arranged = await db.scalars(
        select(Loop.id)
        .where(Loop.position.is_not(None))
        .order_by(Loop.position, Loop.id)
    )
    ordered = list(loop_ids) + [i for i in already_arranged if i not in listed]
    # Renumbered from 0 every time, which also closes any gaps a loop taken
    # out with unarrange_loop left behind.
    await db.execute(
        update(Loop)
        .where(Loop.id.in_(ordered))
        .values(position=case(
            {loop_id: index for index, loop_id in enumerate(ordered)},
            value=Loop.id,
        ))
    )
    await db.commit()
    return ordered


async def unarrange_loop(db: AsyncSession, loop_id: uuid.UUID) -> None:
    """Take a loop out of the arranged order; it goes back to newest-first."""
    loop = await get_loop(db, loop_id)
    loop.position = None
    await db.commit()


def like_count_expr():
    """A loop's like count, correlated to the outer Loop row — for sorting."""
    return (
        select(func.count(Like.id))
        .where(Like.loop_id == Loop.id)
        .correlate(Loop)
        .scalar_subquery()
    )


async def like_counts(
    db: AsyncSession, loop_ids: list[uuid.UUID]
) -> dict[uuid.UUID, int]:
    """Like counts for a page of loops, in one grouped query.

    Loops nobody has liked have no rows and are absent from the result, so
    callers should read it with `.get(loop_id, 0)`.
    """
    if not loop_ids:
        return {}
    rows = await db.execute(
        select(Like.loop_id, func.count(Like.id))
        .where(Like.loop_id.in_(loop_ids))
        .group_by(Like.loop_id)
    )
    return dict(rows.all())


async def serialize_loops(
    db: AsyncSession, loops: list[Loop], schema: type[LoopResponse] = LoopResponse
) -> list[dict]:
    """Dump loops for a response, each with its `like_count` filled in.

    Every endpoint returning loops goes through here so the count is never
    silently left at its default 0, and a page costs one count query however
    many loops it holds.
    """
    likes = await like_counts(db, [loop.id for loop in loops])
    return [
        schema.model_validate(loop)
        .model_copy(update={"like_count": likes.get(loop.id, 0)})
        .model_dump()
        for loop in loops
    ]


async def increment_play_count(db: AsyncSession, loop_id: uuid.UUID) -> None:
    loop = await get_loop(db, loop_id)
    loop.play_count += 1
    await db.commit()


def assert_loop_ready(loop: Loop) -> None:
    """Refuse to serve a loop whose audio is not on S3 yet.

    Replacing a loop's audio (see update_loop) clears file_s3_key/preview_s3_key
    and flips status to "processing" until the Celery job re-encrypts the upload.
    Without this guard the download endpoint happily signs a URL for a NULL key —
    the client gets a 200 pointing at ".../None" with null aes_key/aes_iv, which
    fails on the device long after the request looked successful.
    """
    if loop.status != "ready" or not loop.file_s3_key:
        raise AppError(
            "This loop is still being processed and cannot be downloaded yet",
            status_code=409,
            data={"status": loop.status},
        )


async def assert_audio_present(loop: Loop) -> None:
    """Refuse a loop whose audio is not in the bucket the API is reading.

    assert_loop_ready can only see what the row says, and the row says ready
    for as long as nobody looks. Downloading spends a free-tier slot — a
    lifetime grant — or a month's quota before the URL is handed over, so a key
    that resolves to nothing costs the caller something real and returns a link
    that 404s.

    Only an answered "not there" refuses. A store that cannot be asked — a HEAD
    its policy denies, a moment's outage — leaves the caller exactly as well off
    as before this check existed, since a safeguard against broken links must
    not become an outage of its own.
    """
    if loop.file_s3_key:
        try:
            if await s3_service.object_exists(loop.file_s3_key):
                return
        except Exception as exc:  # noqa: BLE001 - a safeguard, not a gate
            log.warning(
                "audio_presence_unverified",
                loop_id=str(loop.id),
                key=loop.file_s3_key,
                error=str(exc),
            )
            return
    raise AppError(
        "This loop's audio is missing from storage and cannot be downloaded",
        status_code=409,
        data={"status": loop.status, "reason": "missing_object"},
    )


async def check_download_entitlement(
    db: AsyncSession, user: User, loop: Loop
) -> None:
    if loop.is_free:
        return
    purchase = await db.scalar(
        select(Purchase).where(
            Purchase.user_id == user.id,
            Purchase.loop_id == loop.id,
        )
    )
    if not purchase:
        raise EntitlementError()


async def update_loop(
    db: AsyncSession,
    loop_id: uuid.UUID,
    data: LoopUpdate,
    actor: User,
    thumbnail: UploadFile | None = None,
    file: UploadFile | None = None,
) -> tuple[Loop, bool]:
    loop = await get_loop(db, loop_id)

    # Old assets are removed once the row naming their replacement is committed,
    # never before: a request can still fail after this point — the audio below
    # is validated after the thumbnail is written — and a rollback would leave
    # the row pointing at an object that is already gone.
    stale_keys: list[str] = []
    replaced: list[str] = []

    if thumbnail:
        thumb_bytes = await thumbnail.read()
        content_type = thumbnail.content_type or "image/jpeg"
        ext = content_type.split("/")[-1] if "/" in content_type else "jpg"
        new_thumb_key = s3_service.s3_key_for_loop_thumbnail(
            str(loop_id), ext, s3_service.content_digest(thumb_bytes)
        )
        old_thumb_key = loop.thumbnail_s3_key
        # Upload first: deleting first left the row pointing at a missing object
        # if the upload then failed. Re-uploading identical bytes lands on the
        # same key, so only remove the old one when it really is a different key.
        await s3_service.upload_bytes(new_thumb_key, thumb_bytes, content_type)
        loop.thumbnail_s3_key = new_thumb_key
        if old_thumb_key != new_thumb_key:
            replaced.append("thumbnail")
            if old_thumb_key:
                stale_keys.append(old_thumb_key)

    should_reprocess = False
    if file:
        wav_bytes = await validate_wav_upload(file)
        raw_key = s3_service.s3_key_for_raw_loop(str(loop_id))
        await s3_service.upload_bytes(raw_key, wav_bytes, "audio/wav")
        # The encrypted file and the preview are not deleted here. Both keys are
        # derived from the loop id alone, so the job that re-encodes this upload
        # overwrites them in place — deleting first frees no storage and only
        # widens the window where a loop whose job never runs has no audio left
        # at all. The columns are cleared so nothing serves the old audio in the
        # meantime; see assert_loop_ready.
        loop.file_s3_key = None
        loop.preview_s3_key = None
        loop.status = "processing"
        should_reprocess = True
        replaced.append("audio")

    update_fields = data.model_dump(exclude_none=True)
    new_desired = update_fields.pop("desired_price_usd", None)
    for field, value in update_fields.items():
        setattr(loop, field, value)

    # create_loop keeps is_paid as the inverse of is_free; the update path has to
    # do the same or a loop switched to free keeps reporting is_paid=true (and
    # vice versa), which clients use to decide whether to gate the download.
    if "is_free" in update_fields:
        loop.is_paid = not loop.is_free

    if new_desired is not None and new_desired != loop.desired_price_usd:
        loop.desired_price_usd = new_desired
        price_sync_service.mark_price_dirty(loop)
        if not loop.is_free:
            price_sync_service.ensure_sku(loop, "loop")

    admin_audit_service.record_item_edit(
        db, actor, AdminAction.loop_updated, loop, LoopUpdate.model_fields, replaced
    )
    await db.commit()
    await db.refresh(loop)

    await s3_service.delete_objects_after_commit(stale_keys)
    return loop, should_reprocess


async def delete_loop(db: AsyncSession, loop_id: uuid.UUID, actor: User) -> None:
    loop = await get_loop(db, loop_id)
    keys_to_delete = [
        key for key in (
            s3_service.s3_key_for_raw_loop(str(loop_id)),
            loop.file_s3_key,
            loop.preview_s3_key,
            loop.thumbnail_s3_key,
        ) if key
    ]
    admin_audit_service.record_item(db, actor, AdminAction.loop_deleted, loop)
    await db.delete(loop)
    await db.commit()

    # After the row is gone, for the same reason the update path waits: a
    # commit that fails once the objects are deleted leaves a loop the
    # catalogue still lists and nothing can play.
    await s3_service.delete_objects_after_commit(keys_to_delete)
