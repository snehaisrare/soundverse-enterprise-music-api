import asyncio
import io
import math
import os
import struct
import wave
import httpx
from app.config import settings

def _generate_valid_wav_bytes(duration_sec: int = 3, freq: float = 440.0) -> bytes:
    """Generates a valid playable audio file locally with zero external dependencies."""
    sample_rate = 16000
    num_samples = min(duration_sec, 5) * sample_rate
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        frames = bytearray()
        for i in range(num_samples):
            val = int(12000 * math.sin(2 * math.pi * freq * i / sample_rate))
            frames.extend(struct.pack("<h", val))
        wav_file.writeframes(bytes(frames))
    return buf.getvalue()

class MusicProviderResult:
    def __init__(self, audio_bytes: bytes, ext: str, actual_duration_sec: float, model_name: str):
        self.audio_bytes = audio_bytes
        self.ext = ext
        self.actual_duration_sec = actual_duration_sec
        self.model_name = model_name

async def generate_music(
    prompt: str,
    duration_sec: int,
    instrumental: bool,
    is_test: bool,
    mock_config: dict | None = None,
) -> MusicProviderResult:
    mock_config = mock_config or {}
    delay_sec = float(mock_config.get("delay_sec", 0.3))
    should_fail = bool(mock_config.get("should_fail", False))

    if is_test or not settings.FAL_KEY:
        await asyncio.sleep(delay_sec)
        if should_fail:
            raise RuntimeError("Simulated provider timeout/failure during generation")
        audio_bytes = _generate_valid_wav_bytes(duration_sec=3)
        model_name = "mock/soundverse-test-v1" if is_test else "mock/soundverse-local-v1"
        return MusicProviderResult(
            audio_bytes=audio_bytes,
            ext="wav",
            actual_duration_sec=float(duration_sec),
            model_name=model_name,
        )

    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(
            "https://fal.run/fal-ai/minimax-music",
            headers={"Authorization": f"Key {settings.FAL_KEY}", "Content-Type": "application/json"},
            json={"prompt": prompt},
        )
        resp.raise_for_status()
        data = resp.json()
        audio_url = data["audio"]["url"]
        audio_resp = await client.get(audio_url)
        audio_resp.raise_for_status()
        return MusicProviderResult(
            audio_bytes=audio_resp.content,
            ext="mp3",
            actual_duration_sec=float(duration_sec),
            model_name="fal-ai/minimax-music",
        )

def save_audio_file(job_id: str, ext: str, audio_bytes: bytes) -> str:
    os.makedirs(settings.STORAGE_DIR, exist_ok=True)
    file_name = f"{job_id}.{ext}"
    full_path = os.path.join(settings.STORAGE_DIR, file_name)
    with open(full_path, "wb") as f:
        f.write(audio_bytes)
    return file_name