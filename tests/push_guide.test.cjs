const assert = require('node:assert/strict');
const fs = require('node:fs');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(require.resolve('../app/shell.py'), 'utf8');
const setup = source.slice(source.indexOf('  function isInstalledWebApp() {'),
  source.indexOf('  // Two colour tiers.'));
const settle = () => new Promise(resolve => setImmediate(resolve));

async function boot({installed = true, ios = false, native = false, supported = true,
    server = true, denied = false, subscribed = false, stored = new Map()} = {}) {
  const ids = {};
  const requests = [];
  let permissions = 0;
  const element = id => ids[id] ??= {
    hidden: true, disabled: false, classList: {toggle() {}}, setAttribute() {},
    addEventListener(type, fn) { this[type] = fn; }
  };
  const sample = {endpoint: 'https://example.invalid/push',
    toJSON() {return {endpoint: this.endpoint};},
    async unsubscribe() { subscription = null; }};
  let subscription = subscribed ? sample : null;
  const reg = {pushManager: {
    async getSubscription() { return subscription; },
    async subscribe() { return (subscription = sample); }
  }};
  const notification = {permission: denied ? 'denied' : 'default',
    requestPermission() { permissions++; this.permission = 'granted'; return Promise.resolve('granted'); }};
  const window = {matchMedia: () => ({matches: installed && !ios})};
  if (supported) { window.PushManager = {}; window.Notification = notification; }
  vm.runInNewContext(setup, {
    window, Notification: notification,
    navigator: {standalone: ios && installed, userAgent: ios ? 'iPhone' : 'Android',
      serviceWorker: {register: async () => reg, ready: Promise.resolve(reg)}},
    document: {querySelectorAll: () => []},
    localStorage: {getItem: key => stored.get(key), setItem: (key, val) => stored.set(key, val)},
    byId: element, tauriInvoke: () => native, atob,
    fetch: async url => {
      requests.push(url);
      return {ok: true, json: async () => ({enabled: server, public_key: 'AQ', oxygen_alerts: false})};
    }
  });
  await settle();
  return {element, requests, permissions: () => permissions};
}

test('guide appears only for eligible standalone sessions, including iOS', async () => {
  for (const flags of [{installed: false}, {native: true}, {denied: true},
      {server: false}, {subscribed: true}, {supported: false}]) {
    const app = await boot(flags);
    assert.equal(app.element('pushGuide').hidden, true, JSON.stringify(flags));
    assert.equal(app.permissions(), 0);
  }
  for (const ios of [true, false]) {
    const app = await boot({ios});
    assert.equal(app.element('pushGuide').hidden, false);
    assert.equal(app.permissions(), 0);
  }
});

test('enable asks from the tap and offers a separate test', async () => {
  const app = await boot({ios: true});
  const button = app.element('pushGuideAction');
  button.click();
  assert.equal(app.permissions(), 1);
  await settle();
  assert.equal(button.textContent, 'Send test');
  assert.deepEqual(app.requests, ['/api/push/config', '/api/push/subscribe']);
  button.click();
  await settle();
  assert.equal(app.requests.at(-1), '/api/push/test');
  assert.match(app.element('pushGuideHint').textContent, /Test sent/);
});

test('Not now persists without granting permission or subscribing', async () => {
  const stored = new Map();
  const app = await boot({stored});
  app.element('pushGuideSkip').click();
  assert.equal(app.element('pushGuide').hidden, true);
  assert.equal(app.permissions(), 0);
  assert.deepEqual(app.requests, ['/api/push/config']);
  assert.equal((await boot({stored})).element('pushGuide').hidden, true);
});

const installCode = source.slice(source.indexOf('  var deferredInstall = null;'),
  source.indexOf('  // ---- notifications: shell bell'));

function installBoot({apple = false, installed = false, native = false, secure = true,
    sample = false, stored = new Map()} = {}) {
  const elements = {}, handlers = {};
  let workers = 0, prompts = 0;
  const byId = id => elements[id] ??= {
    hidden: true, addEventListener(type, fn) {this[type] = fn;}
  };
  vm.runInNewContext(installCode, {
    byId, document: {body: {style: {}}}, closeProfile() {},
    isInstalledWebApp: () => installed, tauriInvoke: () => native,
    navigator: {userAgent: apple ? 'iPhone' : 'Chrome', serviceWorker: {
      async register() {workers++;}
    }},
    window: {isSecureContext: secure, __OWLET_SAMPLE_DATA__: sample,
      addEventListener(type, fn) {handlers[type] = fn;}},
    localStorage: {getItem: key => stored.get(key), setItem: (key, val) => stored.set(key, val)}
  });
  return {byId, handlers, workers: () => workers, prompts: () => prompts,
    eligible() { handlers.beforeinstallprompt?.({preventDefault() {}, prompt() {prompts++;}}); }};
}

test('Chromium shows an install offer only after the browser says it can install', () => {
  const app = installBoot();
  assert.equal(app.workers(), 1);
  assert.equal(app.byId('installOffer').hidden, true);
  app.eligible();
  assert.equal(app.byId('installOffer').hidden, false);
  assert.equal(app.prompts(), 0);
  app.byId('installOfferButton').click();
  assert.equal(app.prompts(), 1);
  assert.equal(app.byId('installOffer').hidden, true);
});

test('iPhone opens manual steps; installed, native, sample and insecure views stay quiet', () => {
  const app = installBoot({apple: true});
  assert.equal(app.byId('installOffer').hidden, false);
  app.byId('installOfferButton').click();
  assert.equal(app.byId('installBackdrop').hidden, false);
  assert.equal(app.byId('installPwaBtn').hidden, true);
  for (const flags of [{installed:true}, {native:true}, {sample:true}, {secure:false}]) {
    const excluded = installBoot({apple:true, ...flags});
    excluded.eligible();
    assert.equal(excluded.byId('installOffer').hidden, true, JSON.stringify(flags));
  }
});

test('Install hint dismisses without surfacing again', () => {
  const stored = new Map(), app = installBoot({apple:true, stored});
  app.byId('installOfferSkip').click();
  assert.equal(app.byId('installOffer').hidden, true);
  assert.equal(installBoot({apple:true, stored}).byId('installOffer').hidden, true);
});
