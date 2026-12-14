const test = require("node:test");
const assert = require("node:assert/strict");
const { readingStatus, legacyReading } = require("../app/static/mini.js");

const now = Date.parse("2026-12-09T05:30:00Z");
const sample = (age, reporting = true) => ({
  recorded_at: new Date(now - age * 1000).toISOString(),
  reporting,
});

test("Mini Mode suppresses stale and offline vitals", () => {
  assert.equal(readingStatus(sample(4), now, 5), "Updated 4s ago");
  assert.equal(readingStatus(sample(16), now, 5), "No recent reading");
  assert.equal(readingStatus(sample(4, false), now, 5), "Sock not reporting");
  assert.equal(readingStatus(sample(16, false), now, 5), "No recent reading");
  assert.equal(readingStatus(sample(-10), now, 5), "No recent reading");
  assert.equal(readingStatus(null, now, 5), "Waiting for a reading…");
});

test("legacy readings cannot display an unverified sock or backfilled vitals", () => {
  const row = {
    device_serial: "sock-a", raw: {}, recorded_at: sample(4).recorded_at,
    oxygen_saturation: 97, heart_rate: 118, battery: 65,
  };
  assert.equal(legacyReading(row, "sock-a").reporting, true);
  assert.equal(legacyReading(row, "sock-b"), null);
  assert.equal(legacyReading({...row, raw: undefined}, "sock-a"), null);
  assert.equal(legacyReading({...row, raw: {source: "owlet_history_backfill"}}, "sock-a"), null);
  assert.equal(legacyReading({...row, sock_off: true}, "sock-a").reporting, false);
  assert.equal(legacyReading({...row, oxygen_saturation: 0}, "sock-a").reporting, false);
});

const vm = require("node:vm");
const fs = require("node:fs");

test("Mini oxygen tint follows the live reading, independent of notification history", () => {
  const controls = fs.readFileSync(require.resolve("../desktop/src-tauri/src/mini-controls.js"), "utf8");
  const metric = name => ({dataset: {metric: name}, addEventListener() {}});
  const oxygen = metric("oxygen"), battery = metric("battery");
  const handlers = {};
  const elements = {
    miniTiles: {querySelectorAll: () => [oxygen, battery]},
    miniSettings: {addEventListener() {}}, miniPin: {},
    miniAlert: {textContent: "Earlier low oxygen"},
    miniRule: {},
  };
  const document = {
    getElementById: id => elements[id],
    body: {dataset: {}},
    addEventListener: (name, fn) => { handlers[name] = fn; },
  };
  const context = {
    document, Date, URLSearchParams, location: {search: ""},
    sessionStorage: {getItem: () => null},
    localStorage: {getItem: () => JSON.stringify({shown: ["oxygen", "battery"], thresholds: {oxygenLow: 92}})},
    window: {owletMiniDashboardPreferences: {o2_warn_threshold: 90, o2_critical_threshold: 86}},
  };
  vm.runInNewContext(controls + "\ninstallOwletMiniControls(false);", context);
  const report = (o2, charge = 72, live = true) => handlers["owlet-mini-sample"]({
    detail: {live, reading: {recorded_at: new Date().toISOString(), oxygen: o2, battery: charge}},
  });
  const tint = () => document.body.dataset.miniSeverity;
  report(88, 8); // Previously amber; oxygen wins over an active battery warning.
  assert.equal(tint(), "critical");
  assert.equal(oxygen.dataset.flagged, "critical");
  report(87);
  assert.equal(tint(), "critical");
  report(96, 8);
  assert.equal(tint(), "warning"); // Oxygen recovers; battery warning remains.
  assert.equal(oxygen.dataset.flagged, undefined);
  report(91);
  assert.equal(tint(), "critical"); // Local custom oxygen threshold.
  report(96);
  assert.equal(tint(), "none");
  assert.equal(elements.miniAlert.textContent, "Earlier low oxygen");
  report(88);
  report(88, 72, false);
  assert.equal(tint(), "none"); // Stale/offline values must not look current.
});


test("Mini button is not rendered on web and does not duplicate the native control", () => {
  const fs = require("node:fs");
  const vm = require("node:vm");
  const app = fs.readFileSync(require.resolve("../app/shell.py"), "utf8");
  assert.match(app, /<template id="miniModeButtonTemplate"><button id="miniModeButton"[^>]*>Mini Mode<\/button><\/template>/);
  const code = app.slice(app.indexOf("  var miniTemplate ="), app.indexOf("  // ---- desktop-mode notice:"));
  assert.ok(code.includes("miniTemplate.before(miniButton)"));
  for (const [native, currentButton, copies] of [[false, false, 0], [true, false, 1], [true, true, 0]]) {
    const placed = [];
    const template = {
      content: {firstElementChild: {cloneNode: () => ({addEventListener() {}})}},
      before: element => placed.push(element),
    };
    vm.runInNewContext(code, {
      window: native ? {__OWLET_MINI_MODE__: true} : {},
      byId: id => id === "miniModeButtonTemplate" ? template : currentButton,
    });
    assert.equal(placed.length, copies);
  }
});
