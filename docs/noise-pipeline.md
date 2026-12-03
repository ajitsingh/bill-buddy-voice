# Noise pipeline for busy counters

A kirana counter is loud: customers talking over each other, traffic, a pressure
cooker, steel utensils, a TV. The owner speaks *to the shop*, not to the phone.
Bill Buddy Voice handles this in three layers, plus a manual fallback.

```mermaid
flowchart LR
    M[Phone mic] --> L1["1 · Browser DSP<br/>echo cancellation, noise suppression, auto gain"]
    L1 --> L2["2 · Adaptive noise gate (AudioWorklet)<br/>median noise floor, hysteresis, pre-roll"]
    L2 -->|16 kHz PCM, only while someone speaks| L3["3 · Gemini Live VAD<br/>low start sensitivity, 800 ms end silence"]
    L3 --> A[Agent turn]
    P["Hold-to-talk<br/>(very loud shops)"] -. bypasses 2 and 3 .-> A
```

## Layer 1: browser DSP

`getUserMedia` is opened with `echoCancellation`, `noiseSuppression` and
`autoGainControl`. Echo cancellation matters here: the agent speaks through the
same phone, and without it the agent hears itself and interrupts its own read-back.

## Layer 2: adaptive noise gate (on device)

`app/static/capture-worklet.js`, mirrored in Python by `app/noise_gate.py` for testing.

| Step | Setting | Why |
|---|---|---|
| Noise floor | Median level of the last 3 s heard while the gate was closed | A median ignores the gaps between other people's words. A minimum-tracker latched on to those gaps and opened on the next burst of chatter: **27% false opens** in our first version, **0–4%** after the change. |
| Open | 7 dB above the floor for 80 ms | 80 ms rejects clatter (a dropped steel glass) but keeps word onsets |
| Close | Below +4 dB, after a 300 ms hangover | Hysteresis prevents chattering on and off within a sentence |
| Pre-roll | 200 ms before opening is sent too | The first syllable ("*do* kilo") isn't clipped |
| Stuck-open guard | Open for 5 s without a break → learn the new level | The shop simply got louder (a bus outside) |
| Trailing silence | 1.2 s of digital silence after speech, then stop streaming | Lets Gemini's VAD detect end-of-turn cleanly, then saves credits |
| Loud-shop hint | Floor above −28 dBFS → UI suggests hold-to-talk | Below about 0 dB SNR no level-based gate can separate owner from crowd |

The meter in the app shows the live level, the learned floor (red tick) and
whether the gate is open, which is handy to show in the demo.

## Layer 3: Gemini Live voice activity detection

Configured in `app/agent.py → build_live_config` (overridable via `BBV_VAD_*`):

* `start_of_speech_sensitivity = LOW`: background speech is less likely to start a turn.
* `end_of_speech_sensitivity = LOW` and `silence_duration_ms = 800`: owners pause
  mid-sentence ("do kilo… aur… ek dal"), so the turn shouldn't end on a short pause.
* `prefix_padding_ms = 300`.
* `activity_handling = START_OF_ACTIVITY_INTERRUPTS`: the owner can cut into the
  read-back to correct it (barge-in). The browser flushes queued agent audio on
  the `interrupted` event.

## Fallback: hold-to-talk

The **Hold to talk** chip disables server-side VAD (`automatic_activity_detection.disabled`)
and sends explicit `activity_start` / `activity_end` while the button is held.
Nothing is streamed otherwise. This is the right mode at festival rush hour.

## Measured results

Run `make eval-noise` (see [evaluation.md](evaluation.md)). Results on the
synthetic shop-noise generator, with voiced test signals, 3 clips per row:

| SNR (dB) | Speech kept | False opens | Audio streamed |
|---:|---:|---:|---:|
| 20 | 100% | 0.0% | 48% |
| 10 | 100% | 0.0% | 48% |
| 5 | 100% | 0.0% | 47% |
| 0 | 0% | 0.0% | 0% → use hold-to-talk |

These are **synthetic** numbers that validate the mechanism. Replace them with a
run on a 60-second recording from a real shop (`--noise my_shop.wav`) and real
or TTS speech clips, and add the `--live` transcript columns.
