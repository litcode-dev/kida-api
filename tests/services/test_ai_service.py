import pytest
import httpx
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from app.services import ai_service
from app.models.ai_generation import AIProvider


@pytest.mark.asyncio
async def test_generate_audio_suno_calls_suno(monkeypatch):
    mock_bytes = b"fake-audio"
    monkeypatch.setattr(ai_service, "_call_suno", AsyncMock(return_value=mock_bytes))
    result = await ai_service.generate_audio(AIProvider.suno, "chill afrobeat", None)
    assert result == mock_bytes


@pytest.mark.asyncio
async def test_generate_audio_self_hosted_calls_self_hosted(monkeypatch):
    mock_bytes = b"fake-wav"
    monkeypatch.setattr(ai_service, "_call_self_hosted", AsyncMock(return_value=mock_bytes))
    result = await ai_service.generate_audio(AIProvider.self_hosted, "lo-fi trap", "dark")
    assert result == mock_bytes


@pytest.mark.asyncio
async def test_self_hosted_raises_when_url_not_configured():
    from app.exceptions import AppError
    with patch("app.services.ai_service.get_settings") as mock_settings:
        mock_settings.return_value.ai_selfhosted_url = ""
        with pytest.raises(AppError, match="not configured"):
            await ai_service._call_self_hosted("prompt", None)


@pytest.mark.parametrize("outcome", ["streaming", "failed", "pending"])
async def test_suno_reuses_client_and_preserves_timeouts(monkeypatch, outcome):
    from app.exceptions import AppError

    requests = []
    polls = 0

    def respond(request):
        nonlocal polls
        requests.append(request)
        if request.url.path == "/api/generate":
            return httpx.Response(200, json=[{"id": "clip"}])
        if request.url.path == "/api/get":
            polls += 1
            status = "pending" if polls == 1 else outcome
            return httpx.Response(200, json=[{
                "status": status, "audio_url": "https://audio.test/song.mp3",
                "error": "provider error",
            }])
        return httpx.Response(200, content=b"audio")

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond), timeout=30.0)
    monkeypatch.setattr(ai_service, "get_settings", lambda: SimpleNamespace(
        suno_api_key="test-key", suno_api_url="https://suno.test",
    ))
    monkeypatch.setattr(ai_service.asyncio, "sleep", AsyncMock())
    with patch.object(ai_service.httpx, "AsyncClient", return_value=client) as factory:
        if outcome == "streaming":
            assert await ai_service._call_suno("prompt", "style") == b"audio"
            assert requests[-1].extensions["timeout"]["read"] == 60.0
            assert "Authorization" not in requests[-1].headers
        else:
            message = "failed" if outcome == "failed" else "timed out"
            with pytest.raises(AppError, match=message):
                await ai_service._call_suno("prompt", None)
        factory.assert_called_once()
        assert factory.call_args.kwargs["limits"].keepalive_expiry > 5.0

    assert client.is_closed
    assert requests[0].extensions["timeout"]["read"] == 30.0
    for request in requests[1:1 + polls]:
        assert request.extensions["timeout"]["read"] == 15.0
    assert polls == (60 if outcome == "pending" else 2)
