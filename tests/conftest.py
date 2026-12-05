from contextlib import asynccontextmanager
from datetime import datetime

import pytest
from google.genai import types

from app.assistant import ShopAssistant
from app.config import Settings
from app.ledger import Ledger
from app.seed import seed

NOW = datetime(2026, 12, 5, 18, 30)


@pytest.fixture
def ledger(tmp_path) -> Ledger:
    book = Ledger(tmp_path / "shop.db")
    seed(book, now=NOW)
    return book


@pytest.fixture
def assistant(ledger) -> ShopAssistant:
    return ShopAssistant(ledger, clock=lambda: NOW)


@pytest.fixture
def settings(tmp_path, monkeypatch) -> Settings:
    for name in (
        "GEMINI_API_KEY",
        "BBV_GEMINI_API_KEY",
        "BBV_ACCESS_CODE",
        "BBV_USE_VERTEX",
        "BBV_GCP_PROJECT",
        "BBV_DEMO_LOGIN",
    ):
        monkeypatch.delenv(name, raising=False)
    return Settings(_env_file=None, database_path=tmp_path / "web.db")


def tool_call(name: str, call_id: str = "c1", **args) -> types.LiveServerMessage:
    return types.LiveServerMessage(
        tool_call=types.LiveServerToolCall(function_calls=[types.FunctionCall(id=call_id, name=name, args=args)])
    )


def server_text(role: str, text: str) -> types.LiveServerMessage:
    field = "input_transcription" if role == "owner" else "output_transcription"
    return types.LiveServerMessage(server_content=types.LiveServerContent(**{field: types.Transcription(text=text)}))


class FakeLive:
    """Replays scripted Gemini messages; each inner list is one receive() turn."""

    def __init__(self, turns: list[list[types.LiveServerMessage]]) -> None:
        self.turns = list(turns)
        self.sent: list[dict] = []
        self.tool_responses: list = []

    async def send_realtime_input(self, **kwargs) -> None:
        self.sent.append(kwargs)

    async def send_tool_response(self, *, function_responses) -> None:
        self.tool_responses.append(function_responses)

    async def receive(self):
        if not self.turns:
            return
        for message in self.turns.pop(0):
            yield message


class FakeConnector:
    def __init__(self, turns: list[list[types.LiveServerMessage]]) -> None:
        self.live = FakeLive(turns)
        self.configs: list[types.LiveConnectConfig] = []

    def connect(self, config):
        self.configs.append(config)

        @asynccontextmanager
        async def _cm():
            yield self.live

        return _cm()
