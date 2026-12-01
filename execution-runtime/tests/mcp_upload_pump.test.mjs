/** 上传专属pump回归：仅内存Page/RPC，不连接Chrome、不设置真实文件。 */
import assert from 'node:assert/strict';
import test from 'node:test';
import { pumpMcpSession } from '../mcp-session-pump.mjs';

async function run(
  t,
  {
    expired = false,
    enabled = true,
    selector = '[data-runner-upload-id="abc-def"]',
    targetId = 'original',
  } = {},
) {
  const url = 'https://fixture.test/82/preselect-pool';
  const native = [];
  const replies = [];
  const requests = [];
  const args = {
    match: url,
    targetId,
    url,
    transaction_id: 'active',
    selector,
    files: ['/fixture/input.csv'],
    timeoutMs: 1000,
  };
  const commands = [{ id: 'set', op: 'upload_set_files', args }];
  const page = {
    url: () => url,
    isClosed: () => false,
    title: async () => 'fixture',
    locator: (actualSelector) => ({
      setInputFiles: async (files) => native.push({ actualSelector, files }),
    }),
  };
  const context = {
    pages: () => [page],
    browser: () => ({ contexts: () => [context] }),
    newCDPSession: async () => ({
      send: async () => ({ targetInfo: { targetId: 'original' } }),
      detach: async () => {},
    }),
  };
  page.context = () => context;
  t.mock.method(globalThis, 'fetch', async (endpoint, request) => {
    const route = new URL(endpoint).pathname;
    const value = JSON.parse(request.body);
    requests.push({ route, value });
    if (route === '/mcp/upload-authorize' && expired) return { ok: false, status: 403 };
    let result = {};
    if (route === '/mcp/hello') result = { accepted: true };
    if (route === '/mcp/next')
      result = commands.length ? { command: commands.shift() } : { stop: true };
    if (route === '/mcp/reply') replies.push(value.result);
    return { ok: true, json: async () => result };
  });
  await pumpMcpSession(
    page,
    {
      endpoint: 'http://127.0.0.1:1',
      token: 'private-fixture',
      target_id: 'original',
      url,
      maximum_ms: 1000,
      upload_proxy: enabled,
    },
    async () => assert.fail('ordinary native input must not run'),
    async () => ({ detach: async () => {} }),
  );
  return { native, replies, requests };
}

test('negotiated active upload uses original Page marker after transaction authorization', async (t) => {
  const { native, replies, requests } = await run(t);
  assert.equal(native.length, 1);
  assert.equal(replies[0].result.filesSet, true);
  assert.equal(requests.find((r) => r.route === '/mcp/hello').value.upload_proxy, true);
  assert.equal(requests.filter((r) => r.route === '/mcp/upload-authorize').length, 1);
});

test('expired transaction, unnegotiated capability, foreign target and arbitrary selector never set files', async (t) => {
  for (const options of [
    { expired: true },
    { enabled: false },
    { targetId: 'other' },
    { selector: 'input[type=file]' },
  ]) {
    const { native, replies } = await run(t, options);
    assert.equal(native.length, 0);
    assert.ok(replies[0].error);
  }
});
