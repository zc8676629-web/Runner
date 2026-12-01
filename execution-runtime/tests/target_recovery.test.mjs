// renderer 恢复是明确请求的一次受限尝试；假 CDP 不连接用户 Chrome。
import assert from 'node:assert/strict';
import test from 'node:test';
import { diagnoseBrowserTarget, recoverBrowserTarget } from '../browser-worker.mjs';

const environment = 'https://product.test/console/';
const target = {
  targetId: 'original-target',
  type: 'page',
  url: environment + 'dashboard/123',
  title: '原来已登录的方案',
};
const request = {
  target_id: target.targetId,
  expected_url: target.url,
  mode: 'resume_renderer',
  environment,
};

function fixture({ hanging = null, identity = target, missing = false, resumeError = false } = {}) {
  const calls = [];
  const originalPage = {
    isClosed: () => false,
    url: () => '',
    title: () => assert.fail('不等待 Playwright renderer 标题'),
    evaluate: () => assert.fail('不运行 Playwright 页面脚本'),
    context: () => ({
      async newCDPSession() {
        calls.push('page_session');
        if (hanging === 'page_session') return new Promise(() => {});
        return {
          async send(method, params) {
            calls.push(method);
            assert.equal(params, undefined, '恢复不得夹带脚本、输入、导航或存储内容');
            if (method === hanging) return new Promise(() => {});
            if (method === 'Target.getTargetInfo') return { targetInfo: identity };
            assert.equal(method, 'Runtime.runIfWaitingForDebugger');
            if (resumeError) throw Error('fixture protocol rejection');
            return {};
          },
          async detach() {
            calls.push('page_detach');
          },
        };
      },
    }),
  };
  const browser = {
    contexts: () => [{ pages: () => (missing ? [] : [originalPage]) }],
    async newBrowserCDPSession() {
      return {
        async send(method) {
          calls.push(method);
          assert.equal(method, 'Target.getTargets');
          return { targetInfos: [target] };
        },
        async detach() {
          calls.push('browser_detach');
        },
      };
    },
    newPage() {
      assert.fail('不新建页面');
    },
    connectOverCDP() {
      assert.fail('不建立第二个连接');
    },
  };
  return { browser, calls };
}

test('explicit resume maps blank cached URL by target ID and sends exactly one allowed command', async () => {
  const { browser, calls } = fixture();
  const result = await recoverBrowserTarget(browser, request);
  assert.equal(result.acknowledged, true);
  assert.equal(result.delivery, 'acknowledged');
  assert.equal(result.recovery_confirmed, false, '协议回执不能证明页面恢复');
  assert.equal(result.attempt_count, 1);
  assert.equal(result.target_before.url, target.url);
  assert.equal(result.target_after.target_id, target.targetId);
  assert.equal(result.playwright_before.cached_url, '');
  assert.equal(result.playwright_after.cached_url, '');
  assert.equal(result.navigation_performed, false);
  assert.equal(result.storage_values_read, false);
  assert.equal(result.identity_still_matches, true);
  assert.equal(calls.filter((name) => name === 'Runtime.runIfWaitingForDebugger').length, 1);
  assert.equal(calls.at(-1), 'page_detach');
  const repeated = await recoverBrowserTarget(browser, request);
  assert.equal(repeated.repeated_request, true);
  assert.equal(calls.filter((name) => name === 'Runtime.runIfWaitingForDebugger').length, 1);
});

test('wrong scope, credentials, mode, and expected URL reject before any resume', async () => {
  for (const overrides of [
    { expected_url: 'https://other.test/console/123' },
    { expected_url: 'https://user:secret@product.test/console/123' },
    { expected_url: 'javascript:alert(1)' },
    { expected_url: environment + 'dashboard/other' },
    { mode: 'reload' },
    { target_id: 'invalid/id' },
  ]) {
    const { browser, calls } = fixture();
    await assert.rejects(
      recoverBrowserTarget(browser, { ...request, ...overrides }),
      /recover_target_/,
    );
    assert.equal(calls.includes('Runtime.runIfWaitingForDebugger'), false);
  }
});

test('target navigation race and unmapped Page never cause recovery of another page', async () => {
  const changed = fixture({ identity: { ...target, url: environment + 'dashboard/other' } });
  await assert.rejects(recoverBrowserTarget(changed.browser, request), /identity_changed/);
  assert.equal(changed.calls.includes('Runtime.runIfWaitingForDebugger'), false);
  const missing = fixture({ missing: true });
  await assert.rejects(recoverBrowserTarget(missing.browser, request), /page_unavailable/);
  assert.equal(missing.calls.includes('Runtime.runIfWaitingForDebugger'), false);
});

test('concurrent explicit recoveries share one delivery receipt without a second send', async () => {
  const { browser, calls } = fixture();
  const results = await Promise.all([
    recoverBrowserTarget(browser, request),
    recoverBrowserTarget(browser, request),
  ]);
  assert.equal(calls.filter((name) => name === 'Runtime.runIfWaitingForDebugger').length, 1);
  assert.equal(results.filter((result) => result.repeated_request).length, 1);
});

test('unanswered resume has a local deadline, detaches, retains unknown delivery and is not retried', async () => {
  const { browser, calls } = fixture({ hanging: 'Runtime.runIfWaitingForDebugger' });
  const started = Date.now();
  const result = await recoverBrowserTarget(browser, request);
  assert.ok(Date.now() - started < 1900);
  assert.equal(result.delivery, 'unknown');
  assert.equal(result.acknowledged, false);
  assert.equal(result.error_code, 'CDP_COMMAND_TIMEOUT');
  assert.equal(result.recovery_confirmed, false);
  assert.equal(calls.at(-1), 'page_detach');
  await recoverBrowserTarget(browser, request);
  assert.equal(calls.filter((name) => name === 'Runtime.runIfWaitingForDebugger').length, 1);
});

test('protocol failure remains unknown and is never hidden by a successful metadata read', async () => {
  const { browser, calls } = fixture({ resumeError: true });
  const result = await recoverBrowserTarget(browser, request);
  assert.equal(result.delivery, 'unknown');
  assert.equal(result.error_code, 'CDP_COMMAND_REJECTED');
  assert.equal(result.identity_still_matches, true);
  await recoverBrowserTarget(browser, request);
  assert.equal(calls.filter((name) => name === 'Runtime.runIfWaitingForDebugger').length, 1);
});

test('stuck renderer fixed read cannot hang HTTP indefinitely and always detaches', async () => {
  const { browser, calls } = fixture();
  const page = browser.contexts()[0].pages()[0];
  page.context = () => ({
    async newCDPSession() {
      return {
        async send(method) {
          calls.push(method);
          if (method === 'Target.getTargetInfo') return { targetInfo: target };
          assert.equal(method, 'Runtime.evaluate');
          return new Promise(() => {});
        },
        async detach() {
          calls.push('page_detach');
        },
      };
    },
  });
  const started = Date.now();
  const result = await diagnoseBrowserTarget(browser, request);
  assert.ok(Date.now() - started < 1900);
  assert.equal(result.playwright_page_mapped, true);
  assert.equal(result.errors[0].code, 'CDP_COMMAND_TIMEOUT');
  assert.equal(result.errors[0].phase, 'fixed_runtime_read');
  assert.equal(calls.at(-1), 'page_detach');
  assert.equal(calls.includes('Runtime.runIfWaitingForDebugger'), false);
});

test('Page attachment itself is bounded; no recovery is claimed or automatically sent', async () => {
  const { browser, calls } = fixture({ hanging: 'page_session' });
  const started = Date.now();
  const result = await diagnoseBrowserTarget(browser, request);
  assert.ok(Date.now() - started < 1900);
  assert.equal(result.playwright_page_mapped, false);
  assert.equal(result.errors[0].code, 'CDP_COMMAND_TIMEOUT');
  assert.equal(result.errors[0].phase, 'page_session');
  assert.equal(calls.includes('Runtime.runIfWaitingForDebugger'), false);
});
