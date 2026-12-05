# Challenge alignment: Voice-Driven Agentic Workflow Automation

This page answers the four things the problem statement asks every submission
to define, then maps each key capability and demo requirement to the code and
the evidence.

## 1. Target user and setting

**Who:** the owner of a neighbourhood kirana shop, and the helper who minds the
counter when the owner is away.

**Where:** at the counter, phone in hand or on the shelf, with customers
talking, traffic outside and utensils clattering. Speech is Hindi, English or
both in one sentence ("Sharma ji ko do kilo chawal, cash nahi, udhaar").

## 2. Operational friction

Credit (*udhaar*) to regular customers is the shop's riskiest money, and it's kept in a notebook:

* Entries are written in a hurry, mid-sale, and totals are added by hand.
* Stock isn't updated, so items run out unexpectedly.
* Helpers give credit beyond what the owner would allow, and nobody notices until later.
* Dues are forgotten or disputed. Mistakes are found at night, if at all.
* Ledger apps need typing into English forms, which nobody does at a busy counter.

## 3. Action execution path

```mermaid
sequenceDiagram
    participant P as Owner / staff
    participant G as Gemini 3.8 Live
    participant A as ShopAssistant (tools)
    participant L as Ledger + stock
    participant O as Owner (approval)
    P->>G: "Gupta ji ko do litre tel udhaar"
    G->>A: start_entry(credit, Gupta, tel × 2)
    A->>L: price list, stock, Gupta's due, limit, duplicates
    A-->>G: draft v1 · ₹350 · ⚠ over ₹2,000 limit
    G-->>P: "Do litre tel, ₹350. Limit se ₹150 zyada hoga. Phir bhi likhun?"
    P->>G: "Aur ek kilo cheeni bhi" (adds to the entry)
    G->>A: update_entry(+ cheeni 1) → draft v2 · ₹398 · ⚠ still over
    P->>G: "Haan, likh do"
    G->>A: confirm_entry(v2, warnings_approved)
    alt speaker is the owner
        A->>L: save entry, reduce stock, audit log
        G-->>P: "Ho gaya. Gupta ji ka baaki ₹2,198."
    else speaker is counter staff
        A->>O: approval request #7 (reasons attached)
        G-->>P: "Malik ko approval ke liye bhej diya"
        O->>L: Approve → entry saved
        G-->>P: "Malik ne approve kar diya"
    end
```

Every step appears in the app's **Conversation & agent actions** timeline,
with the time each tool took and the reply latency.

## 4. Commercial viability

### Cost per transaction (AI)

`python -m eval.unit_economics` (Gemini 3.8 Live paid tier: audio in
$0.005/min, out $0.018/min; ₹88/$ assumed):

| Scenario | ₹ / transaction | of which re-billed context | ₹ / shop / month (25 voice entries/day) |
|---|---:|---:|---:|
| As built, long sessions | 1.17 | 0.89 | 876 |
| As built, one customer per session | 0.46 | 0.18 | 342 |
| Tuned: one-line read-back, "ho gaya" on save | 0.31 | 0.13 | 235 |

The model taught us a design rule: **Gemini re-bills the whole conversation each
turn, so long sessions cost about 2.5× more.** The app therefore closes a voice session
after 45 s of silence (one short session per customer), keeps replies to one
sentence, and streams audio only while the noise gate is open (about half the
audio never leaves the phone). Per-transaction audio seconds are logged
(`/api/metrics`), so the pilot replaces these assumptions with measured values:
`python -m eval.unit_economics --in-s <measured> --out-s <measured>`.

Cloud Run (scales to zero), SQLite/Firestore and BigQuery add a few paise per
shop per day at pilot scale.

### Who pays and why it scales

* **Distributors and small-business lenders** sponsor the app for the shops they
  serve and get the Gemini Enterprise partner agent over consented, combined
  data: which areas grow, where repayments slow. That's the value a lender
  would otherwise pay field visits for. Cost per shop is a few hundred rupees a
  month, as above.
* **The shop** pays nothing, or a small fee for extra voices and languages.

### Value for the shop (formula, to be measured in the pilot)

`monthly value = time saved + dues recovered + stock-outs avoided − cost`

* Time: if voice saves about 1 minute per credit or payment entry (writing plus evening
  reconciliation), 25 entries a day is about 12 hours a month.
* Dues: every credit entry has a running balance and a read-back, so forgotten
  or disputed udhaar drops. Example: recovering 1% of ₹1,00,000 monthly credit
  is ₹1,000, already about 3× the AI cost above.

These are **planning assumptions**, not measured results. The app logs what's
needed to measure them.

### Measured in the app (`/api/metrics`, "Today's impact" card)

Transactions completed · share fully automated vs sent to owner · spoken
corrections handled · exceptions caught · unsafe actions refused · undo count ·
median and p90 reply latency · audio minutes · AI cost per transaction.

## Key capabilities → implementation → evidence

| Capability (from the brief) | Implementation | Evidence |
|---|---|---|
| Native real-time voice, sub-second, turn-taking, interruptions | Gemini 3.8 Live audio-to-audio over a WebSocket; `START_OF_ACTIVITY_INTERRUPTS`; browser flushes speech on barge-in | Latency badge (end of speech → first audio), median/p90 in metrics; `barge-in-during-readback` case |
| Vernacular and code-switched fluency | Prompt rules for Hinglish corrections; item aliases in Hinglish and Devanagari (*chawal, चावल, cheeni, tel*); grams → kg | 15-case live suite incl. English and Devanagari (`eval/corrections_eval.py`) |
| Tool and API calling | 8 tools, declared `BLOCKING` | `app/agent.py`, `tests/test_agent_and_web.py` |
| Multi-step orchestration | One utterance: resolve customer and items → price → stock, limit and duplicate checks → read-back → save entry, update stock and due → audit → (approval queue) | Timeline view; `test_full_voice_flow_saves_entry` |
| Intelligent decision-making | Agent picks sale / credit / payment / undo / lookup; asks only about uncertain parts | Prompt rules 1–14 in `app/agent.py` |
| Exception handling | Unknown item, short stock, over credit limit, new customer, overpayment, **duplicate within 10 min**, missing customer or amount, stale confirmation, low-confidence audio (ask again) | `tests/test_assistant.py`, `tests/test_workflow.py` |
| Human-in-the-loop | Owner approves warnings by voice; **counter staff's out-of-policy requests go to the owner's approval queue** (PIN-protected), and the decision is announced back at the counter | Approvals card; `test_staff_session_and_owner_decision_end_to_end` |
| Transaction safety | Read-back before every write; `confirm_entry` must quote the read-back's draft version; **undo** with read-back (entry voided, stock restored, kept for audit) | `test_stale_confirmation_is_refused`, `test_undo_reads_back_first_then_reverses` |
| Workflow visibility | Timeline of every tool call with timing, warnings, approvals; draft card with version; audit log table | UI; `audit_log` |
| Acoustic and field resilience | Browser DSP → adaptive median-floor noise gate → tuned Gemini VAD → hold-to-talk; loud-shop hint | [noise-pipeline.md](noise-pipeline.md), `eval/noise_eval.py` |

## Demo requirements checklist

| Required in the demo | How we show it |
|---|---|
| Live voice, natural turn-taking, at least one interruption or correction | Two corrections, one while the agent is reading back |
| More than one language or code-switched, ideally with noise | Hinglish + English + a Devanagari name, shop noise playing |
| Multi-step workflow with a real backend action (mock OK) | Ledger entry, stock reduced, due updated, all on screen |
| Exception or uncertain input, with a human involved | Staff over credit limit → owner approves on a second phone |
| Visible latency and the agent's actions | Latency badge and actions timeline |
| Measurable value and commercial viability | "Today's impact" card and the cost table above |
| Bonus: content for other audiences | Owner: spoken Hindi day summary · Partner: Gemini data agent over combined data (validated, see partner-agent-validation.md) |
