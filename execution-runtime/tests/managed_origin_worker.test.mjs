/** 同连接跨域worker接通离线验证，不连接或激活真实Chrome。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { createManagedOriginWorker, managedOriginAuthorizer } from '../managed-origin-worker.mjs';
import { createWorkerRequestDispatcher } from '../browser-worker.mjs';
const policy = {
  version: 1,
  products: {
    product_a: [
      {
        origin: 'https://profile.example',
        path_prefix: '/user/',
        platform: '甲',
        view_state_checkbox_rules: [
          { label_selector: 'label.view-toggle', exact_label: '仅显示匹配' },
        ],
      },
    ],
  },
};
const scope = { lease_id: 'lease1', task_id: 'task1' };
test('trusted policy rejects another product, origin, platform, and nested path', () => {
  const authorize = managedOriginAuthorizer(policy);
  const good = { product_id: 'product_a', url: 'https://profile.example/user/abc', platform: '甲' };
  assert.equal(authorize(good), true);
  for (const patch of [
    { product_id: 'other' },
    { platform: '乙' },
    { url: 'https://evil.test/user/abc' },
    { url: 'https://profile.example/user/abc/other' },
  ])
    assert.equal(authorize({ ...good, ...patch }), false);
});
test('acquire → scoped observe/native → safe close uses same browser and preserves root/user pages', async (t) => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'managed-worker-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const pages = new Map([
    ['root', 'https://workspace.test/'],
    ['user', 'https://profile.example/user/abc'],
  ]);
  const commands = [];
  let dirty = false;
  const browser = {
    newBrowserCDPSession: async () => ({
      send: async (op, args) => {
        commands.push([op, args]);
        if (op === 'Target.createTarget') {
          assert.equal(args.background, true);
          pages.set('owned', args.url);
          return { targetId: 'owned' };
        }
        if (op === 'Target.closeTarget') {
          pages.delete(args.targetId);
          return { success: true };
        }
        throw Error('unexpected command');
      },
      detach: async () => {},
    }),
  };
  const worker = await createManagedOriginWorker({
    browser,
    policy,
    pinFile: path.join(dir, 'pin'),
    rootTargetId: 'root',
    outputRoot: dir,
    inventory: async () => [...pages].map(([target_id, url]) => ({ target_id, url, type: 'page' })),
    createOperations: ({ requiredTargetId }) => ({
      pin: async () => {},
      status: async () => ({
        execution_pin: { target_id: requiredTargetId },
        pages: [{ url: pages.get(requiredTargetId) }],
      }),
      eval: async (args) => {
        if (args.expr.includes('inspectEntryPage')) {
          const parameters = JSON.parse(args.expr.slice(args.expr.lastIndexOf(')(') + 2, -1));
          const expected = new URL(pages.get(requiredTargetId)).pathname.startsWith('/user/')
            ? policy.products.product_a[0].view_state_checkbox_rules
            : [];
          assert.deepEqual(parameters.view_state_checkbox_rules, expected);
        }
        if (args.expr.includes('"operation":"navigate"')) {
          const operation = JSON.parse(args.expr.slice(args.expr.lastIndexOf(')(') + 2, -1));
          assert.equal(operation.source_url, pages.get(requiredTargetId));
          pages.set(requiredTargetId, operation.target_url);
          return { result: { dispatched: true } };
        }
        return args.expr.includes('inspectEntryPage')
          ? {
              result: {
                safe: !dirty,
                pending: false,
                url: pages.get(requiredTargetId),
                epoch: 42,
                dirty,
                dirty_fields: dirty
                  ? [
                      {
                        tag: 'SELECT',
                        type: 'select-one',
                        value: 'private-value',
                        label: 'private-label',
                      },
                    ]
                  : [],
              },
            }
          : { result: 'observed' };
      },
      native_act: async () => ({ dispatched: true }),
    }),
  });
  const request = {
    product_id: 'product_a',
    url: 'https://profile.example/user/abc',
    platform: '甲',
  };
  const receipt = await worker.acquire(scope, request);
  assert.equal(receipt.target_id, 'owned');
  pages.set('owned', 'https://profile.example/home?secret=private-query');
  await assert.rejects(() => worker.dispatch(scope, 'status', {}), /TARGET_CHANGED/);
  dirty = true;
  const diagnostic = await worker.inspect(scope);
  assert.equal(diagnostic.owned, true);
  assert.equal(diagnostic.path, '/home');
  assert.equal(diagnostic.epoch, 42);
  assert.equal(diagnostic.safe, false);
  assert.equal(diagnostic.dirty_control_types['select:select-one'], 1);
  assert.equal(JSON.stringify(diagnostic).includes('private-'), false);
  dirty = false;
  assert.equal((await worker.recover(scope, request.url)).recovered, true);
  const dispatch = createWorkerRequestDispatcher({
    ops: {},
    getTaskPool: () => null,
    isScreenshotBusy: () => false,
    getOriginTabs: () => worker,
  });
  assert.deepEqual(
    await dispatch({ origin_scope: scope, op: 'eval', args: { expr: 'page read' } }),
    { result: 'observed' },
  );
  assert.equal((await dispatch({ origin_scope: scope, op: 'native_act' })).dispatched, true);
  await assert.rejects(
    () => dispatch({ origin_scope: scope, task_scope: {}, op: 'eval' }),
    /SCOPE_UNAVAILABLE/,
  );
  await assert.rejects(
    () => dispatch({ origin_scope: scope, op: 'upload' }),
    /OPERATION_FORBIDDEN/,
  );
  dirty = true;
  await assert.rejects(() => worker.release(scope), /CLOSE_NOT_SAFE/);
  assert.ok(pages.has('owned'));
  dirty = false;
  assert.equal((await worker.release(scope)).closed, true);
  assert.ok(pages.has('root'));
  assert.ok(pages.has('user'));
  assert.equal(pages.has('owned'), false);
  assert.equal(commands.filter(([op]) => op === 'Target.createTarget').length, 1);
  assert.equal(commands.filter(([op]) => op === 'Target.closeTarget').length, 1);
});
test('worker without configured trusted policy rejects external scopes', async () => {
  const dispatch = createWorkerRequestDispatcher({
    ops: {},
    getTaskPool: () => null,
    isScreenshotBusy: () => false,
  });
  await assert.rejects(() => dispatch({ origin_scope: scope, op: 'eval' }), /SCOPE_UNAVAILABLE/);
});
