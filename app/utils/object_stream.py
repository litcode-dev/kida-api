import asyncio
from contextlib import asynccontextmanager
from http.cookiejar import CookieJar, DefaultCookiePolicy

import anyio
import httpx
import structlog
from fastapi.responses import StreamingResponse

from app.exceptions import AppError

log = structlog.get_logger()
_clients: dict[asyncio.AbstractEventLoop, httpx.AsyncClient] = {}


class _NoCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False


class _StoredObjectResponse(StreamingResponse):
    def __init__(self, content, *, close, media_type):
        super().__init__(content, media_type=media_type)
        self.close_store = close

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Also runs if the response headers cannot be sent, before the
            # body generator has started and acquired its finally block.
            await self.close_store()


@asynccontextmanager
async def lifespan():
    loop = asyncio.get_running_loop()
    async with httpx.AsyncClient(
        limits=httpx.Limits(max_connections=32, max_keepalive_connections=16,
                           keepalive_expiry=30),
        cookies=CookieJar(policy=_NoCookies()),
    ) as client:
        _clients[loop] = client
        try:
            yield
        finally:
            del _clients[loop]


@asynccontextmanager
async def _client():
    client = _clients.get(asyncio.get_running_loop())
    if client is not None:
        yield client
    else:
        async with httpx.AsyncClient() as client:
            yield client


async def stream_stored_object(
    url: str, media_type: str, missing_message: str
) -> StreamingResponse:
    """Stream an object out of the bucket, without passing an error off as audio.

    The response used to be streamed straight through whatever came back. A key
    the bucket does not hold — which is every key, after a migration that moved
    the database but not the objects — therefore reached the player as the
    store's XML error body, under a 200 and an audio content type. Nothing
    downstream could tell that from a file, so a missing object surfaced as a
    player that failed for no stated reason.

    The status is read before the response starts: once the first chunk is out,
    the 200 has been sent and there is no taking it back.
    """
    lease = _client()
    client = await lease.__aenter__()
    try:
        request = client.build_request("GET", url)
        # Shared clients must not carry a store's cookies into another user's
        # request. Storage access is authorized by the signed URL alone.
        request.headers.pop("cookie", None)
        response = await client.send(request, stream=True)
    except BaseException:
        with anyio.CancelScope(shield=True):
            await lease.__aexit__(None, None, None)
        raise

    closed = False

    async def close():
        nonlocal closed
        if closed:
            return
        closed = True
        with anyio.CancelScope(shield=True):
            try:
                await response.aclose()
            finally:
                await lease.__aexit__(None, None, None)

    if response.status_code != 200:
        status_code = response.status_code
        await close()
        if status_code == 404:
            raise AppError(
                missing_message, status_code=409, data={"reason": "missing_object"}
            )
        # Anything else is the store refusing us rather than the object being
        # absent — a signature the bucket rejects, say. That is ours to fix, and
        # must not be reported as though the upload were at fault.
        log.error("preview_store_unavailable", status_code=status_code)
        raise AppError("The audio store could not be reached", status_code=502)

    async def _stream():
        try:
            async for chunk in response.aiter_bytes(8192):
                yield chunk
        finally:
            await close()

    return _StoredObjectResponse(
        _stream(), media_type=media_type, close=close,
    )
