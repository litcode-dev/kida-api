from unittest.mock import patch


from app.services import content_digest_service, producer_analytics_service
from tests.services.test_content_digest_service import (
    _drone, _drum_kit, _loop, _stem_pack, _user,
)
from tests.test_no_n_plus_one import count_queries


async def test_digest_keeps_output_without_loading_wide_catalogue_fields(db_session):
    user = await _user(db_session)
    loop = await _loop(db_session, user.id)
    pack = await _stem_pack(db_session, user.id)
    kit = await _drum_kit(db_session, user.id)
    drone = await _drone(db_session, user.id)
    expected_ids = {
        "loop": [loop.id], "stem_pack": [pack.id],
        "drum_kit": [kit.id], "drone_pad": [drone.id],
    }
    db_session.expunge_all()

    with count_queries() as queries:
        digest, claims = await content_digest_service.collect(db_session)

    assert claims == expected_ids
    assert digest.total == 4
    assert digest.items["loop"][0].subtitle == "Afrobeat · 100 BPM"
    assert len(queries) == 4
    assert all("waveform_data" not in q and "aes_key" not in q for q in queries)


async def test_producer_stats_only_fetch_a_page_and_sql_totals(db_session):
    from app.schemas.producer_analytics import AnalyticsParams
    from app.models.loop import Loop

    user = await _user(db_session)
    owner_id = user.id
    for _ in range(4):
        await _loop(db_session, owner_id)
    db_session.expunge_all()

    with count_queries() as queries, patch.object(
        producer_analytics_service, "AnalyticsItem",
        wraps=producer_analytics_service.AnalyticsItem,
    ) as model:
        data = await producer_analytics_service.get_producer_analytics(
            db_session, owner_id, AnalyticsParams(loops_page=2, page_size=1),
        )

    assert data["loops"]["total"] == 4
    assert len(data["loops"]["items"]) == 1
    assert data["summary"]["total_earnings"] == 0
    assert model.call_count == 1
    assert len(queries) == 6
    assert all("waveform_data" not in q and "aes_key" not in q for q in queries)
    assert not any(isinstance(item, Loop) for item in db_session.identity_map.values())


async def test_stem_pack_summary_skips_child_loading_and_signing(client, db_session):
    from app.services.auth_service import create_access_token
    from app.services import s3_service
    from unittest.mock import AsyncMock

    user = await _user(db_session)
    await _stem_pack(db_session, user.id)
    token = create_access_token(str(user.id), user.role.value)
    # Count the full endpoint including auth and pagination, with cold ORM rows.
    db_session.expunge_all()
    with count_queries() as queries, patch.object(
        s3_service, 'get_download_url', new=AsyncMock(),
    ) as signing:
        response = await client.get('/api/v1/stem-packs?include_details=false',
                                    headers={'Authorization': f'Bearer {token}'})
    assert response.status_code == 200, response.text
    [item] = response.json()['data']['items']
    assert item['title'] == 'Pack'
    assert not {'stems', 'parts', 'arrangements'} & item.keys()
    signing.assert_not_awaited()
    assert len(queries) == 3  # user, total and catalogue metadata


def test_analytics_rejects_unbounded_and_invalid_page_sizes():
    import pytest
    from pydantic import ValidationError
    from app.schemas.producer_analytics import AnalyticsParams
    for values in ({'page_size': 1000000}, {'page_size': 0}, {'loops_page': 0}):
        with pytest.raises(ValidationError):
            AnalyticsParams(**values)
