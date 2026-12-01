/** 命名后台预览的实际句柄与持久租约行为；不连接用户Chrome或业务站点。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import crypto from 'node:crypto';
import { createManagedOriginTabs } from '../managed-origin-tabs.mjs';
import {
  createNamedPreviewController,
  validateNamedPreviewPolicy,
  namedPreviewHook,
  verifyNamedPreviewFrontend,
} from '../named-preview.mjs';
import { createWorkerNamedPreviewFactory } from '../browser-worker.mjs';

const policy = {
  version: 1,
  window_name: 'neutral-review',
  allowed_features: ['width=100,height=80', ''],
  source_origin: 'https://neutral.example',
  source_path_prefix: '/tasks/',
  source_script: { path: '/assets/review-v1.js', sha256: 'a'.repeat(64) },
  targets: [
    { origin: 'https://profile.example', path_prefix: '/person/', platform: 'neutral' },
    { origin: 'https://another.example', path_prefix: '/people/', platform: 'neutral' },
  ],
};

async function fixture(t, root = 'root-a', overrides = {}) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'named-preview-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const calls = [],
    pages = new Map([
      [root, 'https://neutral.example/tasks/one'],
      ['user-owned', 'https://profile.example/person/a'],
    ]);
  let unsafe = false;
  const backend = await createManagedOriginTabs({
    ledgerPath: path.join(dir, 'ledger.json'),
    rootTargetId: root,
    listTargets: async () => [...pages.keys()],
    authorize: async ({ url }) => {
      const u = new URL(url);
      return (
        !u.search &&
        policy.targets.some(
          (x) =>
            u.origin === x.origin &&
            u.pathname.startsWith(x.path_prefix) &&
            /^[a-z]+$/.test(u.pathname.slice(x.path_prefix.length)),
        )
      );
    },
    inspectTarget: async (id) =>
      pages.has(id) ? { target_id: id, type: 'page', url: pages.get(id) } : null,
    inspectCloseSafety: async () => ({ no_unsaved: !unsafe, no_pending: true }),
    createBackground: async (url) => {
      const id = 'owned-' + root + '-' + calls.filter((x) => x.op === 'create').length;
      calls.push({ op: 'create', url, id, background: true });
      pages.set(id, url);
      return { target_id: id, background: true, created: true };
    },
    navigateTarget: async (id, source, url) => {
      assert.equal(pages.get(id), source);
      calls.push({ op: 'navigate', id, url });
      pages.set(id, url);
      return { dispatched: true };
    },
    closeTarget: async (id) => {
      calls.push({ op: 'close', id });
      pages.delete(id);
      return { closed: true, target_id: id };
    },
    dispatchTarget: async () => {
      throw Error('not needed');
    },
  });
  const original = (...args) => {
    calls.push({ op: 'original', args });
    return 'native';
  };
  const context = vm.createContext({
    window: { open: original },
    URL,
    location: { href: pages.get(root) },
  });
  const page = {
    url: () => context.location.href,
    isClosed: () => false,
    evaluate: async (fn, args) =>
      vm.runInContext(`(${fn.toString()})(${JSON.stringify(args)})`, context),
  };
  const manager = await createNamedPreviewController({
    page,
    sourceTargetId: root,
    policy,
    productId: 'neutral',
    policyId: 'review',
    taskId: root + '-run-unique',
    backend,
    verifyVersion: async () => true,
    intervalMs: 60000,
    ...overrides,
  });
  t.after(() => manager.release().catch(() => {}));
  const run = (code) => vm.runInContext(code, context);
  const open = (url = 'https://profile.example/person/a') =>
    run(
      `window.handle=window.open(${JSON.stringify(url)},'neutral-review','width=100,height=80'); window.handle.focus();`,
    );
  return {
    manager,
    backend,
    calls,
    pages,
    page,
    context,
    original,
    run,
    open,
    setUnsafe: (value) => {
      unsafe = value;
    },
  };
}

test('neutral named handle opens, syncs cross-origin on the same target, suppresses focus and closes', async (t) => {
  const f = await fixture(t);
  f.open();
  assert.equal(f.run('window.handle.closed'), false);
  await f.manager.flush();
  const bound = f.manager.status().binding;
  assert.equal(bound.url, 'https://profile.example/person/a');
  assert.equal(f.run('window.__runnerNamedPreviewV1.state.current.pending'), false);
  assert.equal(
    f.run('window.__runnerNamedPreviewV1.state.current.binding.target_id'),
    bound.target_id,
  );
  f.open('https://another.example/people/b');
  assert.equal(f.run('window.__runnerNamedPreviewV1.state.current.pending'), true);
  await f.manager.flush();
  const creates = f.calls.filter((x) => x.op === 'create'),
    sync = f.calls.filter((x) => x.op === 'navigate');
  assert.equal(creates.length, 1);
  assert.equal(sync.length, 1);
  assert.equal(sync[0].id, creates[0].id);
  assert.equal(
    f.calls.some((x) => ['focus', 'activate', 'original'].includes(x.op)),
    false,
  );
  f.run('window.handle.close()');
  await f.manager.flush();
  assert.equal(f.run('window.handle.closed'), true);
  assert.equal(f.run('window.__runnerNamedPreviewV1.state.current.binding'), null);
  assert.equal(f.manager.status().binding, null);
  assert(f.pages.has('root-a'));
  assert(f.pages.has('user-owned'));
  const release = await f.manager.release();
  assert.equal(release.restored, true);
  assert.equal(f.context.window.open, f.original);
});

test('nonmatching windows keep original behavior; URL query, changed features and unknown origin are refused', async (t) => {
  const f = await fixture(t);
  assert.equal(f.run("window.open('/ordinary','other-name')"), 'native');
  assert.throws(() => f.open('https://evil.example/person/a'), /URL_OR_FEATURES_FORBIDDEN/);
  await f.manager.flush();
  assert.equal(f.calls.filter((x) => x.op === 'create').length, 0);
  assert.equal((await f.manager.release()).restored, true);
});

test("unrelated same-policy tasks never close or reuse each other's target", async (t) => {
  const a = await fixture(t, 'root-a'),
    b = await fixture(t, 'root-b');
  a.open();
  b.open();
  await a.manager.flush();
  await b.manager.flush();
  await a.manager.release();
  assert.equal(b.calls.filter((x) => x.op === 'close').length, 0);
  assert.equal(b.run('window.handle.closed'), false);
  assert.equal((await b.manager.flush()).last_error, null);
});

test('unsaved child refuses sync and cleanup, remains owned while the hook is fully restored', async (t) => {
  const f = await fixture(t);
  f.open();
  await f.manager.flush();
  f.setUnsafe(true);
  f.open('https://another.example/people/b');
  assert.equal((await f.manager.flush()).last_error, 'MANAGED_TAB_NAVIGATE_NOT_SAFE');
  assert.equal(f.calls.filter((x) => x.op === 'navigate').length, 0);
  assert.equal(
    f.run('window.__runnerNamedPreviewV1.state.current.binding.url'),
    'https://profile.example/person/a',
  );
  assert.equal(f.run('window.__runnerNamedPreviewV1.state.error'), 'MANAGED_TAB_NAVIGATE_NOT_SAFE');
  const release = await f.manager.release();
  assert.equal(release.retained_owned_child, true);
  assert.equal(release.restored, true);
  assert.equal(f.calls.filter((x) => x.op === 'close').length, 0);
});

test('source identity changes stop all automatic operations and preserve cleanup ownership', async (t) => {
  const f = await fixture(t);
  f.open();
  await f.manager.flush();
  f.context.location.href = 'https://neutral.example/tasks/different';
  assert.equal((await f.manager.flush()).last_error, 'NAMED_PREVIEW_SOURCE_IDENTITY_CHANGED');
  assert.throws(() => f.open(), /SOURCE_IDENTITY_CHANGED/);
  assert.equal((await f.manager.release()).restored, true);
});

test('manual close updates closed and a later open receives a new owned target', async (t) => {
  const f = await fixture(t);
  f.open();
  await f.manager.flush();
  const first = f.calls.find((x) => x.op === 'create').id;
  f.pages.delete(first);
  await f.manager.flush();
  assert.equal(f.run('window.handle.closed'), true);
  f.open('https://profile.example/person/b');
  assert.equal((await f.manager.flush()).last_error, null);
  assert.equal(f.calls.filter((x) => x.op === 'create').length, 2);
});

test('unknown frontend version refuses installation, and a foreign hook is never overwritten', async (t) => {
  await assert.rejects(
    fixture(t, 'root-a', { verifyVersion: async () => false }),
    /FRONTEND_VERSION_UNKNOWN/,
  );
  const f = await fixture(t);
  await assert.rejects(
    f.page.evaluate(namedPreviewHook, { op: 'install', token: 'other', policy }),
    /HOOK_BUSY_OR_UNKNOWN_VERSION/,
  );
  f.context.window.open = () => null;
  await assert.rejects(f.manager.release(), /RESTORE_UNCONFIRMED/);
});

test('frozen policy validation is product-neutral and rejects unknown version or permissive paths', () => {
  assert.equal(
    validateNamedPreviewPolicy({ version: 1, product_id: 'neutral', policies: { review: policy } })
      .policies.review.window_name,
    'neutral-review',
  );
  assert.throws(() => validateNamedPreviewPolicy({ version: 2 }), /POLICY_INVALID/);
  assert.throws(
    () =>
      validateNamedPreviewPolicy({
        version: 1,
        product_id: 'neutral',
        policies: { review: { ...policy, targets: [{ ...policy.targets[0], path_prefix: '/' }] } },
      }),
    /POLICY_INVALID/,
  );
});

test('version verification checks both actual loaded resource and exact source bytes', async () => {
  const bytes = new TextEncoder().encode('version one');
  const context = vm.createContext({
    URL,
    Uint8Array,
    location: { href: 'https://neutral.example/tasks/a' },
    document: { scripts: [{ src: 'https://neutral.example/assets/review-v1.js' }] },
    performance: { getEntriesByType: () => [] },
    crypto: crypto.webcrypto,
    fetch: async () => ({ ok: true, arrayBuffer: async () => bytes.buffer }),
  });
  const page = {
    evaluate: async (fn, args) =>
      vm.runInContext(`(${fn.toString()})(${JSON.stringify(args)})`, context),
  };
  const valid = {
    ...policy,
    source_script: {
      ...policy.source_script,
      sha256: crypto.createHash('sha256').update(bytes).digest('hex'),
    },
  };
  assert.equal(await verifyNamedPreviewFrontend(page, valid), true);
  assert.equal(await verifyNamedPreviewFrontend(page, policy), false);
});

test('queued commands cannot widen the trusted URL policy, and empty sync features are explicit', async (t) => {
  const f = await fixture(t);
  f.open();
  await f.manager.flush();
  f.run(
    "window.synced=window.open('https://profile.example/person/b','neutral-review'); window.synced.focus();",
  );
  assert.equal((await f.manager.flush()).last_error, null);
  assert.equal(f.run('window.synced === window.handle'), true);
  f.run(
    "window.__runnerNamedPreviewV1.state.queue.push({sequence:99,op:'open',generation:1,url:'https://profile.example/person/a?token=bad'});",
  );
  assert.equal((await f.manager.flush()).last_error, 'NAMED_PREVIEW_URL_FORBIDDEN');
  assert.equal(f.calls.filter((x) => x.op === 'navigate').length, 1);
});

test('unknown sync never replays on subsequent flush', async (t) => {
  const f = await fixture(t);
  f.open();
  await f.manager.flush();
  const old = f.backend.navigate;
  let calls = 0;
  f.backend.navigate = async (...args) => {
    calls++;
    await old(...args);
    throw Error('receipt unknown');
  };
  f.open('https://profile.example/person/b');
  assert.equal((await f.manager.flush()).last_error, 'receipt unknown');
  await f.manager.flush();
  assert.equal(calls, 1);
  // 句柄不允许错误后的隐式重开或原生focus回退。
  assert.throws(() => f.open(), /receipt unknown/);
});

test('retained unsafe preview has a repeatable safe cleanup entry without reinstalling a hook', async (t) => {
  const f = await fixture(t);
  f.open();
  await f.manager.flush();
  f.setUnsafe(true);
  const first = await f.manager.release();
  assert.equal(first.retained_owned_child, true);
  assert.equal(first.restored, true);
  assert.equal(f.context.window.open, f.original);
  f.setUnsafe(false);
  const second = await f.manager.release();
  assert.equal(second.retained_owned_child, false);
  assert.equal(second.restored, true);
  assert.equal(f.calls.filter((x) => x.op === 'close').length, 1);
  assert.equal(f.pages.has('user-owned'), true);
});

test('production worker rejects malformed inventory before installing a hook or dispatching native input', async () => {
  let evaluated = 0;
  const factory = createWorkerNamedPreviewFactory({
    browser: {},
    outputRoot: '/unused',
    policy: { version: 1, product_id: 'neutral', policies: { review: policy } },
    readTargets: async () => ({ read_only: true, targets: 'unexpected shape' }),
  });
  await assert.rejects(
    factory({
      page: {
        evaluate: async () => {
          evaluated++;
        },
      },
      sourceTargetId: 'root',
      policyId: 'review',
      taskId: 'run-one',
      pinFile: '/unused/pin',
    }),
    /NAMED_PREVIEW_TARGET_INVENTORY_INVALID/,
  );
  assert.equal(evaluated, 0);
});

test('pre-intent acquire failure preserves first cause and leaves a closed idempotent handle after restore', async (t) => {
  const f = await fixture(t);
  f.backend.acquire = async () => {
    throw Error('(intermediate value).map is not a function');
  };
  f.open();
  assert.equal((await f.manager.flush()).last_error, '(intermediate value).map is not a function');
  const result = await f.manager.release();
  assert.equal(result.active_lease, null);
  assert.equal(result.retained_owned_child, false);
  assert.equal(result.last_error, '(intermediate value).map is not a function');
  assert.equal(result.cleanup_error, null);
  assert.equal(result.restored, true);
  assert.equal(f.run('window.handle.closed'), true);
  assert.doesNotThrow(() => f.run('window.handle.close(); window.handle.focus();'));
  assert.equal(f.calls.filter((x) => x.op === 'create' || x.op === 'close').length, 0);
});

test('released unsafe handle remains truthfully open but cannot break a later frontend close callback', async (t) => {
  const f = await fixture(t);
  f.open();
  await f.manager.flush();
  f.setUnsafe(true);
  assert.equal((await f.manager.release()).retained_owned_child, true);
  assert.equal(f.run('window.handle.closed'), false);
  assert.doesNotThrow(() => f.run('window.handle.close(); window.handle.focus();'));
  assert.equal(f.calls.filter((x) => x.op === 'close').length, 0);
});

test('spontaneous child URL drift invalidates binding readiness and never closes or adopts another page', async (t) => {
  const f = await fixture(t);
  f.open();
  await f.manager.flush();
  const binding = f.manager.status().binding;
  f.pages.set(binding.target_id, 'https://profile.example/person/different');
  assert.equal((await f.manager.flush()).last_error, 'MANAGED_TAB_TARGET_CHANGED');
  assert.equal(f.run('window.__runnerNamedPreviewV1.state.error'), 'MANAGED_TAB_TARGET_CHANGED');
  assert.equal(f.manager.status().binding.url, binding.url);
  assert.equal((await f.manager.release()).retained_owned_child, true);
  assert.equal(f.calls.filter((x) => x.op === 'close').length, 0);
});
