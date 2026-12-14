const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');

const source = fs.readFileSync(require.resolve('../app/pwa.py'), 'utf8');
const worker = source.split('SERVICE_WORKER_JS = """')[1].split('""".strip()')[0];
const origin = 'https://owlet.example';

async function click(tabs) {
  const calls = [];
  const handlers = {};
  const self = {
    location: {origin},
    addEventListener(name, callback) {handlers[name] = callback;},
    clients: {
      async matchAll() {
        return tabs.map(([path, closed]) => ({url: new URL(path, origin).href,
          async focus() {
            if (closed) throw Error('tab closed');
            calls.push(['focus', path]);
          },
        }));
      },
      async openWindow(path) {calls.push(['open', path]);},
    },
  };
  vm.runInNewContext(worker, {self, URL});
  let waiting;
  handlers.notificationclick({
    notification: {close() {calls.push(['close']);}, data: {url:'/share/irrelevant'}},
    waitUntil(promise) {waiting = promise;},
  });
  await waiting;
  return calls;
}

test('notification click prefers an open dashboard over newer share or login tabs', async () => {
  assert.deepEqual(await click([['/share/redacted'], ['/login'], ['/rhythms?range=14']]),
    [['close'], ['focus', '/rhythms?range=14']]);
});

test('notification click opens the fixed dashboard root without a suitable tab', async () => {
  assert.deepEqual(await click([['/share/redacted'], ['/login'], ['https://other.example/']]),
    [['close'], ['open', '/']]);
  assert.deepEqual(await click([['/data', true]]), [['close'], ['open', '/']]);
});
