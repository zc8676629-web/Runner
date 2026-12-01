/** 同target文档重载显式契约，不点击React reset、不重放业务。 */
import assert from 'node:assert/strict';
import test from 'node:test';
import { executeNativeAction } from '../native-action.mjs';

function scene({ clean = true, targetId = 'original', reloadFails = false } = {}) {
  const calls = [];
  let reads = 0;
  const session = {
    send: async () => ({ targetInfo: { targetId } }),
    detach: async () => calls.push('detach'),
  };
  const page = {
    url: () => 'https://fixture.test/result/66',
    evaluate: async () => (++reads === 1 ? { ok: true, label: '重新加载' } : clean),
    context: () => ({ newCDPSession: async () => session }),
    reload: async (options) => {
      calls.push({ reload: options });
      if (reloadFails) throw Object.assign(Error('timeout'), { name: 'TimeoutError' });
    },
    locator: () => {
      throw Error('reload must not click or hover');
    },
    bringToFront: () => {
      throw Error('must remain background');
    },
  };
  return { page, calls };
}
const args = {
  operation: 'click',
  target: 'recovery',
  observationToken: 'fresh',
  timeoutMs: 3800,
  documentReload: {
    version: 1,
    target_id: 'original',
    expected_url: 'https://fixture.test/result/66',
    no_unknown_business_submission: true,
  },
};

test('原pin、同URL且无未保存内容才单次document reload，不走按钮点击或前台', async () => {
  const f = scene();
  const result = await executeNativeAction(f.page, args);
  assert.equal(result.dispatched, true);
  assert.equal(result.mode, 'native-document-reload');
  assert.equal(f.calls.filter((call) => call.reload).length, 1);
  assert.equal(f.calls.at(-1), 'detach');
});
test('未核清业务、URL或target变化、表单占用拒绝重载', async () => {
  for (const [options, patch] of [
    [{}, { no_unknown_business_submission: false }],
    [{}, { expected_url: 'https://other.test' }],
    [{ targetId: 'other' }, {}],
    [{ clean: false }, {}],
  ]) {
    const f = scene(options);
    const result = await executeNativeAction(f.page, {
      ...args,
      documentReload: { ...args.documentReload, ...patch },
    });
    assert.equal(result.dispatched, false);
    assert.equal(f.calls.filter((call) => call.reload).length, 0);
  }
});
test('document reload开始后超时保留未知，不再点击或重载第二次', async () => {
  const f = scene({ reloadFails: true });
  const result = await executeNativeAction(f.page, args);
  assert.equal(result.dispatched, null);
  assert.equal(result.reason, 'document_reload_result_unknown');
  assert.equal(f.calls.filter((call) => call.reload).length, 1);
  assert.equal(f.calls.at(-1), 'detach');
});
