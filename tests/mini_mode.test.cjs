const test = require("node:test");
const assert = require("node:assert/strict");
const { readingStatus } = require("../app/static/mini.js");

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
