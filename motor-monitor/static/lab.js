"use strict";

const $ = id => document.getElementById(id);
const recording = Boolean($("record"));
const fmt = n => n.toLocaleString("en-US");
const bytes = n => n >= 2**30 ? (n / 2**30).toFixed(2) + " GiB" : (n / 2**20).toFixed(2) + " MiB";
const duration = s => [Math.floor(s/3600), Math.floor(s/60)%60, Math.floor(s)%60]
  .map(n => String(n).padStart(2, "0")).join(":");
const query = new URLSearchParams(location.search);
let active = false, busy = false, pending = false, timer, files = [], models = [];
let switching = false, switchError = "";
let error = "", fileKey = null, modelKey = null;

function node(tag, text, cls) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}

function link(name, url, download = false) {
  const a = node("a", name);
  a.href = url;
  if (download) a.download = "";
  return a;
}

async function api(path, payload) {
  const res = await fetch("/api/" + path, payload ? {
    method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify(payload)
  } : {cache: "no-store"});
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "Request failed.");
  return data;
}

function notice(message) {
  $("notice").textContent = message;
  $("notice").hidden = !message;
}

function title(f) {
  return f.id.replace(/^dataset-(....)(..)(..)T(..)(..)(..)Z-(.*)\.csv$/, "$1-$2-$3 · $4:$5:$6 UTC · $7");
}

function description(f) {
  const s = f.stats;
  const values = [bytes(f.bytes)];
  if (s.rows != null) {
    values.push(duration(s.seconds), fmt(s.rows) + " rows", s.hz.toFixed(2) + " rows/s");
    if (s.missing) values.push(fmt(s.missing) + " incomplete");
    if (s.full_fifo) values.push(fmt(s.full_fifo) + " FIFO warnings");
    if (s.error) values.push("Recording interrupted");
  }
  if (f.issue) values.push(f.issue);
  return values.join(" · ");
}

function deleteButton(id, isCsv) {
  const button = node("button", "Delete", "remove-file");
  button.type = "button";
  button.onclick = () => confirmRemoval(isCsv ? "Delete recording?" : "Delete model version?",
    id + (isCsv ? " and its recording summary will be removed from the Pi. Trained models and cloud history stay intact." :
      " will be removed from the Pi. Recordings and other model versions stay intact.") + " This cannot be undone.",
    isCsv ? "/api/recordings/delete" : "/api/training/delete", {id}, () => {
      error = "";
      refresh();
    });
  return button;
}

function renderFiles() {
  const find = $("find").value.toLowerCase().trim();
  const visible = files.filter(f => (f.id + title(f)).toLowerCase().includes(find));
  $("count").textContent = visible.length;
  $("files").replaceChildren();
  for (const f of visible) {
    const row = node("div", null, "file");
    const info = node("div");
    info.append(node("b", title(f)), node("small", description(f)));
    const actions = node("div", null, "actions");
    if (!f.issue) actions.append(link("Train →", "/training?file=" + f.id));
    actions.append(deleteButton(f.id, true), link("Download CSV", "/api/recordings/" + f.id, true));
    row.append(info, actions);
    $("files").append(row);
  }
  if (!visible.length) $("files").append(node("p", find ? "No files match your filter." : "Stop a recording to save your first CSV.", "empty"));
}

function capture(r) {
  active = Boolean(r.active);
  const show = active || r.last;
  $("record").closest(".console").classList.toggle("active", active);
  $("record").textContent = active ? "Stop & save CSV" : "Start recording";
  $("record").disabled = !active && (r.target !== 800 || r.free < 512*2**20);
  $("state").textContent = active ? "Recording" : r.error ? "Stopped" : r.last ? "Saved" : "Ready";
  $("duration").textContent = duration(r.seconds);
  $("filename").textContent = r.active || r.last || "ADXL345 · " + r.target + " Hz target";
  $("storage").textContent = r.target + " Hz target  ·  " + bytes(r.free) + " free";
  $("rows").textContent = fmt(r.rows);
  $("rate").textContent = show && r.seconds >= 1 ? r.hz.toFixed(2) : "—";
  $("missing").textContent = fmt(r.missing);
  $("fifo").textContent = fmt(r.full_fifo);
  const sensors = [
    ["accel","acceleration_magnitude_m_s2",2," m/s²"], ["temp","temperature_c",1," °C"],
    ["sound","sound_relative_db",1," dB rel."], ["current","current_a_dc",4," A"]
  ];
  for (const [id, field, digits, suffix] of sensors) {
    const v = r.reading?.[field];
    $(id).textContent = Number.isFinite(v) ? v.toFixed(digits) + suffix : "Unavailable";
  }
  const warning = r.error || (r.target !== 800 && "Set the collector to 800 Hz before starting.") ||
    (r.stalled && "Recording has stalled. Check the accelerometer connection.") ||
    (r.free < 512 * 2**20 && "Recording needs 512 MiB of free space.") ||
    (sensors.some(([,key]) => !Number.isFinite(r.reading?.[key])) && "Check sensor connections. Missing values leave blank CSV cells.") ||
    (r.full_fifo && "The accelerometer buffer filled. Some samples may have been lost.") ||
    (active && r.seconds > 5 && r.hz < 760 && "The measured rate is below target. Check the accelerometer and Pi workload.");
  $("guidance").classList.toggle("warn", Boolean(warning));
  $("guidance").textContent = warning || (active ? "Recording continues on the Pi if you close this page. Stop to save and download." :
    "For training, record at least 3 minutes of healthy operation with all sensors live and current above +0.10 A.");
}

function selection() {
  return [...document.querySelectorAll("#datasets input:checked")].map(el => el.value);
}

function updateCount() {
  const n = selection().length;
  $("selection").textContent = n + " selected";
  $("train").disabled = !n || n > 100;
}

function renderChoices() {
  const checked = fileKey === null ? [query.get("file")] : selection();
  const list = $("datasets");
  const top = list.scrollTop;
  list.replaceChildren();
  for (const f of files) {
    const item = node("label", null, "choice");
    const box = node("input");
    box.type = "checkbox";
    box.value = f.id;
    box.disabled = Boolean(f.issue);
    box.checked = !box.disabled && checked.includes(f.id);
    const info = node("span", title(f));
    info.append(node("small", description(f)));
    item.append(box, info);
    list.append(item);
  }
  if (!files.length) list.append(node("p", "Record and save a CSV first.", "empty"));
  list.scrollTop = top;
  if (fileKey === null) list.querySelector(":checked")?.scrollIntoView({block:"nearest"});
  updateCount();
}

function mode() {
  const resume = $("setup").elements.mode.value === "continue";
  $("base-label").hidden = !resume;
  $("mode-help").textContent = resume ?
    "Fine-tune existing weights with the original sensor scales. The base model stays unchanged." :
    "Start with random weights and learn new sensor scales.";
  $("train").textContent = resume ? "Continue training" : "Start training";
}

async function activateModel(m) {
  if (switching || !confirm("Use " + m.label + " for live monitoring?\n\n" +
      "Warning " + m.warning.toFixed(3) + " · Alert " + m.alert.toFixed(3) +
      "\nThe live chart will reset and scoring will pause while the model warms up. Saved history stays available.")) return;
  switching = true;
  switchError = "";
  for (const b of document.querySelectorAll("#models .activate")) b.disabled = true;
  $("active-model").textContent = "Switching to " + m.label + "…";
  try {
    await api("training/activate", {id: m.id});
  } catch (e) {
    switchError = e.message;
  } finally {
    switching = false;
    await refresh();
  }
}

function renderModels(activeId) {
  const prev = $("base").value;
  $("models").replaceChildren();
  $("base").replaceChildren();
  $("count").textContent = models.length;
  for (const m of models) {
    const live = m.id === activeId;
    const row = node("div", null, "file");
    const info = node("div");
    const label = m.label || (m.id === "live.npz" ? "Default model" : m.name + (m.created ? " · " + m.id.slice(4,10) : ""));
    info.append(node("b", label));
    const actions = node("div", null, "actions");
    if (live) actions.append(node("span", "Active", "live-badge"));
    if (m.issue) {
      info.append(node("small", m.issue));
    } else {
      $("base").add(new Option(label, m.id));
      const parent = models.find(o => o.id === m.parent);
      if (m.created) {
        info.append(node("small", [m.created.slice(0,16).replace("T"," ") + " UTC", m.epochs + " epochs",
          m.sequences + " sequences", "loss " + (m.loss?.toFixed(4) ?? "—")].join(" · ")));
        const details = node("details");
        details.append(node("summary", m.parent ? "From " + (parent?.label || m.parent) : "New model"));
        for (const id of m.datasets) details.append(node("small", id + (m.skipped.includes(id) ? " (skipped)" : "")));
        info.append(details);
      }
      info.append(node("small", "Warning " + m.warning.toFixed(3) + " · Alert " + m.alert.toFixed(3)));
      if (!live && activeId) {
        const activate = node("button", "Use live", "activate");
        activate.type = "button";
        activate.onclick = () => activateModel(m);
        actions.append(activate);
      }
      const btn = node("button", "Continue");
      btn.type = "button";
      btn.addEventListener("click", () => {
        $("setup").elements.mode.value = "continue";
        $("base").value = m.id;
        mode();
        $("setup").scrollIntoView({block: "start"});
        $("name").focus();
      });
      actions.append(btn);
    }
    if (!live && m.id.startsWith("run-")) actions.append(deleteButton(m.id, false));
    actions.append(link("Download NPZ", "/api/training/" + m.id, true));
    row.append(info, actions);
    $("models").append(row);
  }
  if (models.some(m => m.id === prev && !m.issue)) $("base").value = prev;
}

function training(data) {
  const j = data.job;
  const key = JSON.stringify([data.active_id, data.models]);
  if (key !== modelKey) {
    models = data.models;
    renderModels(data.active_id);
    modelKey = key;
  }
  if (!switching) {
    const current = models.find(m => m.id === data.active_id);
    $("active-model").textContent = data.active_id ? "Active model · " + (current?.label || data.active_id)
      : "Restart motor-maintenance.service on the Pi to enable model selection.";
  }
  $("model-error").textContent = switchError || data.selection_error || "";
  $("model-error").hidden = !$("model-error").textContent;
  const running = j.state === "running" || j.state === "cancelling";
  $("choices").disabled = running;
  $("cancel").hidden = j.state !== "running";
  $("cancel").disabled = false;
  for (const b of document.querySelectorAll("#models button")) {
    b.disabled = b.classList.contains("activate") ? switching : running;
  }
  $("job").textContent = j.state === "running" ? j.stage + " · " + Math.floor(j.percent) + "%" : j.state;
  document.querySelector("progress").value = j.percent || 0;
  $("epoch").textContent = j.epochs ? j.epoch + " / " + j.epochs : "—";
  $("seq").textContent = j.sequences == null ? "—" : fmt(j.sequences);
  $("loss").textContent = j.loss == null ? "—" : j.loss.toFixed(5);
  const skipped = j.skipped?.length ? " Skipped " + j.skipped.length + " files without usable sequences." : "";
  $("detail").textContent = ({
    idle: "Select one or more recordings. Progress and training loss will appear here.",
    complete: "Saved " + j.name + " · " + j.output?.slice(4,10) + " in the model library." + skipped,
    cancelled: "Training cancelled. Existing models are unchanged.",
    failed: j.error,
    cancelling: "Stopping the training worker…",
    running: j.stage === "Reading CSV" ? "Preparing " + j.file : "Training " + j.name + " on the Pi." + skipped
  })[j.state];
}

async function refresh() {
  clearTimeout(timer);
  if (busy) { pending = true; return; }
  busy = true;
  try {
    if (!recording) training(await api("training"));
    const r = await api("recordings");
    const key = r.files.map(f => f.id).join();
    if (key !== fileKey) {
      files = r.files;
      recording ? renderFiles() : renderChoices();
      fileKey = key;
    }
    if (recording) capture(r);
    notice(error);
  } catch (e) {
    notice(e.message + " Retrying…");
    if (recording) { $("record").disabled = true; $("state").textContent = "Disconnected"; }
    else $("choices").disabled = true;
  } finally {
    busy = false;
    timer = setTimeout(refresh, pending ? 0 : recording ? 1000 : 2000);
    pending = false;
  }
}

async function act(path, data = {}) {
  error = "";
  clearTimeout(timer);
  try { await api(path, data); }
  catch (e) { error = e.message; }
  await refresh();
}

if (recording) {
  $("find").addEventListener("input", renderFiles);
  $("record").onclick = () => {
    $("record").disabled = true;
    act("recordings/" + (active ? "stop" : "start"));
  };
} else {
  $("datasets").onchange = () => { updateCount(); error = ""; };
  for (const radio of $("setup").elements.mode) radio.onchange = mode;
  $("setup").onsubmit = event => {
    event.preventDefault();
    const data = {files: selection(), parent: $("setup").elements.mode.value === "continue" ? $("base").value : null,
                  name: $("name").value.trim(), epochs: Number($("epochs").value)};
    $("choices").disabled = true;
    act("training/start", data);
  };
  $("cancel").onclick = () => {
    $("cancel").disabled = true;
    act("training/cancel");
  };
}
refresh();
