"""Cost per voice transaction and per shop per month, from explicit assumptions.

    python -m eval.unit_economics                       # default scenarios
    python -m eval.unit_economics --in-s 9 --out-s 7    # plug in measured values

Replace the per-transaction audio seconds with the measured values from
``/api/metrics`` (audio_minutes_in / out ÷ saved_by_voice) after a pilot day.

Model
-----
* Streamed audio: input $0.005/min, output $0.018/min (Gemini 3.8 Live paid tier,
  25 audio tokens per second).
* Context re-billing: each turn also re-bills the session's accumulated audio
  tokens at the input rate, so cost grows with turns per session. We model a
  session of ``txn_per_session`` transactions, two turns each (entry and
  confirmation), with every earlier turn's input and output audio re-billed.
  Check the real figure against the Cloud Billing console during the pilot.
"""

import argparse
from dataclasses import dataclass

TOKENS_PER_S = 25
IN_PER_M_TOKENS = 3.00
OUT_PER_M_TOKENS = 12.00


@dataclass
class Scenario:
    name: str
    in_s: float  # owner audio streamed per transaction (after the noise gate)
    out_s: float  # agent speech per transaction
    txn_per_session: int
    txn_per_day: int


def cost_per_txn_usd(s: Scenario) -> tuple[float, float]:
    """Return (streamed cost, re-billed context cost) per transaction in USD."""
    streamed = (s.in_s * TOKENS_PER_S * IN_PER_M_TOKENS + s.out_s * TOKENS_PER_S * OUT_PER_M_TOKENS) / 1e6
    turns = s.txn_per_session * 2
    tokens_per_turn = (s.in_s + s.out_s) / 2 * TOKENS_PER_S
    rebilled_tokens = tokens_per_turn * sum(range(turns))  # turn k re-reads the k earlier turns
    rebilled = rebilled_tokens * IN_PER_M_TOKENS / 1e6 / s.txn_per_session
    return streamed, rebilled


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--usd-inr", type=float, default=88.0, help="Exchange rate (assumption; use today's)")
    parser.add_argument("--in-s", type=float, help="Measured owner audio seconds per transaction")
    parser.add_argument("--out-s", type=float, help="Measured agent audio seconds per transaction")
    parser.add_argument("--txn-per-day", type=int, default=25)
    args = parser.parse_args()

    scenarios = [
        Scenario("As built, long sessions", 10, 8, 8, args.txn_per_day),
        Scenario("As built, one customer per session", 10, 8, 2, args.txn_per_day),
        Scenario("Tuned: one-line read-back, 'ho gaya' on save", 8, 5, 2, args.txn_per_day),
    ]
    if args.in_s and args.out_s:
        scenarios.append(Scenario("Measured", args.in_s, args.out_s, 2, args.txn_per_day))

    print(f"| Scenario | ₹ / transaction | of which re-billed context | ₹ / shop / month ({args.txn_per_day}/day) |")
    print("|---|---:|---:|---:|")
    for s in scenarios:
        streamed, rebilled = cost_per_txn_usd(s)
        per_txn = (streamed + rebilled) * args.usd_inr
        monthly = per_txn * s.txn_per_day * 30
        print(f"| {s.name} | {per_txn:.2f} | {rebilled * args.usd_inr:.2f} | {monthly:,.0f} |")


if __name__ == "__main__":
    main()
