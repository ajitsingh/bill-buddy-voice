// Bill Buddy Voice front end: microphone → noise gate → server, and agent speech back.

const $ = (id) => document.getElementById(id);
const OUTPUT_RATE = 24000;

const state = {
  mode: "auto",
  ws: null,
  audioCtx: null,
  worklet: null,
  stream: null,
  player: null,
  code: sessionStorage.getItem("bbv-code") || "",
  ownerPin: sessionStorage.getItem("bbv-owner-pin") || "",
  role: null,
  latencies: [],
  // When the person stopped speaking; the first agent audio after this is the reply latency.
  speechEndedAt: null,
  lastRole: null,
  lastBubble: null,
};

// ------------------------------------------------------------------ UI helpers

function setStatus(text, isError = false) {
  $("status").textContent = text;
  $("status").classList.toggle("error", isError);
}

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function addTranscript(role, text) {
  const list = $("transcript");
  const isSpeech = role === "owner" || role === "agent";
  if (isSpeech && role === state.lastRole && state.lastBubble) {
    state.lastBubble.textContent += text;
  } else {
    state.lastBubble = el("li", text.trimStart(), role);
    list.append(state.lastBubble);
    state.lastRole = role;
  }
  list.scrollTop = list.scrollHeight;
}

function renderDraft(draft) {
  $("draft-empty").hidden = Boolean(draft);
  $("draft").hidden = !draft;
  $("draft-version").textContent = draft ? `v${draft.version}` : "";
  if (!draft) return;
  const kind = { sale: "Cash sale", credit: "Udhaar (credit)", payment: "Payment received" }[draft.kind];
  $("draft-meta").textContent = [kind, draft.customer, draft.new_customer ? "(new customer)" : ""].filter(Boolean).join(" · ");
  $("draft-lines").replaceChildren(
    ...draft.lines.map((line) => {
      const tr = el("tr");
      tr.append(el("td", line.item), el("td", `${line.quantity} ${line.unit}`), el("td", `₹${line.amount}`, "num"));
      return tr;
    }),
  );
  $("draft-total").textContent = `₹${draft.total}`;
  $("draft-warnings").replaceChildren(...[...draft.warnings, ...draft.problems].map((w) => el("li", `⚠ ${w}`)));
  $("draft").classList.remove("flash");
  void $("draft").offsetWidth;
  $("draft").classList.add("flash");
}

function headers(extra = {}) {
  return { "X-Access-Code": state.code, "X-Owner-Pin": state.ownerPin, ...extra };
}

async function refreshToday() {
  refreshMetrics();
  try {
    const res = await fetch("/api/state", { headers: headers() });
    if (res.status === 401) return askCode();
    if (!res.ok) return;
    const data = await res.json();
    $("entries").replaceChildren(
      ...(data.entries.length
        ? data.entries.map((e) => {
            const li = el("li");
            const left = el("span");
            left.append(el("span", e.kind, `kind ${e.kind}`), document.createTextNode(`${e.time} ${e.customer ?? ""} ${e.items.join(", ")}`));
            li.append(left, el("strong", `₹${e.total}`));
            return li;
          })
        : [el("li", "No entries yet today.", "muted")]),
    );
    $("dues").replaceChildren(
      ...data.customers
        .filter((c) => c.due !== "0")
        .map((c) => {
          const li = el("li");
          li.append(el("span", c.name), el("span", `₹${c.due} / ₹${c.limit}`));
          return li;
        }),
    );
    $("low-stock").textContent = data.low_stock.length ? `Low stock: ${data.low_stock.join(", ")}` : "";
  } catch {
    /* offline; try again on next event */
  }
}

async function askCode() {
  $("code-dialog").showModal();
  try {
    const res = await fetch("/api/demo-login");
    if (!res.ok) return;
    const demo = await res.json();
    $("code-input").value = demo.code;
    $("pin-input").value = demo.owner_pin;
    $("login-note").textContent = "Review mode: details are filled in. Pick a role to start.";
  } catch {
    /* no review mode; the person types the code */
  }
}

// ------------------------------------------------------------------ audio out

class Player {
  constructor() {
    this.ctx = new AudioContext({ sampleRate: OUTPUT_RATE });
    this.next = 0;
    this.sources = new Set();
  }
  play(buffer) {
    const pcm = new Int16Array(buffer);
    const audio = this.ctx.createBuffer(1, pcm.length, OUTPUT_RATE);
    const ch = audio.getChannelData(0);
    for (let i = 0; i < pcm.length; i++) ch[i] = pcm[i] / 0x8000;
    const src = this.ctx.createBufferSource();
    src.buffer = audio;
    src.connect(this.ctx.destination);
    const at = Math.max(this.ctx.currentTime + 0.02, this.next);
    src.start(at);
    this.next = at + audio.duration;
    this.sources.add(src);
    src.onended = () => this.sources.delete(src);
  }
  isPlaying() {
    return this.ctx.currentTime < this.next;
  }
  // Owner barged in: stop talking immediately.
  flush() {
    for (const src of this.sources) src.stop();
    this.sources.clear();
    this.next = 0;
  }
  close() {
    this.flush();
    this.ctx.close();
  }
}

// ------------------------------------------------------------------ session

async function start() {
  if (!state.code && (await needsCode())) return askCode();
  setStatus("Connecting…");
  try {
    state.stream = await navigator.mediaDevices.getUserMedia({
      // Layer 1 of the noise pipeline: browser DSP.
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
  } catch {
    return setStatus("Microphone permission is needed.", true);
  }

  state.audioCtx = new AudioContext();
  await state.audioCtx.audioWorklet.addModule("/capture-worklet.js");
  const source = state.audioCtx.createMediaStreamSource(state.stream);
  state.worklet = new AudioWorkletNode(state.audioCtx, "capture-processor");
  state.worklet.port.postMessage({ mode: state.mode });
  source.connect(state.worklet);
  state.player = new Player();

  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws/voice`);
  ws.binaryType = "arraybuffer";
  state.ws = ws;

  ws.onopen = () =>
    ws.send(JSON.stringify({ type: "hello", code: state.code, owner_pin: state.ownerPin, mode: state.mode }));
  ws.onmessage = ({ data }) => (typeof data === "string" ? onEvent(JSON.parse(data)) : onAgentAudio(data));
  ws.onclose = () => stop(false);

  state.worklet.port.onmessage = ({ data }) => {
    if (data.type === "frame" && ws.readyState === WebSocket.OPEN) ws.send(data.pcm.buffer);
    else if (data.type === "pause" && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "mic_pause" }));
    else if (data.type === "level") showLevel(data);
    else if (data.type === "gate") onGate(data);
  };

  $("mic").setAttribute("aria-pressed", "true");
  $("mic-label").textContent = state.mode === "ptt" ? "Hold to speak" : "Listening… tap to stop";
}

function markSpeechEnded(at = performance.now()) {
  state.speechEndedAt = at;
}

// Gate transitions while the agent is talking are echo or barge-in, not the
// end of the person's turn, so they don't start a latency measurement.
function onGate({ open, hangoverMs = 0 }) {
  if (state.player?.isPlaying()) return;
  if (open) state.speechEndedAt = null;
  else markSpeechEnded(performance.now() - hangoverMs);
}

function onAgentAudio(data) {
  if (state.speechEndedAt !== null) {
    const ms = Math.round(performance.now() - state.speechEndedAt);
    state.speechEndedAt = null;
    showLatency(ms);
    if (state.ws?.readyState === WebSocket.OPEN) state.ws.send(JSON.stringify({ type: "latency", ms }));
  }
  state.player.play(data);
}

function stop(closeSocket = true) {
  if (closeSocket && state.ws) state.ws.close();
  state.ws = null;
  state.stream?.getTracks().forEach((t) => t.stop());
  state.audioCtx?.close();
  state.player?.close();
  Object.assign(state, { stream: null, audioCtx: null, worklet: null, player: null });
  $("mic").setAttribute("aria-pressed", "false");
  $("mic").classList.remove("talking");
  $("mic-label").textContent = "Tap to start";
}

async function needsCode() {
  const res = await fetch("/health");
  return (await res.json()).access_code;
}

function onEvent(event) {
  switch (event.type) {
    case "ready":
      setStatus(event.mode === "ptt" ? "Ready. Hold the button and speak." : "Ready. Bolo!");
      showRole(event.role);
      break;
    case "approval": {
      const verdict = event.approved ? "approved" : "rejected";
      addTranscript("tool human-step", `👤 Owner ${verdict} request #${event.id}: ${event.result}`);
      state.lastRole = null;
      refreshToday();
      refreshApprovals();
      break;
    }
    case "transcript":
      addTranscript(event.role, event.text);
      break;
    case "interrupted":
      state.player?.flush();
      break;
    case "turn_complete":
      state.lastRole = null;
      refreshMetrics();
      break;
    case "tool": {
      const [label, kind] = describeTool(event);
      addTranscript(`tool ${kind}`, label);
      state.lastRole = null;
      const r = event.result;
      if (r.saved || r.undone) refreshToday();
      if (r.pending_approval) refreshApprovals();
      if ((event.name === "draft_reminders" || event.name === "customer_statement") && r.ok) {
        renderReminders(r.reminders);
      }
      break;
    }
    case "draft":
      renderDraft(event.draft);
      break;
    case "notice":
      setStatus(event.message);
      if (event.closed) stop();
      break;
    case "error":
      setStatus(event.message, true);
      if (/access code/i.test(event.message)) {
        sessionStorage.removeItem("bbv-code");
        state.code = "";
        askCode();
      }
      break;
  }
}

function showLevel({ db, floor, open, loud }) {
  const pct = (v) => Math.max(0, Math.min(100, ((v + 70) / 70) * 100));
  $("meter-level").style.width = `${pct(db)}%`;
  $("meter-level").classList.toggle("open", open);
  $("meter-floor").style.left = `${pct(floor)}%`;
  $("gate-status").textContent =
    state.mode === "ptt"
      ? "Hold-to-talk: sending only while pressed"
      : loud
        ? "Shop is very loud. 'Hold to talk' will work better."
        : `Noise floor ${floor.toFixed(0)} dB · ${open ? "hearing you" : "ignoring background"}`;
}

const TOOL_LABELS = {
  start_entry: "Draft started",
  update_entry: "Correction applied",
  confirm_entry: "Save",
  cancel_entry: "Draft cancelled",
  undo_last_entry: "Undo",
  customer_balance: "Balance looked up",
  stock_level: "Stock checked",
  stock_overview: "Stock overview",
  dues_list: "Dues list",
  draft_reminders: "Reminders drafted",
  customer_statement: "Statement drafted",
  today_summary: "Day summary",
};

// One line per agent action for the timeline: what it did, how long it took,
// and whether a human had to step in.
function describeTool({ name, result: r, ms }) {
  const took = typeof ms === "number" ? ` · ${ms} ms` : "";
  if (!r.ok) return [`⛔ ${TOOL_LABELS[name] ?? name} refused: ${r.error}${took}`, "warn-step"];
  if (r.saved) return [`✅ Saved entry #${r.entry_id} · ₹${r.total}${r.balance_due ? ` · due ₹${r.balance_due}` : ""}${took}`, "ok-step"];
  if (r.pending_approval) return [`👤 Sent to owner for approval (request #${r.pending_approval})${took}`, "human-step"];
  if (r.undone) return [`↩ Entry #${r.entry_id} undone${took}`, "ok-step"];
  if (name === "customer_statement")
    return [`📝 ${r.customer}'s statement ready: tap to send on WhatsApp${took}`, "human-step"];
  if (name === "draft_reminders")
    return [`📝 ${r.reminders.length} WhatsApp reminder(s) ready: tap to send${took}`, "human-step"];
  if (r.warnings?.length) return [`⚠ ${TOOL_LABELS[name]} v${r.draft_version}: ${r.warnings.join("; ")}${took}`, "warn-step"];
  const version = r.draft_version ? ` v${r.draft_version}` : "";
  return [`🔧 ${TOOL_LABELS[name] ?? name}${version}${took}`, ""];
}

function showRole(role) {
  state.role = role;
  const badge = $("role-badge");
  badge.hidden = !role;
  badge.textContent = role === "owner" ? "Owner" : "Counter staff";
  badge.className = `tag role ${role}`;
  refreshApprovals();
}

function showLatency(ms) {
  state.latencies.push(ms);
  const sorted = [...state.latencies].sort((a, b) => a - b);
  const median = sorted[Math.floor(sorted.length / 2)];
  $("latency").hidden = false;
  $("latency").textContent = `⚡ Reply ${ms} ms after you stopped · median ${median} ms (${sorted.length} turns)`;
}

async function refreshApprovals() {
  const isOwner = state.role === "owner" || Boolean(state.ownerPin);
  try {
    const res = await fetch("/api/approvals", { headers: headers() });
    if (!res.ok) return;
    const { pending } = await res.json();
    $("approvals-card").hidden = pending.length === 0;
    $("approvals").replaceChildren(
      ...pending.map((a) => {
        const li = el("li");
        li.append(el("strong", `#${a.id} · ${a.time} · ${a.summary}`), el("span", a.reasons.join("; "), "reasons"));
        if (isOwner) {
          const actions = el("div", undefined, "actions");
          const yes = el("button", "Approve", "approve");
          const no = el("button", "Reject", "reject");
          yes.type = no.type = "button";
          yes.onclick = () => decide(a.id, true);
          no.onclick = () => decide(a.id, false);
          actions.append(yes, no);
          li.append(actions);
        } else {
          li.append(el("span", "Waiting for the owner…", "muted small"));
        }
        return li;
      }),
    );
  } catch {
    /* try again on the next poll */
  }
}

async function decide(id, approve) {
  const res = await fetch(`/api/approvals/${id}`, {
    method: "POST",
    headers: headers({ "Content-Type": "application/json" }),
    body: JSON.stringify({ approve }),
  });
  if (res.status === 403) setStatus("Only the owner can approve. Enter the owner PIN.", true);
  refreshApprovals();
  refreshToday();
}

function renderReminders(reminders) {
  $("reminders-card").hidden = reminders.length === 0;
  $("reminders").replaceChildren(
    ...reminders.map((r) => {
      const li = el("li");
      li.append(el("strong", `${r.customer} · ₹${r.due}`), el("span", r.message, "msg"));
      // Only ever link to WhatsApp's click-to-chat; the owner sends it themselves.
      if (typeof r.whatsapp_url === "string" && r.whatsapp_url.startsWith("https://wa.me/")) {
        const link = el("a", "Send on WhatsApp", "wa");
        link.href = r.whatsapp_url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        li.append(link);
      }
      return li;
    }),
  );
  $("reminders-card").scrollIntoView({ behavior: "smooth", block: "nearest" });
}

const METRIC_LABELS = [
  ["transactions_completed", "Transactions", (v) => v],
  ["automation_rate", "Fully automated", (v) => (v == null ? "–" : `${Math.round(v * 100)}%`)],
  ["corrections_handled", "Spoken corrections", (v) => v],
  ["exceptions_flagged", "Exceptions caught", (v) => v],
  ["sent_for_owner_approval", "Owner approvals", (v) => v],
  ["latency_ms_median", "Median reply", (v) => (v == null ? "–" : `${v} ms`)],
  ["streamed_audio_cost_per_transaction_inr", "AI cost / txn", (v) => (v == null ? "–" : `₹${v}`)],
  ["undone", "Undone", (v) => v],
];

async function refreshMetrics() {
  try {
    const res = await fetch("/api/metrics", { headers: headers() });
    if (!res.ok) return;
    const m = await res.json();
    $("metrics").replaceChildren(
      ...METRIC_LABELS.map(([key, label, fmt]) => {
        const box = el("div");
        box.append(el("dt", label), el("dd", String(fmt(m[key]))));
        return box;
      }),
    );
  } catch {
    /* offline */
  }
}

// ------------------------------------------------------------------ controls

const mic = $("mic");

mic.addEventListener("click", () => {
  if (state.mode === "ptt") return;
  state.ws ? stop() : start();
});

function pttDown(event) {
  if (state.mode !== "ptt") return;
  event.preventDefault();
  if (!state.ws) return start();
  state.player?.flush();
  state.worklet?.port.postMessage({ ptt: true });
  state.ws.send(JSON.stringify({ type: "ptt_start" }));
  mic.classList.add("talking");
}

function pttUp() {
  if (state.mode !== "ptt" || !state.ws || !mic.classList.contains("talking")) return;
  state.worklet?.port.postMessage({ ptt: false });
  state.ws.send(JSON.stringify({ type: "ptt_end" }));
  markSpeechEnded();
  mic.classList.remove("talking");
}

mic.addEventListener("pointerdown", pttDown);
mic.addEventListener("pointerup", pttUp);
mic.addEventListener("pointerleave", pttUp);
mic.addEventListener("keydown", (e) => (e.key === " " || e.key === "Enter") && !e.repeat && pttDown(e));
mic.addEventListener("keyup", (e) => (e.key === " " || e.key === "Enter") && pttUp());

for (const chip of document.querySelectorAll("[data-mode]")) {
  chip.addEventListener("click", () => {
    if (state.ws) stop();
    state.mode = chip.dataset.mode;
    for (const other of document.querySelectorAll("[data-mode]")) {
      other.classList.toggle("active", other === chip);
      other.setAttribute("aria-checked", String(other === chip));
    }
    $("mic-label").textContent = state.mode === "ptt" ? "Hold to talk" : "Tap to start";
  });
}

$("text-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const text = $("text-input").value.trim();
  if (!text || !state.ws || state.ws.readyState !== WebSocket.OPEN) {
    setStatus("Start the microphone first, then you can also type.", !state.ws);
    return;
  }
  addTranscript("owner", text);
  state.lastRole = null;
  state.ws.send(JSON.stringify({ type: "text", text }));
  markSpeechEnded();
  $("text-input").value = "";
});

$("code-form").addEventListener("submit", (event) => {
  state.code = $("code-input").value;
  // "Shopkeeper / counter" logs in as staff even when a PIN is filled in.
  state.ownerPin = event.submitter?.value === "staff" ? "" : $("pin-input").value;
  sessionStorage.setItem("bbv-code", state.code);
  sessionStorage.setItem("bbv-owner-pin", state.ownerPin);
  refreshToday();
  refreshApprovals();
});

$("owner-btn").addEventListener("click", () => {
  $("code-input").value = state.code;
  askCode();
});

// Only the owner's device needs to watch the approval queue; counter staff get
// the owner's decision pushed over the voice connection.
function watchesApprovals() {
  return state.role === "owner" || Boolean(state.ownerPin);
}

refreshToday();
refreshApprovals();
setInterval(() => {
  if (watchesApprovals() && !document.hidden) refreshApprovals();
}, 4000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refreshApprovals();
});
