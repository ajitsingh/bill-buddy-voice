"""Voice session loop and the web socket bridge, with a scripted fake Gemini."""

import json

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient
from google.genai import types
from pydantic import SecretStr

from app.agent import TOOL_SCHEMAS, VoiceSession, build_live_config
from app.web import create_app
from tests.conftest import FakeConnector, FakeLive, server_text, tool_call


def test_live_config_defaults(settings):
    config = build_live_config(settings)
    vad = config.realtime_input_config.automatic_activity_detection

    assert vad.disabled is False
    assert vad.start_of_speech_sensitivity == types.StartSensitivity.START_SENSITIVITY_LOW
    assert vad.silence_duration_ms == 800
    assert config.realtime_input_config.activity_handling == types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS
    assert all(d.behavior == types.Behavior.BLOCKING for d in config.tools[0].function_declarations)
    assert config.input_audio_transcription is not None


def test_push_to_talk_disables_server_vad(settings):
    assert build_live_config(settings, push_to_talk=True).realtime_input_config.automatic_activity_detection.disabled


def test_every_declared_tool_exists(assistant):
    for schema in TOOL_SCHEMAS:
        assert hasattr(assistant, f"tool_{schema['name']}"), schema["name"]


@pytest.mark.anyio
async def test_voice_session_runs_tools_and_answers(assistant):
    live = FakeLive(
        [
            [
                server_text("owner", "do kilo chawal, nahi nahi teen kilo"),
                tool_call("start_entry", "a", kind="sale", items=[{"item": "chawal", "quantity": 3}]),
            ],
            [server_text("agent", "Teen kilo chawal, 180 rupaye. Sahi hai?")],
        ]
    )
    events = []

    async def emit(event):
        events.append(event)

    await VoiceSession(live, assistant, emit).run()

    [responses] = live.tool_responses
    assert responses[0].id == "a"
    assert responses[0].response["draft_version"] == 1
    drafts = [e for e in events if isinstance(e, dict) and e["type"] == "draft"]
    assert drafts[-1]["draft"]["total"] == "180"
    roles = [e["role"] for e in events if isinstance(e, dict) and e["type"] == "transcript"]
    assert roles == ["owner", "agent"]


@pytest.mark.anyio
async def test_voice_session_forwards_audio_and_interruptions(assistant):
    audio = types.LiveServerMessage(
        server_content=types.LiveServerContent(
            model_turn=types.Content(
                parts=[types.Part(inline_data=types.Blob(data=b"\x01\x00" * 10, mime_type="audio/pcm"))]
            )
        )
    )
    interrupted = types.LiveServerMessage(server_content=types.LiveServerContent(interrupted=True, turn_complete=True))
    events = []

    async def emit(event):
        events.append(event)

    await VoiceSession(FakeLive([[audio, interrupted]]), assistant, emit).run()

    assert events[0] == b"\x01\x00" * 10
    assert {"type": "interrupted"} in events
    assert {"type": "turn_complete"} in events


@pytest.mark.anyio
async def test_input_methods_reach_gemini(assistant):
    live = FakeLive([])

    async def emit(_):
        pass

    session = VoiceSession(live, assistant, emit)
    await session.send_audio(b"\x00\x00" * 320)
    await session.send_text("Sharma ji ka hisaab")
    await session.activity_start()
    await session.activity_end()
    await session.audio_stream_end()

    assert live.sent[0]["audio"].mime_type == "audio/pcm;rate=16000"
    assert live.sent[1] == {"text": "Sharma ji ka hisaab"}
    assert "activity_start" in live.sent[2] and "activity_end" in live.sent[3]
    assert live.sent[4] == {"audio_stream_end": True}


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ---------------------------------------------------------------- web


def ws_events(ws, until="__close__"):
    events = []
    while True:
        try:
            message = ws.receive()
        except Exception:
            break
        if message["type"] == "websocket.close":
            break
        if message.get("text"):
            event = json.loads(message["text"])
            events.append(event)
            if event["type"] == until:
                break
    return events


def test_health_and_static(settings):
    client = TestClient(create_app(settings))

    assert client.get("/health").json() == {"status": "ok", "gemini": False, "access_code": False}
    page = client.get("/")
    assert page.status_code == 200
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert "microphone=(self)" in page.headers["permissions-policy"]
    assert client.get("/capture-worklet.js").status_code == 200


def test_demo_login_is_off_by_default(settings):
    settings.access_code = SecretStr("shop-123")
    client = TestClient(create_app(settings))

    assert client.get("/api/demo-login").status_code == 404


def test_demo_login_fills_in_code_and_pin_in_review_mode(settings):
    settings.access_code = SecretStr("shop-123")
    settings.owner_pin = SecretStr("4321")
    settings.demo_login = True
    client = TestClient(create_app(settings))

    assert client.get("/api/demo-login").json() == {"code": "shop-123", "owner_pin": "4321"}


def test_state_endpoint_lists_seeded_shop(settings):
    body = TestClient(create_app(settings)).get("/api/state").json()

    assert {c["name"] for c in body["customers"]} >= {"Sharma", "Gupta"}
    assert body["entries"] == []


def test_access_code_protects_api_and_voice(settings):
    settings.access_code = SecretStr("kirana123")
    client = TestClient(create_app(settings, connector=FakeConnector([])))

    assert client.get("/api/state").status_code == 401
    assert client.get("/api/state", headers={"X-Access-Code": "kirana123"}).status_code == 200
    with client.websocket_connect("/ws/voice") as ws:
        ws.send_text(json.dumps({"type": "hello", "code": "wrong"}))
        events = ws_events(ws)
    assert "access code" in events[0]["message"]


def test_voice_without_api_key_explains(settings):
    client = TestClient(create_app(settings))
    with client.websocket_connect("/ws/voice") as ws:
        ws.send_text(json.dumps({"type": "hello", "mode": "auto"}))
        events = ws_events(ws)

    assert "GEMINI_API_KEY" in events[0]["message"] and "BBV_USE_VERTEX" in events[0]["message"]


def test_cross_origin_socket_is_refused(settings):
    client = TestClient(create_app(settings, connector=FakeConnector([])))
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/ws/voice", headers={"origin": "https://evil.example"}) as ws,
    ):
        ws.receive_text()


def test_full_voice_flow_saves_entry(settings):
    turns = [
        [tool_call("start_entry", "1", kind="credit", customer="Sharma ji", items=[{"item": "chawal", "quantity": 2}])],
        [tool_call("confirm_entry", "2", draft_version=1)],
    ]
    connector = FakeConnector(turns)
    client = TestClient(create_app(settings, connector=connector))

    with client.websocket_connect("/ws/voice") as ws:
        ws.send_text(json.dumps({"type": "hello", "mode": "ptt"}))
        events = ws_events(ws)

    assert events[0] == {"type": "ready", "mode": "ptt", "role": "owner"}
    tool_results = [e["result"] for e in events if e["type"] == "tool"]
    assert tool_results[-1]["saved"] is True
    assert connector.configs[0].realtime_input_config.automatic_activity_detection.disabled is True
    state = client.get("/api/state").json()
    assert state["entries"][0]["customer"] == "Sharma"
    assert state["entries"][0]["total"] == "120"


class _OpenForeverLive(FakeLive):
    async def receive(self):
        import asyncio

        await asyncio.Event().wait()
        yield  # pragma: no cover


def test_session_limit(settings):
    settings.max_sessions = 1
    connector = FakeConnector([])
    connector.live = _OpenForeverLive([])
    client = TestClient(create_app(settings, connector=connector))

    with client.websocket_connect("/ws/voice") as first:
        first.send_text(json.dumps({"type": "hello"}))
        assert first.receive_json()["type"] == "ready"
        with client.websocket_connect("/ws/voice") as second:
            second.send_text(json.dumps({"type": "hello"}))
            events = ws_events(second)
    assert "Too many" in events[0]["message"]


def test_client_audio_and_controls_reach_gemini(settings):
    connector = FakeConnector([])
    connector.live = _OpenForeverLive([])
    client = TestClient(create_app(settings, connector=connector))

    with client.websocket_connect("/ws/voice") as ws:
        ws.send_text(json.dumps({"type": "hello", "mode": "ptt"}))
        assert ws.receive_json()["type"] == "ready"
        ws.send_bytes(b"\x00\x01" * 320)
        ws.send_bytes(b"\x00")  # odd length: not PCM16, dropped
        ws.send_text(json.dumps({"type": "ptt_start"}))
        ws.send_text(json.dumps({"type": "ptt_end"}))
        ws.send_text(json.dumps({"type": "mic_pause"}))
        ws.send_text(json.dumps({"type": "text", "text": "Gupta ji ka hisaab"}))
        ws.send_text("not json")
        ws.send_text(json.dumps({"type": "text", "text": "ping"}))
        import time

        deadline = time.monotonic() + 2
        while len(connector.live.sent) < 6 and time.monotonic() < deadline:
            time.sleep(0.02)

    sent = connector.live.sent
    assert sent[0]["audio"].data == b"\x00\x01" * 320
    assert [next(iter(s)) for s in sent[1:]] == ["activity_start", "activity_end", "audio_stream_end", "text", "text"]
    assert sent[4] == {"text": "Gupta ji ka hisaab"}


def test_client_uses_vertex_or_api_key(settings, monkeypatch):
    from app import agent

    calls = []
    monkeypatch.setattr("google.genai.Client", lambda **kwargs: calls.append(kwargs) or object())

    settings.use_vertex = True
    settings.gcp_project = "my-project"
    agent.make_client(settings)
    settings.use_vertex = False
    settings.gemini_api_key = SecretStr("k")
    agent.make_client(settings)

    assert calls[0] == {"vertexai": True, "project": "my-project", "location": "us-central1"}
    assert calls[1] == {"api_key": "k"}


def test_vertex_needs_a_project(settings):
    settings.use_vertex = True
    assert settings.gemini_enabled is False
    settings.gcp_project = "p"
    assert settings.gemini_enabled is True


def test_no_route_ends_in_z(settings):
    """Cloud Run reserves some paths ending in "z" (e.g. /healthz) and answers them with its own 404."""
    app = create_app(settings)
    paths = [getattr(route, "path", "") for route in app.routes]

    assert not [p for p in paths if p.rstrip("/").endswith("z")]


def test_litres_shown_as_capital_l(settings):
    client = TestClient(
        create_app(
            settings,
            connector=FakeConnector(
                [
                    [tool_call("start_entry", "1", kind="sale", items=[{"item": "tel", "quantity": 1}])],
                    [tool_call("confirm_entry", "2", draft_version=1)],
                ]
            ),
        )
    )
    with client.websocket_connect("/ws/voice") as ws:
        ws.send_text(json.dumps({"type": "hello"}))
        while True:
            try:
                ws.receive_text()
            except Exception:
                break

    assert client.get("/api/state").json()["entries"][0]["items"] == ["1 L Mustard Oil"]


def test_prompt_guards_seen_in_live_testing():
    """Regressions from a live session: guessed credit, ambiguous 'clear', claimed action without a tool."""
    from app.agent import SYSTEM_PROMPT

    # Shop feedback: a named customer means their khata; don't ask "cash ya udhaar".
    assert "kind=credit" in SYSTEM_PROMPT and 'Do not ask "Cash ya udhaar?"' in SYSTEM_PROMPT
    assert "Do not promise to change or remember it" in SYSTEM_PROMPT
    assert "customer_statement" in SYSTEM_PROMPT and "500 aa gaya" in SYSTEM_PROMPT
    # Shop feedback: no name means ask, and a wrong saved entry is fixed with undo.
    assert "never add or change a surname" in SYSTEM_PROMPT
    assert "Kiske naam pe likhun?" in SYSTEM_PROMPT and "Never say a saved entry cannot be changed" in SYSTEM_PROMPT
    assert "Save karun?" in SYSTEM_PROMPT and '"clear"' in SYSTEM_PROMPT
    assert "unless a tool" in SYSTEM_PROMPT
    assert "draft_reminders" in SYSTEM_PROMPT and "cannot send messages" in SYSTEM_PROMPT
    assert "phir se boliye" in SYSTEM_PROMPT and "Japanese" in SYSTEM_PROMPT
    assert "money going OUT" in SYSTEM_PROMPT and "call cancel_entry" in SYSTEM_PROMPT


def test_every_assistant_tool_is_declared_to_gemini():
    """A tool the model can't see can't be used: undo was missing from the declarations."""
    from app.agent import TOOL_SCHEMAS
    from app.assistant import ShopAssistant

    handlers = {name.removeprefix("tool_") for name in dir(ShopAssistant) if name.startswith("tool_")}
    assert {schema["name"] for schema in TOOL_SCHEMAS} == handlers
