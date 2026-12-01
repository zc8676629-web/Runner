/** HTML5 原生拖动的送达语义和短期拦截清理，不连接浏览器。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { executeNativeAction } from '../native-action.mjs';

function fixture({
  dropFails = false,
  cleanupFails = false,
  staleBeforeDrop = false,
  previewPersists = false,
} = {}) {
  const calls = [];
  const session = new EventEmitter();
  let captured = false;
  session.send = async (method, params) => {
    calls.push({ method, params });
    if (
      method === 'Input.dispatchMouseEvent' &&
      params.type === 'mouseMoved' &&
      params.buttons === 1 &&
      !captured
    ) {
      captured = true;
      session.emit('Input.dragIntercepted', {
        data: {
          items: [{ mimeType: 'application/x-test', data: 'native' }],
          dragOperationsMask: 1,
        },
      });
    }
    if (dropFails && method === 'Input.dispatchDragEvent' && params.type === 'drop')
      throw Error('drop_failed');
    if (cleanupFails && method === 'Input.setInterceptDrags' && !params.enabled)
      throw Error('reset_failed');
  };
  session.detach = async () => calls.push({ method: 'detach' });
  let observations = 0;
  const page = {
    url: () => 'https://fixture.test/page',
    context: () => ({ newCDPSession: async () => session }),
    mouse: { move: async (x, y) => calls.push({ method: 'parkPointer', params: { x, y } }) },
    waitForFunction: async (_fn, _arg, options) => {
      calls.push({ method: 'waitTargetHit', options });
      if (previewPersists) throw Object.assign(Error('occluded'), { name: 'TimeoutError' });
    },
    evaluate: async () => {
      observations++;
      if (observations === 1) return { ok: true, label: 'source', html5Drag: true };
      return !(observations === 3 && staleBeforeDrop);
    },
    locator: () => ({
      hover: async () => calls.push({ method: 'trialHover' }),
      scrollIntoViewIfNeeded: async () => {},
      boundingBox: async () => ({ x: 10, y: 10, width: 80, height: 60 }),
    }),
  };
  return { page, calls, session };
}
const args = {
  operation: 'drag',
  target: 'source',
  dragTarget: 'target',
  observationToken: 'fresh',
  timeoutMs: 3800,
};

test('成功只提交一次drop并解除拦截、监听与逻辑会话', async () => {
  const f = fixture();
  const r = await executeNativeAction(f.page, args);
  assert.equal(r.dispatched, true);
  assert.equal(r.mode, 'native-html5');
  assert.equal(f.calls.filter((c) => c.params?.type === 'drop').length, 1);
  assert.equal(
    f.calls.filter((c) => c.method === 'Input.setInterceptDrags' && c.params.enabled === false)
      .length,
    1,
  );
  assert.equal(f.session.listenerCount('Input.dragIntercepted'), 0);
  assert.equal(f.calls.at(-1).method, 'detach');
});
test('未知drop与滚动后票据变化均不重放，并取消拖动', async () => {
  for (const settings of [{ dropFails: true }, { staleBeforeDrop: true }]) {
    const f = fixture(settings);
    const r = await executeNativeAction(f.page, args);
    assert.equal(r.dispatched, null);
    assert.equal(
      f.calls.filter((c) => c.params?.type === 'drop').length,
      settings.dropFails ? 1 : 0,
    );
    assert.equal(f.calls.filter((c) => c.params?.type === 'dragCancel').length, 1);
    assert.equal(f.session.listenerCount('Input.dragIntercepted'), 0);
    assert.equal(f.calls.at(-1).method, 'detach');
  }
});
test('清理异常明确阻止后续执行，仍然尝试释放自己的会话', async () => {
  const f = fixture({ cleanupFails: true });
  const r = await executeNativeAction(f.page, args);
  assert.equal(r.cleanup_required, true);
  assert.equal(f.calls.at(-1).method, 'detach');
});

test('HTML5源hover预览先原生移出，再试探目标；真实拖放也等目标命中后才drop', async () => {
  const f = fixture();
  const result = await executeNativeAction(f.page, args);
  assert.equal(result.dispatched, true);
  assert.deepEqual(
    f.calls.slice(0, 3).map((call) => call.method),
    ['trialHover', 'parkPointer', 'trialHover'],
  );
  const wait = f.calls.findIndex((call) => call.method === 'waitTargetHit');
  const drop = f.calls.findIndex((call) => call.params?.type === 'drop');
  assert.ok(wait > 0 && drop > wait);
  assert.ok(
    f.calls
      .slice(0, wait)
      .some(
        (call) =>
          call.method === 'Input.dispatchMouseEvent' &&
          call.params.x === 0 &&
          call.params.buttons === 1,
      ),
  );
});

test('持续遮罩不向遮罩drop，按下后的结果保留未知并清理原生拖动', async () => {
  const f = fixture({ previewPersists: true });
  const result = await executeNativeAction(f.page, args);
  assert.equal(result.dispatched, null);
  assert.equal(result.reason, 'drag_result_unknown');
  assert.equal(f.calls.filter((call) => call.params?.type === 'drop').length, 0);
  assert.equal(f.calls.filter((call) => call.params?.type === 'dragCancel').length, 1);
  assert.equal(f.session.listenerCount('Input.dragIntercepted'), 0);
});
