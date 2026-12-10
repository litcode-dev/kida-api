import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ConflictError
from app.schemas.push_broadcast import PushDraftCreate, PushDraftUpdate
from app.services import onesignal_service, push_broadcast_service as service
from tests.conftest import test_engine


async def test_push_dispatch_releases_db_and_blocks_competing_send_and_edits(db_session):
    draft = await service.create_draft(db_session, PushDraftCreate(title='Hello', message='World'), None)
    async def deliver(**kwargs):
        assert not db_session.in_transaction()
        async with AsyncSession(test_engine, expire_on_commit=False) as other:
            with pytest.raises(ConflictError):
                await service.send_draft(other, draft.id)
            await other.rollback()
            with pytest.raises(ConflictError):
                await service.update_draft(other, draft.id, PushDraftUpdate(title='Changed'))
        assert onesignal_service._delivery_id.get() == str(draft.id)
        return {'status_code': 200, 'body': {'id': 'notification', 'recipients': 2}}
    with patch.object(onesignal_service, 'send_to_all', new=AsyncMock(side_effect=deliver)) as send:
        row, unreachable = await service.send_draft(db_session, draft.id)
    assert row.status == 'sent'
    assert row.dispatch_token is None
    assert row.recipients_count == 2
    assert unreachable == []
    send.assert_awaited_once()
    assert onesignal_service._delivery_id.get() is None


async def test_failed_delivery_releases_claim_for_a_retry(db_session):
    draft = await service.create_draft(db_session, PushDraftCreate(title='Hello', message='World'), None)
    with patch.object(onesignal_service, 'send_to_all', new=AsyncMock(side_effect=RuntimeError('network'))):
        with pytest.raises(RuntimeError, match='network'):
            await service.send_draft(db_session, draft.id)
    await db_session.refresh(draft)
    assert draft.status == 'draft'
    assert draft.dispatch_token is None
    with patch.object(onesignal_service, 'send_to_all', new=AsyncMock(return_value={
        'status_code': 200, 'body': {'id': 'notification'},
    })):
        result, _ = await service.send_draft(db_session, draft.id)
    assert result.status == 'sent'


def test_delivery_keys_are_stable_distinct_uuid4_and_scoped():
    payload = {'app_id': 'test', 'included_segments': ['All'], 'contents': {'en': 'Hello'}}
    assert 'idempotency_key' not in onesignal_service._with_idempotency(payload)
    broadcast = uuid.uuid4()
    with onesignal_service.idempotent_delivery(broadcast):
        first = onesignal_service._with_idempotency(payload)['idempotency_key']
        assert uuid.UUID(first).version == 4
        assert first == onesignal_service._with_idempotency(payload)['idempotency_key']
        assert first != onesignal_service._with_idempotency({**payload, 'included_segments': ['Other']})['idempotency_key']
    with onesignal_service.idempotent_delivery(broadcast):
        assert onesignal_service._with_idempotency(payload)['idempotency_key'] == first
    with onesignal_service.idempotent_delivery(uuid.uuid4()):
        assert onesignal_service._with_idempotency(payload)['idempotency_key'] != first
    assert 'idempotency_key' not in onesignal_service._with_idempotency(payload)


async def test_direct_push_releases_auth_transaction_before_delivery(client, db_session):
    from tests.routers.test_push_notifications import _create_user, _auth_headers
    from app.models.user import UserRole
    admin = await _create_user(db_session, UserRole.admin)
    async def deliver(**kwargs):
        assert not db_session.in_transaction()
        return {'status_code': 200, 'body': {'id': 'notification', 'recipients': 2}}
    with patch.object(onesignal_service, 'send_to_all', new=AsyncMock(side_effect=deliver)):
        response = await client.post('/api/v1/push/send/broadcast', headers=_auth_headers(admin),
                                     json={'title': 'Hello', 'message': 'World'})
    assert response.status_code == 200, response.text
