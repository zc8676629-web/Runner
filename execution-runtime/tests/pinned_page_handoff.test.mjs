/** 标准worker跨页隔离回归：复用原Page/CDP逻辑session，不连接/激活真实浏览器。 */
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { createPinnedOps } from '../pinned-session-ops.mjs';
import { workerErrorPayload } from '../browser-worker.mjs';

const origin = 'https://product.test';
const rootUrl = origin + '/console/project/11';
const childUrl = origin + '/review/22?platform=one';

async function fixture(
  t,
  { unknown = false, noChild = false, extraChild = false, forbiddenTargetIds = [] } = {},
) {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'runner-worker-handoff-'));
  t.after(() => fs.rm(directory, { recursive: true, force: true }));
  const context = new EventEmitter();
  const pages = [];
  const commands = [];
  const actualClicks = [];
  const rawIds = new Set();
  let onClick;
  context.pages = () => [...pages];
  context.newCDPSession = async (page) => ({
    send: async (method) => {
      commands.push({ method, target: page.id });
      if (method === 'Target.getTargetInfo')
        return {
          targetInfo: { targetId: page.id, openerId: page.parent?.id, openerFrameId: 'frame' },
        };
      assert.equal(method, 'Emulation.setFocusEmulationEnabled', '不能改变下载或激活标签');
      return {};
    },
    detach: async () => commands.push({ method: 'detach', target: page.id }),
  });
  const make = (id, url, parent = null) => {
    const page = new EventEmitter();
    Object.assign(page, {
      id,
      address: url,
      parent,
      closed: false,
      url: () => page.address,
      isClosed: () => page.closed,
      title: async () => id,
      opener: async () => parent,
      context: () => context,
      bringToFront: () => assert.fail('不得激活标签'),
      evaluate: async (expression, args) => {
        if (typeof expression === 'string') return { page: id, expression };
        if (args?.marker) return { ok: true, label: '打开详情' };
        return true;
      },
      locator: () => ({
        click: async (options) => {
          if (options.trial) return;
          actualClicks.push(id);
          await onClick?.(page);
          if (unknown) throw Error('uncertain_native_receipt');
        },
      }),
    });
    pages.push(page);
    rawIds.add(id);
    return page;
  };
  const root = make('root', rootUrl);
  make('unrelated-existing', childUrl, root);
  const browser = {
    contexts: () => [context],
    isConnected: () => true,
    version: () => 'isolated-fixture',
    connectOverCDP: () => assert.fail('不能另建连接'),
    newPage: () => assert.fail('不能主动开页'),
    newBrowserCDPSession: async () => ({
      send: async (method) => {
        commands.push({ method });
        assert.equal(method, 'Target.getTargets');
        return { targetInfos: [...rawIds].map((targetId) => ({ targetId, type: 'page' })) };
      },
      detach: async () => commands.push({ method: 'browser-session-detach' }),
    }),
  };
  const shots = { busy: false, enqueue: (value) => ({ accepted: true, ...value }) };
  let screenshotPage, uploadPage, uploadArgs;
  const pinFile = path.join(directory, 'pin.json');
  const ops = createPinnedOps({
    requireBackground: false, // 仅保留旧原生opener协议的隔离夹具，不用于日常Chrome。
    browser,
    shots,
    pinFile,
    forbiddenTargetIds,
    environment: origin + '/console/',
    setScreenshotPage: (page) => {
      screenshotPage = page;
    },
    uploadHandler: async (page, args) => {
      uploadPage = page;
      uploadArgs = args;
      return { dispatched: true };
    },
  });
  await ops.pin({ expectedTargetId: 'root' });
  onClick = () => {
    if (!noChild) {
      const child = make('child', childUrl, root);
      context.emit('page', child);
      if (extraChild) context.emit('page', make('other-child', childUrl, root));
    }
  };
  return {
    ops,
    shots,
    pinFile,
    commands,
    actualClicks,
    make,
    context,
    root,
    pages,
    get screenshotPage() {
      return screenshotPage;
    },
    get uploadPage() {
      return uploadPage;
    },
    get uploadArgs() {
      return uploadArgs;
    },
    setClick: (value) => {
      onClick = value;
    },
    rawIds,
  };
}

function clickArgs(intent = 'open-intent') {
  return {
    match: rootUrl,
    operation: 'click',
    target: 'fresh-dom-ticket',
    observationToken: 'token',
    page_handoff: { version: 1, mode: 'new_child', expected_url: childUrl, timeout_ms: 220 },
    handoff_intent_id: intent,
  };
}

function returnArgs(intent = 'return-intent') {
  return {
    match: childUrl,
    mode: 'return_parent',
    source_target_id: 'child',
    expected_target_id: 'root',
    handoff_intent_id: intent,
  };
}

test('same factory binds only newborn child and keeps disk root pin anchor', async (t) => {
  const f = await fixture(t);
  const receipt = await f.ops.native_act(clickArgs());
  assert.equal(receipt.dispatched, true);
  assert.equal(receipt.page_handoff.status, 'bound');
  assert.equal(receipt.page_handoff.intent_id, 'open-intent');
  const status = await f.ops.status();
  assert.ok(status.capabilities.includes('page_handoff'));
  assert.ok(status.capabilities.includes('navigation_recovery'));
  assert.equal(status.execution_anchor.target_id, 'root');
  assert.equal(status.execution_pin.target_id, 'child');
  assert.equal(status.owned_page_family.length, 2);
  assert.equal(status.pages.filter((page) => page.pinned)[0].target_id, 'child');
  assert.equal(JSON.parse(await fs.readFile(f.pinFile)).target_id, 'root');
  const observed = await f.ops.eval({ match: childUrl, expr: 'read-only-facts' });
  assert.equal(observed.result.page, 'child');
  assert.equal(observed.page_binding.active_target_id, 'child');
  assert.equal(observed.page_binding.family[1].creation_verified, true);
  const returned = await f.ops.page_handoff(returnArgs());
  assert.equal(returned.dispatched, true);
  assert.equal(returned.page_binding.active_target_id, 'root');
  assert.equal(returned.page_handoff.intent_id, 'return-intent');
  assert.deepEqual(f.actualClicks, ['root']);
  assert.ok(!f.commands.some(({ method }) => /activate|Download|createTarget/i.test(method)));
});

test('uploads and screenshots stay on active owned Page without changing anchor', async (t) => {
  const f = await fixture(t);
  await f.ops.native_act(clickArgs());
  await f.ops.native_upload({ match: childUrl, fixture: 'file' });
  assert.equal(f.uploadPage.id, 'child');
  assert.equal(f.uploadArgs.browserTargetId, 'child');
  await f.ops.screenshot_async({
    match: childUrl,
    expectedUrl: childUrl,
    file: '/fixture/image.jpg',
  });
  assert.equal(f.screenshotPage.id, 'child');
  assert.equal(JSON.parse(await fs.readFile(f.pinFile)).target_id, 'root');
});

test('unknown click binds by fresh proof and same intent never repeats business input', async (t) => {
  const f = await fixture(t, { unknown: true });
  const first = await f.ops.native_act(clickArgs());
  assert.equal(first.dispatched, null);
  assert.equal(first.page_handoff.status, 'bound');
  const duplicate = await f.ops.native_act(clickArgs());
  assert.equal(duplicate.dispatched, null);
  assert.equal(duplicate.handoff_receipt_reused, true);
  assert.deepEqual(f.actualClicks, ['root']);
  await assert.rejects(
    f.ops.native_act({ ...clickArgs(), target: 'different-ticket' }),
    /INTENT_REUSE_MISMATCH/,
  );
  assert.deepEqual(f.actualClicks, ['root']);
});

test('busy screenshot does not dispatch and missing intent never gets inferred', async (t) => {
  const f = await fixture(t);
  f.shots.busy = true;
  await assert.rejects(
    f.ops.native_act(clickArgs()),
    (error) => error.dispatched === false && /BUSY/.test(error.message),
  );
  f.shots.busy = false;
  await assert.rejects(
    f.ops.native_act({ ...clickArgs(), handoff_intent_id: undefined }),
    /PERSISTED_INTENT_REQUIRED/,
  );
  assert.deepEqual(f.actualClicks, []);
});

test('in-flight intent, concurrent normal operations and return cannot race pointer transition', async (t) => {
  const f = await fixture(t);
  let finishClick, entered;
  const started = new Promise((resolve) => {
    entered = resolve;
  });
  const release = new Promise((resolve) => {
    finishClick = resolve;
  });
  f.setClick(async (page) => {
    entered();
    await release;
    f.context.emit('page', f.make('child', childUrl, page));
  });
  const pending = f.ops.native_act(clickArgs());
  await started;
  const duplicate = await f.ops.native_act(clickArgs());
  assert.equal(duplicate.dispatched, null);
  await assert.rejects(f.ops.eval({ match: rootUrl, expr: 'read' }), /BUSY/);
  await assert.rejects(f.ops.page_handoff(returnArgs()), /BUSY/);
  finishClick();
  assert.equal((await pending).page_handoff.status, 'bound');
  assert.deepEqual(f.actualClicks, ['root']);
});

test('ambiguous newborns and no child never pick an existing same-url tab', async (t) => {
  for (const options of [{ extraChild: true }, { noChild: true }]) {
    const f = await fixture(t, options);
    const receipt = await f.ops.native_act(clickArgs());
    assert.notEqual(receipt.page_handoff.status, 'bound');
    assert.equal((await f.ops.status()).execution_pin.target_id, 'root');
    await f.ops.native_act(clickArgs());
    assert.deepEqual(f.actualClicks, ['root']);
  }
});

test('root closure never adopts a child or a user duplicate as replacement root', async (t) => {
  const f = await fixture(t);
  await f.ops.native_act(clickArgs());
  f.root.closed = true;
  assert.equal((await f.ops.status()).execution_pin.closed, true);
  await assert.rejects(f.ops.eval({ match: childUrl, expr: 'read' }), /closed_or_not_pinned/);
  await assert.rejects(f.ops.page_handoff(returnArgs()), /closed_or_not_pinned/);
});

test('HTTP errors preserve known false and unknown instead of silently losing tri-state', () => {
  const before = Error('before');
  before.dispatched = false;
  assert.equal(workerErrorPayload(before, 'page_handoff').dispatched, false);
  assert.equal(workerErrorPayload(Error('possibly-sent'), 'native_act').dispatched, null);
  assert.equal('dispatched' in workerErrorPayload(Error('read-only'), 'eval'), false);
});

test('same return intent reuses receipt and never changes the active pointer a second time', async (t) => {
  const f = await fixture(t);
  await f.ops.native_act(clickArgs());
  await f.ops.page_handoff(returnArgs());
  const duplicate = await f.ops.page_handoff(returnArgs());
  assert.equal(duplicate.dispatched, true);
  assert.equal(duplicate.handoff_receipt_reused, true);
  assert.equal((await f.ops.status()).execution_pin.target_id, 'root');
  assert.deepEqual(f.actualClicks, ['root']);
});

test('explicit true dispatch information is preserved by HTTP error serialization', () => {
  const after = Error('after');
  after.dispatched = true;
  assert.equal(workerErrorPayload(after, 'page_handoff').dispatched, true);
});

test('return can only use its recorded parent and never guesses another same-origin target', async (t) => {
  const f = await fixture(t);
  await f.ops.native_act(clickArgs());
  const receipt = await f.ops.page_handoff({
    ...returnArgs(),
    expected_target_id: 'unrelated-existing',
  });
  assert.equal(receipt.dispatched, false);
  assert.match(receipt.reason, /RETURN_TARGET_MISMATCH/);
  assert.equal((await f.ops.status()).execution_pin.target_id, 'child');
  assert.deepEqual(f.actualClicks, ['root']);
});

test('池内其他槽位不能被交接接管，失败后清除context与页面监听器', async (t) => {
  const f = await fixture(t, { noChild: true });
  const otherSlot = f.make('other-pool-slot', childUrl, f.root);
  f.setClick(() => {
    f.context.emit('page', otherSlot);
  });
  const receipt = await f.ops.native_act(clickArgs());
  assert.equal(receipt.page_handoff.status, 'child_timeout');
  assert.equal((await f.ops.status()).page_binding.active_target_id, 'root');
  assert.equal(f.context.listenerCount('page'), 0);
  assert.equal(otherSlot.listenerCount('framenavigated'), 0);
});

test('标签池保留target的显式防护拒绝绑定，并释放后台逻辑session', async (t) => {
  const f = await fixture(t, { forbiddenTargetIds: ['child'] });
  const receipt = await f.ops.native_act(clickArgs());
  assert.equal(receipt.page_handoff.status, 'handoff_failed');
  assert.equal(receipt.page_handoff.reason, 'PAGE_HANDOFF_TARGET_RESERVED_BY_TASK_POOL');
  assert.equal((await f.ops.status()).page_binding.active_target_id, 'root');
  assert.equal(f.context.listenerCount('page'), 0);
  assert.equal(f.pages.find((page) => page.id === 'child').listenerCount('framenavigated'), 0);
  const before = f.commands.filter(
    (row) => row.method === 'detach' && row.target === 'root',
  ).length;
  await f.ops.dispose();
  assert.equal(
    f.commands.filter((row) => row.method === 'detach' && row.target === 'root').length,
    before + 1,
  );
});
