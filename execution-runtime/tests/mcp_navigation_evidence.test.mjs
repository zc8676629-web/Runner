/** 同一MCP连接的导航及截图桥回归；仅内存Page、本机数据，不操作浏览器。 */
import assert from 'node:assert/strict';
import test from 'node:test';
import { pumpMcpSession } from '../mcp-session-pump.mjs';
import { createScreenshotQueue } from '../screenshot_queue.mjs';

function fixture(commands, onReply = () => {}) {
  let currentUrl = 'https://fixture.test/a';
  const calls = [];
  const files = new Map();
  const page = {
    url: () => currentUrl,
    isClosed: () => false,
    title: async () => 'Fixture',
    evaluate: async () => ({ ready: true }),
  };
  const context = {
    pages: () => [page],
    browser: () => ({ contexts: () => [context] }),
    newCDPSession: async () => ({
      send: async (command) => {
        calls.push({ cdp: command });
        assert.equal(command, 'Target.getTargetInfo');
        return { targetInfo: { targetId: 'original-target' } };
      },
      detach: async () => {},
    }),
  };
  page.context = () => context;
  const fetch = async (url, options) => {
    const endpoint = new URL(url).pathname;
    const value = JSON.parse(options.body);
    calls.push({ endpoint, value });
    let result = {};
    if (endpoint === '/mcp/hello') result = { accepted: true };
    if (endpoint === '/mcp/next')
      result = commands.length ? { command: commands.shift() } : { stop: true };
    if (endpoint === '/mcp/reply') onReply(value);
    if (endpoint === '/mcp/evidence') {
      if (value.operation === 'write')
        files.set(
          value.file,
          Buffer.from(value.data, value.encoding === 'base64' ? 'base64' : 'utf8'),
        );
      if (value.operation === 'rename') {
        files.set(value.target, files.get(value.file));
        files.delete(value.file);
      }
      if (value.operation === 'remove') files.delete(value.file);
    }
    return { ok: true, json: async () => result };
  };
  return {
    page,
    calls,
    files,
    fetch,
    navigate: (url) => {
      currentUrl = url;
    },
  };
}

const config = {
  endpoint: 'http://127.0.0.1:1',
  token: 'fixture',
  url: 'https://fixture.test/a',
  target_id: 'original-target',
  maximum_ms: 5000,
};
const background = async () => ({
  send: async (command) =>
    command === 'Performance.getMetrics'
      ? { metrics: [{ name: 'Timestamp', value: performance.now() / 1000 }] }
      : {},
  detach: async () => {},
});

test('same target navigates across same-origin URLs without another browser connection', async (t) => {
  const f = fixture([
    { id: 'navigate', op: 'native_act', args: { match: config.url } },
    { id: 'observe', op: 'eval', args: { match: 'https://fixture.test/b', expr: 'read current' } },
  ]);
  t.mock.method(globalThis, 'fetch', f.fetch);
  const result = await pumpMcpSession(
    f.page,
    { ...config, allow_same_origin_navigation: true },
    async () => {
      f.navigate('https://fixture.test/b');
      return { dispatched: true };
    },
    background,
  );
  assert.equal(result.commands, 2);
  assert.equal(f.calls.filter((call) => call.cdp).length, 1);
  const replies = f.calls.filter((call) => call.endpoint === '/mcp/reply');
  assert.equal(replies[1].value.result.url, 'https://fixture.test/b');
});

test('foreign-origin navigation stops before any following command can execute', async (t) => {
  const f = fixture([
    { id: 'navigate', op: 'native_act', args: { match: config.url } },
    { id: 'must-not-run', op: 'eval', args: { match: 'https://evil.test/' } },
  ]);
  t.mock.method(globalThis, 'fetch', f.fetch);
  const result = await pumpMcpSession(
    f.page,
    { ...config, allow_same_origin_navigation: true },
    async () => {
      f.navigate('https://evil.test/');
      return { dispatched: true };
    },
    background,
  );
  assert.equal(result.commands, 1);
  assert.equal(result.reason, 'original_target_closed_or_navigated');
});

test('shared screenshot queue ACK reaches broker before deferred pixels and bridges atomic files', async (t) => {
  let release;
  let captureComplete = false;
  const deferred = new Promise((resolve) => {
    release = resolve;
  });
  const image = Buffer.from([0xff, 0xd8, 0xff, 0xd9]);
  const file = '/receiver/evidence/step.jpg';
  const f = fixture(
    [
      {
        id: 'shot',
        op: 'screenshot_async',
        args: {
          match: config.url,
          expectedUrl: config.url,
          file,
          event: 'step',
          captureTimeoutMs: 3000,
          captureDeadlineMs: Date.now() + 3000,
        },
      },
    ],
    (reply) => {
      assert.equal(reply.result.accepted, true);
      assert.equal(captureComplete, false);
      release();
    },
  );
  t.mock.method(globalThis, 'fetch', f.fetch);
  let factoryCalls = 0;
  const evidenceFactory = (getPage) => {
    factoryCalls++;
    assert.equal(getPage(), f.page);
    return {
      epoch: async () => ({ url: f.page.url() }),
      capture: async (budget) => {
        assert.equal(budget.explicitBudget, true);
        assert.ok(budget.timeoutMs > 0 && budget.timeoutMs <= 3000);
        await deferred;
        captureComplete = true;
        return image;
      },
    };
  };
  await pumpMcpSession(
    f.page,
    { ...config, evidence_root: '/receiver/evidence', path_separator: '/' },
    async () => assert.fail('no native dispatch'),
    background,
    createScreenshotQueue,
    evidenceFactory,
  );
  assert.equal(factoryCalls, 1);
  assert.deepEqual(f.files.get(file), image);
  assert.equal(JSON.parse(f.files.get(file + '.json').toString()).status, 'captured');
  assert.equal(
    [...f.files.keys()].some((name) => name.endsWith('.tmp')),
    false,
  );
  assert.equal(f.calls.filter((call) => call.cdp).length, 1);
});

test('old no-evidence configuration works without injecting screenshot dependencies', async (t) => {
  const f = fixture([]);
  t.mock.method(globalThis, 'fetch', f.fetch);
  const result = await pumpMcpSession(f.page, config, async () => {}, background);
  assert.equal(result.reason, 'explicit_stop');
  assert.equal(
    f.calls.some((call) => call.endpoint === '/mcp/evidence'),
    false,
  );
});
