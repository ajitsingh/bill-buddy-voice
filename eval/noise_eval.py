"""Measure the browser noise gate against shop noise at several speech-to-noise ratios.

Offline, no API key needed:

    python -m eval.noise_eval --speech eval/samples/*.wav --noise my_shop.wav
    python -m eval.noise_eval --speech eval/samples/*.wav          # synthetic noise

For each SNR it reports:

* speech kept      share of speech frames that reach Gemini (want ~100%)
* false opens      share of noise-only frames sent while nobody spoke to the app (want ~0%)
* audio sent       share of all audio streamed (lower saves credits)

With ``--live`` it also streams each noisy clip through Gemini Live (after the
gate, exactly like the browser) and scores the transcript: word error rate and
whether every number in the reference was heard. That needs GEMINI_API_KEY.
"""

import argparse
import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from app.noise_gate import FRAME, GateConfig, run_gate
from eval.audio import RATE, mix_at_snr, read_wav, rms, synthetic_shop_noise, to_pcm16

DEFAULT_SNRS = (20, 10, 5, 0)
LEAD_IN_S = 3.0  # noise before the speech so the gate can learn the room
TAIL_S = 2.0
SPEECH_DB = -45  # frames of the clean clip above this count as speech


@dataclass
class GateScore:
    snr: float
    speech_kept: float
    false_opens: float
    audio_sent: float


def score_gate(
    speech: np.ndarray, noise: np.ndarray, snr: float, config: GateConfig | None = None
) -> tuple[GateScore, np.ndarray, np.ndarray]:
    lead = int(LEAD_IN_S * RATE)
    total = lead + len(speech) + int(TAIL_S * RATE)
    mixed = mix_at_snr(speech, noise[:total] if len(noise) >= total else noise, snr, offset=lead)[:total]

    clean = np.zeros(total, dtype=np.float32)
    clean[lead : lead + len(speech)] = speech
    frames = total // FRAME
    clean_db = np.array([20 * np.log10(rms(clean[i * FRAME : (i + 1) * FRAME]) + 1e-9) for i in range(frames)])
    is_speech = clean_db > SPEECH_DB

    sent = run_gate(mixed, config)
    calibration = (config or GateConfig()).calibration_frames
    # Frames just around speech are fine to send (pre-roll, hangover); score the rest.
    near_speech = np.convolve(is_speech, np.ones(40), mode="same") > 0
    noise_only = ~near_speech
    noise_only[:calibration] = False

    score = GateScore(
        snr=snr,
        speech_kept=float(sent[is_speech].mean()) if is_speech.any() else 1.0,
        false_opens=float(sent[noise_only].mean()) if noise_only.any() else 0.0,
        audio_sent=float(sent.mean()),
    )
    return score, mixed, sent


def gated_audio(mixed: np.ndarray, sent: np.ndarray) -> np.ndarray:
    """What the browser actually streams: gated frames, silence elsewhere."""
    out = np.zeros_like(mixed)
    for i, keep in enumerate(sent):
        if keep:
            out[i * FRAME : (i + 1) * FRAME] = mixed[i * FRAME : (i + 1) * FRAME]
    return out


# ---------------------------------------------------------------- transcript scoring


def words(text: str) -> list[str]:
    return re.findall(r"[\wऀ-ॿ]+", text.casefold())


def word_error_rate(reference: str, hypothesis: str) -> float:
    ref, hyp = words(reference), words(hypothesis)
    if not ref:
        return 0.0
    dist = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, start=1):
        prev, dist[0] = dist[0], i
        for j, h in enumerate(hyp, start=1):
            prev, dist[j] = dist[j], min(dist[j] + 1, dist[j - 1] + 1, prev + (r != h))
    return dist[-1] / len(ref)


NUMBER_WORDS = {
    "ek": 1,
    "one": 1,
    "do": 2,
    "two": 2,
    "teen": 3,
    "three": 3,
    "char": 4,
    "chaar": 4,
    "four": 4,
    "paanch": 5,
    "panch": 5,
    "five": 5,
    "chhe": 6,
    "six": 6,
    "saat": 7,
    "seven": 7,
    "aath": 8,
    "eight": 8,
    "nau": 9,
    "nine": 9,
    "das": 10,
    "ten": 10,
    "dozen": 12,
    "sau": 100,
    "hundred": 100,
}


def numbers_in(text: str) -> set[int]:
    found = {int(n) for n in re.findall(r"\d+", text)}
    found |= {NUMBER_WORDS[w] for w in words(text) if w in NUMBER_WORDS}
    return found


async def transcribe_live(audio: np.ndarray) -> str:
    """Stream audio to Gemini Live in real time and return the input transcription."""
    from google.genai import types

    from app.agent import GeminiConnector, build_live_config
    from app.config import get_settings

    settings = get_settings()
    config = build_live_config(settings)
    config.tools = None
    config.system_instruction = "Listen only. Reply with one word: ok."
    heard: list[str] = []
    async with GeminiConnector(settings).connect(config) as live:

        async def listen() -> None:
            while True:
                async for message in live.receive():
                    content = message.server_content
                    if content and content.input_transcription and content.input_transcription.text:
                        heard.append(content.input_transcription.text)
                    if content and content.turn_complete:
                        return

        listener = asyncio.create_task(listen())
        pcm = to_pcm16(audio)
        step = FRAME * 2
        for start in range(0, len(pcm), step):
            await live.send_realtime_input(
                audio=types.Blob(data=pcm[start : start + step], mime_type="audio/pcm;rate=16000")
            )
            await asyncio.sleep(0.02)
        await live.send_realtime_input(audio_stream_end=True)
        await asyncio.wait_for(listener, timeout=30)
    return "".join(heard).strip()


# ---------------------------------------------------------------- CLI


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--speech", nargs="+", type=Path, required=True, help="Clean speech WAVs (one utterance each)")
    parser.add_argument("--noise", type=Path, help="Recorded shop noise WAV (default: synthetic)")
    parser.add_argument("--snr", nargs="+", type=float, default=list(DEFAULT_SNRS))
    parser.add_argument("--live", action="store_true", help="Also score Gemini Live transcripts (needs API key)")
    parser.add_argument("--references", type=Path, help="JSON {wav name: transcript} for --live scoring")
    parser.add_argument("--save-mixes", type=Path, help="Folder to write the noisy and gated clips")
    parser.add_argument("--out", type=Path, default=Path("eval/results/noise.md"))
    args = parser.parse_args()

    noise_name = args.noise.name if args.noise else "synthetic shop noise"
    references = json.loads(args.references.read_text(encoding="utf-8")) if args.references else {}
    rows = []
    for snr in args.snr:
        scores, wers, numbers_ok = [], [], []
        for path in args.speech:
            speech = read_wav(path)
            needed = int((LEAD_IN_S + TAIL_S) * RATE) + len(speech)
            noise = read_wav(args.noise) if args.noise else synthetic_shop_noise(needed / RATE + 1, seed=len(path.name))
            score, mixed, sent = score_gate(speech, noise, snr)
            scores.append(score)
            if args.save_mixes:
                from eval.audio import write_wav

                write_wav(args.save_mixes / f"{path.stem}_snr{snr:g}_noisy.wav", mixed)
                write_wav(args.save_mixes / f"{path.stem}_snr{snr:g}_gated.wav", gated_audio(mixed, sent))
            if args.live and path.name in references:
                heard = asyncio.run(transcribe_live(gated_audio(mixed, sent)))
                ref = references[path.name]
                wers.append(word_error_rate(ref, heard))
                numbers_ok.append(numbers_in(ref) <= numbers_in(heard))
                print(f"  SNR {snr:>4g} dB  {path.name}: heard {heard!r}")
        row = {
            "snr": snr,
            "speech_kept": np.mean([s.speech_kept for s in scores]),
            "false_opens": np.mean([s.false_opens for s in scores]),
            "audio_sent": np.mean([s.audio_sent for s in scores]),
            "wer": np.mean(wers) if wers else None,
            "numbers": np.mean(numbers_ok) if numbers_ok else None,
        }
        rows.append(row)
        print(
            f"SNR {snr:>4g} dB: speech kept {row['speech_kept']:.0%}, "
            f"false opens {row['false_opens']:.1%}, audio sent {row['audio_sent']:.0%}"
        )

    lines = [
        f"# Noise gate evaluation\n\nNoise: **{noise_name}** · clips: {len(args.speech)} · "
        f"gate settings: `app/noise_gate.py` defaults\n",
        "| SNR (dB) | Speech kept | False opens | Audio sent | WER (Live) | All numbers heard |",
        "|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        wer = f"{r['wer']:.0%}" if r["wer"] is not None else "–"
        nums = f"{r['numbers']:.0%}" if r["numbers"] is not None else "–"
        gate = f"{r['speech_kept']:.0%} | {r['false_opens']:.1%} | {r['audio_sent']:.0%}"
        lines.append(f"| {r['snr']:g} | {gate} | {wer} | {nums} |")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nWrote {args.out}")


if __name__ == "__main__":
    main()
