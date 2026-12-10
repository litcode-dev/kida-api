from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_db
from app.exceptions import parse_model
from app.utils.object_stream import stream_stored_object
from app.middleware.auth_middleware import get_current_user
from app.services import (
    loop_service, s3_service, like_service, free_tier_service, monthly_quota_service,
)
from app.models.monthly_download_usage import MonthlyQuotaType
from app.schemas.loop import LOOP_SORT_DESCRIPTION, LoopFilter
from app.schemas.common import success
from app.models.loop import Genre, TempoFeel
import uuid

router = APIRouter(prefix="/loops", tags=["loops"])


@router.get(
    "",
    summary="List loops",
    description=(
        "Paginated loops. `search` is free text across **title, description, "
        "genre and time signature** — searching `worship` finds a worship-genre loop "
        "whose title never says the word, and `6/8` finds a loop counted in 6/8 as "
        "well as one that mentions it. Genre matching ignores case and punctuation, "
        "so `lofi` finds Lo-fi and `hip hop` finds Hip Hop; time signature joins in "
        "only when the whole term is one, like `6/8`, and widens to every spelling "
        "of the same bar length, so `3/4` also returns the 6/8 loops — the searched "
        "signature first, the equivalents after it, `sort` ordering within each "
        "group. Use the `time_signature` filter instead when you need 3/4 and 6/8 "
        "kept apart.\n\n"
        "Every other parameter is a filter and is ANDed with the search: "
        "`?search=piano&genre=Trap` means a piano match *within* Trap. `tags` and "
        "`time_signature` are the many-valued ones — a loop matches when it carries "
        "any of the values listed — and both still AND against everything else.\n\n"
        "Without `sort`, loops come in the order admins arranged them "
        "(`sort=custom`), with loops nobody has placed after, newest first."
    ),
)
async def list_loops(
    search: str | None = Query(
        None,
        description=(
            "Free text over title, description, genre and time signature. "
            "Equivalent signatures match together — `3/4` also finds 6/8, "
            "ranked below the 3/4 loops."
        ),
    ),
    genre: Genre | None = None,
    bpm_min: int | None = None,
    bpm_max: int | None = None,
    key: str | None = None,
    time_signature: list[str] | None = Query(
        None,
        description=(
            "Time signatures, e.g. `6/8` or `6/8,9/8,12/8`. Repeating the "
            "parameter works too. A loop matches when it carries **any** of them."
        ),
    ),
    tempo_feel: TempoFeel | None = Query(
        None, description="`slow`, `mid` or `fast`"
    ),
    is_free: bool | None = None,
    tags: str | None = Query(
        None,
        description=(
            "Comma-separated tags, e.g. `808,dark`. A loop matches when it "
            "carries **any** of them."
        ),
    ),
    # The catalogue users browse follows the admins' arrangement unless the
    # client asks otherwise. With nothing arranged, `custom` is newest first.
    sort: str = Query(
        "custom",
        description=(
            LOOP_SORT_DESCRIPTION + " Here `newest` follows the arrangement too: "
            "arranged loops first, then the rest newest first."
        ),
    ),
    page: int = 1,
    page_size: int = 20,
    after: uuid.UUID | None = Query(
        None, description="Continue after the last item ID, keeping the same filters and sort; omit page",
    ),
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    filters = parse_model(
        LoopFilter,
        ready_only=True,
        search=search, genre=genre, bpm_min=bpm_min, bpm_max=bpm_max,
        key=key, time_signature=time_signature, tempo_feel=tempo_feel,
        is_free=is_free,
        tags=[t.strip() for t in tags.split(",") if t.strip()] if tags else None,
        # The app asks for `newest`, and the arrangement is what admins want
        # users to see, so for users `newest` means arranged-then-newest —
        # identical to plain newest until anything is arranged. The admin
        # listing keeps `newest` strictly chronological for finding uploads.
        sort="custom" if sort == "newest" else sort,
        page=page, page_size=page_size, after=after,
    )
    loops, total = await loop_service.list_loops(db, filters)
    return success({
        "items": await loop_service.serialize_loops(db, loops),
        "total": total,
        "page": filters.page,
        "page_size": filters.page_size,
    })


@router.get("/{loop_id}")
async def get_loop(loop_id: uuid.UUID, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)):
    loop = await loop_service.get_loop(db, loop_id)
    [data] = await loop_service.serialize_loops(db, [loop])
    return success(data)


@router.get("/{loop_id}/preview")
async def stream_preview(loop_id: uuid.UUID, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)):
    loop = await loop_service.get_loop(db, loop_id)
    # Same reprocessing window as the download path — preview_s3_key is NULL
    # until the Celery job republishes the mp3.
    loop_service.assert_loop_ready(loop)
    url = await s3_service.generate_presigned_url(loop.preview_s3_key, expiry_seconds=300)
    # A streaming response can outlive the request handler by minutes.
    await db.commit()
    return await stream_stored_object(
        url,
        media_type="audio/mpeg",
        missing_message="This loop's preview is missing from storage",
    )


@router.post("/{loop_id}/play")
async def record_play(loop_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await loop_service.increment_play_count(db, loop_id)
    return success(message="Play recorded")


@router.get("/{loop_id}/download")
async def download_loop(
    loop_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    from datetime import datetime, timedelta, timezone
    from app.models.download import Download

    loop = await loop_service.get_loop(db, loop_id)
    await loop_service.check_download_entitlement(db, user, loop)
    # Before enforce_loop_cap: a free-tier slot is a lifetime grant, so it must
    # not be consumed for a loop that cannot actually be downloaded. The row
    # saying ready is not enough — the object it names has to be there too.
    loop_service.assert_loop_ready(loop)
    await loop_service.assert_audio_present(loop)
    await free_tier_service.enforce_loop_cap(db, user, loop)
    await monthly_quota_service.enforce(
        db, user, MonthlyQuotaType.loop, str(loop.id)
    )

    download_url = await s3_service.get_download_url(loop.file_s3_key, expiry_seconds=900)
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=15)

    dl = Download(
        user_id=user.id,
        loop_id=loop.id,
        download_url=download_url,
        expires_at=expires_at,
    )
    db.add(dl)
    loop.download_count += 1
    await db.commit()

    return success({
        "signed_url": download_url,
        "aes_key": loop.aes_key,
        "aes_iv": loop.aes_iv,
        "expires_in_seconds": 900,
    })


@router.post("/{loop_id}/like")
async def like_loop(
    loop_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    await like_service.like_loop(db, user.id, loop_id)
    likes = await loop_service.like_counts(db, [loop_id])
    return success({"like_count": likes.get(loop_id, 0)}, "Loop liked")


@router.delete("/{loop_id}/like")
async def unlike_loop(
    loop_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    await like_service.unlike_loop(db, user.id, loop_id)
    likes = await loop_service.like_counts(db, [loop_id])
    return success({"like_count": likes.get(loop_id, 0)}, "Loop unliked")
