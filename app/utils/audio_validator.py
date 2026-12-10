import io
import asyncio
import soundfile as sf
from fastapi import UploadFile
from app.exceptions import AppError

MAX_FILE_SIZE_BYTES = 30 * 1024 * 1024  # 30 MB
ALLOWED_SAMPLE_RATES = {44100, 48000}


def _validate_wav_bytes(content: bytes) -> None:
    """CPU-bound WAV validation — runs in a thread pool via asyncio.to_thread."""
    try:
        _, sample_rate = sf.read(io.BytesIO(content))
    except Exception:
        raise AppError("Invalid audio file — must be a valid WAV", status_code=422)

    if sample_rate not in ALLOWED_SAMPLE_RATES:
        raise AppError(
            f"Sample rate must be 44100 or 48000 Hz, got {sample_rate} Hz", status_code=422
        )


async def validate_wav_upload(file: UploadFile) -> bytes:
    """Read, size-check, and format-validate an uploaded WAV. Returns raw bytes."""
    # Read just enough to reject oversized uploads, rather than allocating the
    # entire file before applying the limit (multipart files may be on disk).
    content = await file.read(MAX_FILE_SIZE_BYTES + 1)
    if len(content) > MAX_FILE_SIZE_BYTES:
        raise AppError("File exceeds 30 MB limit", status_code=413)

    await asyncio.to_thread(_validate_wav_bytes, content)
    return content
