const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('app/night_page.py', 'utf8');
const body = source.slice(source.indexOf('    function measurementQuality'), source.indexOf('    function dipEvents'));
const context = vm.createContext({ BUCKET_SEC: 300 });
vm.runInContext(body, context);
const at = minutes => new Date(Date.UTC(2026, 0, 10, 2, minutes)).toISOString();
const measured = minutes => ({ bucket_start: at(minutes), avg_oxygen_saturation: 97 });
const noSignal = minutes => ({ bucket_start: at(minutes), avg_oxygen_saturation: null });

test('a night with every bucket measured is 100% with no gaps', () => {
  const quality = context.measurementQuality([0, 5, 10, 15].map(measured));
  assert.deepEqual({ ...quality }, { percent: 100, gaps: 0, longestGapSec: 0 });
});

test('missing and no-signal buckets between readings count as gaps', () => {
  // measured: 0, 5, 20, 25, 45 -> 10 slots, 5 measured; gaps of 2 and 3 buckets
  const rows = [measured(0), measured(5), noSignal(10), measured(20), measured(25), measured(45)];
  const quality = context.measurementQuality(rows);
  assert.deepEqual({ ...quality }, { percent: 50, gaps: 2, longestGapSec: 900 });
});

test('time before the sock went on and after it came off is not a gap', () => {
  const rows = [noSignal(0), noSignal(5), measured(10), measured(15), noSignal(20)];
  assert.deepEqual({ ...context.measurementQuality(rows) }, { percent: 100, gaps: 0, longestGapSec: 0 });
});

test('no readings at all gives no figure rather than 0%', () => {
  assert.equal(context.measurementQuality([noSignal(0)]), null);
  assert.equal(context.measurementQuality([]), null);
});
