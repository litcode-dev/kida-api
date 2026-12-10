import pytest
from app.schemas.loop import LoopFilter
from app.services import loop_service
from tests.services.test_catalogue_search import _user, _loop


@pytest.mark.parametrize('sort', ['custom', 'newest', 'most_downloaded', 'most_played', 'most_liked'])
async def test_cursor_pages_match_the_original_order_with_ties(db_session, sort):
    owner = await _user(db_session)
    rows = [await _loop(db_session, owner.id, title=f'Loop {i}') for i in range(7)]
    # Exercise the arranged-to-unarranged boundary as well as equal positions.
    rows[0].position = rows[1].position = 1
    rows[2].position = 2
    await db_session.commit()
    expected, _ = await loop_service.list_loops(db_session, LoopFilter(sort=sort, page_size=100))
    seen, after = [], None
    for _ in range(5):
        page, total = await loop_service.list_loops(db_session, LoopFilter(sort=sort, page_size=2, after=after))
        assert total == 7
        seen.extend(row.id for row in page)
        if len(page) < 2:
            break
        after = page[-1].id
    assert seen == [row.id for row in expected]
    assert len(set(seen)) == 7


async def test_cursor_keeps_search_signature_relevance(db_session):
    owner = await _user(db_session)
    for signature in ['3/4', '6/8', '3/4', '6/8']:
        await _loop(db_session, owner.id, title='Worship', time_signature=signature)
    expected, _ = await loop_service.list_loops(db_session, LoopFilter(search='3/4', sort='custom'))
    first, total = await loop_service.list_loops(db_session, LoopFilter(search='3/4', sort='custom', page_size=2))
    second, next_total = await loop_service.list_loops(db_session, LoopFilter(search='3/4', sort='custom', page_size=2, after=first[-1].id))
    assert total == next_total == 4
    assert [row.id for row in first + second] == [row.id for row in expected]


async def test_cursor_endpoint_preserves_response_and_validates_pagination(client, db_session):
    import uuid
    from app.services.auth_service import create_access_token
    owner = await _user(db_session)
    for i in range(3):
        await _loop(db_session, owner.id, title=f'Loop {i}')
    headers = {'Authorization': f'Bearer {create_access_token(str(owner.id), owner.role.value)}'}
    first = (await client.get('/api/v1/loops?page_size=2', headers=headers)).json()['data']
    response = await client.get(f"/api/v1/loops?page_size=2&after={first['items'][-1]['id']}", headers=headers)
    assert response.status_code == 200, response.text
    second = response.json()['data']
    assert second['total'] == first['total'] == 3
    assert len(second['items']) == 1
    assert second['items'][0]['id'] not in {item['id'] for item in first['items']}
    assert set(second) == set(first)
    bad = await client.get(f"/api/v1/loops?page=2&after={first['items'][-1]['id']}", headers=headers)
    assert bad.status_code == 422
    missing = await client.get(f'/api/v1/loops?after={uuid.uuid4()}', headers=headers)
    assert missing.status_code == 404
