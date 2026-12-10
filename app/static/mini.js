(function () {
  "use strict";

  // Use wall-clock age, not just the last row's reporting flag. Never show stale
  // numbers as current if the OS suspends this WebView or a request hangs.
  function readingStatus(reading, now, interval) {
    if (!reading) return "Waiting for a reading…";
    var age = now - Date.parse(reading.recorded_at);
    if (!Number.isFinite(age) || age < -5000 || age > Math.max(15000, interval * 3000)) {
      return "No recent reading";
    }
    if (!reading.reporting) return "Sock not reporting";
    return "Updated " + Math.max(0, Math.floor(age / 1000)) + "s ago";
  }

  // The old readings API can return recent history rows. Inspect source metadata
  // on the one candidate, and fail closed on missing metadata or a different sock.
  function legacyReading(row, serial) {
    if (!row || row.device_serial !== serial || !row.raw || typeof row.raw !== "object" ||
        row.raw.source === "owlet_history_backfill") return null;
    var oxygen = row.oxygen_saturation, heart = row.heart_rate;
    var hasVitals = Number.isFinite(oxygen) || Number.isFinite(heart);
    return {
      recorded_at: row.recorded_at, oxygen: oxygen, heart_rate: heart, battery: row.battery,
      reporting: hasVitals && !row.sock_off && !row.sock_disconnected &&
        !(Number.isFinite(oxygen) && oxygen <= 0) && !(Number.isFinite(heart) && heart <= 0)
    };
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { readingStatus: readingStatus, legacyReading: legacyReading };
  }
  if (typeof document === "undefined") return;

  var byId = function (id) { return document.getElementById(id); };
  var query = new URLSearchParams(location.search);
  var account = query.get("account") || sessionStorage.getItem("owletViewAccount");
  var device = query.get("device");
  var sample = null;
  var interval = 5;
  var failure = null;
  var alert = null;
  var busy = false;
  var nextPoll = 0;
  var pollDelay = 5000;
  var scope = new URLSearchParams();
  if (account) scope.set("account", account);
  if (device) scope.set("device", device);

  var bundled = Boolean(document.querySelector("[data-bundled-mini]"));
  var legacy = false;
  var legacyDevice = null;
  var legacyInterval = 5;
  async function legacyJson(path, params, signal) {
    var response = await fetch(path + "?" + params, {
      cache: "no-store", redirect: "error", signal: signal
    });
    if (!response.ok) {
      throw new Error(response.status === 401 || response.status === 403
        ? "Sign in again in the full dashboard" : "Dashboard unavailable");
    }
    return response.json();
  }

  async function fetchLegacy(signal) {
    // Resolve a single account and device before showing any values. Never
    // combine vitals and alerts across accounts or switch socks during a visit.
    if (!legacyDevice) {
      var accounts = (await legacyJson("/api/accounts", "", signal)).accounts;
      if (!Array.isArray(accounts)) throw new Error("Dashboard unavailable");
      var selected = account ? accounts.find(function (a) { return String(a.id) === account; }) :
        accounts.length === 1 ? accounts[0] : null;
      if (!selected || !/^[1-9][0-9]*$/.test(String(selected.id))) {
        throw new Error("Choose an account in the full dashboard");
      }
      if (selected.status === "disconnected") throw new Error("Owlet account disconnected");
      scope.set("account", selected.id);
      var devices = (await legacyJson("/api/devices", scope, signal)).devices;
      if (!Array.isArray(devices)) throw new Error("Dashboard unavailable");
      var socks = devices.filter(function (d) { return String(d.account_id) === String(selected.id); });
      var sock = device ? socks.find(function (d) { return d.serial === device; }) :
        socks.length === 1 ? socks[0] : null;
      if (!sock || !sock.serial) {
        throw new Error(socks.length ? "Choose a sock in the full dashboard" : "Waiting for a reading…");
      }
      legacyDevice = sock.serial;
      legacyInterval = Number(selected.poll_interval_seconds) || 5;
      scope.set("device", legacyDevice);
    }
    var readings = new URLSearchParams(scope);
    readings.set("hours", "1");
    readings.set("limit", "1");
    readings.set("include_raw", "true");
    var notifications = new URLSearchParams(scope);
    notifications.set("hours", "1");
    notifications.set("limit", "1");
    var pair = await Promise.all([
      legacyJson("/api/readings", readings, signal),
      legacyJson("/api/notifications", notifications, signal)
    ]);
    if (!Array.isArray(pair[0]) || !Array.isArray(pair[1].items)) {
      throw new Error("Dashboard unavailable");
    }
    var notice = pair[1].items[0];
    return {
      reading: legacyReading(pair[0][0], legacyDevice),
      latest_notification: notice && notice.device_serial === legacyDevice ? notice : null,
      poll_interval_seconds: legacyInterval
    };
  }

  function paint() {
    var now = Date.now();
    var status = failure || readingStatus(sample, now, interval);
    var live = status.startsWith("Updated ");
    var dot = byId("miniStatus");
    if (bundled) {
      var ageMs = sample ? now - Date.parse(sample.recorded_at) : Infinity;
      var ratio = ageMs / (interval * 1000);
      var mix = function (a, b, f) { return Math.round(a + (b - a) * f); };
      var color = "";
      if (live && ratio <= 1.5) {
        var f = Math.max(0, ratio / 1.5);
        color = "rgb(" + mix(16, 148, f) + "," + mix(220, 163, f) + "," + mix(96, 184, f) + ")";
      } else if (status === "Sock not reporting") {
        color = "#f59e0b";
      } else if (sample || failure) {
        var g = Number.isFinite(ratio) ? Math.max(0, Math.min(1, (ratio - 1.5) / 2.5)) : 1;
        color = "rgb(" + mix(148, 239, g) + "," + mix(163, 68, g) + "," + mix(184, 68, g) + ")";
      }
      dot.dataset.signal = live && ratio <= 1.5 ? "live" : "quiet";
      dot.style.setProperty("--mini-signal", color);
      dot.title = live ? "Live · " + status : status;
      var accessible = live ? "Live reading" : status;
      if (dot.textContent !== accessible) dot.textContent = accessible;
    } else {
      dot.textContent = status;
    }
    byId("miniOxygen").textContent = live && sample.oxygen != null ? sample.oxygen + "%" : "—";
    byId("miniHeart").textContent = live && sample.heart_rate != null ? sample.heart_rate + " bpm" : "—";
    byId("miniBattery").textContent = live && sample.battery != null ? sample.battery + "%" : "—";
    var box = byId("miniAlert");
    var age = alert ? now - Date.parse(alert.recorded_at) : Infinity;
    var recent = !failure && age >= 0 && age <= 15 * 60 * 1000;
    box.dataset.severity = recent ? alert.severity : "none";
    var message = recent
      ? alert.title + " · " + Math.floor(age / 60000) + "m ago"
      : "No recent notifications";
    if (box.textContent !== message) box.textContent = message;
    if (bundled) {
      document.dispatchEvent(new CustomEvent("owlet-mini-sample", {detail: {live: live, reading: sample}}));
    }
  }

  function maybeBatteryToast(notice) {
    var invoke = window.__TAURI__?.core?.invoke;
    var age = Date.now() - Date.parse(notice?.recorded_at);
    if (!bundled || document.hidden || location.origin === "http://localhost:8878" ||
        notice?.event_type !== "battery_threshold_10" || notice.read_at || typeof invoke !== "function" ||
        !Number.isFinite(age) || age < 0 || age > 120000 || !Number.isSafeInteger(notice.id)) return;
    try {
      var key = "owletLastToastId";
      if (notice.id <= Number(localStorage.getItem(key) || 0)) return;
      localStorage.setItem(key, String(notice.id));
      Promise.resolve(invoke("show_native_toast", {title: notice.title, body: notice.message})).catch(function () {});
    } catch (_) { /* no notification if the shared dedup state is unavailable */ }
  }

  async function refresh() {
    if (busy || document.hidden || Date.now() < nextPoll) return;
    busy = true;
    var controller = new AbortController();
    var timeout = setTimeout(function () { controller.abort(); }, 4500);
    try {
      var payload;
      if (legacy) {
        payload = await fetchLegacy(controller.signal);
      } else {
        var response = await fetch("/api/mini?" + scope, { cache: "no-store", signal: controller.signal });
        if (bundled && response.status === 404) {
          legacy = true;
          payload = await fetchLegacy(controller.signal);
        } else if (!response.ok) {
          throw new Error(response.status === 401 ? "Sign in again in the full dashboard" :
            response.status === 409 ? "Choose an account in the full dashboard" :
              response.status === 404 ? "Account or server version unavailable" : "Dashboard unavailable");
        } else {
          payload = await response.json();
        }
      }
      sample = payload.reading;
      // With no explicit device, pin the first sample's sock for this visit.
      if (sample && sample.device && !scope.has("device")) scope.set("device", sample.device);
      alert = payload.latest_notification;
      maybeBatteryToast(alert);
      interval = Number(payload.poll_interval_seconds) || 5;
      pollDelay = Math.min(15000, Math.max(5000, interval * 1000));
      failure = null;
    } catch (err) {
      const statuses = ["Sign in again in the full dashboard", "Choose an account in the full dashboard",
        "Account or server version unavailable", "Owlet account disconnected",
        "Choose a sock in the full dashboard", "Waiting for a reading…"];
      failure = statuses.includes(err?.message) ? err.message : "Dashboard unavailable";
      sample = null;
      alert = null;
      pollDelay = 10000;
    } finally {
      clearTimeout(timeout);
      nextPoll = Date.now() + pollDelay;
      busy = false;
      paint();
    }
  }

  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) { nextPoll = 0; paint(); void refresh(); }
  });
  setInterval(function () { paint(); void refresh(); }, 1000);
  void refresh();
})();
