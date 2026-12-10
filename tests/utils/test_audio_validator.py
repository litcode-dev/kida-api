import io

import numpy as np
import pytest
import soundfile as sf
from fastapi import UploadFile

from app.exceptions import AppError
from app.utils import audio_validator


async def test_oversized_upload_is_rejected_before_reading_the_whole_file(monkeypatch):
    monkeypatch.setattr(audio_validator, "MAX_FILE_SIZE_BYTES", 100)
    source = io.BytesIO(b"x" * 10000)
    upload = UploadFile(source, filename="oversized.wav")

    with pytest.raises(AppError) as error:
        await audio_validator.validate_wav_upload(upload)

    assert error.value.status_code == 413
    assert source.tell() == 101


async def test_wav_exactly_at_size_limit_keeps_all_bytes(monkeypatch):
    source = io.BytesIO()
    sf.write(source, np.zeros(100), 44100, format="WAV")
    content = source.getvalue()
    monkeypatch.setattr(audio_validator, "MAX_FILE_SIZE_BYTES", len(content))
    upload = UploadFile(io.BytesIO(content), filename="valid.wav")

    assert await audio_validator.validate_wav_upload(upload) == content
