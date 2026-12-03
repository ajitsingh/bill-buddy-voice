"""Small audio helpers for the evaluation scripts (numpy only, no ffmpeg)."""

import wave
from pathlib import Path

import numpy as np

RATE = 16_000


def read_wav(path: Path, rate: int = RATE) -> np.ndarray:
    """Read a PCM16 WAV as mono float32 in [-1, 1], resampled to ``rate``."""
    with wave.open(str(path), "rb") as wav:
        if wav.getsampwidth() != 2:
            raise ValueError(f"{path}: only 16-bit PCM WAV is supported")
        channels, source_rate = wav.getnchannels(), wav.getframerate()
        data = np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16).astype(np.float32) / 32768
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    return resample(data, source_rate, rate)


def write_wav(path: Path, signal: np.ndarray, rate: int = RATE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(to_pcm16(signal))


def pcm16_to_float(pcm: bytes) -> np.ndarray:
    return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768


def to_pcm16(signal: np.ndarray) -> bytes:
    return (np.clip(signal, -1, 1) * 32767).astype("<i2").tobytes()


def resample(signal: np.ndarray, source_rate: int, target_rate: int) -> np.ndarray:
    if source_rate == target_rate or len(signal) == 0:
        return signal.astype(np.float32)
    duration = len(signal) / source_rate
    target_times = np.arange(int(duration * target_rate)) / target_rate
    source_times = np.arange(len(signal)) / source_rate
    return np.interp(target_times, source_times, signal).astype(np.float32)


def rms(signal: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(signal, dtype=np.float64)) + 1e-12))


def mix_at_snr(speech: np.ndarray, noise: np.ndarray, snr_db: float, offset: int = 0) -> np.ndarray:
    """Place ``speech`` into a copy of ``noise`` at ``offset`` with the given speech-to-noise ratio."""
    if len(noise) < offset + len(speech):
        noise = np.tile(noise, int(np.ceil((offset + len(speech)) / len(noise))))
    out = noise[: max(len(noise), offset + len(speech))].copy()
    active = speech[np.abs(speech) > 0.01] if np.any(np.abs(speech) > 0.01) else speech
    gain = rms(active) / (rms(out) * 10 ** (snr_db / 20))
    out = out * gain
    out[offset : offset + len(speech)] += speech
    peak = np.max(np.abs(out))
    return (out / peak * 0.9 if peak > 1 else out).astype(np.float32)


def synthetic_shop_noise(seconds: float, seed: int = 1) -> np.ndarray:
    """Stand-in for a busy counter: overlapping murmured voices, hum, traffic and clatter.

    It is only a placeholder so the scripts run out of the box. Record 60 s at a
    real shop for meaningful numbers (see docs/evaluation.md).
    """
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    t = np.arange(n) / RATE
    out = np.zeros(n, dtype=np.float64)

    # Babble: several "talkers" with drifting pitch and syllable-rate envelopes.
    for _ in range(6):
        f0 = rng.uniform(100, 240) * (1 + 0.05 * np.sin(2 * np.pi * rng.uniform(0.1, 0.4) * t))
        phase = 2 * np.pi * np.cumsum(f0) / RATE
        voice = sum(np.sin(k * phase) / k for k in range(1, 6))
        envelope = np.clip(np.sin(2 * np.pi * rng.uniform(2.5, 5) * t + rng.uniform(0, 6)), 0, None)
        gate = np.repeat(rng.random(int(seconds * 2) + 1) > 0.35, RATE // 2)[:n]
        out += voice * envelope * gate * rng.uniform(0.3, 1)

    # Brown-ish traffic rumble and 50 Hz mains hum (fridge, tube light).
    rumble = np.cumsum(rng.normal(0, 1, n))
    rumble -= np.convolve(rumble, np.ones(800) / 800, mode="same")
    out += rumble / (np.max(np.abs(rumble)) + 1e-9) * 2
    out += 0.4 * np.sin(2 * np.pi * 50 * t) + 0.2 * np.sin(2 * np.pi * 100 * t)

    # Occasional clatter (steel utensils, shutters).
    for start in rng.integers(0, max(1, n - 4000), size=int(seconds / 3)):
        burst = rng.normal(0, 1, 4000) * np.exp(-np.arange(4000) / 600)
        out[start : start + 4000] += burst * 3

    out /= rms(out.astype(np.float32))
    return (out * 0.05).astype(np.float32)
