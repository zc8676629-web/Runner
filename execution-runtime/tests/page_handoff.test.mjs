/** 页面交接隔离测试：内存Page事件，不连接或激活任何浏览器。 */
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import test from 'node:test';
import { createPageHandoff } from '../page_handoff.mjs';

function fixture({ delayedOldTarget = false, baselineDelay = 0, backgroundDelay = 0 } = {}) {
  const context = new EventEmitter();
  const pages = [];
  context.pages = () => [...pages];
  let now = 0;
  const calls = [];
  const make = (id, url, opener = null, cdpOpener = null) => {
    const events = new EventEmitter();
    const page = {
      on: (...args) => events.on(...args),
      off: (...args) => events.off(...args),
      emit: (...args) => events.emit(...args),
      listenerCount: (...args) => events.listenerCount(...args),
      id,
      address: url,
      closed: false,
      openerPage: opener,
      cdpOpener,
      url: () => page.address,
      isClosed: () => page.closed,
      opener: async () => page.openerPage,
      context: () => context,
    };
    pages.push(page);
    return page;
  };
  const root = make('root', 'https://demo.test/82/execution');
  const manager = createPageHandoff({
    rootPage: root,
    rootTargetId: 'root',
    listTargetIds:
      delayedOldTarget || baselineDelay
        ? async () => {
            now += baselineDelay;
            return delayedOldTarget ? ['root', 'old-target'] : ['root'];
          }
        : undefined,
    identifyPage: async (page) => ({
      target_id: page.id,
      opener_id: page.cdpOpener,
      opener_frame_id: 'frame',
    }),
    enableBackground: async (page) => {
      now += backgroundDelay;
      calls.push(['background', page.id]);
      return { detach: async () => calls.push(['detach', page.id]) };
    },
    clock: () => now,
    sleep: async (ms) => {
      now += ms;
      for (const page of pages)
        if (page.redirect) {
          page.address = page.redirect;
          page.redirect = null;
        }
    },
  });
  const contract = {
    version: 1,
    mode: 'new_child',
    expected_url: 'https://demo.test/82/manuscript-review/19?platform=xhs&tab=outline',
    timeout_ms: 200,
  };
  const born = (id, { opener = root, url = contract.expected_url, cdpOpener = null } = {}) => {
    const page = make(id, url, opener, cdpOpener);
    context.emit('page', page);
    return page;
  };
  return {
    manager,
    root,
    make,
    born,
    contract,
    calls,
    advance: (ms) => {
      now += ms;
    },
  };
}

test('new child uses fence + authoritative opener + declared URL and explicit parent return', async () => {
  const f = fixture();
  f.make('old-same-url', f.contract.expected_url, f.root);
  let dispatched = 0;
  const result = await f.manager.runChild(
    f.contract,
    async () => {
      dispatched++;
      const child = f.born('child', { url: 'about:blank' });
      child.redirect = f.contract.expected_url;
      return { dispatched: true };
    },
    'cmd-1',
  );
  assert.equal(dispatched, 1);
  assert.equal(result.page_handoff.status, 'bound');
  assert.equal(result.page_handoff.active_target_id, 'child');
  assert.equal(result.page_handoff.command_id, 'cmd-1');
  assert.equal(result.page_handoff.family.length, 2);
  assert.equal(result.page_handoff.family[1].creation_fence_id, result.page_handoff.handoff_id);
  await assert.rejects(f.manager.returnParent('old-same-url'), /PARENT_UNAVAILABLE/);
  assert.equal(
    (await f.manager.returnParent('root', 'cmd-2')).page_handoff.status,
    'returned_parent',
  );
  assert.equal(f.manager.currentPage(), f.root);
  await f.manager.dispose();
  assert.deepEqual(f.calls, [
    ['background', 'child'],
    ['detach', 'child'],
  ]);
});

test('CDP openerId supports noopener, while missing or foreign provenance is never guessed', async () => {
  for (const opener of ['root', null, 'foreign']) {
    const f = fixture();
    const result = await f.manager.runChild(
      f.contract,
      async () => {
        f.born('child', { opener: null, cdpOpener: opener });
        return { dispatched: true };
      },
      'cmd',
    );
    assert.equal(result.page_handoff.status, opener === 'root' ? 'bound' : 'child_timeout');
    assert.equal(f.manager.state().active_target_id, opener === 'root' ? 'child' : 'root');
  }
});

test('preexisting, wrong record, foreign source and ambiguous children cannot be adopted', async () => {
  for (const scenario of ['preexisting', 'record', 'source', 'ambiguous']) {
    const f = fixture();
    f.make('old', f.contract.expected_url, f.root);
    const result = await f.manager.runChild(
      f.contract,
      async () => {
        if (scenario === 'record')
          f.born('new', { url: f.contract.expected_url.replace('/19?', '/20?') });
        if (scenario === 'source')
          f.born('new', { opener: f.make('other', 'https://demo.test/82/config') });
        if (scenario === 'ambiguous') {
          f.born('one');
          f.born('two');
        }
        return { dispatched: true };
      },
      'cmd',
    );
    assert.equal(
      result.page_handoff.status,
      scenario === 'ambiguous' ? 'ambiguous_child' : 'child_timeout',
    );
    assert.equal(f.manager.state().active_target_id, 'root');
    assert.equal(f.calls.length, 0);
  }
});

test('unknown dispatch is never replayed and a proven child remains explicitly unknown', async () => {
  const f = fixture();
  let calls = 0;
  const result = await f.manager.runChild(
    f.contract,
    async () => {
      calls++;
      f.born('child');
      return { dispatched: null };
    },
    'unknown',
  );
  assert.equal(calls, 1);
  assert.equal(result.dispatched, null);
  assert.equal(result.page_handoff.dispatch_unknown, true);
});

test('invalid target contracts fail before dispatch and failed click never adopts a page', async () => {
  const f = fixture();
  for (const changed of [
    { expected_url: 'https://foreign.test/82/manuscript-review/19' },
    { timeout_ms: 0 },
    { expected_url: 'https://demo.test/' },
  ])
    await assert.rejects(
      f.manager.runChild({ ...f.contract, ...changed }, async () => {
        throw Error('must not dispatch');
      }),
      /PAGE_HANDOFF/,
    );
  const result = await f.manager.runChild(
    f.contract,
    async () => ({ dispatched: false }),
    'no-click',
  );
  assert.equal(result.page_handoff.status, 'not_dispatched');
});

test('authoritative target fence rejects an old target whose Page event was delayed', async () => {
  const f = fixture({ delayedOldTarget: true });
  const result = await f.manager.runChild(
    f.contract,
    async () => {
      f.born('old-target');
      return { dispatched: true };
    },
    'delayed-old',
  );
  assert.equal(result.page_handoff.status, 'child_timeout');
  assert.equal(f.manager.state().active_target_id, 'root');
});

test('relative timings distinguish a ready child from pending native dispatch without early adoption', async () => {
  const f = fixture({ baselineDelay: 7, backgroundDelay: 13 });
  let settle;
  let dispatches = 0;
  const pending = f.manager.runChild(
    f.contract,
    async () => {
      dispatches++;
      f.born('child');
      return new Promise((resolve) => {
        settle = resolve;
      });
    },
    'measured-command',
    'measured-intent',
  );
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(f.manager.state().active_target_id, 'root');
  f.advance(400);
  settle({ dispatched: null });
  const result = await pending;
  const timings = result.page_handoff.timings;
  assert.equal(dispatches, 1);
  assert.equal(result.dispatched, null);
  assert.equal(result.page_handoff.dispatch_unknown, true);
  assert.equal(timings.baseline_started_ms, 0);
  assert.equal(timings.baseline_settled_ms, 7);
  assert.equal(timings.dispatch_started_ms, 7);
  assert.equal(timings.first_page_event_ms, 7);
  assert.equal(timings.first_eligible_ms, 7);
  assert.equal(timings.dispatch_settled_ms, 407);
  assert.equal(timings.handoff_scan_started_ms, 407);
  assert.ok(timings.background_started_ms >= 467);
  assert.equal(timings.background_settled_ms - timings.background_started_ms, 13);
  assert.ok(timings.bound_ms >= timings.background_settled_ms);
  assert.equal(f.manager.describe().last_handoff.timings.first_eligible_ms, 7);
  assert.equal(timings.page_event_count, 1);
  assert.ok(timings.eligibility_probe_count >= 1);
  assert.ok(
    Object.entries(timings).every(
      ([key, value]) =>
        key === 'schema' ||
        value === null ||
        (typeof value === 'number' && value >= 0 && value < 1000),
    ),
  );
});

test('redirect eligibility is measured during pending dispatch and listeners leave no mutation afterward', async () => {
  const f = fixture();
  let settle;
  let child;
  const pending = f.manager.runChild(
    f.contract,
    async () => {
      child = f.born('child', { url: 'about:blank' });
      return new Promise((resolve) => {
        settle = resolve;
      });
    },
    'redirect-timing',
    'redirect-intent',
  );
  await new Promise((resolve) => setImmediate(resolve));
  f.advance(12);
  child.address = f.contract.expected_url;
  child.emit('framenavigated', {});
  await new Promise((resolve) => setImmediate(resolve));
  f.advance(100);
  settle({ dispatched: null });
  const result = await pending;
  assert.equal(result.page_handoff.timings.first_page_event_ms, 0);
  assert.equal(result.page_handoff.timings.first_eligible_ms, 12);
  assert.equal(result.page_handoff.timings.dispatch_settled_ms, 112);
  assert.equal(child.listenerCount('framenavigated'), 0);
  const snapshot = JSON.stringify(result.page_handoff.timings);
  child.emit('framenavigated', {});
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(JSON.stringify(result.page_handoff.timings), snapshot);
});
