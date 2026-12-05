"""HTTP + WebSocket server.

Browser protocol on ``/ws/voice``:

* First message (text): ``{"type": "hello", "code": "<access code>", "mode": "auto" | "ptt"}``
* Then binary frames: 16 kHz mono PCM16 microphone audio (already noise-gated in the browser)
* Text control messages: ``{"type": "ptt_start"}``, ``{"type": "ptt_end"}``,
  ``{"type": "mic_pause"}``, ``{"type": "text", "text": "..."}``
* Server sends binary 24 kHz PCM16 speech and JSON events (see ``app.agent.VoiceSession``).
"""

import asyncio
import hmac
import json
import logging
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import Body, Depends, FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect, status
from fastapi.staticfiles import StaticFiles

from app.agent import Connector, GeminiConnector, VoiceSession, build_live_config
from app.assistant import ShopAssistant, apply_approval
from app.config import Settings, get_settings
from app.ledger import Ledger
from app.metrics import day_metrics
from app.money import format_inr
from app.seed import seed

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
MAX_AUDIO_FRAME = 64 * 1024
MAX_TEXT_MESSAGE = 2_000
HELLO_TIMEOUT_S = 10

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; connect-src 'self'; img-src 'self' data:; style-src 'self'; "
        "script-src 'self'; worker-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "microphone=(self), camera=(), geolocation=()",
}


def create_app(settings: Settings | None = None, connector: Connector | None = None) -> FastAPI:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = settings or get_settings()
    tz = ZoneInfo(settings.timezone)
    ledger = Ledger(settings.database_path)
    seed(ledger)
    if connector is None and settings.gemini_enabled:
        connector = GeminiConnector(settings)
    active = {"sessions": 0}
    # Live sessions, so an owner's decision can be announced at the counter.
    listeners: dict[int, tuple[str, VoiceSession, object]] = {}

    def now() -> datetime:
        return datetime.now(tz).replace(tzinfo=None)

    def code_ok(given: str | None) -> bool:
        expected = settings.access_code.get_secret_value()
        return not expected or hmac.compare_digest((given or "").encode(), expected.encode())

    def owner_ok(given: str | None) -> bool:
        expected = settings.owner_pin.get_secret_value()
        return not expected or hmac.compare_digest((given or "").encode(), expected.encode())

    def require_code(x_access_code: Annotated[str | None, Header()] = None) -> None:
        if not code_ok(x_access_code):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Wrong or missing access code.")

    def require_owner(x_owner_pin: Annotated[str | None, Header()] = None) -> None:
        if not owner_ok(x_owner_pin):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the owner can do this.")

    def metric(kind: str, value: float | None = None, detail: str | None = None) -> None:
        ledger.log_event(now(), kind, value, detail)

    app = FastAPI(title="Bill Buddy Voice", version="0.1.0", docs_url="/api/docs", redoc_url=None)

    @app.middleware("http")
    async def security_headers(request, call_next):
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        return response

    @app.get("/health", include_in_schema=False)
    def health() -> dict:
        return {
            "status": "ok",
            "gemini": connector is not None,
            "access_code": bool(settings.access_code.get_secret_value()),
        }

    @app.get("/api/demo-login", include_in_schema=False)
    def demo_login() -> dict:
        if not settings.demo_login:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
        return {
            "code": settings.access_code.get_secret_value(),
            "owner_pin": settings.owner_pin.get_secret_value(),
        }

    @app.get("/api/state", dependencies=[Depends(require_code)])
    def state() -> dict:
        today = now().date()
        entries = ledger.entries_on(today)
        return {
            "date": today.isoformat(),
            "entries": [
                {
                    "id": e.id,
                    "kind": e.kind,
                    "customer": e.customer,
                    "total": format_inr(e.total),
                    "time": e.created_at.strftime("%H:%M"),
                    "items": [f"{_plain(line.quantity)} {_unit(line.unit)} {line.name}" for line in e.lines],
                }
                for e in reversed(entries)
            ],
            "customers": [
                {"name": c.name, "due": format_inr(ledger.balance(c.id)), "limit": format_inr(c.credit_limit)}
                for c in ledger.customers()
            ],
            "low_stock": [
                f"{p.name} ({_plain(p.stock)} {p.unit})" for p in ledger.products() if p.stock <= p.low_stock_at
            ],
        }

    @app.get("/api/metrics", dependencies=[Depends(require_code)])
    def metrics() -> dict:
        return day_metrics(ledger, now().date(), settings)

    @app.get("/api/approvals", dependencies=[Depends(require_code)])
    def approvals() -> dict:
        def shape(a):
            return {
                "id": a.id,
                "action": a.action,
                "summary": a.summary,
                "reasons": a.reasons,
                "status": a.status,
                "time": a.created_at.strftime("%H:%M"),
            }

        return {
            "pending": [shape(a) for a in ledger.approvals("pending")],
            "recent": [shape(a) for a in ledger.approvals(None) if a.status != "pending"][:10],
        }

    @app.post("/api/approvals/{approval_id}", dependencies=[Depends(require_code), Depends(require_owner)])
    async def decide(approval_id: int, approve: Annotated[bool, Body(embed=True)]) -> dict:
        match = next((a for a in ledger.approvals("pending") if a.id == approval_id), None)
        if match is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No pending request with that number.")
        result = apply_approval(ledger, match, approve, now())
        metric("approval_decided", 1.0 if approve else 0.0, result)
        event = {"type": "approval", "id": approval_id, "approved": approve, "result": result}
        for role, session, emit in list(listeners.values()):
            with suppress(Exception):
                await emit(event)
                if role == "staff":
                    verdict = "approved" if approve else "rejected"
                    await session.send_text(
                        f"(Update from the shop owner: request #{approval_id} was {verdict}: {result}.)",
                        from_person=False,
                    )
        return {"id": approval_id, "approved": approve, "result": result}

    @app.websocket("/ws/voice")
    async def voice(ws: WebSocket) -> None:
        origin = ws.headers.get("origin")
        host = ws.headers.get("host")
        if origin and host and origin.split("://", 1)[-1] != host:
            await ws.close(code=1008, reason="Cross-origin connection refused")
            return
        await ws.accept()

        try:
            hello = json.loads(await asyncio.wait_for(ws.receive_text(), HELLO_TIMEOUT_S))
        except (TimeoutError, ValueError, WebSocketDisconnect):
            await _close(ws, 1008, "Expected a hello message")
            return
        if not code_ok(hello.get("code")):
            await _close(ws, 4401, "Wrong access code")
            return
        if connector is None:
            await _close(
                ws,
                4503,
                "Voice is not configured on this server (set GEMINI_API_KEY, or BBV_USE_VERTEX with BBV_GCP_PROJECT)",
            )
            return
        if active["sessions"] >= settings.max_sessions:
            await _close(ws, 4429, "Too many voice sessions right now. Try again in a minute.")
            return

        push_to_talk = hello.get("mode") == "ptt"
        role = "owner" if owner_ok(hello.get("owner_pin")) else "staff"
        assistant = ShopAssistant(
            ledger, clock=now, role=role, shop_name=settings.shop_name, shop_upi_id=settings.shop_upi_id
        )
        send_lock = asyncio.Lock()

        async def emit(event: dict | bytes) -> None:
            async with send_lock:
                if isinstance(event, bytes):
                    await ws.send_bytes(event)
                else:
                    await ws.send_text(json.dumps(event, ensure_ascii=False, default=str))

        active["sessions"] += 1
        try:
            async with connector.connect(build_live_config(settings, push_to_talk)) as live:
                session = VoiceSession(live, assistant, emit, on_metric=metric)
                listeners[id(session)] = (role, session, emit)
                metric("session", None, role)
                started = asyncio.get_running_loop().time()
                await emit({"type": "ready", "mode": "ptt" if push_to_talk else "auto", "role": role})
                pump = asyncio.create_task(session.run())
                reader = asyncio.create_task(_read_client(ws, session))
                loop = asyncio.get_running_loop()
                deadline = loop.time() + settings.max_session_seconds
                done: set = set()
                notice = None
                while not done:
                    done, _ = await asyncio.wait({pump, reader}, timeout=1, return_when=asyncio.FIRST_COMPLETED)
                    if done:
                        break
                    if loop.time() >= deadline:
                        notice = "Session time limit reached. Tap the mic to start again."
                        break
                    if time.perf_counter() - session.last_input_at > settings.idle_close_seconds:
                        notice = "Mic paused after silence to save cost. Tap to continue."
                        break
                for task in (pump, reader):
                    if not task.done():
                        task.cancel()
                        with suppress(asyncio.CancelledError, Exception):
                            await task
                if notice:
                    metric("session_closed", None, notice[:40])
                    await emit({"type": "notice", "message": notice, "closed": True})
                for task in done:
                    if task.exception() and not isinstance(task.exception(), WebSocketDisconnect):
                        log.warning("voice session ended with %r", task.exception())
                metric("audio_in_s", session.audio_in_bytes / (16_000 * 2), None)
                metric("audio_out_s", session.audio_out_bytes / (24_000 * 2), None)
                metric("session_s", asyncio.get_running_loop().time() - started, None)
        except Exception:
            log.exception("voice session failed")
            with suppress(Exception):
                await emit({"type": "error", "message": "Voice service error. Please try again."})
        finally:
            active["sessions"] -= 1
            for key in [k for k, (_, _, e) in listeners.items() if e is emit]:
                listeners.pop(key, None)
            with suppress(Exception):
                await ws.close()

    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
    return app


async def _read_client(ws: WebSocket, session: VoiceSession) -> None:
    while True:
        message = await ws.receive()
        if message["type"] == "websocket.disconnect":
            return
        if message.get("bytes") is not None:
            frame = message["bytes"]
            if 0 < len(frame) <= MAX_AUDIO_FRAME and len(frame) % 2 == 0:
                await session.send_audio(frame)
            continue
        text = message.get("text")
        if not text or len(text) > MAX_TEXT_MESSAGE:
            continue
        try:
            control = json.loads(text)
        except ValueError:
            continue
        kind = control.get("type")
        if kind == "ptt_start":
            await session.activity_start()
        elif kind == "ptt_end":
            await session.activity_end()
        elif kind == "mic_pause":
            await session.audio_stream_end()
        elif kind == "text" and isinstance(control.get("text"), str):
            await session.send_text(control["text"][:500])
        elif kind == "latency" and isinstance(control.get("ms"), int | float):
            session.report_latency(float(control["ms"]))


async def _close(ws: WebSocket, code: int, reason: str) -> None:
    with suppress(Exception):
        await ws.send_text(json.dumps({"type": "error", "message": reason}))
        await ws.close(code=code, reason=reason)


def _unit(unit: str) -> str:
    return "L" if unit == "l" else unit


def _plain(value) -> str:
    return format(value.normalize(), "f")
