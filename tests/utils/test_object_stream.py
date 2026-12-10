import asyncio
from unittest.mock import patch

import httpx
import pytest

from app.exceptions import AppError
from app.utils import object_stream


class Body(httpx.AsyncByteStream):
    def __init__(self):
        self.closed = False
    async def __aiter__(self):
        yield b'audio'
        yield b'end'
    async def aclose(self):
        self.closed = True


async def test_stream_pool_reuses_client_and_closes_each_response():
    bodies, cookies = [], []
    def respond(request):
        cookies.append(request.headers.get('cookie'))
        body = Body()
        bodies.append(body)
        return httpx.Response(200, headers={'set-cookie': 'store=value; Path=/'}, stream=body)
    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    with patch.object(object_stream.httpx, 'AsyncClient', return_value=client) as factory:
        async with object_stream.lifespan():
            for _ in range(3):
                response = await object_stream.stream_stored_object('https://store.test/audio', 'audio/mpeg', 'missing')
                assert b''.join([chunk async for chunk in response.body_iterator]) == b'audioend'
                assert bodies[-1].closed
                assert not client.is_closed
        factory.assert_called_once()
    assert client.is_closed
    assert cookies == [None] * 3
    assert not object_stream._clients


async def test_response_closes_when_sending_headers_fails():
    body = Body()
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, stream=body),
    ))
    with patch.object(object_stream.httpx, 'AsyncClient', return_value=client):
        response = await object_stream.stream_stored_object('https://store.test/audio', 'audio/mpeg', 'missing')
        async def send(message):
            raise RuntimeError('disconnected')
        async def receive():
            await asyncio.Event().wait()
        with pytest.raises(BaseExceptionGroup):
            await response({'type': 'http'}, receive, send)
    assert body.closed
    assert client.is_closed


async def test_missing_response_closes_body_but_keeps_shared_pool():
    body = Body()
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(404, stream=body),
    ))
    with patch.object(object_stream.httpx, 'AsyncClient', return_value=client):
        async with object_stream.lifespan():
            with pytest.raises(AppError) as error:
                await object_stream.stream_stored_object('https://store.test/audio', 'audio/mpeg', 'missing')
            assert error.value.status_code == 409
            assert body.closed
            assert not client.is_closed
    assert client.is_closed
