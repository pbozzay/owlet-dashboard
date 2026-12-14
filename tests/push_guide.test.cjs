const assert = require('node:assert/strict');
const fs = require('node:fs');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(require.resolve('../app/shell.py'), 'utf8');
const setup = source.slice(source.indexOf('  function isInstalledWebApp() {'),
  source.indexOf('  // Two colour tiers.'));
const settle = () => new Promise(resolve => setImmediate(resolve));

async function boot({installed = true, ios = false, native = false, supported = true, mobile = true,
    ipadDesktopUA = false, nativeMarker = false, secure = true, server = true, denied = false,
    subscribed = false, failSave = false, stored = new Map()} = {}) {
  const ids = {};
  const requests = [];
  const openedSettings = [];
  const policy = {battery:true, base_power:true, oxygen:false, monitoring:false};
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
  const window = {matchMedia: () => ({matches: installed && !ios}), isSecureContext: secure,
    __OWLET_APP_VERSION__: nativeMarker ? 'preview' : undefined};
  if (supported) { window.PushManager = {}; window.Notification = notification; }
  vm.runInNewContext(setup, {
    window, Notification: notification,
    navigator: {standalone: ios && installed,
      userAgent: ipadDesktopUA || !mobile ? 'Desktop browser' : (ios ? 'iPhone' : 'Android'),
      platform: ipadDesktopUA ? 'MacIntel' : '', maxTouchPoints: ipadDesktopUA ? 5 : 0,
      serviceWorker: {register: async () => reg, ready: Promise.resolve(reg)}},
    document: {querySelectorAll: () => []},
    localStorage: {getItem: key => stored.get(key), setItem: (key, val) => stored.set(key, val)},
    byId: element, tauriInvoke: () => native, atob,
    openSettingsModal: pane => openedSettings.push(pane),
    fetch: async (url, options) => {
      requests.push(url);
      if (url.endsWith('/preferences')) {
        const optionsBody = JSON.parse(options.body);
        if (failSave) return {ok:false, status:503, json:async()=>({})};
        for (const key of Object.keys(policy)) if (key in optionsBody) policy[key] = optionsBody[key];
        return {ok:true, json:async()=>({...policy})};
      }
      return {ok: true, json: async () => ({enabled: server, public_key: 'AQ', ...policy})};
    }
  });
  await settle();
  return {element, requests, openedSettings, permissions: () => permissions};
}

test('push settings are hidden for mobile tabs, native, insecure and unsupported contexts', async () => {
  for (const flags of [
    {installed:false}, {ios:true, installed:false}, {native:true},
    {nativeMarker:true}, {mobile:false, secure:false}, {mobile:false, supported:false},
  ]) {
    const app = await boot(flags);
    assert.equal(app.element('pushRow').hidden, true, JSON.stringify(flags));
    assert.equal(app.element('pushGuide').hidden, true, JSON.stringify(flags));
    assert.deepEqual(app.requests, []);
  }
  const ipad = await boot({ipadDesktopUA:true, mobile:false});
  assert.equal(ipad.element('pushRow').hidden, false);
  assert.equal(ipad.element('pushGuide').hidden, false);
});

test('supported desktop web has manual settings in tabs and installed PWAs, without onboarding', async () => {
  for (const installed of [false, true]) {
    const app = await boot({mobile:false, installed});
    assert.equal(app.element('pushRow').hidden, false);
    assert.equal(app.element('pushGuide').hidden, true);
    assert.deepEqual(app.requests, ['/api/push/config']);
    assert.equal(app.permissions(), 0);
  }
});

test('desktop permission request starts directly in the settings click', async () => {
  const app = await boot({mobile:false, installed:false});
  app.element('pushToggle').click();
  assert.equal(app.permissions(), 1);
  await settle();
  assert.equal(app.requests.at(-1), '/api/push/subscribe');
  assert.equal(app.element('pushChoices').hidden, false);
  assert.equal(app.element('pushGuide').hidden, true);
});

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
  assert.equal(button.textContent, 'Configure notifications');
  button.click();
  assert.deepEqual(app.openedSettings, ['alerts']);
  assert.equal(app.element('pushGuide').hidden, true);
  assert.equal(app.requests.filter(path => path === '/api/push/test').length, 1);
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

function installBoot({platform = 'desktop', installed = false, native = false,
    secure = true, sample = false, stored = new Map()} = {}) {
  const elements = {}, handlers = {};
  let workers = 0, prompts = 0;
  const byId = id => elements[id] ??= {
    hidden: true, open: false, addEventListener(type, fn) {this[type] = fn;},
    close(){ this.open = false; }, showModal(){ this.open = true; }
  };
  vm.runInNewContext(installCode, {
    byId, document: {body: {style: {}}}, closeProfile() {},
    isInstalledWebApp: () => installed, isAppleMobileBrowser: () => platform === 'iPhone',
    tauriInvoke: () => native,
    navigator: {userAgent: platform, serviceWorker: {
      async register() {workers++;}
    }},
    window: {isSecureContext: secure, __OWLET_SAMPLE_DATA__: sample,
      addEventListener(type, fn) {handlers[type] = fn;}},
    localStorage: {getItem: key => stored.get(key), setItem: (key, val) => stored.set(key, val)}
  });
  return {byId, handlers, workers: () => workers, prompts: () => prompts,
    eligible() { handlers.beforeinstallprompt?.({preventDefault() {}, prompt() {prompts++;}}); }};
}

test('Android tip can offer the real install action once Chromium exposes it', () => {
  const app = installBoot({platform:'Android'});
  assert.equal(app.workers(), 1);
  assert.equal(app.byId('installOffer').open, true);
  assert.equal(app.byId('installOfferButton').hidden, true);
  app.eligible();
  assert.equal(app.byId('installOfferButton').hidden, false);
  assert.equal(app.prompts(), 0);
  app.byId('installOfferButton').click();
  assert.equal(app.prompts(), 1);
  assert.equal(app.byId('installOffer').open, false);
});

test('iPhone shows manual steps; installed, desktop, native, sample and insecure stay quiet', () => {
  const app = installBoot({platform:'iPhone'});
  assert.equal(app.byId('installOffer').open, true);
  assert.match(app.byId('installOfferHint').textContent, /Add to Home Screen/);
  for (const flags of [{installed:true}, {native:true}, {sample:true}, {secure:false},
      {platform:'desktop'}]) {
    const excluded = installBoot({platform:'iPhone', ...flags});
    excluded.eligible();
    assert.equal(excluded.byId('installOffer').open, false, JSON.stringify(flags));
  }
});

test('Mobile install tip shows only once even if the dialog is closed by Escape', () => {
  const stored = new Map(), app = installBoot({platform:'iPhone', stored});
  assert.equal(app.byId('installOffer').open, true);
  app.byId('installOffer').close();
  assert.equal(installBoot({platform:'iPhone', stored}).byId('installOffer').open, false);
});

test('Push choices persist independently and restore confirmed values on save failure', async () => {
  for (const failSave of [false, true]) {
    const app = await boot({subscribed:true, failSave});
    assert.equal(app.element('pushChoices').hidden, false);
    const battery = app.element('pushBatteryChoice');
    const power = app.element('pushPowerChoice');
    assert.equal(battery.checked, true);
    assert.equal(power.checked, true);
    assert.equal(app.element('pushOxygenChoice').checked, false);
    assert.equal(app.element('pushMonitoringChoice').checked, false);
    battery.checked = false;
    app.element('pushChoices').change({target:battery});
    assert.equal(app.element('pushChoices').disabled, true);
    await settle();
    assert.equal(app.requests.at(-1), '/api/push/preferences');
    assert.equal(battery.checked, failSave);
    assert.equal(power.checked, true);
    assert.equal(app.element('pushChoices').disabled, false);
  }
});
