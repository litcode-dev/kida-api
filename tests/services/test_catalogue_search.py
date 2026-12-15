"""Free-text search over the catalogue: title, description, genre — and, for
loops, time signature — in one box.

Searching used to hit the title alone, so a worship-genre loop called
"Midnight Drive" was unfindable by the word a person would actually type.
Loops and stem packs share the rules, so both are covered here.
"""
import uuid
from decimal import Decimal

import pytest

from app.models.loop import Genre, Loop, TempoFeel
from app.models.user import User, UserRole
from app.schemas.loop import LoopFilter
from app.services import loop_service
from app.services.auth_service import create_access_token, hash_password


def _token(user):
    return create_access_token(str(user.id), user.role.value)


async def _user(db):
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4()}@test.com",
        password_hash=await hash_password("pass"),
        full_name="Producer",
        role=UserRole.producer,
    )
    db.add(user)
    await db.flush()
    return user


async def _loop(db, user_id, *, title, genre=Genre.afrobeat, description=None, bpm=100,
                status="ready", time_signature="4/4", tempo_feel=TempoFeel.mid,
                tags=None):
    loop = Loop(
        id=uuid.uuid4(),
        title=title,
        slug=f"{uuid.uuid4().hex[:12]}",
        genre=genre,
        bpm=bpm,
        time_signature=time_signature,
        duration=30,
        tempo_feel=tempo_feel,
        tags=tags or [],
        price=Decimal("10.00"),
        description=description,
        status=status,
        created_by=user_id,
    )
    db.add(loop)
    await db.commit()
    return loop


async def _titles(db, **kwargs):
    loops, _total = await loop_service.list_loops(db, LoopFilter(**kwargs))
    return sorted(loop.title for loop in loops)


async def _ranked(db, **kwargs):
    """Titles in the order the service returned them — for the cases where the
    ordering *is* the behaviour under test."""
    loops, _total = await loop_service.list_loops(db, LoopFilter(**kwargs))
    return [loop.title for loop in loops]


# ── genre matching ────────────────────────────────────────────────────────────


def test_genre_matching_is_case_and_punctuation_insensitive():
    assert Genre.matching("worship") == [Genre.afrobeat_worship, Genre.contemporary_worship]
    assert Genre.matching("lofi") == [Genre.lo_fi]
    assert Genre.matching("LO-FI") == [Genre.lo_fi]
    assert Genre.matching("hip hop") == [Genre.hip_hop]
    assert Genre.matching("rb") == [Genre.rnb]
    assert Genre.matching("edm") == [Genre.edm]
    assert Genre.matching("neosoul") == [Genre.neo_soul]
    assert Genre.matching("Neo-Soul") == [Genre.neo_soul]
    assert Genre.matching("") == []
    assert Genre.matching("   ") == []
    assert Genre.matching("nonsense") == []


# ── search across the three fields ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_search_matches_the_title(db_session):
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Midnight Drive")
    await _loop(db_session, user.id, title="Morning Praise")

    assert await _titles(db_session, search="midnight") == ["Midnight Drive"]


@pytest.mark.asyncio
async def test_search_matches_the_description(db_session):
    user = await _user(db_session)
    await _loop(
        db_session, user.id, title="Untitled 4",
        description="Warm rhodes chords for a slow worship set",
    )
    await _loop(db_session, user.id, title="Other")

    assert await _titles(db_session, search="rhodes") == ["Untitled 4"]


@pytest.mark.asyncio
async def test_search_matches_the_genre(db_session):
    """The point of the change: a genre hit with nothing in the title."""
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Midnight Drive", genre=Genre.afrobeat_worship)
    await _loop(db_session, user.id, title="Trap Thing", genre=Genre.trap)

    assert await _titles(db_session, search="worship") == ["Midnight Drive"]


@pytest.mark.asyncio
async def test_genre_search_ignores_punctuation(db_session):
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Dusty Keys", genre=Genre.lo_fi)

    assert await _titles(db_session, search="lofi") == ["Dusty Keys"]


@pytest.mark.asyncio
async def test_the_three_fields_are_ored(db_session):
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Praise Break", genre=Genre.trap)
    await _loop(db_session, user.id, title="Nameless", genre=Genre.african_praise)
    await _loop(db_session, user.id, title="Notes", genre=Genre.trap,
                description="live praise recording")
    await _loop(db_session, user.id, title="Unrelated", genre=Genre.drill)

    assert await _titles(db_session, search="praise") == ["Nameless", "Notes", "Praise Break"]


@pytest.mark.asyncio
async def test_a_null_description_does_not_hide_a_title_match(db_session):
    # ILIKE against NULL is NULL, so an OR branch must not swallow the row.
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Piano Sketch", description=None)

    assert await _titles(db_session, search="piano") == ["Piano Sketch"]


# ── interaction with the other filters ────────────────────────────────────────


@pytest.mark.asyncio
async def test_search_ands_with_the_genre_filter(db_session):
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Piano Loop", genre=Genre.trap)
    await _loop(db_session, user.id, title="Piano Loop Two", genre=Genre.gospel)

    assert await _titles(db_session, search="piano", genre=Genre.trap) == ["Piano Loop"]


@pytest.mark.asyncio
async def test_search_ands_with_the_bpm_range(db_session):
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Fast Piano", bpm=160)
    await _loop(db_session, user.id, title="Slow Piano", bpm=70)

    assert await _titles(db_session, search="piano", bpm_min=150) == ["Fast Piano"]


@pytest.mark.asyncio
async def test_the_reported_total_counts_search_hits_only(db_session):
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Piano One")
    await _loop(db_session, user.id, title="Piano Two")
    await _loop(db_session, user.id, title="Drums")

    _loops, total = await loop_service.list_loops(db_session, LoopFilter(search="piano"))

    assert total == 2


# ── stem packs use the same rules ─────────────────────────────────────────────


async def _pack(db, user_id, *, title, genre=Genre.afrobeat, description=None):
    from app.models.stem_pack import StemPack, StemPackType

    pack = StemPack(
        id=uuid.uuid4(),
        title=title,
        slug=f"{uuid.uuid4().hex[:12]}",
        genre=genre,
        pack_type=StemPackType.long_form,
        bpm=100,
        key="C",
        tags=[],
        price=Decimal("20.00"),
        description=description,
        created_by=user_id,
    )
    db.add(pack)
    await db.commit()
    return pack


async def _pack_titles(db, **kwargs):
    from app.schemas.stem_pack import StemPackFilter
    from app.services import stem_pack_service

    packs, _total = await stem_pack_service.list_stem_packs(db, StemPackFilter(**kwargs))
    return sorted(p.title for p in packs)


@pytest.mark.asyncio
async def test_pack_search_matches_title_description_and_genre(db_session):
    user = await _user(db_session)
    await _pack(db_session, user.id, title="Praise Session", genre=Genre.trap)
    await _pack(db_session, user.id, title="Nameless", genre=Genre.african_praise)
    await _pack(db_session, user.id, title="Notes", genre=Genre.trap,
                description="recorded at a praise night")
    await _pack(db_session, user.id, title="Unrelated", genre=Genre.drill)

    assert await _pack_titles(db_session, search="praise") == [
        "Nameless", "Notes", "Praise Session",
    ]


@pytest.mark.asyncio
async def test_pack_genre_search_ignores_punctuation(db_session):
    user = await _user(db_session)
    await _pack(db_session, user.id, title="Dusty Keys", genre=Genre.lo_fi)
    await _pack(db_session, user.id, title="Other", genre=Genre.trap)

    assert await _pack_titles(db_session, search="lofi") == ["Dusty Keys"]


@pytest.mark.asyncio
async def test_pack_search_ands_with_the_genre_filter(db_session):
    user = await _user(db_session)
    await _pack(db_session, user.id, title="Piano Pack", genre=Genre.trap)
    await _pack(db_session, user.id, title="Piano Pack Two", genre=Genre.gospel)

    assert await _pack_titles(db_session, search="piano", genre=Genre.trap) == ["Piano Pack"]


@pytest.mark.asyncio
async def test_a_pack_with_no_description_is_still_found_by_title(db_session):
    user = await _user(db_session)
    await _pack(db_session, user.id, title="Guitar Pack", description=None)

    assert await _pack_titles(db_session, search="guitar") == ["Guitar Pack"]


# ── drones search title, description and category name ────────────────────────


async def _category(db, user_id, name):
    from app.models.drone_pad import DronePadCategory

    category = DronePadCategory(id=uuid.uuid4(), name=name, created_by=user_id)
    db.add(category)
    await db.flush()
    return category


async def _drone(db, user_id, *, title, description=None, category=None):
    from app.models.drone_pad import Drone

    drone = Drone(
        id=uuid.uuid4(),
        title=title,
        description=description,
        price=Decimal("0.00"),
        is_free=True,
        category_id=category.id if category else None,
        created_by=user_id,
    )
    db.add(drone)
    await db.commit()
    return drone


async def _drone_titles(db, **kwargs):
    from app.schemas.drone_pad import DronePadFilter
    from app.services import drone_service

    drones, _total = await drone_service.list_drones(db, DronePadFilter(**kwargs))
    return sorted(d.title for d in drones)


@pytest.mark.asyncio
async def test_drone_search_matches_the_title(db_session):
    user = await _user(db_session)
    await _drone(db_session, user.id, title="Deep Space Pad")
    await _drone(db_session, user.id, title="Warm Strings")

    assert await _drone_titles(db_session, search="space") == ["Deep Space Pad"]


@pytest.mark.asyncio
async def test_drone_search_matches_the_description(db_session):
    user = await _user(db_session)
    await _drone(db_session, user.id, title="Untitled", description="swelling cinematic bed")
    await _drone(db_session, user.id, title="Other")

    assert await _drone_titles(db_session, search="cinematic") == ["Untitled"]


@pytest.mark.asyncio
async def test_drone_search_matches_the_category_name(db_session):
    """The point of the change: a category hit with nothing in the title."""
    user = await _user(db_session)
    cinematic = await _category(db_session, user.id, "Cinematic")
    await _drone(db_session, user.id, title="Deep Space Pad", category=cinematic)
    await _drone(db_session, user.id, title="Warm Strings")

    assert await _drone_titles(db_session, search="cinematic") == ["Deep Space Pad"]


@pytest.mark.asyncio
async def test_a_drone_with_no_category_is_still_found_by_title(db_session):
    # The category branch is an EXISTS — it must not exclude uncategorised rows.
    user = await _user(db_session)
    await _drone(db_session, user.id, title="Lonely Pad", category=None)

    assert await _drone_titles(db_session, search="lonely") == ["Lonely Pad"]


@pytest.mark.asyncio
async def test_drone_search_returns_each_drone_once(db_session):
    """A join would duplicate a row matching on both its own field and its
    category; EXISTS keeps it to one."""
    user = await _user(db_session)
    ambient = await _category(db_session, user.id, "Ambient")
    await _drone(db_session, user.id, title="Ambient Pad",
                 description="ambient texture", category=ambient)

    from app.schemas.drone_pad import DronePadFilter
    from app.services import drone_service

    drones, total = await drone_service.list_drones(
        db_session, DronePadFilter(search="ambient")
    )

    assert [d.title for d in drones] == ["Ambient Pad"]
    assert total == 1


@pytest.mark.asyncio
async def test_drone_search_ands_with_the_category_filter(db_session):
    user = await _user(db_session)
    cinematic = await _category(db_session, user.id, "Cinematic")
    ambient = await _category(db_session, user.id, "Ambient")
    await _drone(db_session, user.id, title="Pad One", category=cinematic)
    await _drone(db_session, user.id, title="Pad Two", category=ambient)

    assert await _drone_titles(
        db_session, search="pad", category_id=cinematic.id
    ) == ["Pad One"]


# ── the public catalogue only shows loops that can actually be played ─────────


@pytest.mark.asyncio
async def test_public_listing_hides_loops_that_are_not_ready(db_session):
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Playable", status="ready")
    await _loop(db_session, user.id, title="Still Encoding", status="processing")
    await _loop(db_session, user.id, title="Broken Upload", status="failed")

    assert await _titles(db_session, ready_only=True) == ["Playable"]


@pytest.mark.asyncio
async def test_the_public_total_excludes_unready_loops(db_session):
    """The count drives pagination, so it has to match what is listed."""
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Playable", status="ready")
    await _loop(db_session, user.id, title="Hidden", status="processing")

    _loops, total = await loop_service.list_loops(db_session, LoopFilter(ready_only=True))

    assert total == 1


@pytest.mark.asyncio
async def test_a_producer_still_sees_their_own_uploads_processing(db_session):
    """Hiding them from the producer would remove the only view of an upload
    in flight — the whole point of the status they poll."""
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Playable", status="ready")
    await _loop(db_session, user.id, title="Still Encoding", status="processing")

    assert await _titles(db_session, created_by=user.id) == ["Playable", "Still Encoding"]


@pytest.mark.asyncio
async def test_ready_only_ands_with_search(db_session):
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Piano Ready", status="ready")
    await _loop(db_session, user.id, title="Piano Processing", status="processing")

    assert await _titles(db_session, ready_only=True, search="piano") == ["Piano Ready"]


# ── the same readiness rule for kits, drones and packs ────────────────────────


@pytest.mark.asyncio
async def test_public_listing_hides_a_kit_with_unfinished_samples(db_session):
    from app.models.drum_kit import DrumKit, DrumSample
    from app.schemas.drum_kit import DrumKitFilter
    from app.services import drum_kit_service

    user = await _user(db_session)

    async def _kit(title, statuses):
        kit = DrumKit(
            id=uuid.uuid4(), title=title, slug=uuid.uuid4().hex[:12],
            tags=[], is_free=True, created_by=user.id,
        )
        db_session.add(kit)
        await db_session.flush()
        for status in statuses:
            db_session.add(DrumSample(
                id=uuid.uuid4(), drum_kit_id=kit.id, label="Kick",
                status=status, duration=1,
            ))
        await db_session.commit()

    await _kit("Ready Kit", ("ready", "ready"))
    await _kit("Half Kit", ("ready", "processing"))
    await _kit("Empty Kit", ())

    kits, total = await drum_kit_service.list_drum_kits(
        db_session, DrumKitFilter(ready_only=True)
    )

    assert [k.title for k in kits] == ["Ready Kit"]
    assert total == 1


@pytest.mark.asyncio
async def test_public_listing_hides_a_drone_with_a_failed_pad(db_session):
    from app.models.drone_pad import Drone, DronePad, MusicalKey
    from app.schemas.drone_pad import DronePadFilter
    from app.services import drone_service

    user = await _user(db_session)

    async def _drone_with(title, statuses):
        drone = Drone(
            id=uuid.uuid4(), title=title, price=Decimal("0.00"),
            is_free=True, created_by=user.id,
        )
        db_session.add(drone)
        await db_session.flush()
        for status in statuses:
            db_session.add(DronePad(
                id=uuid.uuid4(), drone_id=drone.id, key=MusicalKey.C,
                duration=30, status=status,
            ))
        await db_session.commit()

    await _drone_with("Good Drone", ("ready",))
    await _drone_with("Broken Drone", ("ready", "failed"))
    await _drone_with("Empty Drone", ())

    drones, total = await drone_service.list_drones(
        db_session, DronePadFilter(ready_only=True)
    )

    assert [d.title for d in drones] == ["Good Drone"]
    assert total == 1


@pytest.mark.asyncio
async def test_public_listing_hides_a_pack_with_unfinished_stems(db_session):
    from app.models.stem_pack import Stem, StemInstrument, StemPack, StemPackType
    from app.schemas.stem_pack import StemPackFilter
    from app.services import stem_pack_service

    user = await _user(db_session)

    async def _pack_with(title, statuses):
        pack = StemPack(
            id=uuid.uuid4(), title=title, slug=uuid.uuid4().hex[:12],
            genre=Genre.afrobeat, pack_type=StemPackType.long_form,
            bpm=100, key="C", tags=[], price=Decimal("20.00"), created_by=user.id,
        )
        db_session.add(pack)
        await db_session.flush()
        for i, status in enumerate(statuses):
            db_session.add(Stem(
                id=uuid.uuid4(), stem_pack_id=pack.id,
                instrument=list(StemInstrument)[i], label="Stem", status=status,
            ))
        await db_session.commit()

    await _pack_with("Ready Pack", ("ready", "ready"))
    await _pack_with("Half Pack", ("ready", "processing"))
    await _pack_with("Empty Pack", ())

    packs, total = await stem_pack_service.list_stem_packs(
        db_session, StemPackFilter(ready_only=True)
    )

    assert [p.title for p in packs] == ["Ready Pack"]
    assert total == 1


@pytest.mark.asyncio
async def test_producers_still_see_their_own_unfinished_uploads(db_session):
    """Same split as loops: the producer view is where an upload in flight is
    tracked, so readiness must not be filtered there."""
    from app.models.drum_kit import DrumKit, DrumSample
    from app.schemas.drum_kit import DrumKitFilter
    from app.services import drum_kit_service

    user = await _user(db_session)
    kit = DrumKit(
        id=uuid.uuid4(), title="Half Kit", slug=uuid.uuid4().hex[:12],
        tags=[], is_free=True, created_by=user.id,
    )
    db_session.add(kit)
    await db_session.flush()
    db_session.add(DrumSample(
        id=uuid.uuid4(), drum_kit_id=kit.id, label="Kick",
        status="processing", duration=1,
    ))
    await db_session.commit()

    kits, _total = await drum_kit_service.list_drum_kits(
        db_session, DrumKitFilter(created_by=user.id)
    )

    assert [k.title for k in kits] == ["Half Kit"]


# ── pagination cannot be used to ask for the whole table ──────────────────────


def test_loop_pagination_is_bounded():
    from app.schemas.loop import LoopFilter

    assert LoopFilter(page_size=100_000).page_size == 100
    assert LoopFilter(page_size=0).page_size == 1
    # page 0 would build OFFSET -20, which Postgres refuses outright.
    assert LoopFilter(page=0).page == 1
    assert LoopFilter(page=-5).page == 1
    # Ordinary values are untouched.
    assert LoopFilter(page=3, page_size=50).page == 3
    assert LoopFilter(page=3, page_size=50).page_size == 50


def test_drone_pagination_is_bounded():
    from app.schemas.drone_pad import DronePadFilter

    assert DronePadFilter(page_size=100_000).page_size == 100
    assert DronePadFilter(page_size=0).page_size == 1
    assert DronePadFilter(page=0).page == 1
    assert DronePadFilter(page=-5).page == 1
    assert DronePadFilter(page=2, page_size=50).page_size == 50


@pytest.mark.asyncio
async def test_a_zero_page_no_longer_500s(client, db_session):
    """It used to reach Postgres as OFFSET -20 and blow up."""
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Anything")

    resp = await client.get("/api/v1/loops?page=0", headers={
        "Authorization": f"Bearer {_token(user)}"
    })

    assert resp.status_code == 200
    assert resp.json()["data"]["items"]


# ── filters that existed in the service but no route could reach ──────────────


@pytest.mark.asyncio
async def test_loops_can_be_filtered_by_tag(client, db_session):
    """LoopFilter.tags was implemented and unreachable — no route exposed it."""
    user = await _user(db_session)
    tagged = await _loop(db_session, user.id, title="Dark Loop")
    tagged.tags = ["dark", "808"]
    plain = await _loop(db_session, user.id, title="Bright Loop")
    plain.tags = ["bright"]
    await db_session.commit()

    resp = await client.get(
        "/api/v1/loops?tags=808", headers={"Authorization": f"Bearer {_token(user)}"}
    )

    assert resp.status_code == 200
    assert [i["title"] for i in resp.json()["data"]["items"]] == ["Dark Loop"]


@pytest.mark.asyncio
async def test_drum_kit_search_covers_the_description(db_session):
    from app.models.drum_kit import DrumKit, DrumSample
    from app.schemas.drum_kit import DrumKitFilter
    from app.services import drum_kit_service

    user = await _user(db_session)

    async def _kit(title, description):
        kit = DrumKit(
            id=uuid.uuid4(), title=title, slug=uuid.uuid4().hex[:12], tags=[],
            is_free=True, description=description, created_by=user.id,
        )
        db_session.add(kit)
        await db_session.flush()
        db_session.add(DrumSample(
            id=uuid.uuid4(), drum_kit_id=kit.id, label="Kick",
            status="ready", duration=1,
        ))
        await db_session.commit()

    await _kit("Untitled Kit", "punchy amapiano log drums")
    await _kit("Other Kit", "trap hats")

    kits, _total = await drum_kit_service.list_drum_kits(
        db_session, DrumKitFilter(search="amapiano")
    )

    assert [k.title for k in kits] == ["Untitled Kit"]


def test_kit_and_pack_pagination_is_bounded():
    from app.schemas.drum_kit import DrumKitFilter
    from app.schemas.stem_pack import StemPackFilter

    for filter_cls in (DrumKitFilter, StemPackFilter):
        assert filter_cls(page_size=100_000).page_size == 100
        assert filter_cls(page_size=0).page_size == 1
        assert filter_cls(page=0).page == 1
        assert filter_cls(page=-2).page == 1


@pytest.mark.asyncio
async def test_tag_filtering_works_on_every_catalogue(db_session):
    """The tag filter compiled but blew up at runtime: the columns used the
    generic ARRAY type, and .overlap() is a Postgres dialect operator."""
    from app.models.drum_kit import DrumKit, DrumSample
    from app.models.stem_pack import StemPack, StemPackType
    from app.schemas.drum_kit import DrumKitFilter
    from app.schemas.stem_pack import StemPackFilter
    from app.services import drum_kit_service, stem_pack_service

    user = await _user(db_session)

    tagged = await _loop(db_session, user.id, title="Tagged Loop")
    tagged.tags = ["808", "dark"]
    await db_session.commit()

    kit = DrumKit(
        id=uuid.uuid4(), title="Tagged Kit", slug=uuid.uuid4().hex[:12],
        tags=["808"], is_free=True, created_by=user.id,
    )
    db_session.add(kit)
    await db_session.flush()
    db_session.add(DrumSample(
        id=uuid.uuid4(), drum_kit_id=kit.id, label="Kick", status="ready", duration=1,
    ))
    pack = StemPack(
        id=uuid.uuid4(), title="Tagged Pack", slug=uuid.uuid4().hex[:12],
        genre=Genre.afrobeat, pack_type=StemPackType.long_form, bpm=100, key="C",
        tags=["808"], price=Decimal("20.00"), created_by=user.id,
    )
    db_session.add(pack)
    await db_session.commit()

    loops, _ = await loop_service.list_loops(db_session, LoopFilter(tags=["808"]))
    kits, _ = await drum_kit_service.list_drum_kits(db_session, DrumKitFilter(tags=["808"]))
    packs, _ = await stem_pack_service.list_stem_packs(db_session, StemPackFilter(tags=["808"]))

    assert [l.title for l in loops] == ["Tagged Loop"]
    assert [k.title for k in kits] == ["Tagged Kit"]
    assert [p.title for p in packs] == ["Tagged Pack"]


# ── tags, time signature and tempo feel as first-class search params ──────────


@pytest.mark.asyncio
async def test_loops_can_be_filtered_by_time_signature(db_session):
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Waltz Loop", time_signature="3/4")
    await _loop(db_session, user.id, title="Six Eight Loop", time_signature="6/8")
    await _loop(db_session, user.id, title="Straight Loop", time_signature="4/4")

    assert await _titles(db_session, time_signature="6/8") == ["Six Eight Loop"]
    assert await _titles(db_session, time_signature="3/4") == ["Waltz Loop"]


@pytest.mark.asyncio
async def test_time_signature_ands_with_the_other_filters(db_session):
    user = await _user(db_session)
    await _loop(
        db_session, user.id, title="Fast Six Eight",
        time_signature="6/8", tempo_feel=TempoFeel.fast, tags=["808"],
    )
    await _loop(
        db_session, user.id, title="Slow Six Eight",
        time_signature="6/8", tempo_feel=TempoFeel.slow, tags=["808"],
    )
    await _loop(
        db_session, user.id, title="Fast Four Four",
        time_signature="4/4", tempo_feel=TempoFeel.fast, tags=["808"],
    )

    titles = await _titles(
        db_session, time_signature="6/8", tempo_feel=TempoFeel.fast, tags=["808"]
    )

    assert titles == ["Fast Six Eight"]


@pytest.mark.asyncio
async def test_several_time_signatures_match_any_of_them(db_session):
    """A compound-meter filter is one request, not three."""
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Six Eight", time_signature="6/8")
    await _loop(db_session, user.id, title="Nine Eight", time_signature="9/8")
    await _loop(db_session, user.id, title="Twelve Eight", time_signature="12/8")
    await _loop(db_session, user.id, title="Straight", time_signature="4/4")

    assert await _titles(db_session, time_signature="6/8,9/8,12/8") == [
        "Nine Eight", "Six Eight", "Twelve Eight",
    ]
    # A list built in code is the same filter as the comma-separated string.
    assert await _titles(db_session, time_signature=["4/4", "9/8"]) == [
        "Nine Eight", "Straight",
    ]


@pytest.mark.asyncio
async def test_a_malformed_signature_is_rejected_not_dropped(db_session):
    """Ignoring the bad half would return the good half's rows, which reads as
    a real answer to a question the caller never asked."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as excinfo:
        LoopFilter(time_signature="6/8,common")
    assert "common" in str(excinfo.value)

    with pytest.raises(ValidationError):
        LoopFilter(time_signature="4/3")


def test_time_signatures_are_deduplicated():
    assert LoopFilter(time_signature="6/8, 6/8 ,9/8").time_signature == ["6/8", "9/8"]


@pytest.mark.asyncio
async def test_a_padded_time_signature_still_matches(db_session):
    """Query strings pick up stray whitespace; the stored value never has any."""
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Six Eight Loop", time_signature="6/8")

    assert await _titles(db_session, time_signature=" 6/8 ") == ["Six Eight Loop"]
    assert await _titles(db_session, time_signature="6/8 , 3/4") == ["Six Eight Loop"]
    # An all-whitespace value is not a filter at all, so it must not drop rows —
    # in particular it must not become an empty IN list, which matches nothing.
    assert await _titles(db_session, time_signature="   ") == ["Six Eight Loop"]
    assert await _titles(db_session, time_signature=[]) == ["Six Eight Loop"]


@pytest.mark.asyncio
async def test_the_public_route_filters_by_time_signature_and_tempo_feel(
    client, db_session
):
    user = await _user(db_session)
    await _loop(
        db_session, user.id, title="Six Eight Loop",
        time_signature="6/8", tempo_feel=TempoFeel.fast, tags=["dark"],
    )
    await _loop(
        db_session, user.id, title="Straight Loop",
        time_signature="4/4", tempo_feel=TempoFeel.slow, tags=["bright"],
    )
    headers = {"Authorization": f"Bearer {_token(user)}"}

    async def _items(query):
        resp = await client.get(f"/api/v1/loops?{query}", headers=headers)
        assert resp.status_code == 200, resp.text
        return [i["title"] for i in resp.json()["data"]["items"]]

    assert await _items("time_signature=6/8") == ["Six Eight Loop"]
    # Comma-separated and a repeated parameter are the same request, and
    # neither silently drops a value the way a single-valued param did.
    assert sorted(await _items("time_signature=6/8,4/4")) == [
        "Six Eight Loop", "Straight Loop",
    ]
    assert sorted(await _items("time_signature=6/8&time_signature=4/4")) == [
        "Six Eight Loop", "Straight Loop",
    ]
    assert await _items("tempo_feel=fast") == ["Six Eight Loop"]
    assert await _items("tags=dark") == ["Six Eight Loop"]
    assert await _items("time_signature=6/8&tempo_feel=fast&tags=dark") == [
        "Six Eight Loop"
    ]
    # ANDed, so a combination nothing satisfies comes back empty rather than
    # falling back to either half.
    assert await _items("time_signature=4/4&tempo_feel=fast") == []


@pytest.mark.asyncio
async def test_a_malformed_time_signature_filter_is_rejected(client, db_session):
    """Not a silent empty page: the route carries the same format rule as upload."""
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Any Loop")

    headers = {"Authorization": f"Bearer {_token(user)}"}

    resp = await client.get("/api/v1/loops?time_signature=common", headers=headers)
    assert resp.status_code == 422
    assert "common" in resp.json()["message"]

    # Rejected as a whole rather than quietly filtering on the valid half.
    partial = await client.get(
        "/api/v1/loops?time_signature=4/4,common", headers=headers
    )
    assert partial.status_code == 422


@pytest.mark.asyncio
async def test_the_producer_route_takes_the_same_three_filters(client, db_session):
    producer = await _user(db_session)
    await _loop(
        db_session, producer.id, title="Six Eight Loop",
        time_signature="6/8", tempo_feel=TempoFeel.fast, tags=["dark", "808"],
    )
    await _loop(
        db_session, producer.id, title="Straight Loop",
        time_signature="4/4", tempo_feel=TempoFeel.slow, tags=["bright"],
    )
    headers = {"Authorization": f"Bearer {_token(producer)}"}

    resp = await client.get(
        "/api/v1/producer/loops?time_signature=6/8&tempo_feel=fast&tags=808,dark",
        headers=headers,
    )

    assert resp.status_code == 200, resp.text
    assert [i["title"] for i in resp.json()["data"]["items"]] == ["Six Eight Loop"]

    bad = await client.get(
        "/api/v1/producer/loops?time_signature=4%2F3", headers=headers
    )
    assert bad.status_code == 422


# ── free text reaches the time signature too ─────────────────────────────────


@pytest.mark.asyncio
async def test_search_finds_a_loop_by_its_time_signature(db_session):
    """A 6/8 loop called "Midnight Drive" was unfindable by the term a person
    types: search hit the text, and the text never says 6/8."""
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Midnight Drive",
                description="rolling compound groove", time_signature="6/8")
    await _loop(db_session, user.id, title="Straight Ahead", time_signature="4/4")

    assert await _titles(db_session, search="6/8") == ["Midnight Drive"]


@pytest.mark.asyncio
async def test_search_ors_the_time_signature_with_the_text(db_session):
    """Same shape as genre: an exact column match ORed with the text, so a loop
    that only mentions the term in its title still comes back."""
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Midnight Drive", time_signature="6/8")
    await _loop(db_session, user.id, title="Not Actually 6/8", time_signature="4/4")
    await _loop(db_session, user.id, title="Unrelated", time_signature="4/4")

    assert await _titles(db_session, search="6/8") == [
        "Midnight Drive", "Not Actually 6/8",
    ]


@pytest.mark.asyncio
async def test_search_only_joins_a_term_that_is_a_whole_time_signature(db_session):
    """A partial term must not reach the column: "6" would drag in every 6/x
    loop alongside every title containing a 6."""
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Compound", time_signature="6/8")
    await _loop(db_session, user.id, title="Waltz", time_signature="3/4")

    assert await _titles(db_session, search="6") == []
    assert await _titles(db_session, search="68") == []
    assert await _titles(db_session, search="/8") == []
    # Padding is the caller's, not the catalogue's. 3/4 comes along because it
    # is the same bar length as 6/8 — see the equivalence tests below.
    assert await _titles(db_session, search=" 6/8 ") == ["Compound", "Waltz"]


@pytest.mark.asyncio
async def test_search_by_time_signature_still_ands_with_the_filters(db_session):
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Compound Trap",
                genre=Genre.trap, time_signature="6/8")
    await _loop(db_session, user.id, title="Compound Gospel",
                genre=Genre.gospel, time_signature="6/8")

    assert await _titles(db_session, search="6/8", genre=Genre.trap) == [
        "Compound Trap",
    ]


@pytest.mark.asyncio
async def test_the_route_searches_the_time_signature(client, db_session):
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Midnight Drive", time_signature="6/8")
    await _loop(db_session, user.id, title="Straight Ahead", time_signature="4/4")

    resp = await client.get(
        "/api/v1/loops?search=6/8", headers={"Authorization": f"Bearer {_token(user)}"}
    )

    assert resp.status_code == 200, resp.text
    assert [i["title"] for i in resp.json()["data"]["items"]] == ["Midnight Drive"]


# ── equivalent time signatures search as one ─────────────────────────────────


@pytest.mark.asyncio
async def test_search_treats_equivalent_signatures_as_one(db_session):
    """3/4 and 6/8 fill a bar with the same six eighth notes, and producers
    file the same groove under either."""
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Waltz", time_signature="3/4")
    await _loop(db_session, user.id, title="Jig", time_signature="6/8")
    await _loop(db_session, user.id, title="Straight", time_signature="4/4")

    assert await _titles(db_session, search="3/4") == ["Jig", "Waltz"]
    # Symmetric: neither spelling is the canonical one.
    assert await _titles(db_session, search="6/8") == ["Jig", "Waltz"]


@pytest.mark.asyncio
async def test_search_equivalence_covers_the_rarer_spellings(db_session):
    """The set is computed, not hand-kept, so a signature nobody planned for
    still lands with its equals."""
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Waltz", time_signature="3/4")
    await _loop(db_session, user.id, title="Fine Grained", time_signature="12/16")
    await _loop(db_session, user.id, title="Finer Still", time_signature="24/32")

    assert await _titles(db_session, search="3/4") == [
        "Fine Grained", "Finer Still", "Waltz",
    ]


@pytest.mark.asyncio
async def test_search_does_not_merge_different_bar_lengths(db_session):
    """Equivalence is same-bar-length, not same-family: 4/4 and 12/8 hold a
    different number of beats and stay apart."""
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Four Four", time_signature="4/4")
    await _loop(db_session, user.id, title="Twelve Eight", time_signature="12/8")
    await _loop(db_session, user.id, title="Seven Eight", time_signature="7/8")

    assert await _titles(db_session, search="4/4") == ["Four Four"]
    assert await _titles(db_session, search="12/8") == ["Twelve Eight"]
    assert await _titles(db_session, search="7/8") == ["Seven Eight"]


@pytest.mark.asyncio
async def test_the_filter_stays_exact_while_search_forgives(db_session):
    """The pair has to keep working in both directions: search is the
    forgiving half, the filter the precise one. Losing the filter's precision
    would leave no way to ask for a waltz and mean it."""
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Waltz", time_signature="3/4")
    await _loop(db_session, user.id, title="Jig", time_signature="6/8")

    assert await _titles(db_session, time_signature="3/4") == ["Waltz"]
    assert await _titles(db_session, time_signature="6/8") == ["Jig"]
    assert await _titles(db_session, search="3/4") == ["Jig", "Waltz"]
    # And the two compose: the filter narrows what the search widened.
    assert await _titles(db_session, search="3/4", time_signature="6/8") == ["Jig"]


def test_equivalent_time_signatures_is_symmetric_and_self_inclusive():
    from app.schemas.loop import equivalent_time_signatures as equivalents

    assert equivalents("3/4") == ["3/4", "6/8", "12/16", "24/32"]
    assert equivalents("6/8") == equivalents("3/4")
    # Never drops the term it was given, whichever spelling that was.
    for signature in ("3/4", "6/8", "4/4", "7/8", "12/8", "24/32"):
        assert signature in equivalents(signature)
    # A rescaling that would need a fractional numerator is not a spelling.
    assert "1/2" not in equivalents("3/4")


# ── the searched signature outranks the ones merely equivalent to it ──────────


@pytest.mark.asyncio
async def test_the_searched_signature_comes_first(db_session):
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Jig", time_signature="6/8")
    await _loop(db_session, user.id, title="Waltz", time_signature="3/4")

    assert await _ranked(db_session, search="6/8") == ["Jig", "Waltz"]
    # And the other way round, from the same two rows.
    assert await _ranked(db_session, search="3/4") == ["Waltz", "Jig"]


@pytest.mark.asyncio
async def test_ranking_holds_when_the_equivalents_are_newer(db_session):
    """Recency is the default sort, so an equivalent uploaded later would win
    on it — relevance has to be the outer key, not a tiebreak after it."""
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Older Jig", time_signature="6/8")
    await _loop(db_session, user.id, title="Newer Waltz", time_signature="3/4")

    assert await _ranked(db_session, search="6/8") == ["Older Jig", "Newer Waltz"]


@pytest.mark.asyncio
async def test_the_chosen_sort_still_orders_within_each_group(db_session):
    user = await _user(db_session)
    quiet_jig = await _loop(db_session, user.id, title="Quiet Jig",
                            time_signature="6/8")
    loud_jig = await _loop(db_session, user.id, title="Loud Jig",
                           time_signature="6/8")
    loud_waltz = await _loop(db_session, user.id, title="Loud Waltz",
                             time_signature="3/4")
    quiet_jig.download_count = 1
    loud_jig.download_count = 50
    loud_waltz.download_count = 900
    await db_session.commit()

    # The 900-download waltz is the most downloaded row by a distance and
    # still ranks below both jigs.
    assert await _ranked(db_session, search="6/8", sort="most_downloaded") == [
        "Loud Jig", "Quiet Jig", "Loud Waltz",
    ]


@pytest.mark.asyncio
async def test_a_text_match_ranks_with_the_equivalents(db_session):
    """A loop that only mentions the term is not in the searched signature, so
    it sits in the same group as the equivalents rather than leading."""
    user = await _user(db_session)
    await _loop(db_session, user.id, title="Sounds like 6/8", time_signature="4/4")
    await _loop(db_session, user.id, title="Actual Jig", time_signature="6/8")

    assert await _ranked(db_session, search="6/8") == [
        "Actual Jig", "Sounds like 6/8",
    ]


@pytest.mark.asyncio
async def test_a_non_signature_search_keeps_the_plain_sort(db_session):
    """No relevance key when the term is not a signature — the sort is the
    only ordering, untouched."""
    user = await _user(db_session)
    cheap = await _loop(db_session, user.id, title="Piano One", time_signature="6/8")
    popular = await _loop(db_session, user.id, title="Piano Two",
                          time_signature="3/4")
    cheap.download_count = 2
    popular.download_count = 80
    await db_session.commit()

    assert await _ranked(db_session, search="Piano", sort="most_downloaded") == [
        "Piano Two", "Piano One",
    ]
