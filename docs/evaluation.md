# Evaluation

Three scripts answer the three questions judges asked. All write Markdown
reports to `eval/results/` that can go straight into the submission.

## 0. Test clips

```bash
make samples           # Gemini TTS: one WAV per spoken turn in eval/cases/corrections.json
```

TTS voices are a quick start. Real voices are better: record the same sentences
on a phone (16-bit WAV), save them as `eval/samples/<case-id>-<turn>.wav`, and every
script picks them up.

Record **60 seconds of real counter noise** too (just leave the phone on the
counter during a busy hour) and save it as `eval/shop_noise.wav`.

## 1. Noise robustness (gate + Gemini transcription)

```bash
python -m eval.noise_eval --speech eval/samples/*.wav --noise eval/shop_noise.wav \
    --snr 20 10 5 0 --live --references eval/samples/references.json
```

* **Speech kept / false opens / audio streamed** need no API key.
* `--live` streams the gated audio to `gemini-3.8-live` in real time and reports
  word error rate and whether **every number** in the sentence was heard
  (numbers are what matter in a ledger).
* `--save-mixes out/` writes the noisy and gated clips so you can listen to them.

## 2. Mid-sentence Hinglish corrections, live

```bash
make eval-text                                         # typed Hinglish, isolates understanding
python -m eval.corrections_eval --mode audio           # spoken (clean)
python -m eval.corrections_eval --mode audio --snr 5 --noise eval/shop_noise.wav
```

15 cases in `eval/cases/corrections.json`, including:

| Case | Owner says | Must end with |
|---|---|---|
| quantity-self-correction | "Do kilo chawal… nahi nahi, teen kilo chawal" | Rice 3 kg |
| customer-self-correction | "Gupta ji ko… sorry, Sharma ji ko ek kilo cheeni udhaar" | credit to Sharma |
| swap-item | "Do kilo moong dal… nahi, moong nahi, toor dal" | Toor Dal 2 kg, no moong |
| credit-to-cash | "…ek litre tel… nahi, udhaar nahi, cash" | cash sale |
| payment-correction | "teen sau… nahi, dhai sau rupaye diye" | payment ₹250 |
| barge-in-during-readback | correction spoken *while the agent reads back* | onion 3 kg |

Each case runs in a fresh Live session against a fresh demo shop with the app's
real prompt, tools and VAD settings, and audio passes through the same noise
gate as the browser. The script compares the final **draft** (nothing is saved)
with the expected result. A unit test (`tests/test_eval.py`) proves every case
is reachable with the tools, so a failure means the agent misunderstood, not
that the test set is wrong.

**Why corrections are safe by design** (not just by prompt):

1. The model can only change a *draft* (`start_entry`, `update_entry`); totals
   are computed in code from the price list.
2. Every change bumps `draft_version`. `confirm_entry` must quote the version
   that was read back, so a "haan" that arrives just after a correction cannot
   save the old numbers (`test_stale_confirmation_is_refused`).
3. Tools are declared `BLOCKING`, so the model always sees the updated draft
   before speaking.
4. Credit over limit, stock shortfall, new customer and overpayment need an
   explicit owner "yes" (`warnings_approved`).

## 3. Gemini Enterprise partner agent

See [gemini-enterprise.md](gemini-enterprise.md). `make partner-demo` prints the
8 validation questions with answers computed in code.

## Results

Fill in after running with your API key:

| Check | Result | Report |
|---|---|---|
| Gate on real shop noise, 5 dB SNR | | `eval/results/noise.md` |
| Corrections, typed | __ / 15 | `eval/results/corrections-text.md` |
| Corrections, spoken, clean | __ / 14 | `eval/results/corrections-audio.md` |
| Corrections, spoken, 5 dB shop noise | __ / 14 | `eval/results/corrections-audio-snr5.md` |
| Partner agent questions | __ / 8 | `docs/partner-agent-validation.md` |
| Median / p90 reply latency (pilot day) | __ ms / __ ms | `/api/metrics` |
| AI cost per transaction, measured | ₹__ | `python -m eval.unit_economics --in-s … --out-s …` |
