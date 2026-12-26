(() => {
  const byId = (id) => document.getElementById(id);
  const canvas = byId("history-chart");
  const chart = canvas.getContext("2d");
  const startInput = byId("history-start");
  const endInput = byId("history-end");
  const download = byId("history-download");
  const focus = byId("history-focus");
  const table = byId("history-table");
  const presets = [...document.querySelectorAll("[data-minutes]")];
  const minute = 60000;
  const windowMs = 5000;
  const pageSize = 20;
  const forecastHorizon = 120;
  const maxExportMinutes = 15;
  const dateTime = new Intl.DateTimeFormat("en-GB", {
    timeZone: "UTC", year: "numeric", month: "short", day: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });
  const clock = new Intl.DateTimeFormat("en-GB", {
    timeZone: "UTC", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
  const clockSeconds = new Intl.DateTimeFormat("en-GB", {
    timeZone: "UTC", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });
  const clockDate = new Intl.DateTimeFormat("en-GB", {
    timeZone: "UTC", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
  const statusStyles = {
    normal: ["Normal", "#187052"],
    warning: ["Warning", "#995812"],
    alert: ["Alert", "#a83149"],
    motor_off: ["Motor off", "#53677b"],
    unscored: ["Unscored", "#6854a5"],
  };
  const modeLabels = {
    low_current: "Confirming run",
    current_out_of_range: "Current out of range",
    running_not_confirmed: "Running not confirmed",
    warming_up: "Collecting history",
    unavailable: "Score unavailable",
  };
  const sensorFields = [
    ["temperature", "temperature_c", 1, "°C"],
    ["current", "current_a_dc", 3, "A"],
    ["sound", "sound_relative_db", 1, "dB"],
    ["acceleration", "acceleration_magnitude_m_s2", 2, "m/s²"],
    ["vibration", "vibration_dynamic_rms", 3, "m/s²"],
  ];

  let rows = [];
  let activeRequest = null;
  let activeIndex = -1;
  let page = 0;
  let geometry = null;
  let syncing = false;

  function finite(value) {
    return typeof value === "number" && Number.isFinite(value);
  }

  function displayNumber(value, digits) {
    return finite(value) ? value.toFixed(digits) : "—";
  }

  function displayScore(value) {
    return displayNumber(value, value >= 10 ? 1 : value >= 1 ? 2 : 3);
  }

  function formatUtc(time) {
    return dateTime.format(time) + " UTC";
  }

  function duration(value) {
    const seconds = Math.max(0, Math.round(value));
    const minutes = Math.floor(seconds / 60);
    const rest = seconds % 60;
    if (!minutes) return rest + " s";
    return minutes + " min" + (rest ? " " + rest + " s" : "");
  }

  function inputToTime(input) {
    return input.value ? Date.parse(input.value + "Z") : NaN;
  }

  function range() {
    const start = inputToTime(startInput);
    const end = inputToTime(endInput);
    if (!finite(start) || !finite(end)) throw new Error("Choose a start and end time in UTC.");
    if (end <= start) throw new Error("Choose an end time after the start time.");
    if (end - start > 1440 * minute) throw new Error("History can be loaded for up to 24 hours at a time.");
    return { start, end };
  }

  function rangeUrl(path, { start, end }) {
    const query = new URLSearchParams({
      start: new Date(start).toISOString(),
      end: new Date(end).toISOString(),
    });
    return path + "?" + query.toString();
  }

  function syncDownload() {
    const note = byId("history-download-note");
    download.hidden = true;
    download.removeAttribute("href");
    note.textContent = "Choose a range of 15 minutes or less to download training data.";
    try {
      const selected = range();
      if (selected.end - selected.start > maxExportMinutes * minute) return;
      download.href = rangeUrl("./api/history/training.csv", selected);
      download.hidden = false;
      note.textContent = "The training CSV includes saved sensor samples and model outputs for this range.";
    } catch {
      // Keep the download unavailable when the current inputs do not describe a range.
    }
  }

  function setPreset(minutes) {
    const end = Math.floor(Date.now() / 1000) * 1000;
    startInput.value = new Date(end - minutes * minute).toISOString().slice(0, 19);
    endInput.value = new Date(end).toISOString().slice(0, 19);
    for (const preset of presets) {
      preset.setAttribute("aria-pressed", String(Number(preset.dataset.minutes) === minutes));
    }
  }

  function message(text, type = "info") {
    const banner = byId("history-message");
    banner.textContent = text;
    banner.dataset.type = type;
  }

  async function refreshSync() {
    if (syncing) return;
    syncing = true;
    const banner = byId("history-sync");
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 6000);
    try {
      const response = await fetch("./api/history/sync", { cache: "no-store", signal: controller.signal });
      if (!response.ok) throw new Error();
      const { pending_batches: pending, supabase_configured: configured, dropped_samples: dropped } = await response.json();
      if (typeof configured !== "boolean" || !finite(pending)) throw new Error();
      let detail = "Local recording · Supabase setup required";
      let state = "local";
      if (configured) {
        state = pending > 0 ? "pending" : "current";
        detail = pending > 0 ? pending.toLocaleString() + (pending === 1 ? " batch awaiting upload" : " batches awaiting upload") : "Supabase uploads up to date";
      }
      if (dropped > 0) {
        state = "dropped";
        detail += " · " + dropped.toLocaleString() + (dropped === 1 ? " sample dropped" : " samples dropped");
      }
      if (banner.textContent !== detail) banner.textContent = detail;
      banner.dataset.sync = state;
    } catch {
      banner.textContent = "Upload status unavailable";
      banner.dataset.sync = "local";
    } finally {
      clearTimeout(timeout);
      syncing = false;
    }
  }

  function status(row) {
    if (row.mode === "motor_off") return "motor_off";
    const code = String(row.state || "").toLowerCase();
    return Object.hasOwn(statusStyles, code) ? code : "unscored";
  }

  function setState(element, row) {
    const code = status(row);
    element.dataset.status = code;
    element.textContent = code === "unscored" ? modeLabels[row.mode] || statusStyles.unscored[0] : statusStyles[code][0];
  }

  function estimateLabel(estimate, includeTime = false) {
    switch (estimate?.status) {
      case "estimated": {
        if (!finite(estimate.eta_seconds)) return "—";
        const label = "About " + duration(estimate.eta_seconds);
        const crossingTime = Date.parse(estimate.crossing_utc);
        return includeTime && finite(crossingTime) ? label + " · " + formatUtc(crossingTime) : label;
      }
      case "reached": return "Threshold reached";
      case "no_rising_trend": return "No steady rise";
      case "beyond_horizon": return "Beyond 2 min";
      case "insufficient_history": return "Awaiting enough scores";
      default: return "—";
    }
  }

  function renderSelected() {
    const row = rows[activeIndex];
    byId("history-selected-time").textContent = [formatUtc(row.time), row.model?.label].filter(Boolean).join(" · ");
    setState(byId("history-selected-state"), row);
    byId("history-selected-score").textContent = displayScore(row.score);
    for (const level of ["warning", "alert"]) {
      byId("history-" + level + "-level").textContent = displayScore(row.thresholds[level]);
      byId("history-selected-" + level).textContent = finite(row.score) ? estimateLabel(row.forecasts?.[level], true) : "—";
    }
    const reason = byId("history-selected-reason");
    reason.textContent = row.reason || "";
    reason.hidden = !row.reason;

    const flags = Array.isArray(row.quality_flags) ? row.quality_flags : String(row.quality_flags || "").split(";");
    const quality = byId("history-selected-quality");
    quality.textContent = flags.filter(Boolean).map((flag) => String(flag).replaceAll("_", " ")).join(" · ");
    quality.hidden = !quality.textContent;

    for (const [id, field, digits, unit] of sensorFields) {
      const value = row.reading?.[field];
      byId("history-" + id).textContent = finite(value) ? displayNumber(value, digits) + " " + unit : "—";
    }
  }

  function renderTable() {
    const fragment = document.createDocumentFragment();
    const first = rows.length - 1 - page * pageSize;
    for (let index = first; index >= Math.max(0, first - pageSize + 1); index--) {
      const row = rows[index];
      const element = document.createElement("tr");
      element.dataset.selected = String(index === activeIndex);
      const time = element.insertCell();
      const select = document.createElement("button");
      select.type = "button";
      select.className = "history-row-button";
      select.dataset.index = index;
      select.setAttribute("aria-pressed", element.dataset.selected);
      select.textContent = dateTime.format(row.time);
      time.append(select);

      const statusChip = document.createElement("span");
      statusChip.className = "history-state";
      setState(statusChip, row);
      element.insertCell().append(statusChip);
      element.insertCell().textContent = displayScore(row.score);
      for (const level of ["warning", "alert"]) {
        element.insertCell().textContent = finite(row.score) ? estimateLabel(row.forecasts?.[level]) : "—";
      }
      element.insertCell().textContent = displayNumber(row.reading?.current_a_dc, 3);
      element.insertCell().textContent = displayNumber(row.reading?.temperature_c, 1);
      fragment.append(element);
    }
    table.replaceChildren(fragment);
    const pages = Math.ceil(rows.length / pageSize);
    byId("history-page").textContent = (page + 1) + " of " + pages;
    byId("history-prev").disabled = page === 0;
    byId("history-next").disabled = page + 1 >= pages;
  }

  function selectWindow(index) {
    activeIndex = index;
    page = Math.floor((rows.length - 1 - index) / pageSize);
    renderSelected();
    renderTable();
    drawChart();
  }

  function circle(x, y, radius, fill, stroke = null) {
    chart.beginPath();
    chart.arc(x, y, radius, 0, 2 * Math.PI);
    chart.fillStyle = fill;
    chart.fill();
    if (stroke) {
      chart.strokeStyle = stroke;
      chart.lineWidth = 1.5;
      chart.stroke();
    }
  }

  function projection(row) {
    if (!finite(row.score)) return [];
    const trend = [row.forecasts?.warning, row.forecasts?.alert].find(
      (value) => finite(value?.fitted_score_at_selection) && finite(value?.score_per_minute),
    );
    if (!trend) return [];
    const points = [[row.time, row.score]];
    for (let seconds = 5; seconds <= forecastHorizon; seconds += 5) {
      points.push([row.time + seconds * 1000, Math.max(0, trend.fitted_score_at_selection + trend.score_per_minute * seconds / 60)]);
    }
    return points;
  }

  function drawChart() {
    if (!chart || !rows.length || !canvas.clientWidth) return;
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    const scale = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
    chart.setTransform(scale, 0, 0, scale, 0, 0);

    const selected = rows[activeIndex];
    const thresholds = selected.thresholds;
    const focusOnWindow = focus.getAttribute("aria-pressed") === "true";
    const projected = projection(selected);
    const projectionEnd = projected.length ? projected[projected.length - 1][0] : selected.time;
    const start = focusOnWindow ? selected.time - minute : rows[0].time - windowMs;
    const end = focusOnWindow ? selected.time + forecastHorizon * 1000 : Math.max(rows[rows.length - 1].time, projectionEnd);
    const visible = rows.filter((row) => row.time >= start && row.time <= end);
    const left = 48;
    const right = width - 12;
    const top = 12;
    const bottom = height - 53;
    const bandTop = height - 43;
    const x = (time) => left + (time - start) / (end - start) * (right - left);

    const reference = visible.reduce((peak, row) => Math.max(peak, row.thresholds.alert || 0), 1);
    const observedPeak = visible.reduce((peak, row) => finite(row.score) ? Math.max(peak, row.score) : peak, reference);
    const peak = projected.reduce((max, point) => Math.max(max, point[1]), observedPeak) * 1.1;
    const compress = peak > reference * 4;
    const scoreAxis = (score) => compress ? Math.log1p(Math.max(0, score) / reference) : Math.max(0, score);
    const maxY = scoreAxis(peak);
    const y = (score) => bottom - scoreAxis(score) / maxY * (bottom - top);
    geometry = { left, right, start, end };

    chart.font = "11px Segoe UI, sans-serif";
    chart.textBaseline = "middle";
    chart.textAlign = "right";
    chart.lineWidth = 1;
    for (let index = 0; index <= 4; index++) {
      const level = maxY * index / 4;
      const score = compress ? Math.expm1(level) * reference : level;
      const position = top + (1 - index / 4) * (bottom - top);
      chart.fillStyle = "#53677b";
      chart.fillText(displayScore(score), left - 6, position);
      chart.strokeStyle = "#e3eaf0";
      chart.beginPath();
      chart.moveTo(left, position);
      chart.lineTo(right, position);
      chart.stroke();
    }
    for (const level of ["warning", "alert"]) {
      if (!finite(thresholds[level])) continue;
      chart.strokeStyle = statusStyles[level][1];
      chart.setLineDash([2, 4]);
      chart.beginPath();
      let value = visible[0]?.thresholds[level] ?? thresholds[level];
      chart.moveTo(left, y(value));
      for (const row of visible) {
        if (row.thresholds[level] === value) continue;
        const boundary = Math.max(left, x(row.time - windowMs));
        chart.lineTo(boundary, y(value));
        value = row.thresholds[level];
        chart.moveTo(boundary, y(value));
      }
      chart.lineTo(right, y(value));
      chart.stroke();
    }
    chart.setLineDash([]);

    chart.strokeStyle = "#137784";
    chart.lineWidth = 1.6;
    chart.beginPath();
    let previousTime = null;
    for (const row of visible) {
      if (!finite(row.score)) {
        previousTime = null;
        continue;
      }
      const horizontal = x(row.time);
      const vertical = y(row.score);
      if (previousTime !== null && row.time - previousTime <= 1.5 * windowMs) {
        chart.lineTo(horizontal, vertical);
      } else {
        chart.moveTo(horizontal - 1, vertical);
        chart.lineTo(horizontal, vertical);
      }
      previousTime = row.time;
    }
    chart.stroke();

    if (projected.length) {
      chart.strokeStyle = "#6854a5";
      chart.lineWidth = 2;
      chart.setLineDash([5, 4]);
      chart.beginPath();
      chart.moveTo(x(selected.time), y(selected.score));
      for (const [time, score] of projected.slice(1)) chart.lineTo(x(time), y(score));
      chart.stroke();
      chart.setLineDash([]);
      for (const level of ["warning", "alert"]) {
        const estimate = selected.forecasts?.[level];
        const offset = estimate?.crossing_offset_seconds;
        if (estimate?.status === "estimated" && finite(offset) && offset > 0 && offset <= forecastHorizon && finite(thresholds[level])) {
          circle(x(selected.time + offset * 1000), y(thresholds[level]), 4, "#fff", statusStyles[level][1]);
        }
      }
    }

    for (const code of ["unscored", "motor_off", "normal", "warning", "alert"]) {
      chart.fillStyle = statusStyles[code][1];
      for (const row of visible) {
        if (status(row) !== code) continue;
        const startX = x(Math.max(start, row.time - windowMs));
        const endX = x(row.time);
        chart.fillRect(startX, bandTop, Math.max(.4, endX - startX), 7);
      }
    }

    const marker = x(selected.time);
    chart.strokeStyle = "#8191a1";
    chart.lineWidth = 1;
    chart.setLineDash([3, 3]);
    chart.beginPath();
    chart.moveTo(marker, top);
    chart.lineTo(marker, bandTop + 7);
    chart.stroke();
    chart.setLineDash([]);
    if (finite(selected.score)) circle(marker, y(selected.score), 4.5, "#137784", "#fff");

    const spansDates = new Date(start).toISOString().slice(0, 10) !== new Date(end).toISOString().slice(0, 10);
    const tickClock = end - start <= 3 * minute ? clockSeconds : clock;
    const tickFormatter = spansDates && width >= 540 ? clockDate : tickClock;
    const divisions = width < 540 ? 2 : 4;
    chart.fillStyle = "#53677b";
    for (let index = 0; index <= divisions; index++) {
      const time = start + (end - start) * index / divisions;
      chart.textAlign = index === 0 ? "left" : index === divisions ? "right" : "center";
      chart.fillText(tickFormatter.format(time), x(time), height - 17);
    }
  }

  async function loadHistory() {
    activeRequest?.abort();
    const controller = new AbortController();
    activeRequest = controller;
    const results = byId("history-results");
    results.hidden = true;
    geometry = null;
    syncDownload();
    try {
      const selected = range();
      message("Loading saved history…");
      const response = await fetch(rangeUrl("./api/history", selected), { cache: "no-store", signal: controller.signal });
      const data = await response.json().catch(() => null);
      if (!response.ok || !Array.isArray(data?.rows)) throw new Error(data?.error || "Saved history is temporarily unavailable.");
      if (activeRequest !== controller) return;
      rows = data.rows.map((row) => ({ ...row, thresholds: row.thresholds || data.thresholds || {}, time: Date.parse(row.timestamp_utc) }))
        .filter((row) => finite(row.time)).sort((first, second) => first.time - second.time);
      if (!rows.length) {
        message("No saved motor windows were found in this range. Try another time range.", "empty");
        return;
      }

      let detail = rows.length.toLocaleString() + " saved windows.";
      if (data.source === "local") detail += " Showing history saved on the Raspberry Pi.";
      if (data.source === "supabase") detail += " Showing history saved in Supabase.";
      if (data.source === "local+supabase") detail += " Showing history from the Raspberry Pi and Supabase.";
      if (data.has_more) detail += " The result limit was reached. Use a shorter range to review every window.";
      message(detail);
      byId("history-chart-empty").hidden = rows.some((row) => finite(row.score));
      results.hidden = false;
      focus.setAttribute("aria-pressed", "false");
      focus.textContent = "Focus on selected window";
      selectWindow(rows.length - 1);
    } catch (error) {
      if (activeRequest === controller && error.name !== "AbortError") {
        const detail = error instanceof TypeError ? "Could not contact saved history. Try loading again." : error.message;
        message(detail, "error");
      }
    } finally {
      if (activeRequest === controller) activeRequest = null;
    }
  }

  byId("preview-cloud").onclick = async () => {
    const output = byId("cloud-result");
    const button = byId("preview-cloud");
    button.disabled = true;
    output.textContent = "Checking Supabase…";
    try {
      const selected = range();
      const times = {start: new Date(selected.start).toISOString(), end: new Date(selected.end).toISOString()};
      const preview = await removalRequest("/api/history/cloud-preview", times);
      const summary = preview.batches + " batches and " + preview.scores + " scores from " +
        formatUtc(selected.start) + " to " + formatUtc(selected.end);
      output.textContent = "Cloud preview · " + summary;
      if (preview.batches || preview.scores) {
        confirmRemoval("Delete cloud records?", summary + ". Only the cloud copies will be removed. This cannot be undone.",
          "/api/history/cloud-delete", {...times, revision: preview.revision}, result => {
            output.textContent = "Supabase removed " + result.batches + " batches and " + result.scores + " scores. Local records are retained.";
            loadHistory();
          });
      }
    } catch (error) {
      output.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  };

  for (const preset of presets) {
    preset.addEventListener("click", () => {
      setPreset(Number(preset.dataset.minutes));
      loadHistory();
    });
  }
  for (const input of [startInput, endInput]) {
    input.addEventListener("input", () => {
      for (const preset of presets) preset.setAttribute("aria-pressed", "false");
      syncDownload();
    });
  }

  byId("history-range").addEventListener("submit", (event) => {
    event.preventDefault();
    loadHistory();
  });
  byId("history-prev").addEventListener("click", () => {
    page--;
    renderTable();
  });
  byId("history-next").addEventListener("click", () => {
    page++;
    renderTable();
  });
  table.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-index]");
    if (!button) return;
    selectWindow(Number(button.dataset.index));
    table.querySelector('[aria-pressed="true"]')?.focus({ preventScroll: true });
  });
  focus.addEventListener("click", () => {
    const enabled = focus.getAttribute("aria-pressed") !== "true";
    focus.setAttribute("aria-pressed", String(enabled));
    focus.textContent = enabled ? "Show entire range" : "Focus on selected window";
    drawChart();
  });
  canvas.addEventListener("click", (event) => {
    if (!geometry) return;
    const { left, right, start, end } = geometry;
    const position = Math.min(right, Math.max(left, event.clientX - canvas.getBoundingClientRect().left));
    const time = start + (position - left) / (right - left) * (end - start);
    let index = activeIndex;
    rows.forEach((row, candidate) => {
      if (row.time >= start && row.time <= end && Math.abs(row.time - time) < Math.abs(rows[index].time - time)) index = candidate;
    });
    selectWindow(index);
  });

  if (window.ResizeObserver) new ResizeObserver(drawChart).observe(canvas);
  else window.addEventListener("resize", drawChart);

  setPreset(15);
  loadHistory();
  refreshSync();
  setInterval(refreshSync, 15000);
})();
