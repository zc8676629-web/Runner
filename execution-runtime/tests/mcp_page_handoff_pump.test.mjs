/** 同一pump跨页连续领取隔离回归，不创建CDP或浏览器。 */
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import test from 'node:test';
import { pumpMcpSession } from '../mcp-session-pump.mjs';
import { createPageHandoff } from '../page_handoff.mjs';

test('pump observes proven new child then returns to parent with root authentication and page bindings', async (t) => {
  const calls = [];
  const context = new EventEmitter();
  const pages = [];
  const make = (id, url, opener = null) => {
    const page = {
      id,
      url: () => url,
      isClosed: () => false,
      title: async () => id,
      context: () => context,
      opener: async () => opener,
      evaluate: async () => {
        calls.push(['evaluate', id]);
        return { product_snapshot: true };
      },
    };
    pages.push(page);
    return page;
  };
  const sourceUrl = 'https://demo.test/82/execution';
  const childUrl = 'https://demo.test/82/manuscript-review/19?platform=xhs&tab=outline';
  const root = make('root', sourceUrl);
  make('preexisting', childUrl, root);
  context.pages = () => [...pages];
  context.browser = () => ({ contexts: () => [context] });
  context.newCDPSession = async (page) => ({
    send: async (op) => {
      if (op === 'Target.getTargets')
        return { targetInfos: pages.map((item) => ({ targetId: item.id })) };
      assert.equal(op, 'Target.getTargetInfo');
      calls.push(['target-info', page.id]);
      return {
        targetInfo: { targetId: page.id, openerId: page.id === 'child' ? 'root' : undefined },
      };
    },
    detach: async () => {},
  });
  const commands = [
    {
      id: 'open',
      op: 'native_act',
      args: {
        match: sourceUrl,
        handoff_intent_id: 'armed-intent-1',
        page_handoff: {
          version: 1,
          mode: 'new_child',
          expected_url: childUrl,
          timeout_ms: 200,
        },
      },
    },
    { id: 'observe-child', op: 'eval', args: { match: childUrl, expr: 'observe' } },
    {
      id: 'return',
      op: 'page_handoff',
      args: {
        match: childUrl,
        mode: 'return_parent',
        handoff_intent_id: 'return-intent',
        source_target_id: 'child',
        expected_target_id: 'root',
      },
    },
    { id: 'observe-root', op: 'eval', args: { match: sourceUrl, expr: 'observe' } },
  ];
  const replies = [];
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    const body = JSON.parse(options.body);
    const path = new URL(url).pathname;
    let value = {};
    if (path === '/mcp/hello') {
      assert.equal(body.page_handoff, true);
      value = { accepted: true };
    }
    if (path === '/mcp/next') {
      assert.equal(body.target_id, 'root');
      value = commands.length ? { command: commands.shift() } : { stop: true };
    }
    if (path === '/mcp/reply') {
      assert.equal(body.target_id, 'root');
      replies.push(body);
      value = { accepted: true };
    }
    return { ok: true, json: async () => value };
  });
  let now = 0;
  const result = await pumpMcpSession(
    root,
    {
      endpoint: 'http://127.0.0.1:1',
      token: 'fixture',
      url: sourceUrl,
      target_id: 'root',
      maximum_ms: 2000,
      page_handoff: true,
    },
    async (page) => {
      assert.equal(page, root);
      calls.push(['dispatch', page.id]);
      const child = make('child', childUrl); // noopener supported by authoritative CDP openerId.
      context.emit('page', child);
      return { dispatched: true };
    },
    async (page) => {
      calls.push(['background', page.id]);
      return { detach: async () => {} };
    },
    undefined,
    undefined,
    (options) =>
      createPageHandoff({
        ...options,
        clock: () => now,
        sleep: async (ms) => {
          now += ms;
        },
      }),
  );
  assert.equal(result.reason, 'explicit_stop');
  assert.deepEqual(
    calls.filter(([kind]) => kind === 'evaluate'),
    [
      ['evaluate', 'child'],
      ['evaluate', 'root'],
    ],
  );
  assert.deepEqual(
    calls.filter(([kind]) => kind === 'dispatch'),
    [['dispatch', 'root']],
  );
  assert.equal(replies[0].result.page_handoff.status, 'bound');
  assert.equal(replies[0].result.page_handoff.family[1].lineage, 'cdp_opener_id');
  assert.equal(replies[1].result.page_binding.active_target_id, 'child');
  assert.equal(replies[1].result.page_binding.command_id, 'open');
  assert.equal(replies[1].result.page_binding.last_handoff.intent_id, 'armed-intent-1');
  assert.equal(replies[2].result.page_handoff.status, 'returned_parent');
  assert.equal(replies[2].result.dispatched, true);
  assert.equal(replies[2].result.page_handoff.intent_id, 'return-intent');
  assert.equal(replies[3].result.page_binding.active_target_id, 'root');
});
