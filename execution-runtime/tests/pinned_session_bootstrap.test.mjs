// 首次部署回归：仅使用模拟 CDP/Page 与临时文件，不连接或操作真实 Chrome。
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import net from 'node:net';
import { EventEmitter } from 'node:events';
import { installPinnedSession, runBrowserWorker } from '../browser-worker.mjs';
import {
  createPinnedOps,
  matchesEnvironmentUrl,
  validateEnvironmentUrl,
} from '../pinned-session-ops.mjs';

const environment = 'https://product.test/console/';
function page(target, url = environment + 'dashboard/same', options = {}) {
  const events = [];
  let closed = false;
  return Object.assign(new EventEmitter(), {
    events,
    url: () => url,
    setUrl(value) {
      url = value;
    },
    isClosed: () => closed,
    close() {
      closed = true;
    },
    title: async () => '离线固定页面',
    evaluate: async (expression) => {
      assert.equal(typeof expression, 'string', '显式绑定不读取旧 DOM 标记');
      return { expression, target };
    },
    bringToFront() {
      assert.fail('不得激活标签');
    },
    context: () => ({
      newCDPSession: async () => ({
        async send(method) {
          events.push(method);
          if (method === 'Target.getTargetInfo') {
            if (options.identityFailure) throw Error('fixture_identity_failure');
            return { targetInfo: options.emptyIdentity ? {} : { targetId: target } };
          }
          assert.equal(method, 'Emulation.setFocusEmulationEnabled');
          if (options.focusFailure) throw Error('fixture_background_failure');
          if (options.focusWait) await options.focusWait;
          return {};
        },
        async detach() {
          events.push('detach');
        },
      }),
    }),
  });
}
async function fixture(t, pages, savedPin) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'runner-bootstrap-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const pinFile = path.join(dir, 'pin.json');
  if (savedPin !== undefined) await fs.writeFile(pinFile, JSON.stringify(savedPin));
  const browser = {
    contexts: () => [{ pages: () => pages }],
    isConnected: () => true,
    version: () => 'mock-CDP',
    newPage() {
      assert.fail('不得新建标签');
    },
    connectOverCDP() {
      assert.fail('不得重复连接 Chrome');
    },
  };
  const ops = {};
  const config = {
    ops,
    browser,
    pinFile,
    environment,
    shots: { busy: false },
    setScreenshotPage() {},
  };
  const installed = await installPinnedSession(config);
  return { ops, browser, pinFile, config, installed };
}

test('first startup without a pin always exposes selection/status with stable target IDs', async (t) => {
  const pages = [page('first'), page('second'), page('outside', 'https://other.test/')];
  const { ops } = await fixture(t, pages);
  assert.equal(typeof ops.pin, 'function');
  const status = await ops.status();
  assert.equal(status.execution_pin, null);
  assert.deepEqual(
    status.pages.map((entry) => entry.target_id),
    ['first', 'second', null],
  );
  assert.deepEqual(
    status.pages.map((entry) => entry.eligible),
    [true, true, false],
  );
  await assert.rejects(ops.eval({ match: environment, expr: 'anything' }), /not_pinned/);
  const record = await ops.pin({ expectedTargetId: 'second' });
  assert.equal(record.target_id, 'second');
  assert.equal(record.bound_by, 'explicit_browser_target');
  assert.ok((await ops.status()).capabilities.includes('native_document_reload'));
  assert.equal((await ops.eval({ match: environment, expr: 'readonly' })).result.target, 'second');
  assert.deepEqual(pages[1].events, [
    'Target.getTargetInfo',
    'detach',
    'Emulation.setFocusEmulationEnabled',
  ]);
});

test('a unique complete URL binds without DOM markers; duplicate URLs require target ID', async (t) => {
  const selected = page('right', environment + 'dashboard/unique');
  const { ops } = await fixture(t, [selected, page('other')]);
  assert.equal((await ops.pin({ expectedUrl: selected.url() })).bound_by, 'unique_explicit_url');
  const duplicate = await fixture(t, [page('one'), page('two')]);
  await assert.rejects(
    duplicate.ops.pin({ expectedUrl: environment + 'dashboard/same' }),
    /not_unique:2/,
  );
  assert.equal((await duplicate.ops.status()).execution_pin, null);
});

test('both explicit selectors must refer to the same page and existing binding cannot drift', async (t) => {
  const a = page('a', environment + 'a'),
    b = page('b', environment + 'b');
  const { ops } = await fixture(t, [a, b]);
  await assert.rejects(ops.pin({ expectedTargetId: 'a', expectedUrl: b.url() }), /pin_conflict/);
  const first = await ops.pin({ expectedTargetId: 'a', expectedUrl: a.url() });
  assert.equal((await ops.pin({ expectedTargetId: 'a' })).page_id, first.page_id);
  await assert.rejects(ops.pin({ expectedTargetId: 'b' }), /pin_conflict/);
  await assert.rejects(ops.pin({ expectedUrl: b.url() }), /pin_conflict/);
  assert.equal((await ops.status()).execution_pin.target_id, 'a');
});

test('closed or wrong-site bound page never switches to a matching replacement', async (t) => {
  const old = page('old'),
    pages = [old, page('replacement')];
  const { ops } = await fixture(t, pages);
  await ops.pin({ expectedTargetId: 'old' });
  old.setUrl('https://product.test.evil/console/dashboard/same');
  await assert.rejects(ops.pin(), /url_mismatch/);
  await assert.rejects(ops.eval({ match: 'console', expr: 'fixture' }), /url_mismatch/);
  old.close();
  await assert.rejects(ops.pin({ expectedTargetId: 'replacement' }), /closed_no_auto_rebind/);
  assert.equal((await ops.status()).execution_pin.target_id, 'old');
});

test('saved target restores without marker and stale saved target stays locked', async (t) => {
  const restored = await fixture(t, [page('copy'), page('saved')], { target_id: 'saved' });
  assert.equal(restored.installed.restoreError, null);
  assert.equal((await restored.ops.status()).execution_pin.bound_by, 'same_saved_browser_target');
  const stale = await fixture(t, [page('replacement')], { target_id: 'missing' });
  assert.equal(stale.installed.restoreError, 'ORIGINAL_EXECUTION_TAB_NOT_BOUND');
  assert.equal((await stale.ops.status()).required_target_id, 'missing');
  await assert.rejects(
    stale.ops.pin({ expectedTargetId: 'replacement' }),
    /saved_execution_target_conflict/,
  );
  await assert.rejects(
    stale.ops.pin({ expectedUrl: environment + 'dashboard/same' }),
    /not_unique:0/,
  );
});

test('target identity read failure remains visible and cannot establish a guessed identity', async (t) => {
  for (const options of [{ identityFailure: true }, { emptyIdentity: true }]) {
    const selected = page('unreadable', environment + 'broken', options);
    const { ops, pinFile } = await fixture(t, [selected]);
    const row = (await ops.status()).pages[0];
    assert.equal(row.target_id, null);
    assert.ok(row.target_error);
    await assert.rejects(ops.pin({ expectedUrl: selected.url() }), /identity/);
    assert.equal((await ops.status()).execution_pin, null);
    await assert.rejects(fs.access(pinFile), /ENOENT/);
    assert.equal(selected.events.includes('Emulation.setFocusEmulationEnabled'), false);
  }
});

test('background setup failure does not publish pin or replay connection', async (t) => {
  const selected = page('failure', environment + 'broken', { focusFailure: true });
  const { ops, pinFile } = await fixture(t, [selected]);
  await assert.rejects(ops.pin({ expectedTargetId: 'failure' }), /fixture_background_failure/);
  assert.equal((await ops.status()).execution_pin, null);
  await assert.rejects(fs.access(pinFile), /ENOENT/);
  assert.equal(selected.events.at(-1), 'detach');
});

test('a concurrent first binding cannot race another target or publish partial identity', async (t) => {
  let finish;
  const focusWait = new Promise((resolve) => {
    finish = resolve;
  });
  const a = page('a', environment + 'a', { focusWait }),
    b = page('b', environment + 'b');
  const { ops } = await fixture(t, [a, b]);
  const first = ops.pin({ expectedTargetId: 'a' });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal((await ops.status()).execution_pin, null);
  await assert.rejects(ops.pin({ expectedTargetId: 'b' }), /pin_in_progress/);
  finish();
  assert.equal((await first).target_id, 'a');
});

test('environment is explicit HTTP(S) origin and segment-bounded path, never a string prefix', () => {
  assert.equal(validateEnvironmentUrl('http://localhost:3000/app/'), 'http://localhost:3000/app/');
  assert.equal(matchesEnvironmentUrl('https://product.test/console/a', environment), true);
  for (const url of [
    'https://product.test/console-other',
    'https://product.test.evil/console/a',
    'http://product.test/console/a',
  ]) {
    assert.equal(matchesEnvironmentUrl(url, environment), false);
  }
  for (const bad of [
    'file:///tmp/page',
    'javascript:alert(1)',
    'not a URL',
    'https://u:p@product.test/',
    'https://product.test/?secret=x',
    'https://product.test/#fragment',
  ]) {
    assert.throws(() => validateEnvironmentUrl(bad), /invalid_product_environment/);
  }
  assert.throws(
    () => createPinnedOps({ environment: 'file:///tmp' }),
    /invalid_product_environment/,
  );
});

test('saved pin corruption or environment change is diagnosed rather than reinitialized', async (t) => {
  await assert.rejects(fixture(t, [page('one')], {}), /saved_execution_pin_invalid/);
  await assert.rejects(
    fixture(t, [page('one')], { target_id: 'one', environment: 'https://different.test/' }),
    /environment_conflict/,
  );
});

test('duplicate worker port fails before any CDP connection or session-file write', async () => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'runner-duplicate-worker-'));
  const occupied = net.createServer();
  await new Promise((resolve) => occupied.listen(0, '127.0.0.1', resolve));
  const marker = path.join(dir, 'unexpected-connect');
  const fakeModule = path.join(dir, 'playwright-fixture.mjs');
  await fs.writeFile(
    fakeModule,
    `import fs from 'node:fs'; export const chromium = { connectOverCDP() { fs.writeFileSync(${JSON.stringify(marker)}, 'called'); throw Error('unexpected_CDP_connect'); } };`,
  );
  const patch = {
    RUNNER_PLAYWRIGHT_MODULE: fakeModule,
    RUNNER_PORT: String(occupied.address().port),
    RUNNER_OUTPUT_ROOT: dir,
    RUNNER_SESSION_FILE: path.join(dir, 'session.json'),
    RUNNER_PIN_FILE: path.join(dir, 'pin.json'),
    RUNNER_ENVIRONMENT: environment,
  };
  const old = Object.fromEntries(Object.keys(patch).map((key) => [key, process.env[key]]));
  Object.assign(process.env, patch);
  try {
    await assert.rejects(runBrowserWorker(), (error) => error.code === 'EADDRINUSE');
    await assert.rejects(fs.access(marker), /ENOENT/);
    await assert.rejects(fs.access(patch.RUNNER_SESSION_FILE), /ENOENT/);
  } finally {
    for (const [key, value] of Object.entries(old)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
    await new Promise((resolve) => occupied.close(resolve));
    await fs.rm(dir, { recursive: true, force: true });
  }
});
