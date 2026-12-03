"""Undo, duplicates, staff → owner approvals, latency and business metrics."""

import json
import sqlite3
import time
from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from google.genai import types
from pydantic import SecretStr

from app.agent import VoiceSession
from app.assistant import ShopAssistant, apply_approval
from app.ledger import Ledger
from app.web import create_app
from tests.conftest import NOW, FakeConnector, FakeLive, server_text, tool_call

RICE_2 = [{"item": "chawal", "quantity": 2}]


def save(bot, **args):
    bot.call("start_entry", args)
    return bot.call("confirm_entry", {"draft_version": bot.draft.version, "warnings_approved": True})


# ---------------------------------------------------------------- undo


def test_undo_reads_back_first_then_reverses(assistant, ledger):
    sharma = ledger.find_customer("Sharma")
    before_due, before_stock = ledger.balance(sharma.id), ledger.find_product("rice").stock
    saved = save(assistant, kind="credit", customer="Sharma", items=RICE_2)

    preview = assistant.call("undo_last_entry", {})
    assert preview["entry_id"] == saved["entry_id"]
    assert "Udhaar" in preview["read_back"] and "Rice" in preview["read_back"]
    assert ledger.balance(sharma.id) == before_due + 120  # nothing changed yet

    done = assistant.call("undo_last_entry", {"entry_id": saved["entry_id"], "confirmed": True})

    assert done["undone"] is True
    assert ledger.balance(sharma.id) == before_due
    assert ledger.find_product("rice").stock == before_stock
    assert ledger.entries_on(NOW.date()) == []
    assert not assistant.call("undo_last_entry", {"entry_id": saved["entry_id"], "confirmed": True})["ok"]


def test_undo_with_nothing_saved(assistant):
    assert not assistant.call("undo_last_entry", {})["ok"]


def test_opening_balances_cannot_be_undone(assistant):
    # Only opening balances exist after seeding.
    assert not assistant.call("undo_last_entry", {})["ok"]


# ---------------------------------------------------------------- duplicates


def test_repeated_credit_within_minutes_is_flagged(assistant):
    save(assistant, kind="credit", customer="Sharma", items=RICE_2)
    assistant.call("start_entry", {"kind": "credit", "customer": "Sharma", "items": RICE_2})

    assert any("duplicate" in w for w in assistant.snapshot()["warnings"])


def test_repeated_cash_sale_is_normal(assistant):
    save(assistant, kind="sale", items=RICE_2)
    assistant.call("start_entry", {"kind": "sale", "items": RICE_2})

    assert assistant.snapshot()["warnings"] == []


def test_duplicate_window_expires(ledger):
    clock = {"now": NOW}
    bot = ShopAssistant(ledger, clock=lambda: clock["now"])
    save(bot, kind="payment", customer="Fatima", amount=100)
    clock["now"] = NOW + timedelta(minutes=11)
    bot.call("start_entry", {"kind": "payment", "customer": "Fatima", "amount": 100})

    assert not any("duplicate" in w for w in bot.snapshot()["warnings"])


# ---------------------------------------------------------------- staff → owner


@pytest.fixture
def staff(ledger):
    return ShopAssistant(ledger, clock=lambda: NOW, role="staff")


def test_staff_routine_entry_saves_directly(staff):
    staff.call("start_entry", {"kind": "sale", "items": RICE_2})

    assert staff.call("confirm_entry", {"draft_version": 1})["saved"] is True


def test_staff_exception_goes_to_owner_not_ledger(staff, ledger):
    gupta = ledger.find_customer("Gupta")
    staff.call("start_entry", {"kind": "credit", "customer": "Gupta", "items": [{"item": "tel", "quantity": 2}]})

    result = staff.call("confirm_entry", {"draft_version": 1, "warnings_approved": True})

    assert result["saved"] is False
    assert result["pending_approval"] and result["sent_to"] == "owner"
    assert ledger.balance(gupta.id) == Decimal("1800.00")
    [pending] = ledger.approvals("pending")
    assert "Gupta" in pending.summary and "limit" in pending.reasons[0]
    assert staff.draft is None


def test_owner_approval_applies_and_rejection_does_not(staff, ledger):
    gupta = ledger.find_customer("Gupta")
    staff.call("start_entry", {"kind": "credit", "customer": "Gupta", "items": [{"item": "tel", "quantity": 2}]})
    staff.call("confirm_entry", {"draft_version": 1, "warnings_approved": True})
    staff.call("start_entry", {"kind": "credit", "customer": "Rekha", "items": RICE_2})
    staff.call("confirm_entry", {"draft_version": 1, "warnings_approved": True})
    rekha_request, gupta_request = ledger.approvals("pending")

    assert "saved as entry" in apply_approval(ledger, gupta_request, True, NOW)
    assert apply_approval(ledger, rekha_request, False, NOW) == "rejected"

    assert ledger.balance(gupta.id) == Decimal("2150.00")
    assert ledger.find_customer("Rekha") is None
    assert ledger.approvals("pending") == []
    assert {a.status for a in ledger.approvals(None)} == {"approved", "rejected"}


def test_approved_new_customer_is_created(staff, ledger):
    staff.call("start_entry", {"kind": "credit", "customer": "Rekha", "items": RICE_2})
    staff.call("confirm_entry", {"draft_version": 1, "warnings_approved": True})

    apply_approval(ledger, ledger.approvals()[0], True, NOW)

    assert ledger.balance(ledger.find_customer("Rekha").id) == Decimal("120.00")


def test_staff_undo_needs_owner(staff, ledger):
    staff.call("start_entry", {"kind": "sale", "items": RICE_2})
    saved = staff.call("confirm_entry", {"draft_version": 1})

    result = staff.call("undo_last_entry", {"entry_id": saved["entry_id"], "confirmed": True})

    assert result["pending_approval"]
    assert len(ledger.entries_on(NOW.date())) == 1
    apply_approval(ledger, ledger.approvals()[0], True, NOW)
    assert ledger.entries_on(NOW.date()) == []


def test_approval_that_no_longer_applies_is_closed(ledger, staff):
    staff.call("start_entry", {"kind": "sale", "items": RICE_2})
    saved = staff.call("confirm_entry", {"draft_version": 1})
    staff.call("undo_last_entry", {"entry_id": saved["entry_id"], "confirmed": True})
    ledger.void(saved["entry_id"], NOW, "undone elsewhere")

    result = apply_approval(ledger, ledger.approvals()[0], True, NOW)

    assert result.startswith("could not apply")
    assert ledger.approvals("pending") == []


def test_old_database_gets_undo_columns(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE entries (id INTEGER PRIMARY KEY, kind TEXT, customer_id INTEGER, total TEXT,"
        " entry_date TEXT, created_at TEXT, lines TEXT DEFAULT '[]', note TEXT)"
    )
    conn.commit()
    conn.close()

    Ledger(path)

    check = sqlite3.connect(path)
    columns = {row[1] for row in check.execute("PRAGMA table_info(entries)")}
    check.close()
    assert {"voided_at", "voided_reason"} <= columns


# ---------------------------------------------------------------- latency and metrics


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_audio_bytes_counted_and_no_server_side_latency_guess(assistant):
    audio = types.LiveServerMessage(
        server_content=types.LiveServerContent(
            model_turn=types.Content(parts=[types.Part(inline_data=types.Blob(data=b"\0\0", mime_type="audio/pcm"))])
        )
    )
    live = FakeLive(
        [[server_text("owner", "ek kilo chawal"), tool_call("start_entry", kind="sale", items=RICE_2), audio]]
    )
    events, metrics = [], []

    async def emit(event):
        events.append(event)

    session = VoiceSession(live, assistant, emit, on_metric=lambda *m: metrics.append(m))
    await session.run()

    assert session.audio_out_bytes == 2
    assert not [e for e in events if isinstance(e, dict) and e["type"] == "latency"]
    assert not [m for m in metrics if m[0] == "latency_ms"]


def test_client_reported_latency_is_bounded(assistant):
    metrics = []
    session = VoiceSession(FakeLive([]), assistant, emit=None, on_metric=lambda *m: metrics.append(m))

    assert session.report_latency(640.4) is True
    assert session.report_latency(1) is False  # not a real voice reply
    assert session.report_latency(120_000) is False

    assert metrics == [("latency_ms", 640, None)]


@pytest.mark.anyio
async def test_outcomes_are_recorded_as_metrics(assistant):
    live = FakeLive(
        [
            [tool_call("start_entry", "1", kind="credit", customer="Gupta", items=[{"item": "tel", "quantity": 2}])],
            [tool_call("update_entry", "2", set_quantities=[{"item": "tel", "quantity": 1}])],
            [tool_call("confirm_entry", "3", draft_version=1)],
            [tool_call("confirm_entry", "4", draft_version=2, warnings_approved=True)],
        ]
    )
    metrics = []

    async def emit(_):
        pass

    await VoiceSession(live, assistant, emit, on_metric=lambda *m: metrics.append(m)).run()
    kinds = [m[0] for m in metrics]

    assert kinds.count("correction") == 1
    assert "exception_flagged" in kinds
    assert "tool_refused" in kinds  # stale version refused
    assert "saved" in kinds


# ---------------------------------------------------------------- web


def _owner_settings(settings):
    settings.owner_pin = SecretStr("4321")
    return settings


def _drain(ws, until):
    while True:
        event = json.loads(ws.receive_text())
        if event["type"] == until:
            return event


def test_staff_session_and_owner_decision_end_to_end(settings):
    _owner_settings(settings)
    turns = [
        [tool_call("start_entry", "1", kind="credit", customer="Gupta", items=[{"item": "tel", "quantity": 2}])],
        [tool_call("confirm_entry", "2", draft_version=1, warnings_approved=True)],
    ]
    connector = FakeConnector(turns)
    client = TestClient(create_app(settings, connector=connector))

    with client.websocket_connect("/ws/voice") as ws:
        ws.send_text(json.dumps({"type": "hello"}))
        assert ws.receive_json()["role"] == "staff"
        while True:
            event = ws.receive_json()
            if event["type"] == "tool" and event["name"] == "confirm_entry":
                break
    assert event["result"]["pending_approval"] == 1

    pending = client.get("/api/approvals").json()["pending"]
    assert pending[0]["action"] == "record" and "limit" in pending[0]["reasons"][0]

    assert client.post("/api/approvals/1", json={"approve": True}).status_code == 403
    decided = client.post("/api/approvals/1", json={"approve": True}, headers={"X-Owner-Pin": "4321"})
    assert decided.json()["approved"] is True
    assert client.post("/api/approvals/1", json={"approve": True}, headers={"X-Owner-Pin": "4321"}).status_code == 404

    state = client.get("/api/state").json()
    assert state["entries"][0]["customer"] == "Gupta"


def test_owner_pin_makes_session_owner(settings):
    _owner_settings(settings)
    client = TestClient(create_app(settings, connector=FakeConnector([])))
    with client.websocket_connect("/ws/voice") as ws:
        ws.send_text(json.dumps({"type": "hello", "owner_pin": "4321"}))
        assert ws.receive_json()["role"] == "owner"


def test_decision_is_announced_to_live_staff_session(settings):
    _owner_settings(settings)

    class Waiting(FakeLive):
        async def receive(self):
            import asyncio

            await asyncio.Event().wait()
            yield  # pragma: no cover

    connector = FakeConnector([])
    connector.live = Waiting([])
    app = create_app(settings, connector=connector)
    client = TestClient(app)
    ledger_path = settings.database_path
    staff = ShopAssistant(Ledger(ledger_path), clock=lambda: NOW, role="staff")
    staff.call("start_entry", {"kind": "credit", "customer": "Rekha", "items": RICE_2})
    staff.call("confirm_entry", {"draft_version": 1, "warnings_approved": True})

    with client.websocket_connect("/ws/voice") as ws:
        ws.send_text(json.dumps({"type": "hello"}))
        assert ws.receive_json()["role"] == "staff"
        client.post("/api/approvals/1", json={"approve": False}, headers={"X-Owner-Pin": "4321"})
        event = _drain(ws, "approval")
        deadline = time.monotonic() + 2
        while not connector.live.sent and time.monotonic() < deadline:
            time.sleep(0.02)

    assert event == {"type": "approval", "id": 1, "approved": False, "result": "rejected"}
    assert "Update from the shop owner" in connector.live.sent[0]["text"]


def test_metrics_endpoint(settings):
    turns = [
        [tool_call("start_entry", "1", kind="sale", items=RICE_2)],
        [tool_call("update_entry", "2", set_quantities=[{"item": "chawal", "quantity": 3}])],
        [tool_call("confirm_entry", "3", draft_version=2)],
    ]
    client = TestClient(create_app(settings, connector=FakeConnector(turns)))
    with client.websocket_connect("/ws/voice") as ws:
        ws.send_text(json.dumps({"type": "hello"}))
        ws.send_bytes(b"\0\0" * 16_000)  # 1 s of audio
        while True:
            try:
                ws.receive_text()
            except Exception:
                break

    m = client.get("/api/metrics").json()

    assert m["transactions_completed"] == 1
    assert m["saved_by_voice"] == 1
    assert m["corrections_handled"] == 1
    assert m["automation_rate"] == 1.0
    assert m["voice_sessions"] == 1
    assert m["streamed_audio_cost_per_transaction_inr"] is not None


def test_idle_session_is_closed_to_save_cost(settings):
    settings.idle_close_seconds = 1

    class Waiting(FakeLive):
        async def receive(self):
            import asyncio

            await asyncio.Event().wait()
            yield  # pragma: no cover

    connector = FakeConnector([])
    connector.live = Waiting([])
    client = TestClient(create_app(settings, connector=connector))
    with client.websocket_connect("/ws/voice") as ws:
        ws.send_text(json.dumps({"type": "hello"}))
        ws.receive_json()
        ws.send_bytes(b"\0\0" * 320)  # digital silence doesn't count as activity
        notice = _drain(ws, "notice")

    assert notice["closed"] is True and "silence" in notice["message"]


def test_latency_from_browser_reaches_metrics(settings):
    turns = [[tool_call("today_summary", "1")]]
    client = TestClient(create_app(settings, connector=FakeConnector(turns)))
    with client.websocket_connect("/ws/voice") as ws:
        ws.send_text(json.dumps({"type": "hello"}))
        ws.receive_json()
        ws.send_text(json.dumps({"type": "latency", "ms": 812}))
        ws.send_text(json.dumps({"type": "latency", "ms": "fast"}))  # ignored
        while True:
            try:
                ws.receive_text()
            except Exception:
                break

    assert client.get("/api/metrics").json()["latency_ms_median"] == 812
