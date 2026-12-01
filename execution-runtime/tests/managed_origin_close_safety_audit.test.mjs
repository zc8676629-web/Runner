/** 关闭前创建CDP逻辑会话期间出现草稿时，不能沿用旧的safe结果。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { createManagedOriginWorker } from '../managed-origin-worker.mjs';

test('close rechecks unsaved state after asynchronous session preparation', async (t) => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'origin-close-audit-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const pages = new Map([['root', 'https://workspace.test/']]);
  let dirty = false;
  let sessions = 0;
  let closed = false;
  const browser = {
    newBrowserCDPSession: async () => {
      sessions += 1;
      if (sessions === 2) dirty = true;
      return {
        send: async (op, args) => {
          if (op === 'Target.createTarget') {
            pages.set('owned', args.url);
            return { targetId: 'owned' };
          }
          if (op === 'Target.closeTarget') {
            closed = true;
            pages.delete(args.targetId);
            return { success: true };
          }
          throw Error('unexpected command');
        },
        detach: async () => {},
      };
    },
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
    inventory: async () => [...pages].map(([target_id, url]) => ({ target_id, url, type: 'page' })),
    createOperations: () => ({
      pin: async () => {},
      eval: async () => ({
        result: { safe: !dirty, pending: false, url: pages.get('owned') },
      }),
    }),
  });
  const scope = { lease_id: 'audit', task_id: 'audit' };
  await worker.acquire(scope, {
    product_id: 'demo',
    platform: 'demo',
    url: 'https://profile.test/user/abc',
  });
  let rejected = false;
  try {
    await worker.release(scope);
  } catch {
    rejected = true;
  }
  assert.equal(closed, false, 'session preparation后页面已有草稿，却仍派发关闭');
  assert.equal(rejected, true);
});

for (const [message, reason] of [
  ['original_execution_marker_not_unique:0', 'TARGET_PAGE_MAPPING_UNAVAILABLE'],
  ['private-token-from-page', 'FIXED_SAFETY_INSPECTION_FAILED'],
]) {
  test(
    'fixed diagnostic classifies mapping failure without exposing raw errors: ' + reason,
    async (t) => {
      const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'origin-diagnostic-audit-'));
      t.after(() => fs.rm(dir, { recursive: true, force: true }));
      const pages = new Map([['root', 'https://workspace.test/']]);
      const browser = {
        newBrowserCDPSession: async () => ({
          send: async (_op, args) => {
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
        inventory: async () =>
          [...pages].map(([target_id, url]) => ({ target_id, url, type: 'page' })),
        createOperations: () => ({
          pin: async () => {
            throw Error(message);
          },
        }),
        mappingWaitMs: 0,
      });
      const scope = { lease_id: 'audit', task_id: 'audit' };
      await worker.acquire(scope, {
        product_id: 'demo',
        platform: 'demo',
        url: 'https://profile.test/user/abc',
      });
      pages.set('owned', 'https://profile.test/home?token=secret');
      const diagnostic = await worker.inspect(scope);
      assert.equal(diagnostic.reason, reason);
      assert.equal(diagnostic.inspection_available, false);
      assert.equal(diagnostic.path, '/home');
      assert.equal(JSON.stringify(diagnostic).includes('secret'), false);
      assert.equal(JSON.stringify(diagnostic).includes('private-token'), false);
    },
  );
}
