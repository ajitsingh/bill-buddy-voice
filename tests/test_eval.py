import json
from pathlib import Path

import numpy as np
import pytest

from eval.audio import mix_at_snr, rms, synthetic_shop_noise
from eval.corrections_eval import compare
from eval.noise_eval import numbers_in, score_gate, word_error_rate
from tests.test_noise_gate import voiced

CASES = json.loads((Path(__file__).parents[1] / "eval/cases/corrections.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_every_case_is_reachable_with_the_tools(case, assistant):
    """Guard against typos in the test set: an 'oracle' using the tools directly must pass."""
    expect = case["expect"]
    args = {"kind": expect["kind"]}
    if "customer" in expect:
        args["customer"] = expect["customer"]
    if "items" in expect:
        args["items"] = [{"item": name, "quantity": qty} for name, qty in expect["items"].items()]
    if "amount" in expect:
        args["amount"] = expect["amount"]

    assert assistant.call("start_entry", args)["ok"]
    assert compare(expect, assistant.snapshot()) == (True, "ok")


def test_compare_reports_differences(assistant):
    assistant.call("start_entry", {"kind": "sale", "items": [{"item": "chawal", "quantity": 2}]})

    ok, detail = compare({"kind": "credit", "customer": "Sharma", "items": {"Rice": 3}}, assistant.snapshot())

    assert not ok
    assert "kind" in detail and "customer" in detail and "items" in detail
    assert compare({"kind": "sale"}, None) == (False, "no draft was created")


def test_word_error_rate():
    assert word_error_rate("do kilo chawal", "do kilo chawal") == 0
    assert word_error_rate("do kilo chawal", "do kilo") == pytest.approx(1 / 3)
    assert word_error_rate("", "anything") == 0


def test_numbers_in_handles_digits_and_hindi_words():
    assert numbers_in("Sharma ji ko do kilo chawal, 250 rupaye") == {2, 250}
    assert numbers_in("teen sau") == {3, 100}


def test_mix_at_snr_hits_target():
    speech = voiced(1, -20)
    noise = synthetic_shop_noise(3)
    mixed = mix_at_snr(speech, noise, snr_db=10, offset=16_000)
    noise_part = mixed[:16_000]

    measured = 20 * np.log10(rms(speech) / rms(noise_part))
    assert measured == pytest.approx(10, abs=1.5)


def test_gate_scores_on_synthetic_shop_noise():
    speech = np.concatenate([voiced(0.8, -18), np.zeros(4000, np.float32), voiced(0.6, -18)])
    score, _, _ = score_gate(speech, synthetic_shop_noise(8, seed=3), snr=10)

    assert score.speech_kept > 0.95
    assert score.false_opens < 0.05
    assert score.audio_sent < 0.7
