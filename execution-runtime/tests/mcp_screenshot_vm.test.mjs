/** MCP unsafe VM不提供performance/process/require；仅内存Page和同连接CDP fixture。 */
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import { execFileSync } from 'node:child_process';
import { EventEmitter } from 'node:events';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';
import { createScreenshotQueue } from '../screenshot_queue.mjs';
import { pumpMcpSession } from '../mcp-session-pump.mjs';

test('restricted MCP VM captures root/child/root with target-specific injected monotonic clock', async () => {
  const rootUrl = 'https://fixture.test/82/execution';
  const childUrl = 'https://fixture.test/82/manuscript-review/19?platform=xhs';
  const context = new EventEmitter();
  const pages = [],
    pixels = [],
    clocks = [],
    files = new Map();
  const geometry = {
    viewport: { width: 100, height: 100 },
    document: { width: 100, height: 100 },
    scroll: { x: 0, y: 0 },
    anchors: [],
  };
  const make = (id, url, opener = null) => {
    const page = {
      id,
      url: () => url,
      isClosed: () => false,
      title: async () => id,
      context: () => context,
      opener: async () => opener,
      evaluate: async (_fn, ...args) => (args.length ? geometry : { url }),
      screenshot: async (options) => {
        assert.ok(options.timeout > 0 && options.timeout <= 3000);
        pixels.push(id);
        return Buffer.from('jpeg');
      },
    };
    pages.push(page);
    return page;
  };
  const root = make('root', rootUrl);
  const session = (page) => ({
    send: async (command) => {
      if (command === 'Target.getTargetInfo')
        return {
          targetInfo: { targetId: page.id, openerId: page.id === 'child' ? 'root' : undefined },
        };
      if (command === 'Target.getTargets')
        return { targetInfos: pages.map((p) => ({ targetId: p.id })) };
      if (command === 'Performance.getMetrics') {
        clocks.push(page.id);
        return { metrics: [{ name: 'Timestamp', value: Number(process.hrtime.bigint()) / 1e9 }] };
      }
      assert.equal(command, 'Performance.enable');
      return {};
    },
    detach: async () => {},
  });
  context.pages = () => pages;
  context.browser = () => ({ contexts: () => [context] });
  context.newCDPSession = async (page) => session(page);
  const shot = (id, url) => ({
    id,
    op: 'screenshot_async',
    args: {
      match: url,
      expectedUrl: url,
      file: '/evidence/' + id + '.jpg',
      captureTimeoutMs: 3000,
      captureDeadlineMs: Date.now() + 3000,
    },
  });
  const commands = [
    shot('root-before', rootUrl),
    {
      id: 'open',
      op: 'native_act',
      args: {
        match: rootUrl,
        handoff_intent_id: 'one',
        page_handoff: { version: 1, mode: 'new_child', expected_url: childUrl, timeout_ms: 500 },
      },
    },
    shot('child', childUrl),
    {
      id: 'return',
      op: 'page_handoff',
      args: {
        match: childUrl,
        mode: 'return_parent',
        source_target_id: 'child',
        expected_target_id: 'root',
        handoff_intent_id: 'two',
      },
    },
    shot('root-after', rootUrl),
  ];
  const sandbox = vm.createContext({
    URL,
    AbortSignal,
    Buffer,
    crypto,
    setTimeout,
    clearTimeout,
    fetch: async (url, options) => {
      const path = new URL(url).pathname,
        data = JSON.parse(options.body);
      let result = {};
      if (path === '/mcp/hello' || path === '/mcp/reply') result = { accepted: true };
      if (path === '/mcp/next')
        result = commands.length ? { command: commands.shift() } : { stop: true };
      if (path === '/mcp/evidence') {
        if (data.operation === 'write')
          files.set(
            data.file,
            Buffer.from(data.data, data.encoding === 'base64' ? 'base64' : 'utf8'),
          );
        if (data.operation === 'rename') {
          files.set(data.target, files.get(data.file));
          files.delete(data.file);
        }
        if (data.operation === 'remove') files.delete(data.file);
      }
      return { ok: true, json: async () => result };
    },
  });
  assert.equal(
    vm.runInContext('typeof performance + ":" + typeof process + ":" + typeof require', sandbox),
    'undefined:undefined:undefined',
  );
  const captureSource = fs
    .readFileSync(new URL('../evidence_capture.mjs', import.meta.url), 'utf8')
    .replaceAll('export ', '');
  const capture = vm.runInContext(captureSource + ';createEvidenceCapture', sandbox);
  const queue = vm.runInContext('(' + createScreenshotQueue.toString() + ')', sandbox);
  const pump = vm.runInContext('(' + pumpMcpSession.toString() + ')', sandbox);
  // 使用真实 MCP 生成器的依赖注入结果，避免把仅适用于 Node 模块的 import.meta
  // 直接序列化进受限 VM；生成过程不连接浏览器、不读取会话或凭据。
  const generated = execFileSync(
    process.env.RUNNER_TEST_PYTHON ||
      fileURLToPath(new URL('../../vendor/jev-ultrafast/.venv/bin/python', import.meta.url)),
    ['-c', 'from tools.mcp_session import pump_source; print(pump_source({}))'],
    { encoding: 'utf8', cwd: new URL('../..', import.meta.url) },
  );
  const factorySource = generated.replace(
    /\nreturn pumpMcpSession\(page,[\s\S]*$/,
    '\nreturn createPageHandoff;\n}',
  );
  assert.notEqual(factorySource, generated);
  const handoff = await vm.runInContext('(' + factorySource + ')', sandbox)(null);
  const result = await pump(
    root,
    {
      endpoint: 'http://127.0.0.1:1',
      token: 'fixture',
      url: rootUrl,
      target_id: 'root',
      page_handoff: true,
      evidence_root: '/evidence',
      path_separator: '/',
      maximum_ms: 3000,
    },
    async () => {
      const child = make('child', childUrl, root);
      context.emit('page', child);
      return { dispatched: true };
    },
    async (page) => session(page),
    queue,
    capture,
    handoff,
  );
  assert.equal(result.reason, 'explicit_stop');
  assert.deepEqual(pixels, ['root', 'child', 'root']);
  assert.ok(clocks.includes('child') && clocks.includes('root'));
  for (const name of ['root-before', 'child', 'root-after'])
    assert.equal(JSON.parse(files.get('/evidence/' + name + '.jpg.json')).status, 'captured');
});
