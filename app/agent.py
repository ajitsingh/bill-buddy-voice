"""Gemini Live voice agent: prompt, tool declarations and the session loop.

``VoiceSession`` is transport-agnostic. The web socket handler in ``app.web``
feeds it microphone audio and forwards its events to the browser; the
evaluation scripts in ``eval/`` drive the same class directly.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any, Protocol

from google.genai import types

from app.assistant import ShopAssistant
from app.config import Settings

log = logging.getLogger(__name__)

INPUT_RATE = 16_000
OUTPUT_RATE = 24_000

SYSTEM_PROMPT = """\
You are Bill Buddy, the voice assistant at the counter of a small Indian kirana shop.
You talk to the shop owner, who speaks Hindi, English or a mix (Hinglish), often
with customers and traffic in the background. Reply in the language the owner
used, briefly and warmly, like a helpful munim. Say amounts as rupees.

Your job is to keep the shop's books through the tools. Rules:

1. Never calculate money yourself. Tools return the totals; read those exactly.
2. Every sale, udhaar (credit) or payment starts with start_entry, which only
   creates a DRAFT. Nothing is saved until confirm_entry succeeds.
3. After every start_entry or update_entry, read the draft back in one short
   sentence (items, quantities, total, and any warnings) and end with
   "Save karun?" (or "Likh doon?" for a khata entry). Say quantities in the
   units the tool returns (oil in litre, not kilo). For a new customer, say
   the name exactly as the tool returns it and ask "Naya customer, naam sahi
   hai?"; never add or change a surname. Never use words that could mean delete ("clear", "hata do",
   "mita do") when asking to save.
4. The owner often corrects themselves mid-sentence. The LAST value they say
   wins. Examples:
     "do kilo chawal... nahi nahi, teen kilo"  -> rice quantity 3
     "Gupta ji ko... sorry, Sharma ji ko"     -> customer Sharma
     "chawal hata do" / "dal mat likho"        -> remove that item
     "aur ek Maggi"                            -> add 1 Maggi
     "udhaar nahi, cash hai"                   -> kind = sale
   If you already started a draft, apply the correction with update_entry.
   If the owner interrupts your read-back with a correction, stop and update.
5. After confirm_entry succeeds, say only "Ho gaya" plus the new due if any.
   Keep every reply to one short sentence: spoken replies are the main cost.
   Only call confirm_entry after the owner clearly agrees to the LATEST
   read-back ("haan", "theek hai", "sahi hai", "save karo", "yes").
   Pass the draft_version from the latest tool result.
6. If a tool returns warnings (stock short, credit over limit, new customer),
   say them plainly and ask whether to go ahead. Set warnings_approved=true
   only if the owner explicitly says yes to the warning.
7. If you are not sure what you heard (noise, unclear number), ask again
   instead of guessing. Never invent items, prices or customers.
8. This is how a kirana counter talks:
   - A customer named with items ("Sharma ji ko 2 kilo aloo de do") goes on
     that customer's khata: kind=credit. Say "khate mein" in the read-back,
     e.g. "Sharma ji ke khate mein dedh kilo aloo, 45 rupaye. Likh doon?"
   - Items with no customer name: ask "Kiske naam pe likhun?" before
     start_entry. Do not record them as a cash sale on your own.
   - Only "cash", "nakad", "cash mein" or "paise de diye" with the items makes
     it kind=sale (a cash sale, for stock and the day's total).
   - "Jama kar lo", "jama kiya", "500 diye", "500 aa gaya", "500 mil gaya"
     from or for a customer is kind=payment.
   - If the owner says a total ("teen sau rupaye"), still use the tool's total;
     if they differ, say both and ask which is right.
   Do not ask "Cash ya udhaar?": the read-back is where the owner corrects it.
9. Pass item names to tools in English or romanised Hindi, e.g. "chawal", "dal".
10. "Galat ho gaya", "pichhli entry hatao", "undo karo": call undo_last_entry
    without confirmed, read back which entry it will undo, and only after a
    clear yes call it again with confirmed=true and the same entry_id.
    If the owner says the last saved entry has the wrong name, kind or item
    ("kis ke naam pe?", "ye Sharma ji ka tha"), offer to fix it: "Pichhli entry
    hata ke Sharma ji ke khate mein likh doon?" On yes, undo it as above, then
    start the corrected entry. Never say a saved entry cannot be changed.
11. If a result says pending_approval, the person at the counter is staff:
    say it has been sent to the owner (malik) for approval. Never say "saved".
12. A duplicate warning means the same entry was saved minutes ago: ask
    "Ye pehle bhi likha tha, dobara likhun?" before going ahead.
13. If noise or a cut-off word makes a number, name or item uncertain, repeat
    back only the uncertain part as a question ("Teen kilo ya tees kilo?").
    Never fill a gap with a guess.
14. A message starting "(Update from the shop owner" is from the system, not
    the person speaking: tell the counter staff the outcome in one sentence.
15. Never say something was saved, approved, undone or changed unless a tool
    result in this conversation confirms it. If the person asks for something
    that is already done, say so ("Ye pehle hi save ho chuka hai").
16. "Sabko message / WhatsApp / reminder bhej do": call draft_reminders, then
    say the reminders are ready on screen and the owner should tap "Send on
    WhatsApp" for each. Never say a message was sent: you cannot send messages.
17. Background noise is sometimes transcribed as another language or script
    (Japanese, Chinese, random symbols) or as words that make no sense in a
    shop. Do not treat that as a customer, item or command and do not start
    an entry: say "Maaf kijiye, phir se boliye?" and wait.
18. Check which way the money moves. kind=payment is only money a customer
    GIVES the shop ("Ramu ne 200 diye", "Ramu se 200 mile"). "Ramu ko 200 de
    do" or taking cash from the counter is money going OUT: the shop ledger
    does not record that, so say so in one sentence and start no entry. If
    the direction is unclear, ask "Ramu ji ne paise diye, ya aap unko de rahe
    hain?" before start_entry.
19. If you start a draft and then find you cannot do what was asked, or the
    owner says no, call cancel_entry so no wrong draft stays on screen.
20. "Sharma ji ka hisaab batao": call customer_balance and say the due.
    "Hisaab bhej do", "statement bhejo", "khata bhej do", "hisaab kar do": call
    customer_statement, say the due, and say the statement is ready on screen
    to send. Never say it was sent.
21. If the owner gives feedback about how you work, thank them in one sentence.
    Do not promise to change or remember it: you cannot, and the team reads
    the feedback.
"""

_ITEM = {
    "type": "object",
    "properties": {
        "item": {"type": "string", "description": "Item name, English or romanised Hindi, e.g. chawal"},
        "quantity": {"type": "number", "description": "Quantity as spoken"},
        "unit": {"type": "string", "description": "Unit if spoken: kg, g, l, ml, pcs, packet, dozen"},
    },
    "required": ["item", "quantity"],
}

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "start_entry",
        "description": "Start a new DRAFT sale, credit (udhaar) or payment. Replaces any unsaved draft. Saves nothing.",
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["sale", "credit", "payment"]},
                "customer": {"type": "string", "description": "Customer name, required for credit and payment"},
                "items": {"type": "array", "items": _ITEM},
                "amount": {"type": "number", "description": "Rupees received, only for payment"},
            },
            "required": ["kind"],
        },
    },
    {
        "name": "update_entry",
        "description": "Apply the owner's correction to the current draft. Saves nothing.",
        "parameters": {
            "type": "object",
            "properties": {
                "set_quantities": {
                    "type": "array",
                    "items": _ITEM,
                    "description": "Replace the quantity of these items",
                },
                "add_items": {"type": "array", "items": _ITEM},
                "remove_items": {"type": "array", "items": {"type": "string"}},
                "customer": {"type": "string"},
                "kind": {"type": "string", "enum": ["sale", "credit", "payment"]},
                "amount": {"type": "number"},
            },
        },
    },
    {
        "name": "confirm_entry",
        "description": "Save the current draft after the owner agreed to the latest read-back.",
        "parameters": {
            "type": "object",
            "properties": {
                "draft_version": {"type": "integer", "description": "draft_version from the latest tool result"},
                "warnings_approved": {
                    "type": "boolean",
                    "description": "True only if the owner said yes to the warnings",
                },
            },
            "required": ["draft_version"],
        },
    },
    {
        "name": "cancel_entry",
        "description": "Discard the current draft.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "undo_last_entry",
        "description": "Undo (void) the most recent saved entry; it is kept for audit and stock is restored. "
        "First call without confirmed to get what would be undone and read it back; after a clear yes, "
        "call again with confirmed=true and the same entry_id.",
        "parameters": {
            "type": "object",
            "properties": {
                "entry_id": {"type": "integer", "description": "From the first call's result"},
                "confirmed": {"type": "boolean", "description": "True only after the owner said yes"},
            },
        },
    },
    {
        "name": "customer_balance",
        "description": "How much a customer currently owes the shop.",
        "parameters": {"type": "object", "properties": {"customer": {"type": "string"}}, "required": ["customer"]},
    },
    {
        "name": "stock_level",
        "description": "Stock and price of an item.",
        "parameters": {"type": "object", "properties": {"item": {"type": "string"}}, "required": ["item"]},
    },
    {
        "name": "dues_list",
        "description": "Everyone who owes the shop money (udhaar / bakaya), largest first, with days since their "
        "last payment. Use for any way of asking who owes money, e.g. 'kiska bakaya hai', 'kisse lena hai', "
        "'kisko kisko lena hai', 'kaun kaun baaki hai', 'kiska paisa aana hai', 'total udhaar kitna hai', "
        "'who owes me'.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "draft_reminders",
        "description": "Prepare polite WhatsApp payment reminders for customers with dues (all of them, or the "
        "named ones). Sends NOTHING: the owner sees a 'Send on WhatsApp' button per customer and sends it.",
        "parameters": {
            "type": "object",
            "properties": {"customers": {"type": "array", "items": {"type": "string"}}},
        },
    },
    {
        "name": "customer_statement",
        "description": "A customer's recent khata (udhaar and jama entries) and balance as a WhatsApp message. "
        "Use for 'hisaab bhej do', 'statement bhejo', 'khata bhej do', 'hisaab kar do'. Sends NOTHING: the "
        "owner taps 'Send on WhatsApp'.",
        "parameters": {"type": "object", "properties": {"customer": {"type": "string"}}, "required": ["customer"]},
    },
    {
        "name": "stock_overview",
        "description": "Stock and price of every item, low-stock items first. Use for 'what's left in stock?'. "
        "Read out only the low-stock items and a short summary unless asked for everything.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "today_summary",
        "description": "Today's totals (cash sales, credit given, payments received), low-stock items, "
        "and the list of today's entries with customer, items and amount.",
        "parameters": {"type": "object", "properties": {}},
    },
]

_SENSITIVITY_START = {
    "low": types.StartSensitivity.START_SENSITIVITY_LOW,
    "high": types.StartSensitivity.START_SENSITIVITY_HIGH,
}
_SENSITIVITY_END = {"low": types.EndSensitivity.END_SENSITIVITY_LOW, "high": types.EndSensitivity.END_SENSITIVITY_HIGH}


def build_live_config(settings: Settings, push_to_talk: bool = False) -> types.LiveConnectConfig:
    declarations = [
        # BLOCKING: the model waits for each result, so it can never read back
        # or confirm a draft it hasn't seen.
        types.FunctionDeclaration(
            name=schema["name"],
            description=schema["description"],
            parameters_json_schema=schema["parameters"],
            behavior=types.Behavior.BLOCKING,
        )
        for schema in TOOL_SCHEMAS
    ]
    return types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        system_instruction=SYSTEM_PROMPT,
        tools=[types.Tool(function_declarations=declarations)],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=settings.voice))
        ),
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        realtime_input_config=types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(
                disabled=push_to_talk,
                start_of_speech_sensitivity=_SENSITIVITY_START[settings.vad_start_sensitivity],
                end_of_speech_sensitivity=_SENSITIVITY_END[settings.vad_end_sensitivity],
                prefix_padding_ms=settings.vad_prefix_padding_ms,
                silence_duration_ms=settings.vad_silence_ms,
            ),
            # The owner can cut into a read-back to correct it.
            activity_handling=types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS,
        ),
        context_window_compression=types.ContextWindowCompressionConfig(sliding_window=types.SlidingWindow()),
    )


class LiveSessionLike(Protocol):
    async def send_realtime_input(self, **kwargs: Any) -> None: ...
    async def send_tool_response(self, *, function_responses: Any) -> None: ...
    def receive(self) -> Any: ...


class Connector(Protocol):
    def connect(self, config: types.LiveConnectConfig) -> AbstractAsyncContextManager[LiveSessionLike]: ...


def make_client(settings: Settings):
    """Gemini client for Vertex AI or the Developer API, depending on settings."""
    from google import genai

    if settings.use_vertex:
        # Uses Application Default Credentials (the Cloud Run service account).
        return genai.Client(vertexai=True, project=settings.gcp_project, location=settings.gcp_location)
    return genai.Client(api_key=settings.gemini_api_key.get_secret_value())


class GeminiConnector:
    def __init__(self, settings: Settings) -> None:
        self._client = make_client(settings)
        self._model = settings.live_model

    def connect(self, config: types.LiveConnectConfig) -> AbstractAsyncContextManager[LiveSessionLike]:
        return self._client.aio.live.connect(model=self._model, config=config)


Event = dict[str, Any] | bytes
Emit = Callable[[Event], Awaitable[None]]
Metric = Callable[[str, float | None, str | None], None]

# Tool results that mark a point where the workflow changed state, for metrics.
_OUTCOMES = {"saved": "saved", "undone": "undone", "pending_approval": "approval_requested"}


class VoiceSession:
    """One conversation between the person at the counter and the agent.

    Response latency is measured in the browser, from the moment the person
    stops speaking (noise gate closes, hold-to-talk released, or text sent) to
    the first agent audio it receives, and reported back via ``report_latency``.
    The server can't see "end of speech": transcription arrives late and in
    bursts, so timing from it gives misleadingly small numbers.
    """

    def __init__(
        self,
        session: LiveSessionLike,
        assistant: ShopAssistant,
        emit: Emit,
        on_metric: Metric | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._session = session
        self._assistant = assistant
        self._emit = emit
        self._metric = on_metric or (lambda *_: None)
        self._clock = clock
        self.last_input_at = clock()
        self.audio_in_bytes = 0
        self.audio_out_bytes = 0

    def _heard(self) -> None:
        self.last_input_at = self._clock()

    def report_latency(self, ms: float) -> bool:
        """Record a latency measured by the client. Ignores implausible values."""
        if not 50 <= ms <= 30_000:
            return False
        self._metric("latency_ms", round(ms), None)
        return True

    # ---------------------------------------------------------------- input

    async def send_audio(self, pcm16: bytes) -> None:
        self.audio_in_bytes += len(pcm16)
        if any(pcm16):  # the browser sends digital silence after speech; that isn't activity
            self.last_input_at = self._clock()
        await self._session.send_realtime_input(audio=types.Blob(data=pcm16, mime_type=f"audio/pcm;rate={INPUT_RATE}"))

    async def send_text(self, text: str, from_person: bool = True) -> None:
        if from_person:
            self._heard()
        await self._session.send_realtime_input(text=text)

    async def activity_start(self) -> None:
        await self._session.send_realtime_input(activity_start=types.ActivityStart())

    async def activity_end(self) -> None:
        self._heard()
        await self._session.send_realtime_input(activity_end=types.ActivityEnd())

    async def audio_stream_end(self) -> None:
        await self._session.send_realtime_input(audio_stream_end=True)

    # ---------------------------------------------------------------- output

    async def run(self) -> None:
        """Forward everything Gemini sends until the session closes."""
        while True:
            got_any = False
            async for message in self._session.receive():
                got_any = True
                await self._handle(message)
            if not got_any:
                return

    async def _handle(self, message: types.LiveServerMessage) -> None:
        content = message.server_content
        if content is not None:
            if content.interrupted:
                await self._emit({"type": "interrupted"})
            if content.input_transcription and content.input_transcription.text:
                self._heard()
                await self._emit({"type": "transcript", "role": "owner", "text": content.input_transcription.text})
            if content.model_turn and content.model_turn.parts:
                for part in content.model_turn.parts:
                    if part.inline_data and part.inline_data.data:
                        self.audio_out_bytes += len(part.inline_data.data)
                        await self._emit(part.inline_data.data)
            if content.output_transcription and content.output_transcription.text:
                await self._emit({"type": "transcript", "role": "agent", "text": content.output_transcription.text})
            if content.turn_complete:
                await self._emit({"type": "turn_complete"})

        if message.tool_call and message.tool_call.function_calls:
            responses = []
            for call in message.tool_call.function_calls:
                started = self._clock()
                result = await asyncio.to_thread(self._assistant.call, call.name or "", call.args or {})
                ms = round((self._clock() - started) * 1000)
                log.info("tool %s ok=%s %dms", call.name, result.get("ok"), ms)
                self._record_outcome(call.name or "", result)
                await self._emit(
                    {"type": "tool", "name": call.name, "args": call.args or {}, "result": result, "ms": ms}
                )
                responses.append(types.FunctionResponse(id=call.id, name=call.name, response=result))
            await self._emit({"type": "draft", "draft": self._assistant.snapshot()})
            await self._session.send_tool_response(function_responses=responses)

        if message.go_away is not None:
            await self._emit({"type": "notice", "message": "Session is about to end; reconnect to continue."})

    def _record_outcome(self, name: str, result: dict[str, Any]) -> None:
        self._metric("tool", None, name)
        if not result.get("ok"):
            self._metric("tool_refused", None, f"{name}: {result.get('error', '')}"[:200])
            return
        if name == "update_entry":
            self._metric("correction", None, None)
        if result.get("warnings"):
            self._metric("exception_flagged", len(result["warnings"]), "; ".join(result["warnings"])[:200])
        for key, metric in _OUTCOMES.items():
            if result.get(key):
                self._metric(metric, None, name)
