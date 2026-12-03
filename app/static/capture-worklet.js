// Microphone capture: resample to 16 kHz PCM16 and apply an adaptive noise gate.
// The same algorithm is implemented in Python (app/noise_gate.py) for offline evaluation;
// keep the two in step. Design notes: docs/noise-pipeline.md

const TARGET_RATE = 16000;
const FRAME = 320; // 20 ms at 16 kHz

const DEFAULTS = {
  openMarginDb: 7, // open when this far above the noise floor...
  closeMarginDb: 4, // ...and close below this (hysteresis)
  absoluteMinDb: -55, // never open for anything quieter than this
  attackFrames: 4, // 80 ms above threshold before opening (ignores clatter)
  hangoverFrames: 15, // keep open 300 ms after speech drops
  prerollFrames: 10, // 200 ms of audio before the gate opened is sent too
  calibrationFrames: 50, // first second learns the room
  historyFrames: 150, // noise floor = median of the last 3 s heard while closed
  floorPercentile: 50,
  stuckOpenFrames: 250, // open 5 s without a break = the shop got louder
  pttHintDb: -28, // floor this high: suggest hold-to-talk
  trailingSilenceFrames: 60, // keep sending zeros 1.2 s after speech so server VAD sees the end
};

class CaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.cfg = { ...DEFAULTS };
    this.mode = "auto";
    this.pttHeld = false;
    this.ratio = sampleRate / TARGET_RATE;
    this.resampleCursor = 0;
    this.frame = new Float32Array(FRAME);
    this.frameFill = 0;

    this.floorDb = -60;
    this.history = [];
    this.open = false;
    this.above = 0;
    this.hangover = 0;
    this.openFrames = 0;
    this.silentFrames = Infinity;
    this.preroll = [];
    this.levelTick = 0;

    this.port.onmessage = ({ data }) => {
      if (data.mode) this.mode = data.mode;
      if (typeof data.ptt === "boolean") this.pttHeld = data.ptt;
      if (data.config) Object.assign(this.cfg, data.config);
    };
  }

  process(inputs) {
    const channel = inputs[0] && inputs[0][0];
    if (!channel) return true;

    // Linear-interpolation resample from the context rate to 16 kHz.
    let pos = this.resampleCursor;
    while (pos < channel.length - 1) {
      const i = Math.floor(pos);
      const t = pos - i;
      this.frame[this.frameFill++] = channel[i] * (1 - t) + channel[i + 1] * t;
      if (this.frameFill === FRAME) {
        this.handleFrame(this.frame);
        this.frameFill = 0;
      }
      pos += this.ratio;
    }
    this.resampleCursor = pos - (channel.length - 1);
    return true;
  }

  handleFrame(frame) {
    let sum = 0;
    for (let i = 0; i < frame.length; i++) sum += frame[i] * frame[i];
    const db = 20 * Math.log10(Math.sqrt(sum / frame.length) + 1e-9);
    const pcm = toPcm16(frame);

    if (this.mode === "ptt") {
      if (this.pttHeld) this.send(pcm);
      this.reportLevel(db, this.pttHeld);
      return;
    }

    this.updateFloor(db);
    if (this.history.length < this.cfg.calibrationFrames) {
      this.reportLevel(db, false);
      return; // still learning the room
    }
    const openAt = Math.max(this.floorDb + this.cfg.openMarginDb, this.cfg.absoluteMinDb);
    const closeAt = Math.max(this.floorDb + this.cfg.closeMarginDb, this.cfg.absoluteMinDb);

    if (!this.open) {
      this.above = db > openAt ? this.above + 1 : 0;
      if (this.above >= this.cfg.attackFrames) {
        this.open = true;
        this.port.postMessage({ type: "gate", open: true });
        this.hangover = this.cfg.hangoverFrames;
        this.openFrames = 0;
        for (const buffered of this.preroll) this.send(buffered);
        this.preroll = [];
      }
    } else {
      this.openFrames += 1;
      if (db < closeAt) {
        this.hangover -= 1;
        if (this.hangover <= 0) {
          this.open = false;
          this.port.postMessage({ type: "gate", open: false, hangoverMs: this.cfg.hangoverFrames * 20 });
        }
      } else {
        this.hangover = this.cfg.hangoverFrames;
      }
    }

    if (this.open) {
      this.silentFrames = 0;
      this.send(pcm);
    } else {
      this.preroll.push(pcm);
      if (this.preroll.length > this.cfg.prerollFrames) this.preroll.shift();
      // After speech, send real silence for a while so the server can detect
      // end of turn; then stop streaming entirely to save cost.
      if (this.silentFrames < this.cfg.trailingSilenceFrames) {
        this.send(new Int16Array(FRAME));
        this.silentFrames += 1;
        if (this.silentFrames === this.cfg.trailingSilenceFrames) this.port.postMessage({ type: "pause" });
      }
    }
    this.reportLevel(db, this.open);
  }

  updateFloor(db) {
    // Learn only from frames that aren't the owner speaking, unless the gate
    // has been stuck open for 5 s (then the shop simply got louder).
    if (!this.open || this.openFrames > this.cfg.stuckOpenFrames) {
      this.history.push(db);
      if (this.history.length > this.cfg.historyFrames) this.history.shift();
    }
    const sorted = [...this.history].sort((a, b) => a - b);
    const index = Math.min(sorted.length - 1, Math.floor((sorted.length * this.cfg.floorPercentile) / 100));
    this.floorDb = sorted[index];
  }

  send(pcm) {
    this.port.postMessage({ type: "frame", pcm }, [pcm.buffer]);
  }

  reportLevel(db, open) {
    if (++this.levelTick % 5) return;
    this.port.postMessage({ type: "level", db, floor: this.floorDb, open, loud: this.floorDb > this.cfg.pttHintDb });
  }
}

function toPcm16(frame) {
  const out = new Int16Array(frame.length);
  for (let i = 0; i < frame.length; i++) {
    const s = Math.max(-1, Math.min(1, frame[i]));
    out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
  }
  return out;
}

registerProcessor("capture-processor", CaptureProcessor);
