# Bill Buddy Voice · बिल बडी

**A voice agent that keeps a kirana shop's accounts. The owner speaks in Hindi, English or Hinglish; the agent records the sale, credit (*udhaar*) or payment, reads it back, and saves it only after a "haan".**

Built for *Build with Google Gemini: Enterprise Voice AI Buildathon* · Problem statement: Voice-driven agentic workflow automation.

[![CI](https://github.com/ajitsingh/bill-buddy-voice/actions/workflows/ci.yml/badge.svg)](https://github.com/ajitsingh/bill-buddy-voice/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12%2B-blue)
![Model](https://img.shields.io/badge/Gemini-3.8%20Live-1a73e8)
![License](https://img.shields.io/badge/license-MIT-green)

---

> "Sharma ji ko do kilo chawal… nahi nahi, teen kilo… aur ek dal, udhaar mein likho."
>
> **Bill Buddy:** "Sharma ji, teen kilo chawal aur ek kilo toor dal, ₹360 udhaar. Total baaki ₹1,510. Sahi hai?"
>
> "Haan."  → **saved**, stock updated, due updated.

## Why

Small shops run on a notebook: sales, stock and above all credit to regular
customers. Entries are rushed, totals are added by hand, and dues are
forgotten. Ledger apps exist, but they expect typing into English forms, which
nobody does mid-sale.

## Challenge alignment

Every requirement in the problem statement is mapped to code and evidence in
**[docs/challenge-alignment.md](docs/challenge-alignment.md)**: target user and setting, operational friction,
action execution path, commercial viability with cost per transaction, and the demo checklist.

## What judges asked for, and where it is

| Feedback | Answer | Where |
|---|---|---|
| Noise / VAD pipeline for busy shops | Browser DSP → adaptive median-floor noise gate on device → tuned Gemini Live VAD, plus hold-to-talk. Measured per SNR. | [docs/noise-pipeline.md](docs/noise-pipeline.md), `app/static/capture-worklet.js`, `eval/noise_eval.py` |
| Prove mid-sentence Hinglish corrections live | Draft → correct → confirm workflow with versioned read-backs and barge-in. 15-case live test suite, typed, spoken and spoken in noise. | [docs/evaluation.md](docs/evaluation.md), `app/assistant.py`, `eval/corrections_eval.py` |
| Validate the distributor/lender Gemini Enterprise agent | Consented, pseudonymised BigQuery views with a 5-shop privacy floor, Gemini-powered BigQuery data agent (Conversational Analytics) over the views only, checked on 8 questions against answers computed in code: 8 of 8 match. Publishing it to a Gemini Enterprise app is the next step. | [docs/partner-agent-validation.md](docs/partner-agent-validation.md), [docs/gemini-enterprise.md](docs/gemini-enterprise.md), `partner/` |

## How it works

```mermaid
flowchart LR
    O((Owner)) -- speech --> B["Phone browser<br/>DSP + noise gate"]
    B -- 16 kHz PCM over WebSocket --> W["Cloud Run<br/>FastAPI"]
    W <--> L["Gemini 3.8 Live<br/>speech in/out, VAD, tool calls"]
    L -- tool calls --> T["ShopAssistant<br/>drafts, maths, policy"]
    T -- confirmed only --> D[(Ledger<br/>SQLite)]
    W -- 24 kHz speech, transcript, draft --> B
    D -. consented daily totals .-> BQ[(BigQuery views)] --> GE[BigQuery data agent<br/>Gemini, partner teams]
```

**The model listens; the code counts.** Gemini understands the speech and
decides which tool to call. Every rupee is computed in Python with `Decimal`
from the shop's price list, and nothing is written until the owner confirms the
exact draft version that was read back.

| Tool | What it does | Writes? |
|---|---|---|
| `start_entry` | New draft: sale, credit or payment | no |
| `update_entry` | Apply a correction: quantity, item, customer, kind, amount | no |
| `confirm_entry` | Save, only with the latest `draft_version` and warnings approved. Counter staff's exceptions go to the owner's approval queue instead | **yes** |
| `undo_last_entry` | Read back, then on confirmation void the entry (kept for audit) and restore stock | **yes** |
| `cancel_entry` | Discard the draft | no |
| `customer_balance`, `stock_level`, `today_summary` | Answers | no |

Exceptions it catches: unknown item, short stock, credit over limit, new
customer, overpayment, the same credit or payment twice within 10 minutes,
missing details, and a confirmation for a draft that has since changed.

**Two people, two roles.** With `BBV_OWNER_PIN` set, whoever opens the app
without the PIN is *counter staff*. Routine entries save directly; anything out
of policy (over limit, new customer, undo) goes to the owner's **approval
queue**. The owner approves from their own phone, and the decision is spoken
back at the counter.

**Visible and measurable.** Every reply shows its latency (end of speech to
first audio). Every tool call appears in the action timeline with its timing.
`/api/metrics` and the *Today's impact* card count transactions, automation
rate, corrections, exceptions, approvals, undos and AI cost per transaction.

Item names resolve through Hindi, Hinglish and Devanagari aliases
(*chawal / चावल → Rice*, *cheeni → Sugar*); "500 gram" becomes 0.5 kg.

## Quick start

Requires Python 3.12+, Chrome or Edge, and either a Google Cloud project with
Vertex AI enabled (recommended; uses Cloud credits) or a Gemini API key from
[Google AI Studio](https://aistudio.google.com/apikey).

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env
# Vertex AI: set BBV_USE_VERTEX=true and BBV_GCP_PROJECT, then:
gcloud auth application-default login
make run                                               # http://localhost:8000
```

A demo shop (15 products, 6 customers with existing dues) is created on first
start. Tap the mic and try:

* *"Sharma ji ko do kilo chawal aur ek kilo dal udhaar mein likho"*
* *"Paanch kilo atta… nahi, chaar kilo"* while it reads back
* *"Gupta ji ne paanch sau rupaye jama kiye"*
* *"Aaj ka hisaab batao"*

Microphones need HTTPS or `localhost`. To try on a phone, deploy to Cloud Run (below).

**Review mode.** Set `BBV_DEMO_LOGIN=true` for a judging window: the login
screen fills in the access code and owner PIN, and the reviewer picks
*Shopkeeper / counter* or *Owner*. This makes the code public, so turn it off
afterwards (`BBV_DEMO_LOGIN=false`) and rotate the code and PIN.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `BBV_USE_VERTEX`, `BBV_GCP_PROJECT`, `BBV_GCP_LOCATION` | `false`, —, `us-central1` | Use Vertex AI with the service account (recommended) |
| `GEMINI_API_KEY` | — | Alternative: Gemini Developer API key |
| `BBV_ACCESS_CODE` | empty | Shared code for the public demo, so strangers can't spend your credits |
| `BBV_OWNER_PIN` | empty | Enables staff vs owner roles and the approval queue |
| `BBV_IDLE_CLOSE_SECONDS` | `45` | Close a voice session after silence (cost, see business case) |
| `BBV_LIVE_MODEL` | `gemini-3.8-live` | Live model |
| `BBV_VAD_START_SENSITIVITY` / `END` | `low` / `low` | Gemini VAD tuning |
| `BBV_VAD_SILENCE_MS` | `800` | Pause before a turn ends |
| `BBV_MAX_SESSIONS` | `3` | Parallel voice sessions |
| `BBV_MAX_SESSION_SECONDS` | `600` | Hard cap per session |

## Testing

```bash
make check        # ruff + 91 tests, offline, ~6 s, >90% coverage
make audit        # pip-audit
```

The suite uses a scripted fake of the Gemini Live session, so the whole path
(browser socket → agent → tools → ledger) is tested without network. Live
behaviour is measured separately by the scripts in `eval/`.

## Deploy to Cloud Run

```bash
PROJECT=your-project-id
gcloud services enable run.googleapis.com aiplatform.googleapis.com secretmanager.googleapis.com cloudbuild.googleapis.com

gcloud iam service-accounts create bill-buddy-voice
gcloud projects add-iam-policy-binding $PROJECT \
  --member serviceAccount:bill-buddy-voice@$PROJECT.iam.gserviceaccount.com --role roles/aiplatform.user

printf "%s" "a-code" | gcloud secrets create bbv-access-code --data-file=-
printf "%s" "4821"   | gcloud secrets create bbv-owner-pin --data-file=-
# (grant the service account roles/secretmanager.secretAccessor on both secrets)

gcloud run deploy bill-buddy-voice --source . --region asia-south1 \
  --service-account bill-buddy-voice@$PROJECT.iam.gserviceaccount.com \
  --allow-unauthenticated --max-instances 1 --timeout 900 \
  --set-env-vars BBV_USE_VERTEX=true,BBV_GCP_PROJECT=$PROJECT,BBV_GCP_LOCATION=us-central1 \
  --set-secrets BBV_ACCESS_CODE=bbv-access-code:latest,BBV_OWNER_PIN=bbv-owner-pin:latest
```

Confirm which Vertex AI region serves `gemini-3.8-live` for your project and set
`BBV_GCP_LOCATION` to it.

`--timeout 900` keeps WebSocket sessions alive longer than the 10-minute session
cap. One instance because the demo ledger is SQLite. Set a **budget alert** in
Billing so the $100 credit is never exceeded.

## Security & privacy

* No API key in production: Cloud Run calls Vertex AI with its service account. Access code and owner PIN come from Secret Manager; `.env` is git-ignored.
* Access code compared in constant time. The WebSocket refuses cross-origin connections and caps frame size.
* Parallel-session and session-length caps protect credits. On device, the noise gate stops streaming during silence.
* Strict CSP (no inline script), `Permissions-Policy: microphone=(self)`, no referrer, no framing.
* Model output is rendered with `textContent` only. All SQL is parameterised. Every write goes to an audit log.
* Partner data: opt-in, keyed-hash shop ids, no customer data, areas with fewer than 5 shops hidden.

## Project layout

```
app/
  agent.py         Gemini Live config, system prompt, tool declarations, session loop
  assistant.py     Draft → correct → confirm workflow, warnings, all money maths
  ledger.py        Customers, products, stock, entries, audit log (SQLite)
  web.py           FastAPI, WebSocket bridge, roles, approvals, session caps
  metrics.py       Business metrics for the day
  noise_gate.py    Python twin of the browser noise gate (for evaluation)
  static/          PWA: capture-worklet.js (gate), app.js, UI
eval/              Noise and correction evaluations against the real model
partner/           Consented export, synthetic dataset, BigQuery views, golden answers
docs/              Noise pipeline, evaluation, Gemini Enterprise setup, demo script
tests/             91 offline tests
```

## Roadmap

* Bill photo reading with Gemini 3.8 Live video: the owner points the camera at a handwritten bill and talks through it
* WhatsApp receipts after each sale (payment reminders are already drafted for the owner to send)
* Tamil, Marathi and Bengali voices; per-shop custom item names

## Author

Built by **Ajit Singh** ([shilpiajit.com](https://www.shilpiajit.com/) · [GitHub](https://github.com/ajitsingh)) for the Build with Gemini Enterprise Voice AI Buildathon 2026.
Questions and feedback are welcome through GitHub issues.

## License

[MIT](LICENSE)
