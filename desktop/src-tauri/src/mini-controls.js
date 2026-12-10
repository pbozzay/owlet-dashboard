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
  function ranges() {
    const p = window.owletMiniDashboardPreferences || {};
    const valid = (n, fallback) => Number.isFinite(n) && n >= 70 && n <= 99 ? Math.round(n) : fallback;
    const warn = valid(p.o2_warn_threshold, 90);
    return {warn, critical: Math.min(warn - 1, valid(p.o2_critical_threshold, 86))};
  }
  const windowMs = 15 * 60 * 1000;
  function apply() {
    const range = ranges();
    const oxygen = current?.oxygen;
    const oxygenSeverity = Number.isFinite(oxygen)
      ? oxygen < range.critical ? "critical" : oxygen < range.warn ? "warning" : ""
      : "";
    const batteryLow = Number.isFinite(current?.battery) && current.battery <= 10 && !current.charging;
    let warning = batteryLow || oxygenSeverity === "warning";
    for (const item of tiles.querySelectorAll("[data-metric]")) {
      item.hidden = !prefs.shown.includes(item.dataset.metric);
      const metric = item.dataset.metric;
      const flagged = fields.some(([key, , field, , compare]) => field === metric && current &&
        Number.isFinite(current[field]) && Number.isFinite(prefs.thresholds[key]) &&
        compare(current[field], prefs.thresholds[key]));
      warning ||= flagged;
      const severity = metric === "oxygen" && oxygenSeverity ? oxygenSeverity
        : flagged || (metric === "battery" && batteryLow) ? "warning" : "";
      if (severity) item.dataset.flagged = severity;
      else delete item.dataset.flagged;
    }
    document.body.dataset.miniSeverity = oxygenSeverity === "critical" ? "critical" : warning ? "warning" : "none";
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
    svg.setAttribute("viewBox", "0 0 300 132");
    svg.dataset.metric = metric;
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
    const values = recent.map(p => p[screen]);
    const bottom = 102, top = 12, left = 27, right = 294;
    const observedMin = Math.min(...values), observedMax = Math.max(...values);
    const padding = Math.max(screen === "heart_rate" ? 5 : 2, (observedMax - observedMin) * .12);
    const min = Math.floor(observedMin - padding);
    const high = Math.ceil(observedMax + padding);
    const y = v => bottom - ((v - min) / (high - min)) * (bottom - top);
    const end = Math.max(recent[0].at + 60000, now);
    const start = Math.max(now - windowMs, recent[0].at);
    const x = t => left + (t - start) * (right - left) / (end - start);
    const node = (tag, attrs, txt) => {
      const result = create(tag);
      for (const [key, value] of Object.entries(attrs)) result.setAttribute(key, value);
      if (txt) result.textContent = txt;
      return result;
    };
    for (let i = 0; i <= 3; i++) {
      const v = min + (high - min) * i / 3;
      svg.append(node("line", {x1:left, x2:right, y1:y(v), y2:y(v), class:"mini-chart-grid"}),
        node("text", {x:1, y:y(v)+3, class:"mini-chart-label"}, String(Math.round(v))));
    }
    if (screen === "oxygen") {
      const limits = ranges();
      for (const tier of ["warn", "critical"]) {
        const v = limits[tier];
        if (v > min && v < high) svg.append(node("line", {x1:left, x2:right, y1:y(v), y2:y(v),
          class:"mini-chart-threshold " + tier}));
      }
    }
    const groups = [];
    recent.forEach((p, i) => {
      if (!i || p.segment !== recent[i - 1].segment || p.at - recent[i - 1].at > 30000) groups.push([]);
      groups[groups.length - 1].push(p);
    });
    const gradient = node("linearGradient", {id:"miniArea", x1:0, x2:0, y1:0, y2:1});
    gradient.append(node("stop", {offset:"0%", "stop-color":"currentColor", "stop-opacity":".2"}),
      node("stop", {offset:"100%", "stop-color":"currentColor", "stop-opacity":"0"}));
    const defs = create("defs");
    defs.append(gradient);
    svg.append(defs);
    for (const group of groups) {
      const coords = group.map(p => x(p.at).toFixed(1) + " " + y(p[screen]).toFixed(1));
      const d = "M" + coords.join(" L");
      if (coords.length > 1) svg.append(node("path", {d:d + " L" + x(group[group.length - 1].at) + " " + bottom +
        " L" + x(group[0].at) + " " + bottom + " Z", fill:"url(#miniArea)"}));
      svg.append(node("path", {d, class:"mini-chart-line"}));
    }
    const last = recent[recent.length - 1];
    svg.append(node("circle", {cx:x(last.at), cy:y(last[screen]), r:3, class:"mini-chart-dot"}));
    const time = t => new Date(t).toLocaleTimeString([], {hour:"numeric", minute:"2-digit"});
    svg.append(node("text", {x:left, y:123, class:"mini-chart-label"}, time(start)),
      node("text", {x:right, y:123, "text-anchor":"end", class:"mini-chart-label"}, time(end)));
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
    function updatePin(state, reason) {
      replied = true;
      pinned = typeof state === "boolean" ? state : null;
      pin.disabled = pinned === null;
      pin.title = pinned === null ? (reason === "unsupported" ? "Pin requires a supported Windows 11 24H2/25H2 build"
        : reason === "explorer" ? "Windows Explorer did not make desktop pinning available"
        : "Desktop pin did not respond")
        : pinned ? "Keep on this desktop" : "Show on all desktops";
      pin.setAttribute("aria-label", pin.title);
      pin.setAttribute("aria-pressed", String(pinned === true));
    }
    window.addEventListener("owlet-native-desktop-pin", event => updatePin(event.detail, event.unavailable));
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
