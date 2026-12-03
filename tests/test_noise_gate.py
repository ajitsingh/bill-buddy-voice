import numpy as np

from app.noise_gate import FRAME, run_gate

RATE = 16_000
rng = np.random.default_rng(7)


def noise(seconds: float, db: float) -> np.ndarray:
    level = 10 ** (db / 20)
    return rng.normal(0, level, int(RATE * seconds)).astype(np.float32)


def voiced(seconds: float, db: float) -> np.ndarray:
    """A crude voice stand-in: harmonic tone with a syllable-rate envelope."""
    t = np.arange(int(RATE * seconds)) / RATE
    tone = sum(np.sin(2 * np.pi * f * t) / k for k, f in enumerate((140, 280, 420, 560), start=1))
    envelope = 0.6 + 0.4 * np.sin(2 * np.pi * 4 * t)
    signal = tone * envelope
    signal /= np.sqrt(np.mean(signal**2))
    return (signal * 10 ** (db / 20)).astype(np.float32)


def frames(seconds: float) -> int:
    return int(RATE * seconds) // FRAME


def test_steady_background_never_opens_gate():
    sent = run_gate(noise(8, -40))

    assert sent[frames(1) :].mean() < 0.02


def test_speech_above_noise_passes():
    background = noise(6, -40)
    speech = voiced(2, -20)
    background[RATE * 3 : RATE * 5] += speech

    sent = run_gate(background)
    during_speech = sent[frames(3) : frames(5)]

    assert during_speech.mean() > 0.9


def test_preroll_includes_audio_before_opening():
    background = noise(4, -45)
    background[RATE * 2 :] += voiced(2, -20)

    sent = run_gate(background)
    first_open = int(np.argmax(sent))

    assert first_open <= frames(2)


def test_gate_adapts_when_shop_gets_louder():
    quiet, loud = noise(3, -50), noise(12, -35)
    sent = run_gate(np.concatenate([quiet, loud]))

    # It may open briefly when the noise jumps, but must settle down again.
    assert sent[-frames(4) :].mean() < 0.05


def test_silence_below_absolute_floor_never_opens():
    assert not run_gate(noise(5, -70)).any()


def test_python_gate_matches_browser_worklet():
    """The offline evaluation is only meaningful if both gates use the same numbers."""
    import re
    from dataclasses import fields
    from pathlib import Path

    from app.noise_gate import GateConfig

    js = (Path(__file__).parents[1] / "app/static/capture-worklet.js").read_text()
    block = js[js.index("const DEFAULTS") : js.index("};", js.index("const DEFAULTS"))]
    js_values = {
        re.sub(r"([A-Z])", r"_\1", key).lower(): float(value)
        for key, value in re.findall(r"(\w+):\s*(-?[\d.]+)", block)
    }
    for field in fields(GateConfig):
        assert js_values[field.name] == float(getattr(GateConfig(), field.name)), field.name
