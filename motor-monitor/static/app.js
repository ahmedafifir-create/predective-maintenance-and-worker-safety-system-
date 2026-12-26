(() => {
  const byId = (id) => document.getElementById(id);
  const canvas = byId("score-chart");
  const chart = canvas.getContext("2d");
  const slider = byId("window");
  const followButton = byId("follow");
  const currentZeroButton = byId("current-zero");
  const rangeButtons = [...document.querySelectorAll("[data-range]")];
  const windowSeconds = 5;
  const pollMilliseconds = 2500;
  const utcTime = new Intl.DateTimeFormat("en-GB", {
    timeZone: "UTC", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });
  const utcDate = new Intl.DateTimeFormat("en-GB", { timeZone: "UTC", day: "numeric", month: "short" });
  const palette = {
    score: "#137784", projection: "#6854a5", warning: "#995812", alert: "#a83149",
    grid: "#e3eaf0", axis: "#596d80", marker: "#8191a1", future: "#f7f5fb",
  };
  const sensors = [
    ["temperature", "temperature_c", 1, "°C"],
    ["current", "current_a_dc", 2, "A"],
    ["sound", "sound_relative_db", 1, "dB"],
    ["acceleration", "acceleration_magnitude_m_s2", 2, "m/s²"],
    ["vibration", "vibration_dynamic_rms", 2, "m/s²"],
  ];
  const qualityLabels = {
    missing_sensor: "Missing sensor values",
    invalid_sensor: "Invalid sensor values",
    suspect_acceleration: "Acceleration peak flagged for review",
    suspect_temperature: "Temperature spike flagged for review",
    timestamp_gap: "Sampling gap",
    insufficient_coverage: "Incomplete sample coverage",
    insufficient_sensor_data: "Insufficient usable sensor values",
    temperature_history: "Collecting temperature history",
    lstm_history: "Collecting one minute of feature history",
  };
  const modeLabels = {
    motor_off: "Motor off",
    low_current: "Low current",
    current_out_of_range: "Current out of range",
    running_not_confirmed: "Running not confirmed",
    warming_up: "Collecting history",
    unavailable: "Score unavailable",
  };

  let payload = null;
  let fetchFailed = false;
  let fetchedAt = null;
  let rangeMinutes = 0;
  let series = [];
  let viewStart = null;
  let followLive = true;
  let selectedTime = null;
  let visibleRows = [];
  let chartGeometry = null;
  let measuringZero = false;

  function finite(value) { return typeof value === "number" && Number.isFinite(value); }

  function text(id, value) {
    const element = byId(id);
    if (element.textContent !== value) element.textContent = value;
  }

  function epoch(value) {
    return typeof value === "string" ? Date.parse(value) : NaN;
  }

  function utc(value) {
    const time = typeof value === "number" ? value : epoch(value);
    return finite(time) ? utcTime.format(time) + " UTC" : "";
  }

  function number(value, digits, unit = "") {
    return finite(value) ? value.toFixed(digits) + (unit ? " " + unit : "") : "—";
  }

  function scoreText(score) {
    return number(score, score >= 10 ? 1 : score >= 1 ? 2 : 3);
  }

  function duration(seconds) {
    const rounded = Math.max(0, Math.round(seconds));
    const hours = Math.floor(rounded / 3600);
    const minutes = Math.floor(rounded / 60) % 60;
    const rest = rounded % 60;
    return [hours && hours + " h", minutes && minutes + " min", rest && rest + " s"].filter(Boolean).join(" ") || "0 s";
  }

  function datedUtc(time) {
    return finite(time) ? utcDate.format(time) + " · " + utc(time) : "";
  }

  // The first reading represents a complete five-second window. A preset
  // cannot project more time than the Pi has actually collected.
  function horizonFor(entry) {
    if (!entry || !series.length) return 0;
    const available = (entry.time - series[0].time) / 1000 + windowSeconds;
    const requested = rangeMinutes ? rangeMinutes * 60 : entry.row.run_seconds;
    return Math.min(available, requested || 0, payload.forecast_settings.history_seconds);
  }

  function inView(forecast, horizon, time) {
    if (!["estimated", "beyond_horizon"].includes(forecast?.status)) return forecast;
    const offset = forecast.crossing_offset_seconds;
    if (!finite(offset)) return forecast;
    const eta = forecast.eta_seconds ?? Math.ceil(offset / windowSeconds - 1e-10) * windowSeconds;
    return eta > horizon ? { status: "beyond_horizon" } : {
      ...forecast, status: "estimated", eta_seconds: eta, crossing_utc: new Date(time + eta * 1000).toISOString(),
    };
  }

  function readableFlags(flags) {
    const tokens = Array.isArray(flags) ? flags : typeof flags === "string" ? flags.split(";") : [];
    return tokens.filter(Boolean).map((flag) => qualityLabels[flag] || String(flag).replaceAll("_", " ")).join(" · ");
  }

  function forecastSummary(forecast, horizon) {
    switch (forecast?.status) {
      case "estimated": {
        const at = datedUtc(epoch(forecast.crossing_utc));
        if (!finite(forecast.eta_seconds)) break;
        return { label: `About ${duration(forecast.eta_seconds)}`, detail: at ? `Projected at ${at} if the trend holds.` : "Estimate assumes the recent trend continues." };
      }
      case "reached": return { label: "Threshold reached", detail: "The score is at or above this threshold." };
      case "no_rising_trend": return { label: "No steady rise", detail: "Recent scores do not support a crossing time." };
      case "beyond_horizon": return { label: `Beyond ${duration(horizon)}`, detail: "Projected crossing is outside the forecast window." };
      case "insufficient_history": return { label: "Waiting for history", detail: "Needs one minute of consecutive model scores." };
    }
    return { label: "—", detail: "Waiting for consecutive model scores." };
  }

  function renderCurrentCalibration() {
    const calibration = payload?.current_calibration;
    const adcLive = !fetchFailed && finite(calibration?.sensor_voltage_v);
    const motorLive = payload?.source?.status === "live";
    text("current-sensor-voltage", number(adcLive ? calibration.sensor_voltage_v * 1000 : null, 3, "mV"));
    text("current-zero-voltage", number(finite(calibration?.zero_voltage_v) ? calibration.zero_voltage_v * 1000 : null, 3, "mV"));
    const savedAt = utc(calibration?.calibrated_at_utc);
    byId("current-zero-voltage").title = savedAt ? `Measured at ${savedAt}` : "";
    currentZeroButton.disabled = measuringZero || !adcLive || calibration?.available !== true;
    if (!measuringZero && !byId("current-calibration-status").dataset.type) {
      const message = !adcLive ? "Waiting for INA219 on I²C-1 at 0x40." :
        !motorLive ? "Waiting for live motor status to set zero." : "Turn the motor off before setting zero.";
      calibrationMessage(message);
    }
  }

  function calibrationMessage(message, type = "") {
    byId("current-calibration-status").dataset.type = type;
    text("current-calibration-status", message);
  }

  async function setCurrentZero() {
    if (currentZeroButton.disabled) return;
    measuringZero = true;
    renderCurrentCalibration();
    calibrationMessage("Keep the motor off while measuring zero.");
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch("./api/current-calibration", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: "{}", signal: controller.signal,
      });
      const result = await response.json();
      if (!response.ok) {
        calibrationMessage(result?.error || "Zero calibration is unavailable.", "error");
        return;
      }
      if (!finite(result?.zero_voltage_v)) throw new Error("Missing zero voltage.");
      payload.current_calibration = result;
      calibrationMessage("Zero voltage saved.", "success");
    } catch {
      calibrationMessage("Could not confirm calibration. Check the saved zero voltage before retrying.", "error");
    } finally {
      clearTimeout(timeout);
      measuringZero = false;
      renderCurrentCalibration();
    }
  }

  function renderOverview() {
    const source = payload?.source;
    const status = fetchFailed ? "offline" : source?.status || "waiting";
    byId("source-badge").dataset.source = status;
    const statusLabel = { live: "Live data", stale: "Data stale", waiting: "Waiting for data", offline: "Feed offline" };
    text("source-state", statusLabel[status] || statusLabel.waiting);
    text("source-detail", fetchFailed ? "The local dashboard lost contact with its data feed." : source?.label || "Connecting to the Raspberry Pi sensor feed.");

    const reading = payload?.reading;
    const readingTime = utc(reading?.timestamp_utc || source?.latest_utc);
    const extraAge = fetchFailed && fetchedAt !== null ? Math.max(0, (Date.now() - fetchedAt) / 1000) : 0;
    const age = finite(source?.age_seconds) ? Math.max(0, source.age_seconds + extraAge) : null;
    const live = status === "live";
    text("last-reading", readingTime ? `${live ? "Latest" : "Last received"} ${readingTime}${!live && age !== null ? ` · ${duration(age)} ago` : ""}` : "Waiting for the first reading");
    text("reading-time", !live && readingTime ? "Last received values" : "");
    byId("reading-time").hidden = live || !readingTime;
    byId("reading-cards").dataset.current = String(live && Boolean(reading));
    for (const [id, key, decimals, unit] of sensors) text(id, number(reading?.[key], decimals, unit));
    renderCurrentCalibration();

    text("active-model", fetchFailed ? "Unavailable" : payload?.active_model?.label || "Default model");
    const motor = payload?.motor;
    const mode = motor?.mode;
    const motorOff = mode === "motor_off";
    const scoredState = !modeLabels[mode] && ["Normal", "Warning", "Alert"].includes(motor?.state) ? motor.state : null;
    const condition = live ? scoredState?.toLowerCase() || mode || "waiting" : status;
    byId("condition").dataset.state = condition;
    const motorLabel = live ? scoredState || modeLabels[mode] || "Waiting for score" : statusLabel[status] || statusLabel.waiting;
    text("motor-state", motorLabel);
    const currentScore = live && scoredState && finite(motor?.score);
    const scoreTime = utc(motor?.timestamp_utc);
    text("motor-score", currentScore ? `Reconstruction score ${scoreText(motor.score)}${scoreTime ? ` · ${scoreTime}` : ""}` : "");
    byId("motor-score").hidden = !currentScore;
    const fallback = { stale: "Current motor condition needs fresh sensor readings.", offline: "Current motor condition is unavailable while the feed is offline.", waiting: "Sensor readings and model scores will appear as they arrive." };
    const motorHelp = {
      motor_off: "Scoring pauses while the motor is off.",
      low_current: "Scoring pauses while current is near zero.",
    };
    text("motor-reason", live ? motor?.reason || (scoredState ? "Latest scored sensor window." : motorHelp[mode] || "Collecting enough consecutive sensor windows for the model.") : fallback[status] || fallback.waiting);
    const quality = live ? readableFlags(motor?.quality_flags) : "";
    text("motor-quality", quality);
    byId("motor-quality").hidden = !quality;

    const latest = series.at(-1);
    const horizon = horizonFor(latest);
    const forecastHelp = !live ? "A current estimate needs live scores." : motorOff
      ? "Estimates are paused while the motor is off." : "Waiting for a scored motor window.";
    for (const severity of ["warning", "alert"]) {
      const summary = currentScore
        ? forecastSummary(inView(payload?.forecasts?.[severity], horizon, latest?.time), horizon)
        : { label: "—", detail: forecastHelp };
      text(`${severity}-eta`, summary.label);
      text(`${severity}-detail`, summary.detail);
      text(`${severity}-level`, scoreText(payload?.thresholds?.[severity]));
    }
  }

  function chooseRow(time, follow = false) {
    followLive = follow;
    selectedTime = time;
    renderTimeline();
  }

  function acceptRows(next) {
    const incoming = next.rows.map(row => ({ time: epoch(row.timestamp_utc), row }));
    if (next.incremental) {
      const first = epoch(next.first_utc);
      while (series.length && series[0].time < first) series.shift();
      for (const entry of incoming) series.push(entry);
    } else {
      series = incoming;
    }
  }

  function chartRows() {
    const latest = series.at(-1);
    if (!latest) return [];
    const seconds = horizonFor(latest) || payload.forecast_settings.history_seconds;
    viewStart = Math.max(series[0].time - windowSeconds * 1000, latest.time - seconds * 1000);
    return series.filter(entry => entry.time >= viewStart);
  }

  function canProject(active) {
    return finite(active?.row.score) && (!followLive || (!fetchFailed &&
      payload?.source?.status === "live" && payload.motor?.mode === "scored"));
  }

  function renderTimeline() {
    visibleRows = chartRows();
    const lastIndex = visibleRows.length - 1;
    let index = followLive ? lastIndex : visibleRows.findIndex((entry) => entry.time === selectedTime);
    if (index < 0 && lastIndex >= 0) {
      index = visibleRows.findIndex((entry) => entry.time >= selectedTime);
      if (index < 0) index = lastIndex;
    }
    const active = visibleRows[index];
    const horizon = horizonFor(active);
    const hasFit = canProject(active) && finite(active.row.forecasts?.warning?.score_per_minute);
    const spanText = hasFit
      ? (followLive ? duration(horizon) + " recorded" : "Selected reading") + " · " + duration(horizon) + " projected"
      : active?.row.mode === "motor_off" ? "Forecast paused while the motor is off."
      : "Forecasts match the recorded time shown.";
    text("forecast-span", spanText);
    canvas.setAttribute("aria-label", "Reconstruction score. " + spanText);
    if (active) selectedTime = active.time;
    followButton.setAttribute("aria-pressed", String(followLive));
    text("follow", followLive ? "Following live" : "Follow live");
    for (const button of rangeButtons) button.setAttribute("aria-pressed", String(Number(button.dataset.range) === rangeMinutes));

    byId("selection-control").hidden = !active;
    byId("inspector").hidden = !active;
    byId("chart-empty").hidden = visibleRows.some(({ row }) => finite(row.score));
    const latestMotorOff = visibleRows[lastIndex]?.row.mode === "motor_off";
    text("chart-empty", latestMotorOff ? "No scores in this range. The motor was off at the last reading." : "Waiting for the first model score.");
    if (active) {
      const { row } = active;
      const motorOff = row.mode === "motor_off";
      const selectedState = modeLabels[row.mode] || row.state;
      slider.max = String(lastIndex);
      slider.value = String(index);
      slider.setAttribute("aria-valuetext", `${datedUtc(active.time)}, ${selectedState || "unscored"}`);
      text("selected-time", datedUtc(active.time));
      text("inspector-heading", followLive ? "Latest score window" : "Selected score window");
      const selectedScore = !motorOff && finite(row.score) ? `${scoreText(row.score)} · ${row.state || "Scored"}` : null;
      text("selected-score", selectedScore || (motorOff ? selectedState : "Score unavailable"));
      const flags = readableFlags(row.quality_flags);
      text("selected-reason", [row.reason, flags].filter(Boolean).join(" · "));
      for (const severity of ["warning", "alert"]) {
        const forecast = inView(row.forecasts?.[severity], horizon, active.time);
        text(`selected-${severity}`, canProject(active) ? forecastSummary(forecast, horizon).label : "—");
      }
    }
    drawChart(active);
  }

  function projection(active, horizon, thresholds) {
    const row = active?.row;
    const forecasts = row?.forecasts;
    const fits = [forecasts?.warning, forecasts?.alert];
    const trend = fits.find((fit) => finite(fit?.fitted_score_at_selection) && finite(fit?.score_per_minute));
    if (!canProject(active) || !trend || !finite(horizon) || horizon <= 0) return { samples: [], crossings: [] };

    const samples = [{ time: active.time, score: row.score }];
    const projected = (seconds) => ({
      time: active.time + seconds * 1000,
      score: Math.max(0, trend.fitted_score_at_selection + trend.score_per_minute * seconds / 60),
    });
    // A linear fit needs only a bounded number of points even on a compressed axis.
    const step = Math.max(windowSeconds, horizon / 300);
    if (step > windowSeconds) samples.push(projected(windowSeconds));
    for (let seconds = step; seconds < horizon; seconds += step) samples.push(projected(seconds));
    const zero = -60 * trend.fitted_score_at_selection / trend.score_per_minute;
    if (zero > windowSeconds && zero < horizon) samples.push(projected(zero));
    samples.push(projected(horizon));
    const crossings = [];
    for (const severity of ["warning", "alert"]) {
      const forecast = inView(forecasts[severity], horizon, active.time);
      const offset = forecast?.crossing_offset_seconds;
      const threshold = thresholds[severity];
      if (forecast?.status === "estimated" && finite(offset) && offset > 0 && finite(threshold)) {
        crossings.push({ time: active.time + Math.min(offset, horizon) * 1000, score: threshold, severity });
      }
    }
    const ordered = [...samples, ...crossings].sort((first, second) => first.time - second.time);
    return { samples: ordered, crossings };
  }

  function line(x1, y1, x2, y2, color, width = 1, dash = []) {
    chart.beginPath();
    chart.strokeStyle = color;
    chart.lineWidth = width;
    chart.setLineDash(dash);
    chart.moveTo(x1, y1);
    chart.lineTo(x2, y2);
    chart.stroke();
    chart.setLineDash([]);
  }

  function dot(x, y, radius, fill, stroke) {
    chart.beginPath();
    chart.arc(x, y, radius, 0, Math.PI * 2);
    chart.fillStyle = fill;
    chart.fill();
    if (stroke) {
      chart.strokeStyle = stroke;
      chart.lineWidth = 1.8;
      chart.stroke();
    }
  }

  function drawChart(active = visibleRows.find((entry) => entry.time === selectedTime)) {
    if (!chart) return;
    const { width, height } = canvas.getBoundingClientRect();
    if (width <= 0 || height <= 0) return;
    const ratio = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    chart.setTransform(ratio, 0, 0, ratio, 0, 0);

    const left = 52, right = width - 8, top = 18, bottom = height - 42;
    const thresholds = payload?.thresholds || {};
    const horizon = horizonFor(active);
    const projected = projection(active, horizon, thresholds);
    const first = visibleRows.length ? viewStart : null;
    const last = visibleRows[visibleRows.length - 1]?.time;
    const projectedEnd = projected.samples[projected.samples.length - 1]?.time;
    const end = finite(first) ? Math.max(last, projectedEnd ?? last, first + windowSeconds * 1000) : null;
    const x = (time) => finite(end) ? left + (time - first) / (end - first) * (right - left) : left;
    chartGeometry = finite(last) ? { x, firstX: x(first), lastX: x(last) } : null;

    const reference = Math.max(thresholds.alert || 0, thresholds.warning || 0) || 1;
    const peak = visibleRows.reduce((max, entry) => finite(entry.row.score) ? Math.max(max, entry.row.score) : max,
      projected.samples.reduce((max, sample) => Math.max(max, sample.score), reference));
    const compressed = peak > 9 * reference;
    const transform = (score) => compressed ? Math.log1p(Math.max(0, score) / reference) : Math.max(0, score);
    const inverse = (amount) => compressed ? reference * Math.expm1(amount) : amount;
    const maxY = transform(peak) * 1.06;
    const y = (score) => bottom - transform(score) / maxY * (bottom - top);

    if (projectedEnd > last) {
      chart.fillStyle = palette.future;
      chart.fillRect(x(last), top, x(projectedEnd) - x(last), bottom - top);
    }
    chart.font = '11px "Segoe UI", system-ui, sans-serif';
    chart.textAlign = "right";
    chart.textBaseline = "middle";
    for (let tick = 0; tick <= 4; tick += 1) {
      const tickY = bottom - (bottom - top) * tick / 4;
      line(left, tickY, right, tickY, palette.grid);
      chart.fillStyle = palette.axis;
      chart.fillText(scoreText(inverse(maxY * tick / 4)), left - 6, tickY);
    }
    if (compressed) {
      chart.textAlign = "left";
      chart.fillText("Compressed scale", left, 7);
    }
    if (finite(end)) {
      const divisions = width < 480 ? 2 : width < 800 ? 4 : 6;
      const showDates = utcDate.format(first) !== utcDate.format(end);
      for (let tick = 0; tick <= divisions; tick += 1) {
        const time = first + (end - first) * tick / divisions;
        chart.textAlign = tick === 0 ? "left" : tick === divisions ? "right" : "center";
        chart.fillStyle = palette.axis;
        const clock = utcTime.format(time);
        chart.fillText(end - first >= 7200000 ? clock.slice(0, 5) : clock, x(time), bottom + 12);
        if (showDates) chart.fillText(utcDate.format(time), x(time), bottom + 27);
      }
      if (!showDates) {
        chart.textAlign = "center";
        chart.fillText(utcDate.format(first) + " UTC", (left + right) / 2, bottom + 27);
      } else {
        chart.textAlign = "right";
        chart.fillText("UTC", left - 6, bottom + 27);
      }
    }

    for (const severity of ["warning", "alert"]) {
      const threshold = thresholds[severity];
      if (finite(threshold)) line(left, y(threshold), right, y(threshold), palette[severity], 1.25, [3, 4]);
    }
    chart.beginPath();
    chart.strokeStyle = palette.score;
    chart.lineWidth = 1.9;
    chart.lineJoin = "round";
    let previousTime = null;
    for (const { time, row } of visibleRows) {
      if (!finite(row.score)) {
        previousTime = null;
        continue;
      }
      if (previousTime !== null && time - previousTime <= windowSeconds * 1500) {
        chart.lineTo(x(time), y(row.score));
      } else {
        chart.moveTo(x(time), y(row.score));
      }
      previousTime = time;
    }
    chart.stroke();
    // Coalesce warning dots sharing a horizontal pixel, preserving the highest score.
    const markers = new Map();
    for (const { time, row } of visibleRows) {
      if (!finite(row.score) || !["Warning", "Alert"].includes(row.state)) continue;
      const column = Math.round(x(time));
      const old = markers.get(column);
      if (!old || row.score > old.score) markers.set(column, row);
    }
    for (const [column, row] of markers) dot(column, y(row.score), 2.6, palette[row.state.toLowerCase()]);

    if (projected.samples.length) {
      chart.beginPath();
      chart.strokeStyle = palette.projection;
      chart.lineWidth = 2;
      chart.setLineDash([7, 5]);
      const [anchor, ...tail] = projected.samples;
      chart.moveTo(x(anchor.time), y(anchor.score));
      for (const sample of tail) chart.lineTo(x(sample.time), y(sample.score));
      chart.stroke();
      chart.setLineDash([]);
      for (const crossing of projected.crossings) dot(x(crossing.time), y(crossing.score), 4.5, "#fff", palette[crossing.severity]);
    }
    if (active) {
      const px = x(active.time);
      line(px, top, px, bottom, palette.marker, 1, [2, 4]);
      if (finite(active.row.score)) dot(px, y(active.row.score), 4.6, palette.score, "#fff");
    }
  }

  async function refresh() {
    const controller = new AbortController();
    const cursor = series.at(-1)?.row.timestamp_utc;
    const timeout = setTimeout(() => controller.abort(), cursor ? 7000 : 20000);
    try {
      const url = "./api/live" + (cursor ? "?after=" + encodeURIComponent(cursor) : "");
      const response = await fetch(url, { cache: "no-store", signal: controller.signal });
      if (!response.ok) throw new Error("The data feed did not respond.");
      const next = await response.json();
      if (!next?.source || !Array.isArray(next.rows)) throw new Error("Unexpected data feed response.");
      acceptRows(next);
      payload = next;
      fetchedAt = Date.now();
      fetchFailed = false;
    } catch {
      fetchFailed = true;
    } finally {
      clearTimeout(timeout);
      renderOverview();
      renderTimeline();
      setTimeout(refresh, pollMilliseconds);
    }
  }

  canvas.addEventListener("click", (event) => {
    const position = event.clientX - canvas.getBoundingClientRect().left;
    if (!chartGeometry || position < chartGeometry.firstX - 0.5 || position > chartGeometry.lastX + 0.5) return;
    let nearest = visibleRows[0];
    for (const entry of visibleRows) {
      if (Math.abs(chartGeometry.x(entry.time) - position) < Math.abs(chartGeometry.x(nearest.time) - position)) nearest = entry;
    }
    chooseRow(nearest.time);
  });
  currentZeroButton.addEventListener("click", setCurrentZero);
  slider.addEventListener("input", () => {
    const entry = visibleRows[Number(slider.value)];
    if (entry) chooseRow(entry.time);
  });
  followButton.addEventListener("click", () => chooseRow(selectedTime, !followLive));
  for (const button of rangeButtons) button.addEventListener("click", () => {
    rangeMinutes = Number(button.dataset.range);
    renderOverview();
    renderTimeline();
  });
  if (typeof ResizeObserver !== "undefined") new ResizeObserver(() => drawChart()).observe(canvas);
  else window.addEventListener("resize", () => drawChart());
  renderTimeline();
  refresh();
})();
