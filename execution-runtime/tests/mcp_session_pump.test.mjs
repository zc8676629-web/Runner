/** 已有 MCP 的 pump/原生动作单元回归，只使用内存 Page 与本机协议 fixture。 */
import assert from 'node:assert/strict';
import test from 'node:test';
import { pumpMcpSession } from '../mcp-session-pump.mjs';
import { executeNativeAction } from '../native-action.mjs';

function nativePage({
  valid = true,
  trialFails = false,
  dispatchFails = false,
  fresh = true,
  trialMinimum = 0,
} = {}) {
  const calls = [];
  const page = {
    url: () => 'https://demo.test/product.html',
    evaluate: async (_fn, arg) => {
      calls.push({ kind: 'guard', arg });
      if ('marker' in arg) return { ok: valid, reason: 'stale_candidate', label: '选项' };
      return fresh;
    },
    locator: (selector) => {
      calls.push({ kind: 'locator', selector });
      return {
        click: async (options) => {
          calls.push({ kind: 'click', options });
          if (options.trial && options.timeout < trialMinimum) {
            const error = Error('private page content');
            error.name = 'TimeoutError';
            throw error;
          }
          if ((options.trial && trialFails) || (!options.trial && dispatchFails))
            throw Error('fixture_failure');
        },
        hover: async (options) => {
          calls.push({ kind: 'hover', options });
          if ((options.trial && trialFails) || (!options.trial && dispatchFails))
            throw Error('fixture_failure');
        },
        dragTo: async (destination, options) => {
          calls.push({ kind: 'drag', destination, options });
          if ((options.trial && trialFails) || (!options.trial && dispatchFails))
            throw Error('fixture_failure');
        },
        fill: async (value) => calls.push({ kind: 'fill', value }),
        press: async (value) => calls.push({ kind: 'press', value }),
      };
    },
  };
  return { page, calls };
}

test('shared native implementation preserves trial, fresh check and single dispatch', async () => {
  const { page, calls } = nativePage();
  const receipt = await executeNativeAction(page, {
    target: 'candidate-1',
    observationToken: 'current',
    operation: 'click',
  });
  assert.equal(receipt.dispatched, true);
  const [trial, click] = calls.filter((call) => call.kind === 'click').map((call) => call.options);
  assert.equal(trial.trial, true);
  assert.ok(trial.timeout > 0 && trial.timeout <= 800);
  assert.ok(click.timeout > 800 && click.timeout <= 1600);
});

test('drag requires distinct bound destination, trials and dispatches once', async () => {
  const { page, calls } = nativePage();
  const args = {
    target: 'source',
    dragTarget: 'destination',
    observationToken: 'token',
    operation: 'drag',
    timeoutMs: 3800,
  };
  const receipt = await executeNativeAction(page, args);
  assert.equal(receipt.dispatched, true);
  const drags = calls.filter((call) => call.kind === 'drag');
  assert.equal(drags.length, 2);
  assert.equal(drags[0].options.trial, true);
  assert.equal(drags[1].options.trial, undefined);
  assert.ok(drags[0].options.timeout <= 3000 && drags[1].options.timeout <= 3800);
  assert.equal(calls.filter((call) => call.kind === 'guard').length, 2);
  for (const destination of [undefined, 'source']) {
    assert.equal(
      (await executeNativeAction(page, { ...args, dragTarget: destination })).dispatched,
      false,
    );
  }
});

test('drag trial failure or changed targets never dispatches; unknown is not replayed', async () => {
  for (const settings of [
    { valid: false },
    { trialFails: true },
    { fresh: false },
    { dispatchFails: true },
  ]) {
    const { page, calls } = nativePage(settings);
    const result = await executeNativeAction(page, {
      target: 'source',
      dragTarget: 'destination',
      observationToken: 'token',
      operation: 'drag',
      timeoutMs: 3800,
    });
    assert.equal(result.dispatched, settings.dispatchFails ? null : false);
    assert.equal(
      calls.filter((call) => call.kind === 'drag' && !call.options.trial).length,
      settings.dispatchFails ? 1 : 0,
    );
  }
});

test('hover uses trial, rechecks target and dispatches exactly once within budget', async () => {
  const { page, calls } = nativePage();
  const result = await executeNativeAction(page, {
    target: 'candidate-1',
    observationToken: 'current',
    operation: 'hover',
    timeoutMs: 1200,
  });
  assert.equal(result.dispatched, true);
  const actions = calls.filter((call) => call.kind === 'hover');
  assert.equal(actions.length, 2);
  assert.equal(actions[0].options.trial, true);
  assert.ok(actions[0].options.timeout > 0 && actions[0].options.timeout < 1200);
  assert.ok(actions[1].options.timeout > 0 && actions[1].options.timeout <= 1200);
  assert.equal(calls.filter((call) => call.kind === 'guard').length, 2);
  assert.equal(
    calls.some((call) => call.kind === 'click'),
    false,
  );
});

test('hover does not dispatch for stale, blocked or changed targets', async () => {
  for (const settings of [{ valid: false }, { trialFails: true }, { fresh: false }]) {
    const { page, calls } = nativePage(settings);
    const result = await executeNativeAction(page, {
      target: 'candidate-1',
      observationToken: 'current',
      operation: 'hover',
      timeoutMs: 1200,
    });
    assert.equal(result.dispatched, false);
    assert.equal(calls.filter((call) => call.kind === 'hover' && !call.options.trial).length, 0);
  }
});

test('hover with uncertain delivery is not repeated', async () => {
  const { page, calls } = nativePage({ dispatchFails: true });
  const result = await executeNativeAction(page, {
    target: 'candidate-1',
    observationToken: 'current',
    operation: 'hover',
    timeoutMs: 1200,
  });
  assert.equal(result.dispatched, null);
  assert.equal(calls.filter((call) => call.kind === 'hover' && !call.options.trial).length, 1);
});

test('long scroll gets bounded trial time, then one guarded dispatch', async () => {
  const { page, calls } = nativePage({ trialMinimum: 1200 });
  const result = await executeNativeAction(page, {
    target: 'candidate-1',
    observationToken: 'current',
    operation: 'click',
    timeoutMs: 3800,
  });
  assert.equal(result.dispatched, true);
  const clicks = calls.filter((call) => call.kind === 'click');
  assert.equal(clicks.length, 2);
  assert.ok(clicks[0].options.timeout >= 1200 && clicks[0].options.timeout <= 3000);
  assert.ok(clicks[1].options.timeout <= 3800);
  assert.equal(calls.filter((call) => call.kind === 'guard').length, 2);
});

test('short budget does not dispatch when trial cannot complete and redacts failure', async () => {
  const { page, calls } = nativePage({ trialMinimum: 1200 });
  const result = await executeNativeAction(page, {
    target: 'candidate-1',
    observationToken: 'current',
    operation: 'click',
    timeoutMs: 300,
  });
  assert.deepEqual(result, {
    dispatched: false,
    reason: 'not_actionable',
    errorType: 'TimeoutError',
  });
  assert.ok(calls.find((call) => call.kind === 'click').options.timeout < 300);
  assert.equal(calls.filter((call) => call.kind === 'click' && !call.options.trial).length, 0);
  assert.equal(JSON.stringify(result).includes('private page content'), false);
});

test('zero remaining budget never dispatches', async () => {
  const { page, calls } = nativePage();
  const result = await executeNativeAction(page, {
    target: 'candidate-1',
    observationToken: 'current',
    operation: 'click',
    timeoutMs: 0,
  });
  assert.equal(result.dispatched, false);
  assert.equal(calls.filter((call) => call.kind === 'click').length, 0);
});

test('stale, blocked and changed candidate never dispatch a click', async () => {
  for (const settings of [{ valid: false }, { trialFails: true }, { fresh: false }]) {
    const { page, calls } = nativePage(settings);
    const result = await executeNativeAction(page, {
      target: 'candidate-1',
      observationToken: 'current',
      operation: 'click',
    });
    assert.equal(result.dispatched, false);
    assert.equal(calls.filter((call) => call.kind === 'click' && !call.options.trial).length, 0);
  }
});

test('an uncertain actual click is not retried', async () => {
  const { page, calls } = nativePage({ dispatchFails: true });
  const result = await executeNativeAction(page, {
    target: 'candidate-1',
    observationToken: 'current',
    operation: 'click',
  });
  assert.equal(result.dispatched, null);
  assert.equal(calls.filter((call) => call.kind === 'click' && !call.options.trial).length, 1);
});

test('fixed fill and supported key use direct native input without generating text', async () => {
  const { page, calls } = nativePage();
  const args = { target: 'candidate-1', observationToken: 'current' };
  assert.equal(
    (await executeNativeAction(page, { ...args, operation: 'fill', value: '固定文字' })).dispatched,
    true,
  );
  assert.equal(
    (await executeNativeAction(page, { ...args, operation: 'key', value: 'Enter' })).dispatched,
    true,
  );
  assert.equal(calls.find((call) => call.kind === 'fill').value, '固定文字');
  assert.equal(calls.find((call) => call.kind === 'press').value, 'Enter');
});

function pumpFixture(commands, { target = 'target-1' } = {}) {
  const calls = [];
  const page = {
    url: () => 'https://demo.test/product.html',
    isClosed: () => false,
    title: async () => 'Demo',
    evaluate: async (expr) => ({ expression: expr }),
  };
  const context = {
    pages: () => [page],
    browser: () => ({ contexts: () => [context] }),
    newCDPSession: async () => ({
      send: async (command) => {
        calls.push({ command });
        assert.equal(command, 'Target.getTargetInfo');
        return { targetInfo: { targetId: target } };
      },
      detach: async () => calls.push({ detach: true }),
    }),
  };
  page.context = () => context;
  const fetch = async (url, options) => {
    const path = new URL(url).pathname;
    calls.push({ path, value: JSON.parse(options.body) });
    let value = {};
    if (path === '/mcp/hello') value = { accepted: true };
    if (path === '/mcp/next')
      value = commands.length ? { command: commands.shift() } : { stop: true };
    return { ok: true, json: async () => value };
  };
  return { page, calls, fetch };
}

test('pump reuses original target and handles multiple commands in one invocation', async (t) => {
  const commands = [
    {
      id: 'read',
      op: 'eval',
      args: { match: 'https://demo.test/product.html', expr: 'current DOM' },
    },
    {
      id: 'click',
      op: 'native_act',
      args: { match: 'https://demo.test/product.html', target: 'fresh' },
    },
  ];
  const fixture = pumpFixture(commands);
  t.mock.method(globalThis, 'fetch', fixture.fetch);
  let nativeCalls = 0;
  const result = await pumpMcpSession(
    fixture.page,
    {
      endpoint: 'http://127.0.0.1:1',
      token: 'fixture',
      url: fixture.page.url(),
      target_id: 'target-1',
      maximum_ms: 1000,
    },
    async (page, args) => {
      assert.equal(page, fixture.page);
      assert.equal(args.target, 'fresh');
      nativeCalls++;
      return { dispatched: true };
    },
    async (page) => {
      assert.equal(page, fixture.page);
      fixture.calls.push({ background: true });
      return { detach: async () => fixture.calls.push({ backgroundDetached: true }) };
    },
  );
  assert.equal(result.commands, 2);
  assert.equal(result.reason, 'explicit_stop');
  assert.equal(nativeCalls, 1);
  assert.equal(fixture.calls.filter((call) => call.path === '/mcp/hello').length, 1);
  assert.equal(fixture.calls.filter((call) => call.command).length, 1);
  assert.equal(fixture.calls.filter((call) => call.path === '/mcp/reply').length, 2);
  assert.equal(fixture.calls.filter((call) => call.background).length, 1);
  assert.equal(fixture.calls.at(-1).backgroundDetached, true);
});

test('pump rejects another target without attaching or switching pages', async (t) => {
  const fixture = pumpFixture([], { target: 'another' });
  t.mock.method(globalThis, 'fetch', fixture.fetch);
  await assert.rejects(
    pumpMcpSession(
      fixture.page,
      {
        endpoint: 'http://127.0.0.1:1',
        token: 'fixture',
        url: fixture.page.url(),
        target_id: 'target-1',
        maximum_ms: 1000,
      },
      async () => assert.fail('must not act'),
    ),
    /ORIGINAL_TARGET_NOT_FOUND/,
  );
  assert.equal(fixture.calls.filter((call) => call.path).length, 0);
});

test('rejected broker attachment releases pinned background capability without claiming ownership', async (t) => {
  const fixture = pumpFixture([]);
  t.mock.method(globalThis, 'fetch', async () => ({
    ok: true,
    json: async () => ({ accepted: false }),
  }));
  let detached = 0;
  await assert.rejects(
    pumpMcpSession(
      fixture.page,
      {
        endpoint: 'http://127.0.0.1:1',
        token: 'fixture',
        url: fixture.page.url(),
        target_id: 'target-1',
        maximum_ms: 1000,
      },
      async () => assert.fail('must not dispatch'),
      async () => ({ detach: async () => detached++ }),
    ),
    /ALREADY_ATTACHED/,
  );
  assert.equal(detached, 1);
});
