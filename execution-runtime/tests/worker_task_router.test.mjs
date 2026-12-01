/** 离线 HTTP 验证生产派发路由的 scope、三页交错及旧操作隔离。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { createTaskTabPool } from '../task-tab-pool.mjs';
import { createWorkerRequestDispatcher, workerErrorPayload } from '../browser-worker.mjs';

test('真实HTTP经过生产路由后scope保持独立，截图上传不能串页', async (t) => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'runner-http-pool-'));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  const seen = [];
  const pool = await createTaskTabPool({
    file: path.join(root, 'pool.json'),
    environment: 'https://example.test/console/',
    inventory: async () => ({
      targets: ['a', 'b', 'c'].map((target_id) => ({
        target_id,
        type: 'page',
        url: 'https://example.test/console/',
      })),
    }),
    createOperations: async (scope) =>
      Object.fromEntries(
        ['status', 'eval', 'native_act', 'native_upload', 'screenshot_async'].map((op) => [
          op,
          async (args) => {
            seen.push({ scope, op, args });
            return { target_id: scope.target_id, task_id: scope.task_id, op };
          },
        ]),
      ),
  });
  const ops = Object.fromEntries(
    ['configure_pool', 'pool_status', 'acquire_task', 'release_task'].map((op) => [
      op,
      (args) => pool[op](args),
    ]),
  );
  ops.eval = () => assert.fail('旧操作不得执行');
  ops.native_act = ops.eval;
  const dispatch = createWorkerRequestDispatcher({
    ops,
    getTaskPool: () => pool,
    isScreenshotBusy: () => false,
  });
  const server = http.createServer(async (req, res) => {
    let data = '';
    for await (const chunk of req) data += chunk;
    const payload = JSON.parse(data);
    try {
      res.end(JSON.stringify(await dispatch(payload)));
    } catch (error) {
      res.statusCode = 500;
      res.end(JSON.stringify(workerErrorPayload(error, payload.op)));
    }
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const request = async (payload) => {
    const response = await fetch(`http://127.0.0.1:${server.address().port}/`, {
      method: 'POST',
      body: JSON.stringify(payload),
    });
    return { status: response.status, body: await response.json() };
  };
  assert.equal(
    (
      await request({
        op: 'configure_pool',
        args: { pool_id: 'pool', target_ids: ['a', 'b', 'c'] },
      })
    ).status,
    200,
  );
  const scopes = ['a', 'b', 'c'].map((id) => ({
    pool_id: 'pool',
    task_id: 'task-' + id,
    target_id: id,
    lease_id: 'lease-' + id,
  }));
  await Promise.all(scopes.map((args) => request({ op: 'acquire_task', args })));
  for (const op of ['eval', 'native_act', 'native_upload', 'screenshot_async', 'status']) {
    const results = await Promise.all(
      scopes.map((task_scope) => request({ op, task_scope, args: { ticket: op } })),
    );
    assert.deepEqual(
      results.map((r) => r.body.target_id),
      ['a', 'b', 'c'],
    );
    assert(results.every((r) => r.status === 200));
  }
  for (const op of [
    'eval',
    'native_act',
    'native_upload',
    'screenshot_async',
    'page_handoff',
    'open_tab',
  ]) {
    const result = await request({ op, args: {} });
    assert.equal(result.status, 500);
    assert.equal(result.body.reason, 'task_scope_required');
  }
  const foreign = await request({
    op: 'native_act',
    task_scope: { ...scopes[0], lease_id: 'wrong' },
    args: {},
  });
  assert.equal(foreign.body.dispatched, false);
  assert.equal(foreign.body.reason, 'task_lease_mismatch');
  assert.equal(seen.length, 15);
});

test('旧动作在途时不得配置或领取池，避免切换窗口产生竞争', async () => {
  let finish;
  const pool = {
    isConfigured: () => false,
    configure_pool: () => assert.fail('在途不配置'),
    acquire_task: () => assert.fail('在途不领取'),
  };
  const ops = {
    eval: () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
    configure_pool: pool.configure_pool,
    acquire_task: pool.acquire_task,
  };
  const dispatch = createWorkerRequestDispatcher({
    ops,
    getTaskPool: () => pool,
    isScreenshotBusy: () => false,
  });
  const pending = dispatch({ op: 'eval', args: {} });
  await assert.rejects(dispatch({ op: 'configure_pool', args: {} }), /legacy_execution_busy/);
  await assert.rejects(dispatch({ op: 'acquire_task', args: {} }), /legacy_execution_busy/);
  finish();
  await pending;
});
