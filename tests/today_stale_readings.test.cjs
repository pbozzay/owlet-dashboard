const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

// Run the real Today script against a minimal document and a fake API.
const page = fs.readFileSync('app/now_page.py', 'utf8').replace(/\\\\/g, '\\');
const scripts = [...page.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(match => match[1]);
const insights = fs.readFileSync('app/static/insights.js', 'utf8');
const MINUTE = 60 * 1000;
const NOW = Date.UTC(2026, 0, 10, 12, 0, 0);

function element() {
  return {
    style: { setProperty() {} }, dataset: {}, children: [], childNodes: [{}, {}], value: '', textContent: '',
    innerHTML: '', hidden: false, clientWidth: 800, clientHeight: 300,
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 800, height: 300, right: 800, bottom: 300 }),
    addEventListener() {}, removeEventListener() {}, setAttribute() {}, removeAttribute() {}, appendChild() {},
    getAttribute: () => null, querySelector: () => element(), querySelectorAll: () => [], remove() {}, closest: () => null,
  };
}

async function settle() { for (let i = 0; i < 50; i++) await new Promise(resolve => setImmediate(resolve)); }

async function today(readings, hangOnce = false) {
  const elements = {};
  const clock = { now: NOW };
  const api = { readings, status: 200, requests: 0 };
  const deadlines = new Map();
  let deadlineId = 0;
  const timers = [];
  class FakeDate extends Date {
    constructor(...args) { super(...(args.length ? args : [clock.now])); }
    static now() { return clock.now; }
  }
  const context = {
    console, Date: FakeDate, URLSearchParams, requestAnimationFrame: () => 0, cancelAnimationFrame() {},
    AbortController, setTimeout: (run, delay) => { deadlines.set(++deadlineId, { run, delay }); return deadlineId; },
    clearTimeout: id => deadlines.delete(id), clearInterval() {},
    setInterval: (run, every) => { timers.push({ run, every }); return timers.length; },
    localStorage: { getItem: () => null, setItem() {} }, location: { search: '', pathname: '/' },
    history: { replaceState() {} }, matchMedia: () => ({ matches: false, addEventListener() {} }),
    getComputedStyle: () => ({ getPropertyValue: () => '' }), ResizeObserver: class { observe() {} },
    document: {
      getElementById: id => elements[id] || (elements[id] = element()), createElement: element, addEventListener() {},
      querySelector: () => element(), querySelectorAll: () => [], body: element(), documentElement: element(), hidden: false,
    },
    addEventListener() {}, owletSelectedFrom: accounts => accounts[0], owletEscapeHtml: String,
    owletO2: () => ({ warn: 90, critical: 85 }),
    owletPronouns: () => ({ subj: 'they', subjIs: 'they are', obj: 'them', poss: 'their' }),
    owletFetch: async (url, options) => {
      const reply = body => ({ ok: api.status === 200, status: api.status, json: async () => body });
      if (url.startsWith('/api/readings')) {
        api.requests++;
        if (hangOnce && api.requests === 1) return new Promise((_, reject) => options.signal.addEventListener('abort', () => reject(new Error('timeout'))));
        return reply(api.status === 200 ? api.readings : { detail: 'error' });
      }
      if (url.startsWith('/api/accounts')) return { ok: true, json: async () => ({ accounts: [{ id: 1, poll_interval_seconds: 5 }] }) };
      return { ok: true, json: async () => ({ rollups: [], events: [], devices: [] }) };
    },
  };
  context.window = context;
  vm.createContext(context);
  vm.runInContext(insights, context);
  for (const script of scripts) vm.runInContext(script, context);
  await settle();
  const poll = timers.find(timer => timer.every === 5000);
  return {
    api, clock, text: id => String(elements[id].textContent), html: id => elements[id].innerHTML,
    poll: async () => { poll.run(); await settle(); },
    abortReadings: async () => { [...deadlines.values()].find(x => x.delay === 10000).run(); await settle(); },
  };
}

const asleep = endsAt => Array.from({ length: 60 }, (_, i) => ({
  device_serial: 'SAMPLE', recorded_at: new Date(endsAt - (59 - i) * 5000).toISOString(),
  heart_rate: 120, oxygen_saturation: 98, movement: 2, sleep_state: '8', battery: 80,
}));

test('a fresh reading is shown as current', async () => {
  const page = await today(asleep(NOW - 5000));
  assert.equal(page.text('o2Value'), '98');
  assert.equal(page.text('tsLive'), '● live');
  assert.match(page.html('statusLine'), /in light sleep/);
});

test('the last reading before collection stopped is not shown as current', async () => {
  const page = await today(asleep(NOW - 3 * 60 * MINUTE));
  for (const id of ['o2Value', 'hrValue', 'sleepValue', 'moveValue']) assert.equal(page.text(id), '—', id);
  assert.equal(page.text('sleepBand'), 'no recent reading');
  assert.equal(page.text('tsLive'), '○ no new readings');
  assert.match(page.html('statusLine'), /No new readings for <b>3h 00m<\/b>/);
  assert.doesNotMatch(page.html('statusLine'), /asleep|light sleep/);
});

test('values age out while the API keeps failing, and come back with it', async () => {
  const page = await today(asleep(NOW - 5000));
  page.api.status = 500;
  page.clock.now = NOW + MINUTE;
  await page.poll();
  assert.equal(page.text('o2Value'), '98');   // one missed minute is not an outage
  page.clock.now = NOW + 10 * MINUTE;
  await page.poll();
  assert.equal(page.text('o2Value'), '—');
  assert.equal(page.text('tsLive'), '○ no new readings');
  page.api.status = 200;
  page.api.readings = asleep(page.clock.now - 5000);
  await page.poll();
  assert.equal(page.text('o2Value'), '98');
  assert.equal(page.text('tsLive'), '● live');
});

test('a hanging first request stays offline, does not overlap and recovers', async () => {
  const page = await today(asleep(NOW - 5000), true);
  assert.notEqual(page.text('tsLive'), '● live');
  await page.poll();
  assert.equal(page.api.requests, 1);
  await page.abortReadings();
  await page.poll();
  assert.ok(page.api.requests > 1);
  assert.equal(page.text('o2Value'), '98');
  assert.equal(page.text('tsLive'), '● live');
});
