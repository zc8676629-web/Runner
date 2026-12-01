/** 离线验证同连接标签租约、恢复、动态复用和交错执行；不访问真实网页。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { createTaskTabPool } from '../task-tab-pool.mjs';

async function fixture(t) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'runner-tab-pool-'));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  const targets = ['a', 'b', 'c'].map((target_id) => ({
    target_id,
    type: 'page',
    url: 'https://example.test/console/',
  }));
  const calls = [];
  const options = {
    file: path.join(root, 'pool.json'),
    environment: 'https://example.test/console/',
    inventory: async () => ({ targets }),
    createOperations: async (scope) => ({
      status: async () => ({ target: scope.target_id }),
      eval: async ({ wait }) => {
        calls.push(['start', scope.task_id, scope.target_id]);
        if (wait) await wait;
        calls.push(['end', scope.task_id, scope.target_id]);
        return scope.target_id;
      },
      native_act: async () => {
        throw Object.assign(Error('unknown_delivery'), { dispatched: null });
      },
    }),
  };
  const pool = await createTaskTabPool(options);
  await pool.configure_pool({ pool_id: 'pool', target_ids: ['a', 'b', 'c'] });
  const scope = (task_id, target_id) => ({
    pool_id: 'pool',
    task_id,
    target_id,
    lease_id: 'lease-' + task_id,
  });
  return { pool, scope, options, calls, targets };
}

test('三标签交错执行且空闲标签可立即领取第四项，慢页不阻塞', async (t) => {
  const { pool, scope, calls } = await fixture(t);
  const scopes = ['a', 'b', 'c'].map((id) => scope(id, id));
  await Promise.all(scopes.map((s) => pool.acquire_task(s)));
  let finish;
  const slow = pool.dispatch(scopes[0], 'eval', {
    wait: new Promise((r) => {
      finish = r;
    }),
  });
  assert.equal(await pool.dispatch(scopes[1], 'eval', {}), 'b');
  assert.equal(await pool.dispatch(scopes[2], 'eval', {}), 'c');
  assert.equal(
    (await pool.release_task({ task_scope: scopes[0], completed: true })).released,
    false,
  );
  await pool.release_task({ task_scope: scopes[1], completed: true });
  const fourth = scope('four', 'b');
  await pool.acquire_task(fourth);
  assert.equal(await pool.dispatch(fourth, 'eval', {}), 'b');
  assert(!calls.some((row) => row[0] === 'end' && row[1] === 'a'));
  finish();
  await slow;
  assert.equal((await pool.pool_status()).slots.filter((s) => s.lease).length, 3);
});

test('同页排他、重复领取幂等、越权scope及第四槽拒绝', async (t) => {
  const { pool, scope } = await fixture(t);
  const a = scope('one', 'a');
  await Promise.all([pool.acquire_task(a), pool.acquire_task(a)]);
  await assert.rejects(pool.acquire_task(scope('two', 'a')), /lease_mismatch/);
  await assert.rejects(pool.acquire_task(scope('one', 'b')), /already_leased/);
  await assert.rejects(pool.dispatch({ ...a, lease_id: 'wrong' }, 'eval', {}), /lease_mismatch/);
  await assert.rejects(pool.configure_pool({ pool_id: 'other', target_ids: ['a'] }), /pool_leased/);
  await assert.rejects(
    pool.configure_pool({ pool_id: 'pool', target_ids: ['a', 'b', 'c', 'd'] }),
    /invalid/,
  );
  await assert.rejects(pool.dispatch(a, 'pin', {}), /rebinding_forbidden/);
});

test('重启恢复未知送达任务仍占原标签，关闭目标不自动替换', async (t) => {
  const { pool, scope, options, targets } = await fixture(t);
  const a = scope('one', 'a');
  await pool.acquire_task(a);
  await assert.rejects(pool.dispatch(a, 'native_act', {}), /unknown_delivery/);
  await assert.rejects(pool.release_task({ task_scope: a, completed: false }), /not_safe/);
  const restarted = await createTaskTabPool(options);
  assert.equal((await restarted.pool_status()).slots[0].lease.task_id, 'one');
  await restarted.acquire_task(a);
  await assert.rejects(restarted.acquire_task(scope('new', 'a')), /lease_mismatch/);
  targets.splice(1, 1);
  const closed = (await restarted.pool_status()).slots.find((s) => s.target_id === 'b');
  assert.equal(closed.ready, false);
  await assert.rejects(restarted.acquire_task(scope('new', 'b')), /unavailable/);
});

test('未加载完的空闲标签不派发，跨环境路径不能冒充目标', async (t) => {
  const { options, scope, targets } = await fixture(t);
  const pool = await createTaskTabPool({ ...options, isReady: async () => false });
  assert((await pool.pool_status()).slots.every((s) => s.ready === false));
  await assert.rejects(pool.acquire_task(scope('one', 'a')), /not_ready/);
  targets[0].url = 'https://example.test/console-evil/';
  await assert.rejects(pool.acquire_task(scope('one', 'a')), /unavailable/);
});

test('释放回执丢失后重复归还幂等，异步截图完成前不能回收', async (t) => {
  const { options, scope } = await fixture(t);
  let screenshotBusy = true;
  const pool = await createTaskTabPool({
    ...options,
    createOperations: async () => ({
      isBusy: () => screenshotBusy,
    }),
  });
  const a = scope('one', 'a');
  await pool.acquire_task(a);
  assert.equal((await pool.release_task({ task_scope: a, completed: true })).released, false);
  screenshotBusy = false;
  await pool.release_task({ task_scope: a, completed: true });
  const restarted = await createTaskTabPool(options);
  assert.equal((await restarted.release_task({ task_scope: a, completed: true })).repeated, true);
  await assert.rejects(restarted.acquire_task(a), /lease_completed/);
  await restarted.configure_pool({ pool_id: 'pool', target_ids: [] });
  assert.equal(restarted.isConfigured(), false);
});

test('损坏的持久化标签数、重复target和租约目标不匹配被拒绝', async (t) => {
  const { options, scope } = await fixture(t);
  const base = JSON.parse(await fs.readFile(options.file, 'utf8'));
  for (const change of [
    { target_ids: ['a', 'b', 'c', 'd'] },
    { target_ids: ['a', 'a'] },
    { leases: { a: scope('one', 'b') } },
    { leases: { a: scope('one', 'a'), b: scope('one', 'b') } },
  ]) {
    await fs.writeFile(options.file, JSON.stringify({ ...base, ...change }));
    await assert.rejects(createTaskTabPool(options), /saved_task_pool_invalid/);
  }
});

test('挂起的就绪检查有界返回，其他标签可领取且不重复探测挂起页', async (t) => {
  const { options, scope } = await fixture(t);
  const calls = [];
  let settle;
  const pending = new Promise((resolve) => {
    settle = resolve;
  });
  const pool = await createTaskTabPool({
    ...options,
    readinessTimeoutMs: 20,
    isReady: async (target) => {
      calls.push(target);
      return target === 'a' ? pending : true;
    },
  });
  for (let index = 0; index < 2; index++) {
    const status = await pool.pool_status();
    assert.equal(status.slots[0].reason, 'target_readiness_timeout');
    assert.equal(status.slots[0].ready, false);
    assert.equal(status.slots[1].ready, true);
  }
  assert.equal(calls.filter((id) => id === 'a').length, 1);
  const b = scope('ready-task', 'b');
  await pool.acquire_task(b);
  assert.equal(await pool.dispatch(b, 'eval', {}), 'b');
  assert.equal((await pool.release_task({ task_scope: b, completed: true })).released, true);
  settle(true);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal((await pool.pool_status()).slots[0].ready, true);
  assert.equal(calls.filter((id) => id === 'a').length, 1);
});

test('产品根地址省略末尾斜杠仍能配置同一池，跨域和不同业务路径继续拒绝', async (t) => {
  const { options } = await fixture(t);
  const pool = await createTaskTabPool({
    ...options,
    file: options.file + '.root',
    environment: 'https://example.test',
  });
  await pool.configure_pool({
    pool_id: 'pool',
    target_ids: ['a'],
    environment: 'https://example.test',
  });
  await assert.rejects(
    pool.configure_pool({
      pool_id: 'pool',
      target_ids: ['a'],
      environment: 'https://other.test/console',
    }),
    /environment_conflict/,
  );
  await assert.rejects(
    pool.configure_pool({
      pool_id: 'pool',
      target_ids: ['a'],
      environment: 'https://example.test/different',
    }),
    /environment_conflict/,
  );
});

test('领取时就绪检查挂起不能永久占住控制队列或提前写入租约', async (t) => {
  const { options, scope } = await fixture(t);
  const pool = await createTaskTabPool({
    ...options,
    readinessTimeoutMs: 20,
    isReady: async (target) => (target === 'a' ? new Promise(() => {}) : true),
  });
  const b = scope('existing', 'b');
  await pool.acquire_task(b);
  const rejected = assert.rejects(pool.acquire_task(scope('hung', 'a')), /not_ready/);
  const released = pool.release_task({ task_scope: b, completed: true });
  await rejected;
  assert.equal((await released).released, true);
  const status = await pool.pool_status();
  assert.equal(status.slots[0].lease, null);
  assert.equal(status.slots[1].lease, null);
});
