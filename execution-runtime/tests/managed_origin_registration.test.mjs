/** CDP已创建目标而Playwright尚未注册Page时，只允许有界等待同一个目标。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { createManagedOriginWorker } from '../managed-origin-worker.mjs';

async function fixture(t, mode, mappingWaitMs = 5000) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'origin-registration-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const url = 'https://profile.test/user/abc';
  const pages = new Map([
    ['root', 'https://workspace.test/'],
    ['user', url],
  ]);
  const counts = { create: 0, pin: 0, status: 0, inventory: 0 };
  const browser = {
    newBrowserCDPSession: async () => ({
      send: async (op, args) => {
        assert.equal(op, 'Target.createTarget');
        assert.equal(args.background, true);
        counts.create++;
        pages.set('owned', args.url);
        return { targetId: 'owned' };
      },
      detach: async () => {},
    }),
  };
  const worker = await createManagedOriginWorker({
    browser,
    policy: {
      version: 1,
      products: {
        demo: [{ origin: 'https://profile.test', path_prefix: '/user/', platform: 'demo' }],
      },
    },
    pinFile: path.join(dir, 'pin'),
    rootTargetId: 'root',
    outputRoot: dir,
    mappingWaitMs,
    inventory: async () => {
      counts.inventory++;
      if (mode === 'between' && counts.inventory === 4)
        pages.set('owned', 'https://profile.test/home');
      return [...pages].map(([target_id, url]) => ({ target_id, url, type: 'page' }));
    },
    createOperations: ({ requiredTargetId }) => ({
      pin: async ({ expectedTargetId, expectedUrl }) => {
        counts.pin++;
        assert.equal(requiredTargetId, 'owned');
        assert.equal(expectedTargetId, 'owned');
        assert.equal(expectedUrl, url);
        if (mode === 'delay' && counts.pin <= 2)
          throw Error('original_execution_marker_not_unique:0');
        if (mode === 'waiting') {
          pages.set('owned', 'https://profile.test/home');
          throw Error('original_execution_marker_not_unique:0');
        }
        if (mode === 'after') pages.set('owned', 'https://profile.test/home');
        if (mode === 'other-error') throw Error('original_execution_marker_not_unique:2');
        if (mode === 'timeout') throw Error('original_execution_marker_not_unique:0');
      },
      status: async () => {
        counts.status++;
        return { execution_pin: { target_id: 'owned' } };
      },
    }),
  });
  const scope = { task_id: 'task', lease_id: 'lease' };
  await worker.acquire(scope, { product_id: 'demo', platform: 'demo', url });
  return { worker, counts, pages, scope, url };
}

test('delayed Page registration waits in program and creates no second target', async (t) => {
  const f = await fixture(t, 'delay');
  const result = await f.worker.dispatch(f.scope, 'status', {});
  assert.equal(result.execution_pin.target_id, 'owned');
  assert.equal(f.counts.create, 1);
  assert.equal(f.counts.pin, 3);
  assert.equal(f.counts.status, 1);
  assert.equal(f.pages.get('user'), f.url);
  assert.equal(f.pages.get('root'), 'https://workspace.test/');
});
for (const mode of ['waiting', 'after', 'between']) {
  test('URL drift during initialization rejects exact target: ' + mode, async (t) => {
    const f = await fixture(t, mode);
    await assert.rejects(
      () => f.worker.dispatch(f.scope, 'status', {}),
      /MANAGED_TAB_TARGET_CHANGED/,
    );
    assert.equal(f.counts.create, 1);
    assert.equal(f.counts.status, 0);
    assert.equal(f.counts.pin, mode === 'between' ? 0 : 1);
  });
}
test('ambiguous mapping is never retried and absent mapping has bounded failure', async (t) => {
  const ambiguous = await fixture(t, 'other-error');
  await assert.rejects(
    () => ambiguous.worker.dispatch(ambiguous.scope, 'status', {}),
    /not_unique:2/,
  );
  assert.equal(ambiguous.counts.pin, 1);
  const missing = await fixture(t, 'timeout', 0);
  await assert.rejects(
    () => missing.worker.dispatch(missing.scope, 'status', {}),
    /REGISTRATION_TIMEOUT/,
  );
  assert.equal(missing.counts.pin, 1);
  assert.equal(missing.counts.create, 1);
});
