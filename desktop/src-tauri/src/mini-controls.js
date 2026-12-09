// Desktop-only presentation state. No preferences, graph data or custom
// thresholds are sent back to the server or written outside this WebView.
function installOwletMiniControls(windows) {
  const el = id => document.getElementById(id);
  const metrics = {
    oxygen: {title: "Oxygen", unit: "%"},
    heart_rate: {title: "Heart rate", unit: " bpm"},
    battery: {title: "Battery", unit: "%"},
  };
  const fields = [
    ["oxygenLow", "Oxygen below (%)", "oxygen", 100, (v, n) => v < n],
    ["heartLow", "Heart rate below (bpm)", "heart_rate", 300, (v, n) => v < n],
    ["heartHigh", "Heart rate above (bpm)", "heart_rate", 300, (v, n) => v > n],
    ["batteryLow", "Battery below (%)", "battery", 100, (v, n) => v < n],
  ];
  const search = new URLSearchParams(location.search);
  const storageKey = "owlet-mini-prefs/v1:" + JSON.stringify([
    search.get("account") || sessionStorage.getItem("owletViewAccount") || "only-account",
    search.get("device") || "only-selected-sock",
  ]);
  const show = Object.keys(metrics);
  let prefs = {shown: show, notices: true, thresholds: {}};
  try {
    const raw = JSON.parse(localStorage.getItem(storageKey) || "null");
    if (raw) {
      const shown = show.filter(k => Array.isArray(raw.shown) && raw.shown.includes(k));
      if (shown.length) prefs.shown = shown;
      prefs.notices = raw.notices !== false;
      for (const [key, , , max] of fields) {
        const n = raw.thresholds?.[key];
        if (Number.isFinite(n) && n >= 1 && n <= max) prefs.thresholds[key] = n;
      }
    }
  } catch (_) { /* no persisted preference */ }

  const dialog = el("miniPanel");
  const tiles = el("miniTiles");
  let current = null, latest = null, trigger = null, screen = "dashboard";
  let points = [];
  const windowMs = 15 * 60 * 1000;
  function apply() {
    for (const item of tiles.querySelectorAll("[data-metric]")) {
      item.hidden = !prefs.shown.includes(item.dataset.metric);
      const metric = item.dataset.metric;
      const flagged = fields.some(([key, , field, , compare]) => field === metric && current &&
        Number.isFinite(current[field]) && Number.isFinite(prefs.thresholds[key]) &&
        compare(current[field], prefs.thresholds[key]));
      if (flagged) item.dataset.flagged = "";
      else delete item.dataset.flagged;
    }
    el("miniAlert").hidden = !prefs.notices;
    const flags = fields.filter(([key, , field, , compare]) => current &&
      Number.isFinite(current[field]) && Number.isFinite(prefs.thresholds[key]) &&
      compare(current[field], prefs.thresholds[key]));
    const text = flags.length ? "Custom threshold: " + [...new Set(flags.map(f => metrics[f[2]].title))].join(", ") : "";
    el("miniRule").hidden = flags.length === 0;
    if (el("miniRule").textContent !== text) el("miniRule").textContent = text;
  }

  function back() {
    if (screen === "dashboard") return false;
    screen = "dashboard";
    dialog.hidden = true;
    el("miniOverview").hidden = false;
    dialog.replaceChildren();
    if (trigger?.isConnected && !trigger.hidden) trigger.focus();
    else el("miniSettings")?.focus();
    return true;
  }
  window.owletMiniBack = back;
  function panel(name, title, source) {
    screen = name;
    trigger = source;
    el("miniOverview").hidden = true;
    dialog.hidden = false;
    dialog.innerHTML = '<div class="mini-panel-head"><button type="button" class="mini-icon" aria-label="Back to Mini Mode">←</button><b></b></div>';
    dialog.querySelector("b").textContent = title;
    const button = dialog.querySelector("button");
    button.addEventListener("click", back);
    button.focus();
  }

  function settings(source) {
    panel("settings", "Mini Mode settings", source);
    const form = document.createElement("form");
    form.className = "mini-preferences";
    const list = document.createElement("fieldset");
    list.innerHTML = "<legend>Show on the card</legend>";
    for (const k of show.concat("notices")) {
      const label = document.createElement("label");
      const input = document.createElement("input");
      input.type = "checkbox";
      input.name = k;
      input.checked = k === "notices" ? prefs.notices : prefs.shown.includes(k);
      label.append(input, k === "notices" ? "Dashboard alerts" : metrics[k].title);
      list.append(label);
    }
    form.append(list);
    const numbers = document.createElement("fieldset");
    numbers.innerHTML = "<legend>Custom visual thresholds</legend>";
    for (const [k, labelText, , max] of fields) {
      const label = document.createElement("label");
      label.textContent = labelText;
      const input = document.createElement("input");
      input.name = k;
      input.type = "number";
      input.min = "1";
      input.max = String(max);
      input.step = "any";
      input.placeholder = "Off";
      if (Number.isFinite(prefs.thresholds[k])) input.value = prefs.thresholds[k];
      label.append(input);
      numbers.append(label);
    }
    form.append(numbers);
    const hint = document.createElement("small");
    hint.textContent = "Leave blank to disable. Custom thresholds highlight fresh readings here and don't change Owlet's alerts.";
    form.append(hint);
    const save = document.createElement("button");
    save.type = "submit";
    save.textContent = "Save";
    save.className = "mini-icon";
    const error = document.createElement("p");
    error.className = "mini-form-error";
    error.setAttribute("role", "alert");
    form.append(error, save);
    form.addEventListener("submit", event => {
      event.preventDefault();
      const next = {shown: show.filter(k => form.elements[k].checked), notices: form.elements.notices.checked, thresholds: {}};
      for (const [k] of fields) {
        if (form.elements[k].value !== "") next.thresholds[k] = form.elements[k].valueAsNumber;
      }
      if (!next.shown.length) {
        error.textContent = "Keep at least one measurement visible.";
        return;
      }
      if (next.thresholds.heartLow >= next.thresholds.heartHigh) {
        error.textContent = "The lower heart-rate threshold must be below the upper threshold.";
        return;
      }
      prefs = next;
      try { localStorage.setItem(storageKey, JSON.stringify(prefs)); } catch (_) { /* use for this visit */ }
      apply();
      back();
    });
    dialog.append(form);
  }

  function graph(metric, source) {
    panel(metric, metrics[metric].title + " · Live", source);
    const text = document.createElement("p");
    text.id = "miniGraphStatus";
    text.className = "mini-graph-status";
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.id = "miniChart";
    svg.setAttribute("viewBox", "0 0 300 84");
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", "Live line graph of " + metrics[metric].title.toLowerCase());
    dialog.append(text, svg);
    draw();
  }

  function draw() {
    if (!metrics[screen]) return;
    const svg = el("miniChart");
    const now = Date.now();
    if (!svg) return;
    const recent = points.filter(p => p.at >= now - windowMs && Number.isFinite(p[screen]));
    const text = el("miniGraphStatus");
    text.textContent = current && Number.isFinite(current[screen])
      ? current[screen] + metrics[screen].unit + " · Collected while Mini is open"
      : "No recent reading · Chart pauses when the sock stops reporting";
    svg.replaceChildren();
    if (!recent.length) return;
    const create = tag => document.createElementNS(svg.namespaceURI, tag);
    const min = Math.min(...recent.map(p => p[screen]));
    const high = Math.max(...recent.map(p => p[screen]));
    const y = v => 74 - ((v - min + 0.5) / (high - min + 1)) * 64;
    // Grow the time scale with this visit; use wall time to preserve gaps.
    const end = Math.max(recent[0].at + 60000, now);
    const start = Math.max(now - windowMs, recent[0].at);
    const x = t => 4 + (t - start) * 292 / (end - start);
    const path = create("path");
    path.setAttribute("d", recent.map((p, i) =>
      (i && p.segment === recent[i - 1].segment && p.at - recent[i - 1].at <= 30000 ? "L" : "M") +
      x(p.at).toFixed(1) + " " + y(p[screen]).toFixed(1)).join(" "));
    path.setAttribute("class", "mini-chart-line");
    const last = recent[recent.length - 1];
    const dot = create("circle");
    dot.setAttribute("cx", x(last.at));
    dot.setAttribute("cy", y(last[screen]));
    dot.setAttribute("r", "3");
    dot.setAttribute("class", "mini-chart-dot");
    svg.append(path, dot);
  }

  let segment = 0;
  document.addEventListener("owlet-mini-sample", event => {
    const row = event.detail?.reading;
    const at = Date.parse(row?.recorded_at);
    current = event.detail?.live && Number.isFinite(at) ? row : null;
    if (!current && latest) segment++;
    if (current && (!latest || latest !== at) && (!points.length || at > points[points.length - 1].at)) {
      points.push({at, segment, oxygen: row.oxygen, heart_rate: row.heart_rate, battery: row.battery});
    }
    latest = current ? at : null;
    points = points.filter(p => p.at > Date.now() - windowMs).slice(-180);
    apply();
    draw();
  });
  for (const item of tiles.querySelectorAll("[data-metric]")) {
    item.addEventListener("click", () => graph(item.dataset.metric, item));
  }
  el("miniSettings").addEventListener("click", event => settings(event.currentTarget));
  const pin = el("miniPin");
  pin.hidden = !windows;
  if (windows) {
    let pinned = null, replied = false;
    const sendPin = action => window.chrome?.webview?.postMessage("owlet:desktop:" + action);
    function updatePin(state) {
      replied = true;
      pinned = typeof state === "boolean" ? state : null;
      pin.disabled = pinned === null;
      pin.title = pinned === null ? "Desktop pin unavailable on this Windows build"
        : pinned ? "Keep on this desktop" : "Show on all desktops";
      pin.setAttribute("aria-label", pin.title);
      pin.setAttribute("aria-pressed", String(pinned === true));
    }
    window.addEventListener("owlet-native-desktop-pin", event => updatePin(event.detail));
    pin.disabled = true;
    pin.title = "Checking desktop pin";
    for (const delay of [100, 350, 1000]) {
      setTimeout(() => { if (!replied) sendPin("read-pin"); }, delay);
    }
    setTimeout(() => { if (!replied) updatePin(null); }, 2500);
    pin.addEventListener("click", event => {
      if (event.isTrusted && pinned !== null) sendPin(pinned ? "unpin" : "pin");
    });
  }
  apply();
}
