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

  if (typeof module !== "undefined" && module.exports) module.exports = { readingStatus: readingStatus };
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

  function paint() {
    var now = Date.now();
    var status = failure || readingStatus(sample, now, interval);
    var live = status.startsWith("Updated ");
    byId("miniStatus").textContent = status;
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
  }

  async function refresh() {
    if (busy || document.hidden || Date.now() < nextPoll) return;
    busy = true;
    var controller = new AbortController();
    var timeout = setTimeout(function () { controller.abort(); }, 4500);
    try {
      var response = await fetch("/api/mini?" + scope, { cache: "no-store", signal: controller.signal });
      if (!response.ok) {
        failure = response.status === 401 ? "Sign in again in the full dashboard" :
          response.status === 409 ? "Choose an account in the full dashboard" :
            response.status === 404 ? "Account or server version unavailable" : "Dashboard unavailable";
        sample = null;
        alert = null;
        pollDelay = 10000;
      } else {
        var payload = await response.json();
        sample = payload.reading;
        // With no explicit device, pin the first sample's sock for this visit.
        if (sample && sample.device && !scope.has("device")) scope.set("device", sample.device);
        alert = payload.latest_notification;
        interval = Number(payload.poll_interval_seconds) || 5;
        pollDelay = Math.min(15000, Math.max(5000, interval * 1000));
        failure = null;
      }
    } catch (_) {
      failure = "Dashboard unavailable";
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
