"""Prove mid-sentence corrections against the real Gemini Live agent.

    python -m eval.corrections_eval --mode text                 # typed Hinglish
    python -m eval.corrections_eval --mode audio                # clips from eval/samples
    python -m eval.corrections_eval --mode audio --snr 5        # + synthetic shop noise
    python -m eval.corrections_eval --mode audio --snr 5 --noise my_shop.wav

Each case runs in a fresh Live session against a fresh demo shop, using the
same prompt, tools and VAD settings as the app. Audio goes through the same
noise gate as the browser. After the agent's read-back, the *draft* is compared
with the expected result. Nothing is confirmed or saved.

Barge-in cases send the correction as soon as the agent starts speaking its
read-back, to test interruption handling.
"""

import argparse
import asyncio
import json
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import numpy as np

from app.agent import GeminiConnector, VoiceSession, build_live_config
from app.assistant import ShopAssistant
from app.config import get_settings
from app.ledger import Ledger
from app.noise_gate import FRAME
from app.seed import seed
from eval.audio import RATE, read_wav, synthetic_shop_noise, to_pcm16
from eval.noise_eval import gated_audio, score_gate

CASES = Path("eval/cases/corrections.json")
SAMPLES = Path("eval/samples")
TURN_TIMEOUT_S = 30
QUIET_AFTER_TURN_S = 2.0


@dataclass
class Outcome:
    case_id: str
    passed: bool
    detail: str
    owner_heard: str = ""
    agent_said: str = ""
    seconds: float = 0.0
    tools: list[str] = field(default_factory=list)


def compare(expect: dict, draft: dict | None) -> tuple[bool, str]:
    if draft is None:
        return False, "no draft was created"
    problems = []
    if draft["kind"] != expect["kind"]:
        problems.append(f"kind {draft['kind']} ≠ {expect['kind']}")
    if "customer" in expect and (draft["customer"] or "").casefold() != expect["customer"].casefold():
        problems.append(f"customer {draft['customer']} ≠ {expect['customer']}")
    if "items" in expect:
        got = {line["item"]: Decimal(line["quantity"]) for line in draft["lines"]}
        want = {name: Decimal(str(qty)) for name, qty in expect["items"].items()}
        if got != want:
            problems.append(f"items {dict(sorted(got.items()))} ≠ {dict(sorted(want.items()))}")
    if "amount" in expect and Decimal(draft["total"].replace(",", "")) != Decimal(str(expect["amount"])):
        problems.append(f"amount {draft['total']} ≠ {expect['amount']}")
    return not problems, "; ".join(problems) or "ok"


class Turns:
    """Collects session events and lets the runner wait for the agent."""

    def __init__(self) -> None:
        self.owner: list[str] = []
        self.agent: list[str] = []
        self.tools: list[str] = []
        self.turn_done = asyncio.Event()
        self.agent_audio = asyncio.Event()
        self.last_event = time.monotonic()

    async def emit(self, event) -> None:
        self.last_event = time.monotonic()
        if isinstance(event, bytes):
            self.agent_audio.set()
            return
        if event["type"] == "transcript":
            (self.owner if event["role"] == "owner" else self.agent).append(event["text"])
        elif event["type"] == "tool":
            self.tools.append(event["name"])
        elif event["type"] == "turn_complete":
            self.turn_done.set()

    async def settle(self) -> None:
        """Wait for a completed turn and then a short quiet period (tool follow-ups)."""
        await asyncio.wait_for(self.turn_done.wait(), TURN_TIMEOUT_S)
        # Polling for a quiet period (no single event marks "the agent is done").
        while time.monotonic() - self.last_event < QUIET_AFTER_TURN_S:  # noqa: ASYNC110
            await asyncio.sleep(0.2)


async def stream(session: VoiceSession, audio: np.ndarray) -> None:
    pcm = to_pcm16(audio)
    step = FRAME * 2
    for start in range(0, len(pcm), step):
        await session.send_audio(pcm[start : start + step])
        await asyncio.sleep(FRAME / RATE)


def prepare_audio(path: Path, snr: float | None, noise: np.ndarray | None) -> np.ndarray:
    speech = read_wav(path)
    if snr is None:
        return np.concatenate([speech, np.zeros(int(1.2 * RATE), dtype=np.float32)])
    background = noise if noise is not None else synthetic_shop_noise(len(speech) / RATE + 7, seed=len(path.name))
    _, mixed, sent = score_gate(speech, background, snr)
    # Skip most of the learning lead-in to keep sessions short, but keep what the gate sent.
    return gated_audio(mixed, sent)[int(2.5 * RATE) :]


async def run_case(case: dict, mode: str, snr: float | None, noise: np.ndarray | None) -> Outcome:
    settings = get_settings()
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        ledger = Ledger(Path(tmp) / "shop.db")
        seed(ledger, now=datetime.now())
        assistant = ShopAssistant(ledger)
        turns = Turns()
        async with GeminiConnector(settings).connect(build_live_config(settings)) as live:
            session = VoiceSession(live, assistant, turns.emit)
            pump = asyncio.create_task(session.run())
            try:
                for index, text in enumerate(case["turns"]):
                    turns.turn_done.clear()
                    turns.agent_audio.clear()
                    if mode == "text":
                        await session.send_text(text)
                    else:
                        await stream(session, prepare_audio(SAMPLES / f"{case['id']}-{index}.wav", snr, noise))
                    is_last = index == len(case["turns"]) - 1
                    if case.get("barge_in") and not is_last:
                        await asyncio.wait_for(turns.agent_audio.wait(), TURN_TIMEOUT_S)
                        await asyncio.sleep(0.8)  # let the read-back begin, then interrupt it
                    else:
                        await turns.settle()
            except TimeoutError:
                pass
            finally:
                pump.cancel()
        passed, detail = compare(case["expect"], assistant.snapshot())
        return Outcome(
            case["id"],
            passed,
            detail,
            " ".join(turns.owner).strip(),
            " ".join(turns.agent).strip(),
            time.monotonic() - started,
            turns.tools,
        )


async def run_all(cases: list[dict], mode: str, snr: float | None, noise: np.ndarray | None) -> list[Outcome]:
    results = []
    for case in cases:
        if mode == "audio" and case.get("text_only"):
            continue
        try:
            outcome = await run_case(case, mode, snr, noise)
        except Exception as exc:
            outcome = Outcome(case["id"], False, f"error: {exc!r}")
        mark = "PASS" if outcome.passed else "FAIL"
        print(f"{mark}  {outcome.case_id:<28} {outcome.detail}")
        if not outcome.passed and outcome.agent_said:
            print(f"      agent said: {outcome.agent_said[:160]}")
        results.append(outcome)
    return results


def report(results: list[Outcome], mode: str, snr: float | None, noise_name: str, out: Path) -> None:
    passed = sum(r.passed for r in results)
    condition = "clean" if snr is None else f"{noise_name} at {snr:g} dB SNR"
    lines = [
        f"# Correction handling: {passed}/{len(results)} passed\n",
        f"Mode: **{mode}** · condition: **{condition}** · model: `{get_settings().live_model}` · "
        f"run: {datetime.now():%Y-%m-%d %H:%M}\n",
        "| Case | Result | Detail | Owner (as heard) | Agent said | Tools called |",
        "|---|---|---|---|---|---|",
    ]
    for r in results:
        heard = r.owner_heard.replace("|", "/")[:90]
        said = r.agent_said.replace("|", "/")[:120]
        lines.append(
            f"| {r.case_id} | {'✅' if r.passed else '❌'} | {r.detail} | {heard} | {said} | {', '.join(r.tools)} |"
        )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n{passed}/{len(results)} passed. Wrote {out}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=("text", "audio"), default="text")
    parser.add_argument("--snr", type=float, help="Mix shop noise at this speech-to-noise ratio (audio mode)")
    parser.add_argument("--noise", type=Path, help="Recorded shop noise WAV (default synthetic)")
    parser.add_argument("--only", nargs="*", help="Run only these case ids")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    if not get_settings().gemini_enabled:
        raise SystemExit("Configure Gemini in .env first (GEMINI_API_KEY, or BBV_USE_VERTEX + BBV_GCP_PROJECT).")
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    if args.only:
        cases = [c for c in cases if c["id"] in args.only]
    noise = read_wav(args.noise) if args.noise else None
    results = asyncio.run(run_all(cases, args.mode, args.snr, noise))
    suffix = "" if args.snr is None else f"-snr{args.snr:g}"
    out = args.out or Path(f"eval/results/corrections-{args.mode}{suffix}.md")
    report(results, args.mode, args.snr, args.noise.name if args.noise else "synthetic shop noise", out)


if __name__ == "__main__":
    main()
