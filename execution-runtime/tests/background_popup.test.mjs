/** 公共弹页捕获回归：VM只验证单次作用域；真实Chrome验证由单独的headless测试覆盖。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { popupCapture } from '../background-popup.mjs';

function fixture() {
  const calls = [],
    listeners = new Map();
  const original = (...args) => calls.push(args);
  const window = { open: original };
  const context = vm.createContext({
    window,
    location: { href: 'https://neutral.test/root' },
    URL,
    document: {
      addEventListener: (kind, fn) => listeners.set(kind, fn),
      removeEventListener: (kind, fn) => {
        if (listeners.get(kind) === fn) listeners.delete(kind);
      },
    },
  });
  return {
    window,
    calls,
    original,
    listeners,
    run: (args) =>
      vm.runInContext(`(${popupCapture.toString()})(${JSON.stringify(args)})`, context),
  };
}

test('one scope captures a popup and restores original behavior without opening a foreground page', () => {
  const f = fixture();
  f.run({ op: 'install', token: 'one' });
  assert.equal(f.window.open('/child?platform=one', '_blank'), null);
  const record = f.run({ op: 'restore', token: 'one' });
  assert.equal(record.requests[0].url, 'https://neutral.test/child?platform=one');
  assert.equal(f.calls.length, 0);
  assert.equal(f.window.open, f.original);
  assert.equal(f.listeners.size, 0);
  f.window.open('/manual', '_blank');
  assert.equal(f.calls.length, 1);
});

test('another capture cannot overwrite a pending scope or restore it using another token', () => {
  const f = fixture();
  f.run({ op: 'install', token: 'one' });
  assert.throws(() => f.run({ op: 'install', token: 'two' }), /CAPTURE_BUSY/);
  assert.throws(() => f.run({ op: 'restore', token: 'two' }), /CAPTURE_CHANGED/);
  f.run({ op: 'restore', token: 'one' });
});

test('new-tab anchor default is suppressed while native click handlers can still run', () => {
  const f = fixture();
  f.run({ op: 'install', token: 'one' });
  let prevented = false;
  f.listeners.get('click')({
    target: { closest: () => ({ href: 'https://neutral.test/child', rel: 'noopener' }) },
    preventDefault: () => {
      prevented = true;
    },
  });
  assert.equal(prevented, true);
  assert.equal(f.run({ op: 'restore', token: 'one' }).requests.length, 1);
});
