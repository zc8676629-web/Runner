/** 外域任务页协议离线测试；不连接浏览器，不打开页面。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import crypto from 'node:crypto';
import { createManagedOriginTabs } from '../managed-origin-tabs.mjs';

async function fixture(t, overrides = {}) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'runner-managed-tab-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const pages = new Map([
    ['root', 'https://workspace.example/app'],
    ['user-tab', 'https://profile.example/user/abc'],
  ]);
  const calls = { create: 0, close: [], dispatch: [] };
  const options = {
    ledgerPath: path.join(dir, 'ledger.json'),
    rootTargetId: 'root',
    listTargets: async () => [...pages.keys()],
    authorize: async ({ product_id, url }) =>
      product_id === 'product_a' &&
      new URL(url).origin === 'https://profile.example' &&
      /^\/user\/[a-z]+$/.test(new URL(url).pathname),
    createBackground: async (url) => {
      calls.create++;
      const target_id = 'created-' + calls.create;
      pages.set(target_id, url);
      return { target_id, created: true, background: true };
    },
    inspectTarget: async (target_id) =>
      pages.has(target_id) ? { target_id, type: 'page', url: pages.get(target_id) } : null,
    inspectCloseSafety: async () => ({ no_unsaved: true, no_pending: true }),
    closeTarget: async (target_id) => {
      calls.close.push(target_id);
      pages.delete(target_id);
      return { closed: true, target_id };
    },
    dispatchTarget: async (target_id, operation) => {
      calls.dispatch.push([target_id, operation]);
      return { ok: true };
    },
    ...overrides,
  };
  const manager = await createManagedOriginTabs(options);
  return { manager, calls, pages, options };
}
const scope = { lease_id: 'lease1', task_id: 'task1' };
const request = { product_id: 'product_a', url: 'https://profile.example/user/abc?token=secret' };

test('isolates user page, root pin and task scope; closes only created target', async (t) => {
  const f = await fixture(t);
  const acquired = await f.manager.acquire(scope, request);
  assert.equal(acquired.target_id, 'created-1');
  assert.deepEqual(await f.manager.dispatch(scope, 'eval', {}), { ok: true });
  await assert.rejects(
    () => f.manager.dispatch({ ...scope, task_id: 'other' }, 'eval', {}),
    /SCOPE_MISMATCH/,
  );
  assert.deepEqual(await f.manager.release(scope), { closed: true, repeated: false });
  assert.deepEqual(await f.manager.release(scope), { closed: true, repeated: true });
  assert.deepEqual(f.calls.close, ['created-1']);
  assert.ok(f.pages.has('root'));
  assert.ok(f.pages.has('user-tab'));
  const ledger = await fs.readFile(f.options.ledgerPath, 'utf8');
  assert.ok(!ledger.includes('secret'));
});

test('rejects other product and untrusted domain without creating target', async (t) => {
  const f = await fixture(t);
  await assert.rejects(
    () => f.manager.acquire(scope, { ...request, product_id: 'product_b' }),
    /URL_FORBIDDEN/,
  );
  await assert.rejects(
    () => f.manager.acquire(scope, { ...request, url: 'https://evil.example/user/abc' }),
    /URL_FORBIDDEN/,
  );
  assert.equal(f.calls.create, 0);
});

test('unknown create receipt survives restart and never replays', async (t) => {
  let attempts = 0;
  const f = await fixture(t, {
    createBackground: async () => {
      attempts++;
      throw Error('unknown');
    },
  });
  await assert.rejects(() => f.manager.acquire(scope, request), /CREATE_RECEIPT_UNKNOWN/);
  const restored = await createManagedOriginTabs(f.options);
  await assert.rejects(() => restored.acquire(scope, request), /PREVIOUS_DISPATCH_UNRESOLVED/);
  assert.equal(attempts, 1);
});

test('target drift and unsafe draft prevent action and closure', async (t) => {
  const f = await fixture(t, {
    inspectCloseSafety: async () => ({ no_unsaved: false, no_pending: true }),
  });
  const acquired = await f.manager.acquire(scope, request);
  await assert.rejects(() => f.manager.release(scope), /CLOSE_NOT_SAFE/);
  f.pages.set(acquired.target_id, 'https://profile.example/user/other');
  await assert.rejects(() => f.manager.dispatch(scope, 'eval', {}), /TARGET_CHANGED/);
  assert.deepEqual(f.calls.close, []);
});

test('unknown close receipt is never repeated', async (t) => {
  let attempts = 0;
  const f = await fixture(t, {
    closeTarget: async () => {
      attempts++;
      throw Error('unknown');
    },
  });
  await f.manager.acquire(scope, request);
  await assert.rejects(() => f.manager.release(scope), /CLOSE_RECEIPT_UNKNOWN/);
  const restored = await createManagedOriginTabs(f.options);
  await assert.rejects(() => restored.release(scope), /NOT_READY/);
  assert.equal(attempts, 1);
});

test('trusted product policies can independently authorize more than one product', async (t) => {
  const f = await fixture(t, {
    authorize: async ({ product_id, url }) => {
      const host = new URL(url).hostname;
      return (
        (product_id === 'product_a' && host === 'one.example') ||
        (product_id === 'product_b' && host === 'two.example')
      );
    },
  });
  await f.manager.acquire(scope, { product_id: 'product_a', url: 'https://one.example/user/abc' });
  const other = { task_id: 'task2', lease_id: 'lease2' };
  await assert.rejects(
    () =>
      f.manager.acquire(other, { product_id: 'product_b', url: 'https://one.example/user/abc' }),
    /URL_FORBIDDEN/,
  );
  const acquired = await f.manager.acquire(other, {
    product_id: 'product_b',
    url: 'https://two.example/user/abc',
  });
  assert.equal(acquired.target_id, 'created-2');
});

test('ready lease survives restart without creating a duplicate target', async (t) => {
  const f = await fixture(t);
  const first = await f.manager.acquire(scope, request);
  const restored = await createManagedOriginTabs(f.options);
  const next = await restored.acquire(scope, request);
  assert.equal(next.target_id, first.target_id);
  assert.equal(next.recovered, true);
  assert.equal(f.calls.create, 1);
});

test('existing user target cannot be adopted from a faulty create receipt', async (t) => {
  const f = await fixture(t, {
    createBackground: async () => ({ created: true, background: true, target_id: 'user-tab' }),
  });
  await assert.rejects(() => f.manager.acquire(scope, request), /CREATE_RECEIPT_UNKNOWN/);
  await assert.rejects(() => f.manager.release(scope), /NOT_READY/);
  assert.deepEqual(f.calls.close, []);
  assert.ok(f.pages.has('user-tab'));
});

test('independent instances reload persistent lease and do not duplicate target', async (t) => {
  const f = await fixture(t);
  const second = await createManagedOriginTabs(f.options);
  const first = await f.manager.acquire(scope, request);
  const recovered = await second.acquire(scope, request);
  assert.equal(recovered.target_id, first.target_id);
  assert.equal(recovered.recovered, true);
  assert.equal(f.calls.create, 1);
});

test('an existing cross-process lock fails closed without clearing it', async (t) => {
  const f = await fixture(t);
  const lock = f.options.ledgerPath + '.lock';
  await fs.writeFile(lock, 'unknown dispatcher');
  await assert.rejects(() => f.manager.acquire(scope, request), /LOCK_BUSY/);
  assert.equal(await fs.readFile(lock, 'utf8'), 'unknown dispatcher');
  assert.equal(f.calls.create, 0);
});

test('scope cannot call arbitrary worker operations', async (t) => {
  const f = await fixture(t);
  await f.manager.acquire(scope, request);
  await assert.rejects(
    () => f.manager.dispatch(scope, 'close_owned_children', {}),
    /OPERATION_FORBIDDEN/,
  );
  assert.deepEqual(f.calls.close, []);
});

test('revoked policy blocks later target dispatch and closing', async (t) => {
  let allowed = true;
  const f = await fixture(t, { authorize: async () => allowed });
  await f.manager.acquire(scope, { ...request, platform: 'example' });
  allowed = false;
  await assert.rejects(() => f.manager.dispatch(scope, 'eval', {}), /POLICY_CHANGED/);
  await assert.rejects(() => f.manager.release(scope), /POLICY_CHANGED/);
  assert.deepEqual(f.calls.close, []);
});

test('explicit recovery uses original URL and owned target once, preserving root and user page', async (t) => {
  let navigations = 0;
  const f = await fixture(t, {
    recoverTarget: async (id, source, destination) => {
      assert.equal(source, 'https://profile.example/home');
      assert.equal(destination, request.url);
      navigations++;
      f.pages.set(id, destination);
      return { dispatched: true };
    },
  });
  const { target_id } = await f.manager.acquire(scope, request);
  f.pages.set(target_id, 'https://profile.example/home');
  await assert.rejects(() => f.manager.dispatch(scope, 'eval', {}), /TARGET_CHANGED/);
  await assert.rejects(
    () => f.manager.recover(scope, 'https://profile.example/user/other'),
    /URL_FORBIDDEN/,
  );
  assert.equal((await f.manager.recover(scope, request.url)).recovered, true);
  assert.equal((await f.manager.recover(scope, request.url)).dispatched, false);
  assert.equal(navigations, 1);
  assert.equal(f.calls.create, 1);
  assert.ok(f.pages.has('root') && f.pages.has('user-tab'));
});

test('unknown recovery survives restart and never navigates twice', async (t) => {
  let navigations = 0;
  const f = await fixture(t, {
    recoverTarget: async () => {
      navigations++;
      throw Error('unknown');
    },
  });
  const { target_id } = await f.manager.acquire(scope, request);
  f.pages.set(target_id, 'https://profile.example/home');
  await assert.rejects(() => f.manager.recover(scope, request.url), /RECEIPT_UNKNOWN/);
  const restarted = await createManagedOriginTabs(f.options);
  await assert.rejects(() => restarted.recover(scope, request.url), /PREVIOUS_DISPATCH_UNRESOLVED/);
  assert.equal(navigations, 1);
  assert.ok(!(await fs.readFile(f.options.ledgerPath, 'utf8')).includes('secret'));
});

test('recovery refuses dirty or foreign-origin target', async (t) => {
  let navigations = 0;
  const f = await fixture(t, {
    inspectCloseSafety: async () => ({ no_unsaved: false, no_pending: true }),
    recoverTarget: async () => {
      navigations++;
    },
  });
  const { target_id } = await f.manager.acquire(scope, request);
  f.pages.set(target_id, 'https://profile.example/home');
  await assert.rejects(() => f.manager.recover(scope, request.url), /RECOVERY_NOT_SAFE/);
  f.pages.set(target_id, 'https://evil.test/home');
  await assert.rejects(() => f.manager.recover(scope, request.url), /RECOVERY_TARGET_CHANGED/);
  assert.equal(navigations, 0);
});

test('fixed inspection accepts same-origin drift only for its owned lease', async (t) => {
  const f = await fixture(t, {
    inspectFixedSafety: async () => ({ inspection_available: true, safe: false }),
  });
  const { target_id } = await f.manager.acquire(scope, request);
  f.pages.set(target_id, 'https://profile.example/home');
  assert.equal((await f.manager.inspect(scope)).owned, true);
  await assert.rejects(() => f.manager.inspect({ ...scope, task_id: 'other' }), /SCOPE_MISMATCH/);
  f.pages.set(target_id, 'https://evil.test/home');
  await assert.rejects(() => f.manager.inspect(scope), /INSPECTION_TARGET_CHANGED/);
});

const currentHash = (url) => crypto.createHash('sha256').update(url).digest('hex');
test('explicit confirmed redirect cleanup closes only the owned same-origin target', async (t) => {
  const f = await fixture(t);
  const { target_id } = await f.manager.acquire(scope, request);
  const currentUrl = 'https://profile.example/live/abc?private=secret';
  f.pages.set(target_id, currentUrl);
  await assert.rejects(() => f.manager.dispatch(scope, 'eval', {}), /TARGET_CHANGED/);
  await assert.rejects(() => f.manager.release(scope), /TARGET_CHANGED/);
  const hash = currentHash(currentUrl);
  assert.equal((await f.manager.releaseRedirected(scope, hash)).closed, true);
  assert.equal((await f.manager.releaseRedirected(scope, hash)).repeated, true);
  assert.deepEqual(f.calls.close, [target_id]);
  assert.ok(f.pages.has('root') && f.pages.has('user-tab'));
  assert.equal((await fs.readFile(f.options.ledgerPath, 'utf8')).includes('private='), false);
});
test('redirect cleanup rejects stale hash, another origin, task or dirty page', async (t) => {
  let dirty = true;
  const f = await fixture(t, {
    inspectCloseSafety: async () => ({ no_unsaved: !dirty, no_pending: true }),
  });
  const { target_id } = await f.manager.acquire(scope, request);
  f.pages.set(target_id, 'https://profile.example/live/abc');
  await assert.rejects(
    () => f.manager.releaseRedirected(scope, currentHash(request.url)),
    /CONFIRMATION_CHANGED/,
  );
  await assert.rejects(
    () =>
      f.manager.releaseRedirected(
        { ...scope, task_id: 'other' },
        currentHash(f.pages.get(target_id)),
      ),
    /SCOPE_MISMATCH/,
  );
  await assert.rejects(
    () => f.manager.releaseRedirected(scope, currentHash(f.pages.get(target_id))),
    /CLOSE_NOT_SAFE/,
  );
  dirty = false;
  f.pages.set(target_id, 'https://evil.test/live/abc');
  await assert.rejects(
    () => f.manager.releaseRedirected(scope, currentHash(f.pages.get(target_id))),
    /CONFIRMATION_CHANGED/,
  );
  assert.deepEqual(f.calls.close, []);
});
test('unknown redirected close persists intent and never dispatches again', async (t) => {
  let calls = 0;
  const f = await fixture(t, {
    closeTarget: async () => {
      calls++;
      throw Error('unknown');
    },
  });
  const { target_id } = await f.manager.acquire(scope, request);
  f.pages.set(target_id, 'https://profile.example/live/abc');
  const hash = currentHash(f.pages.get(target_id));
  await assert.rejects(() => f.manager.releaseRedirected(scope, hash), /RECEIPT_UNKNOWN/);
  const restored = await createManagedOriginTabs(f.options);
  await assert.rejects(() => restored.releaseRedirected(scope, hash), /NOT_READY/);
  assert.equal(calls, 1);
});

test('unknown named sync remains navigating across restart and never dispatches twice', async (t) => {
  let calls = 0;
  const f = await fixture(t, {
    navigateTarget: async () => {
      calls++;
      throw Error('lost receipt');
    },
  });
  await f.manager.acquire(scope, request);
  await assert.rejects(
    f.manager.navigate(scope, 'https://profile.example/user/def'),
    /NAVIGATE_RECEIPT_UNKNOWN/,
  );
  assert.equal((await f.manager.status(scope)).state, 'navigating');
  const restored = await createManagedOriginTabs(f.options);
  await assert.rejects(restored.navigate(scope, 'https://profile.example/user/def'), /NOT_READY/);
  assert.equal(calls, 1);
});

test('named sync cannot navigate an unsafe child or an unauthorized URL', async (t) => {
  let calls = 0;
  const f = await fixture(t, {
    inspectCloseSafety: async () => ({ no_unsaved: false, no_pending: true }),
    navigateTarget: async () => {
      calls++;
      return { dispatched: true };
    },
  });
  await f.manager.acquire(scope, request);
  await assert.rejects(
    f.manager.navigate(scope, 'https://profile.example/user/def'),
    /NAVIGATE_NOT_SAFE/,
  );
  await assert.rejects(f.manager.navigate(scope, 'https://evil.example/user/def'), /URL_FORBIDDEN/);
  assert.equal(calls, 0);
});
