"""Audio PCM conversion, adaptive silence trimming, and WAV encoding."""

from __future__ import annotations

import io
import wave

import numpy as np

DEFAULT_MAX_AUDIO_SECONDS = 60
HARD_MAX_AUDIO_BYTES = 16 * 1024 * 1024  # 16 MiB hard ceiling


def compute_max_audio_bytes(
    rate: int,
    width: int,
    channels: int,
    *,
    max_seconds: int = DEFAULT_MAX_AUDIO_SECONDS,
    hard_cap_bytes: int = HARD_MAX_AUDIO_BYTES,
) -> int:
    """Compute bounded maximum PCM buffer size for a single STT utterance."""
    safe_rate = max(8000, min(192000, int(rate) if rate else 16000))
    safe_width = max(1, min(4, int(width) if width else 2))
    safe_channels = max(1, min(8, int(channels) if channels else 1))
    safe_sec = max(1, int(max_seconds))
    return min(hard_cap_bytes, safe_rate * safe_width * safe_channels * safe_sec)


def pcm_to_16k_mono_float32(
    pcm_bytes: bytes,
    rate: int,
    width: int,
    channels: int,
    *,
    target_rate: int = 16000,
) -> np.ndarray:
    """Convert raw PCM bytes to mono float32 array in [-1.0, 1.0] at target_rate."""
    if not pcm_bytes:
        return np.zeros(0, dtype=np.float32)

    if width == 2:
        audio = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) / 32768.0
    elif width == 4:
        audio = np.frombuffer(pcm_bytes, dtype="<i4").astype(np.float32) / 2147483648.0
    elif width == 1:
        audio = (np.frombuffer(pcm_bytes, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ValueError(f"Unsupported sample width: {width}")

    if channels > 1:
        usable = (audio.size // channels) * channels
        audio = audio[:usable].reshape(-1, channels).mean(axis=1)

    if rate != target_rate and audio.size > 1:
        new_len = max(1, int(round(audio.size * target_rate / rate)))
        old_idx = np.linspace(0.0, audio.size - 1, num=audio.size, dtype=np.float64)
        new_idx = np.linspace(0.0, audio.size - 1, num=new_len, dtype=np.float64)
        audio = np.interp(new_idx, old_idx, audio).astype(np.float32)

    return np.clip(audio, -1.0, 1.0).astype(np.float32)


def trim_and_pad_audio(
    samples: np.ndarray,
    trim_silence: bool = True,
    *,
    sample_rate: int = 16000,
    pad_silence_ms: int = 320,
    speech_margin_ms: int = 120,
    fade_ms: int = 10,
    min_duration_sec: float = 0.12,
) -> tuple[np.ndarray, bool]:
    """Trim excessive leading/trailing silence, add fade + padding, and return (audio, has_speech)."""
    if samples.size == 0:
        return samples, False

    peak = float(np.max(np.abs(samples)))
    if peak < 0.0015:
        return np.zeros(0, dtype=np.float32), False

    if trim_silence and samples.size > int(sample_rate * 0.4):
        frame_len = int(sample_rate * 0.020)
        hop_len = int(sample_rate * 0.010)
        n_frames = 1 + max(0, (samples.size - frame_len) // hop_len)
        if n_frames > 1:
            idx = (
                np.arange(frame_len)[None, :]
                + (np.arange(n_frames) * hop_len)[:, None]
            )
            frames = samples[idx]
            rms = np.sqrt(np.mean(frames * frames, axis=1))
            noise_floor = max(float(np.percentile(rms, 20)), 0.002)
            max_rms = float(np.max(rms))
            threshold = min(max(noise_floor * 3.0, 0.008), max(max_rms * 0.25, 0.003))
            active = np.flatnonzero(rms >= threshold)
            if active.size == 0:
                return np.zeros(0, dtype=np.float32), False

            margin = int(sample_rate * (speech_margin_ms / 1000.0))
            start_sample = max(0, int(active[0]) * hop_len - margin)
            end_sample = min(
                samples.size,
                int(active[-1]) * hop_len + frame_len + margin,
            )
            samples = samples[start_sample:end_sample].copy()

    fade_len = min(int(sample_rate * (fade_ms / 1000.0)), samples.size // 2)
    if fade_len > 1:
        ramp = np.linspace(0.0, 1.0, num=fade_len, dtype=np.float32)
        samples = samples.copy()
        samples[:fade_len] *= ramp
        samples[-fade_len:] *= ramp[::-1]

    pad_len = int(sample_rate * (pad_silence_ms / 1000.0))
    padded = np.pad(samples, (pad_len, pad_len), mode="constant")

    min_len = int(sample_rate * min_duration_sec)
    if padded.size < min_len:
        padded = np.pad(padded, (0, min_len - padded.size), mode="constant")

    return padded.astype(np.float32), True


def float32_to_wav_bytes(audio: np.ndarray, sample_rate: int = 16000) -> bytes:
    """Encode mono float32 samples in [-1.0, 1.0] into 16-bit PCM WAV bytes."""
    clipped = np.clip(audio, -1.0, 1.0)
    pcm16 = (clipped * 32767.0).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16)
    return buf.getvalue()
