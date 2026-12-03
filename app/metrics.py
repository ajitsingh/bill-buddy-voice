"""Business metrics for the day: what the challenge calls measurable value.

Everything is computed from the ledger and the ``events`` table that the voice
sessions write (see ``VoiceSession._record_outcome``).
"""

from collections import Counter
from datetime import date
from statistics import median

from app.config import Settings
from app.ledger import Ledger


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * pct / 100))]


def day_metrics(ledger: Ledger, day: date, settings: Settings) -> dict:
    events = ledger.events_on(day)
    counts = Counter(kind for kind, _, _ in events)
    latencies = [value for kind, value, _ in events if kind == "latency_ms" and value is not None]
    audio_in_s = sum(value or 0 for kind, value, _ in events if kind == "audio_in_s")
    audio_out_s = sum(value or 0 for kind, value, _ in events if kind == "audio_out_s")

    transactions = len(ledger.entries_on(day))
    by_voice = counts["saved"]
    escalated = counts["approval_requested"]
    handled = by_voice + escalated

    # Streamed-audio cost only: a floor. Gemini also re-bills the accumulated
    # session context each turn, so compare with the Billing console (docs/business-case.md).
    cost_usd = (
        audio_in_s / 60 * settings.price_audio_in_per_min_usd + audio_out_s / 60 * settings.price_audio_out_per_min_usd
    )
    cost_inr = cost_usd * settings.usd_to_inr

    return {
        "date": day.isoformat(),
        "transactions_completed": transactions,
        "saved_by_voice": by_voice,
        "sent_for_owner_approval": escalated,
        "automation_rate": round(by_voice / handled, 3) if handled else None,
        "corrections_handled": counts["correction"],
        "exceptions_flagged": counts["exception_flagged"],
        "unsafe_actions_refused": counts["tool_refused"],
        "undone": counts["undone"],
        "voice_sessions": counts["session"],
        "latency_ms_median": round(median(latencies)) if latencies else None,
        "latency_ms_p90": _percentile(latencies, 90),
        "audio_minutes_in": round(audio_in_s / 60, 2),
        "audio_minutes_out": round(audio_out_s / 60, 2),
        "streamed_audio_cost_inr": round(cost_inr, 2),
        "streamed_audio_cost_per_transaction_inr": round(cost_inr / by_voice, 2) if by_voice else None,
    }
