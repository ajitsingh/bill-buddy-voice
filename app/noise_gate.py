"""Python twin of the browser noise gate in ``static/capture-worklet.js``.

Used by ``eval/noise_eval.py`` to measure how the gate behaves on real or
synthetic shop noise without a browser. Keep the constants and logic in step
with the JavaScript version (``tests/test_noise_gate.py`` checks the constants).

How it works
------------
* The noise floor is the **median** level of the last 3 s of audio heard while
  the gate was closed. A median ignores the gaps between other people's
  words, which a minimum-tracker would latch on to.
* The gate opens when the level stays ``open_margin_db`` above that floor for
  ``attack_frames`` (so a dropped steel glass doesn't open it), and closes,
  with hysteresis and a hangover, when it falls back below ``close_margin_db``.
* If the gate stays open for 5 s without a break, the shop has simply got
  louder: those frames are fed into the floor so it catches up.
* When the floor itself is very high (``ptt_hint_db``), level alone can't
  separate the owner from the crowd, and the UI suggests hold-to-talk.
"""

import math
from collections import deque
from dataclasses import dataclass, field

import numpy as np

FRAME = 320  # 20 ms at 16 kHz


@dataclass
class GateConfig:
    open_margin_db: float = 7
    close_margin_db: float = 4
    absolute_min_db: float = -55
    attack_frames: int = 4
    hangover_frames: int = 15
    preroll_frames: int = 10
    calibration_frames: int = 50
    history_frames: int = 150
    floor_percentile: float = 50
    stuck_open_frames: int = 250
    ptt_hint_db: float = -28


@dataclass
class NoiseGate:
    config: GateConfig = field(default_factory=GateConfig)
    floor_db: float = -60.0
    is_open: bool = False
    _history: deque = field(default_factory=deque)
    _above: int = 0
    _hangover: int = 0
    _open_frames: int = 0

    def step(self, frame: np.ndarray) -> bool:
        """Feed one 20 ms float frame in [-1, 1]; return whether the gate is open."""
        cfg = self.config
        rms = float(np.sqrt(np.mean(np.square(frame, dtype=np.float64))))
        db = 20 * math.log10(rms + 1e-9)

        if not self.is_open or self._open_frames > cfg.stuck_open_frames:
            self._history.append(db)
            if len(self._history) > cfg.history_frames:
                self._history.popleft()
        self.floor_db = _median_like(self._history, cfg.floor_percentile) if self._history else db
        if len(self._history) < cfg.calibration_frames:
            return False  # still learning the room

        open_at = max(self.floor_db + cfg.open_margin_db, cfg.absolute_min_db)
        close_at = max(self.floor_db + cfg.close_margin_db, cfg.absolute_min_db)

        if not self.is_open:
            self._above = self._above + 1 if db > open_at else 0
            if self._above >= cfg.attack_frames:
                self.is_open = True
                self._hangover = cfg.hangover_frames
                self._open_frames = 0
        else:
            self._open_frames += 1
            if db < close_at:
                self._hangover -= 1
                if self._hangover <= 0:
                    self.is_open = False
            else:
                self._hangover = cfg.hangover_frames
        return self.is_open

    @property
    def suggests_push_to_talk(self) -> bool:
        return self.floor_db > self.config.ptt_hint_db


def _median_like(values: deque, percentile: float) -> float:
    # Same rule as the browser: sort and take the element at floor(n * p / 100).
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * percentile / 100))]


def run_gate(signal: np.ndarray, config: GateConfig | None = None) -> np.ndarray:
    """Return one boolean per 20 ms frame: was it sent to Gemini?

    Pre-roll is applied the way the browser does it: when the gate opens, the
    preceding ``preroll_frames`` are sent too.
    """
    gate = NoiseGate(config or GateConfig())
    frames = len(signal) // FRAME
    sent = np.zeros(frames, dtype=bool)
    preroll = gate.config.preroll_frames
    was_open = False
    for i in range(frames):
        is_open = gate.step(signal[i * FRAME : (i + 1) * FRAME])
        if is_open:
            sent[i] = True
            if not was_open:
                sent[max(0, i - preroll) : i] = True
        was_open = is_open
    return sent
