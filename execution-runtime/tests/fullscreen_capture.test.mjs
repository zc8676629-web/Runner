/** 原生全屏观察的离线事件夹具；不代替真实浏览器全屏验证。 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const source = fs.readFileSync(
  new URL('../runner_core/fullscreen_capture.js', import.meta.url),
  'utf8',
);
function scene() {
  const listeners = new Map(),
    timers = new Map();
  let next = 0;
  const document = {
    fullscreenElement: null,
    addEventListener(name, cb) {
      (listeners.get(name) || listeners.set(name, new Set()).get(name)).add(cb);
    },
    removeEventListener(name, cb) {
      listeners.get(name)?.delete(cb);
    },
  };
  const context = vm.createContext({
    document,
    window: {},
    setTimeout: (cb) => {
      timers.set(++next, cb);
      return next;
    },
    clearTimeout: (id) => timers.delete(id),
  });
  const hook = vm.runInContext(source.trim().replace(/;$/, ''), context);
  const root = { isConnected: true };
  const args = {
    root,
    owner: 'neutral:media:7',
    attempt: 'a'.repeat(32),
    before: 'false',
    desired: 'true',
  };
  const fire = (name, trusted) =>
    [...(listeners.get(name) || [])].forEach((cb) => cb({ isTrusted: trusted }));
  return {
    document,
    context,
    hook,
    args,
    root,
    fire,
    timers,
    count: () => [...listeners.values()].reduce((sum, callbacks) => sum + callbacks.size, 0),
  };
}

test('只观察绑定容器的可信进入和退出事件，完成释放监听；不调用窗口API', () => {
  const s = scene();
  assert.equal(s.hook(s.args, false), null);
  assert.equal(s.count(), 0);
  assert.equal(s.hook(s.args, true).state, 'armed');
  s.document.fullscreenElement = s.root;
  s.fire('fullscreenchange', false);
  assert.equal(s.hook(s.args, false).state, 'armed', '合成事件不能作原生证明');
  s.fire('fullscreenchange', true);
  const observed = s.hook(s.args, false);
  assert.equal(observed.state, 'received');
  assert.equal(observed.actual, 'target');
  assert.equal(observed.trusted_event, true);
  assert.equal(s.count(), 0);
  assert.equal(s.timers.size, 0);
  const exit = { ...s.args, attempt: 'b'.repeat(32), before: 'true', desired: 'false' };
  assert.equal(s.hook(exit, true).state, 'armed');
  s.document.fullscreenElement = null;
  s.fire('fullscreenchange', true);
  assert.equal(s.hook(exit, false).actual, 'none');
  assert.equal(s.hook(exit, false).state, 'received');
  assert.equal(s.count(), 0);
});

test('错容器、身份改变、错误事件及超时不能冒充全屏，未知不允许新尝试', () => {
  for (const kind of ['other', 'detached', 'error', 'timeout']) {
    const s = scene();
    s.hook(s.args, true);
    assert.equal(s.hook({ ...s.args, owner: 'other' }, false).state, 'fullscreen_identity_changed');
    assert.equal(
      s.hook({ ...s.args, attempt: 'b'.repeat(32) }, true).state,
      'previous_fullscreen_attempt_unresolved',
    );
    if (kind === 'timeout') [...s.timers.values()][0]();
    else if (kind === 'error') s.fire('fullscreenerror', true);
    else {
      s.document.fullscreenElement = kind === 'other' ? {} : s.root;
      if (kind === 'detached') s.root.isConnected = false;
      s.fire('fullscreenchange', true);
    }
    if (kind !== 'detached') assert.notEqual(s.hook(s.args, false).state, 'received');
    assert.equal(s.count(), 0);
    assert.equal(s.timers.size, 0);
    if (kind === 'timeout')
      assert.equal(
        s.hook({ ...s.args, attempt: 'b'.repeat(32) }, true).state,
        'previous_fullscreen_attempt_unresolved',
      );
  }
  const s = scene();
  s.document.fullscreenElement = {};
  assert.equal(s.hook(s.args, true).state, 'fullscreen_baseline_changed');
  assert.equal(s.count(), 0);
});
