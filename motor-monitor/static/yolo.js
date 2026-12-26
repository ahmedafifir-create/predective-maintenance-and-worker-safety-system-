"use strict";

const byId = id => document.getElementById(id);
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
const setText = (el, value) => { if (el.textContent !== value) el.textContent = value; };
let state = null;
let polling = false, timer, closed = false;

async function command(mode, action, session, signal) {
  const response = await fetch("/api/yolo/" + mode + "/" + action, {
    method: "POST", signal, cache: "no-store", keepalive: action.startsWith("off/"),
    headers: session ? {"X-Camera-Output": "confirmed"} : {}
  });
  if (!response.ok) throw Error("Camera request failed");
  return action.startsWith("streams/") ? response : response.json();
}

// Camera Wall sends network-order (camera ID, byte count) before each JPEG.
// Read arbitrary HTTP chunks and decode only the latest complete frame.
async function readStream(response, id, render) {
  const reader = response.body.getReader();
  let pending = new Uint8Array(0);
  while (true) {
    const {value, done} = await reader.read();
    if (done) return;
    const buf = new Uint8Array(pending.length + value.length);
    buf.set(pending);
    buf.set(value, pending.length);
    const header = new DataView(buf.buffer);
    let pos = 0, latest;
    while (buf.length - pos >= 8) {
      const size = header.getUint32(pos + 4);
      if (header.getUint32(pos) !== Number(id) || size < 1 || size > 2097152) throw Error("Invalid frame");
      if (buf.length - pos < 8 + size) break;
      latest = buf.subarray(pos + 8, pos + 8 + size);
      pos += 8 + size;
    }
    pending = buf.slice(pos);
    if (latest) {
      const bitmap = await createImageBitmap(new Blob([latest], {type: "image/jpeg"}));
      try { render(bitmap); } finally { bitmap.close(); }
    }
  }
}

function draw(canvas, boxes, restricted) {
  const w = canvas.width, h = canvas.height;
  const context = canvas.getContext("2d");
  context.clearRect(0, 0, w, h);
  context.lineWidth = 2;
  const size = Math.max(12, Math.round(w / 33));
  context.font = "bold " + size + "px sans-serif";
  for (const item of boxes) {
    const [x, y, r, b] = item.box.map((v, i) => v * (i % 2 ? h : w));
    const caption = item.assessment || item.label;
    const color = restricted || item.ppe_violation ? "#ff9983" : "#81f2da";
    context.strokeStyle = color;
    context.strokeRect(x, y, r - x, b - y);
    const width = Math.min(w, context.measureText(caption).width + 10);
    const top = Math.max(0, y - size - 6), left = Math.max(0, Math.min(w - width, x));
    context.fillStyle = "#091822e6";
    context.fillRect(left, top, width, size + 6);
    context.fillStyle = color;
    context.fillText(caption, left + 5, top + size + 1, width - 10);
  }
}

class Feed {
  constructor(card) {
    this.id = card.dataset.id;
    const find = selector => card.querySelector(selector);
    this.viewer = find(".viewer");
    this.frame = find(".frame");
    this.overlay = find(".boxes");
    this.placeholder = find(".placeholder");
    this.tag = find(".live-tag");
    this.view = find(".view");
    this.toggle = find(".detect");
    this.result = find(".result");
    this.expand = find(".expand");
    this.view.setAttribute("aria-describedby", card.getAttribute("aria-labelledby"));
    this.toggle.setAttribute("aria-describedby", card.getAttribute("aria-labelledby"));
    this.view.onclick = () => this.stream ? this.stop() : this.start();
    this.toggle.onchange = () => this.toggle.checked ? this.detect() : this.disable();
    this.expand.onclick = () => {
      if (document.fullscreenElement) document.exitFullscreen();
      else this.viewer.requestFullscreen().catch(() => {});
    };
  }

  message(value, tone = "") {
    setText(this.result, value);
    this.result.dataset.tone = tone;
  }

  update() {
    const attached = state?.cameras[this.id];
    const ready = Boolean(attached && state.ready);
    if (this.stream && (!ready || state.mode !== this.stream.mode)) {
      this.stop("Video stopped. Check the camera connection and start again.");
      return;
    }
    this.view.disabled = !ready;
    this.view.dataset.active = Boolean(this.stream);
    setText(this.view, this.stream ? "Stop video" : "Start video");
    const ledMissing = this.id === "2" && state?.signals.red_led_on == null;
    this.toggle.disabled = !this.session && !(this.stream?.live && state.weights[this.id] &&
      state.signals.output_available !== false && !ledMissing);
    if (this.stream?.live && !this.session && state.weights[this.id]) {
      if (ledMissing || state.signals.output_available === false) {
        this.message(ledMissing ? "PPE LED service unavailable" : "Camera output unavailable", "alert");
        this.waitingForOutput = true;
      } else if (this.waitingForOutput) {
        this.waitingForOutput = false;
        this.message("Detection off");
      }
    }
    if (this.stream?.live) return;
    let title, hint;
    if (!state) {
      title = "Connection lost";
      hint = "Waiting for Motor Monitor to respond.";
    } else if (!state.ready) {
      title = "YOLO Live unavailable";
      hint = "Check the YOLO environment on the Pi.";
    } else if (!attached) {
      title = "Camera not connected";
      hint = "Connect a USB camera to the Pi.";
    } else if (this.stream) {
      title = "Starting video…";
      hint = attached;
    } else {
      title = "Camera ready";
      hint = attached;
    }
    setText(this.placeholder.querySelector("strong"), title);
    setText(this.placeholder.querySelector("span"), hint);
  }

  async start() {
    if (this.stream || !state?.cameras[this.id]) return;
    const session = this.stream = {mode: state.mode, controller: new AbortController(), live: false};
    this.message("Opening camera…");
    this.update();
    const timeout = () => {
      if (this.stream === session) this.stop("Video timed out. Check the camera and retry.");
    };
    this.watch = setTimeout(timeout, 20000);
    try {
      const response = await command(session.mode, "streams/" + this.id, false, session.controller.signal);
      await readStream(response, this.id, bitmap => {
        if (session !== this.stream) return;
        if (!session.live || this.frame.width !== bitmap.width || this.frame.height !== bitmap.height) {
          for (const canvas of [this.frame, this.overlay]) {
            canvas.width = bitmap.width;
            canvas.height = bitmap.height;
            canvas.hidden = false;
          }
          session.live = true;
          this.placeholder.hidden = true;
          this.tag.hidden = false;
          this.expand.hidden = !document.fullscreenEnabled;
          this.message(state.weights[this.id] ? "Detection off" : "Model file missing on the Pi.");
          this.update();
        }
        this.frame.getContext("2d").drawImage(bitmap, 0, 0);
        clearTimeout(this.watch);
        this.watch = setTimeout(timeout, 4500);
      });
    } catch { /* A deliberate stop also aborts the pending stream read. */ }
    if (session === this.stream) this.stop("Camera unavailable or in use. Check the USB connection and retry.");
  }

  stop(reason) {
    clearTimeout(this.watch);
    this.disable();
    this.stream?.controller.abort();
    this.stream = null;
    if (document.fullscreenElement === this.viewer) document.exitFullscreen();
    this.placeholder.hidden = false;
    this.frame.hidden = this.overlay.hidden = this.tag.hidden = this.expand.hidden = true;
    this.frame.width = this.frame.width;
    this.update();
    if (reason) this.message(reason, "alert");
  }

  release(session) {
    command(session.mode, "off/" + this.id + "/" + session.key, false, AbortSignal.timeout(5000)).catch(() => {});
  }

  disable() {
    if (this.session?.key) this.release(this.session);
    this.session = null;
    this.toggle.checked = false;
    clearTimeout(this.expiry);
    this.overlay.width = this.overlay.width;
    this.message("Detection off");
    if (this.id === "2") updateSignals();
  }

  async detect() {
    if (!this.stream?.live || this.toggle.disabled) return this.disable();
    const mode = this.stream.mode;
    const question = this.id === "0"
      ? "Enable the GPIO27 stop relay for people in this camera’s full view? " +
        (mode === "local" ? "LOW requests a stop. " : "") +
        "The request can clear when detection stops or expires. Confirm the stop input and manual restart are verified."
      : "Enable the red LED for people with a PPE violation in this camera’s view?";
    if (!confirm(question)) {
      return this.disable();
    }
    const session = this.session = {mode};
    this.message("Loading detector on the Pi…");
    if (this.id === "2") updateSignals();
    try {
      session.key = await command(mode, "enable/" + this.id, true, AbortSignal.timeout(6000));
      if (session !== this.session) return this.release(session);
      while (session === this.session) {
        const start = performance.now();
        const boxes = await command(mode, "detect/" + this.id + "/" + session.key, true, AbortSignal.timeout(105000));
        if (session !== this.session) return;
        draw(this.overlay, boxes, this.id === "0");
        const people = boxes.filter(b => b.label.toLowerCase() === "person");
        session.alert = this.id === "0" ? people.length > 0 : people.some(b => b.ppe_violation);
        const text = !people.length ? "No person detected" : this.id === "0" ?
          (people.length === 1 ? "1 person" : people.length + " people") + " in the restricted zone" :
          people.map((p,i) => "Person " + (i+1) + " · " + p.assessment).join("  /  ");
        this.message(text, session.alert ? "alert" : "ok");
        updateSignals();
        clearTimeout(this.expiry);
        this.expiry = setTimeout(() => {
          if (session !== this.session) return;
          draw(this.overlay, [], false);
          session.alert = undefined;
          this.message("Waiting for a fresh detection…");
          updateSignals();
        }, 4000);
        await pause(Math.max(40, 1000 - (performance.now() - start)));
      }
    } catch {
      if (this.session === session) {
        this.disable();
        this.message("Detection unavailable. Check the camera and " +
          (this.id === "0" ? "GPIO27 relay." : "PPE LED service."), "alert");
      }
    }
  }
}

const feeds = [...document.querySelectorAll(".feed")].map(el => new Feed(el));
function signal(id, value, on, off, unknown = "Unavailable") {
  const el = byId(id);
  setText(el, value === true ? on : value === false ? off : unknown);
  el.dataset.tone = value === true ? "alert" : value === false ? "ok" : "";
}

function updateSignals() {
  const s = state?.signals || {};
  const level = s.level ? " · " + s.level : "";
  signal("relay", s.stop_requested, "Stop requested" + level, "No request" + level,
         s.output_available ? "Standby" : "Unavailable");
  const ppeMissing = state && !state.cameras["2"] && s.ppe_violation === false;
  signal("ppe", ppeMissing ? null : s.ppe_violation, "Check PPE", "Inactive",
         ppeMissing ? "No camera" : "Unavailable");
  signal("led", s.red_led_on, "On", "Off");
  signal("motor", s.motor_alert, "Active", "Inactive");
  setText(byId("led-pin"), s.ppe_led_gpio != null ? "GPIO" + s.ppe_led_gpio : "");
}

async function refresh(manual = false) {
  if (polling || closed) return;
  polling = true;
  clearTimeout(timer);
  if (manual) byId("refresh").disabled = true;
  try {
    const response = await fetch("/api/yolo/status", {cache:"no-store", signal:AbortSignal.timeout(4000)});
    if (!response.ok) throw Error();
    state = await response.json();
    const n = Object.keys(state.cameras).length;
    setText(byId("inventory"), n + " of 2 connected");
    const offline = state.signals.output_available === false;
    setText(byId("mode"), offline ? "Hardware status unavailable. Check the camera worker." :
      "Enable detection to control outputs. A person in the restricted zone requests a stop. Only a PPE violation turns on the red LED.");
    byId("mode").dataset.kind = offline ? "error" : "wall";
  } catch {
    state = null;
    setText(byId("inventory"), "Connection lost");
    setText(byId("mode"), "Camera status unavailable. Retrying automatically.");
    byId("mode").dataset.kind = "error";
  } finally {
    for (const f of feeds) f.update();
    updateSignals();
    polling = false;
    byId("refresh").disabled = false;
    if (!closed) timer = setTimeout(refresh, state ? 750 : 2500);
  }
}

byId("refresh").onclick = () => refresh(true);
window.addEventListener("pagehide", () => {
  closed = true;
  clearTimeout(timer);
  for (const f of feeds) f.stop();
});
window.addEventListener("pageshow", () => { closed = false; refresh(); });

