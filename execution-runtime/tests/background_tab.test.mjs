// 显式后台开页回归：模拟协议响应，不访问真实 Chrome 或任何业务页面。
import assert from 'node:assert/strict';
import test from 'node:test';
import { openBackgroundTab } from '../browser-worker.mjs';
const environment = 'https://product.test/console/';
const url = environment + 'dashboard/123';
function fixture({ targets = [], createError = false, wait = null } = {}) {
  const calls = [];
  const browser = {
    connectOverCDP() {
      assert.fail('不能建立新浏览器连接');
    },
    newPage() {
      assert.fail('只能显式CDP background创建，不能触发前台newPage');
    },
    async newBrowserCDPSession() {
      calls.push(['logical-session']);
      return {
        async send(method, args) {
          calls.push([method, args]);
          if (method === 'Target.getTargets') return { targetInfos: targets };
          assert.equal(method, 'Target.createTarget');
          if (wait) await wait;
          if (createError) throw Error('fixture response lost');
          return { targetId: 'new-target' };
        },
        async detach() {
          calls.push(['detach']);
        },
      };
    },
  };
  return { calls, browser };
}

test('explicit background open creates exactly once over the existing browser socket', async () => {
  const { browser, calls } = fixture();
  const result = await openBackgroundTab(browser, { url, environment });
  assert.deepEqual(result, {
    created: true,
    reused: false,
    target_id: 'new-target',
    url,
    background: true,
  });
  assert.deepEqual(calls, [
    ['logical-session'],
    ['Target.getTargets', undefined],
    ['Target.createTarget', { url, background: true }],
    ['detach'],
  ]);
});

test('one exact existing target is reused without create or activation', async () => {
  const { browser, calls } = fixture({ targets: [{ targetId: 'existing', type: 'page', url }] });
  assert.deepEqual(await openBackgroundTab(browser, { url, environment }), {
    created: false,
    reused: true,
    target_id: 'existing',
    url,
  });
  assert.equal(calls.filter(([name]) => name === 'Target.createTarget').length, 0);
  assert.equal(calls.filter(([name]) => name === 'Target.activateTarget').length, 0);
});

test('ambiguous existing targets reject instead of choosing first or creating another', async () => {
  const { browser, calls } = fixture({
    targets: ['one', 'two'].map((targetId) => ({ targetId, type: 'page', url })),
  });
  await assert.rejects(
    openBackgroundTab(browser, { url, environment }),
    /existing_target_not_unique/,
  );
  assert.equal(calls.filter(([name]) => name === 'Target.createTarget').length, 0);
  assert.equal(calls.at(-1)[0], 'detach');
});

test('already bound same-URL tabs are skipped for an explicit additional tab', async () => {
  const { browser, calls } = fixture({ targets: [{ targetId: 'bound', type: 'page', url }] });
  const result = await openBackgroundTab(browser, { url, environment, exclude: ['bound'] });
  assert.equal(result.target_id, 'new-target');
  assert.deepEqual(calls[2], ['Target.createTarget', { url, background: true }]);
});

test('wrong origin/path, URL credentials and executable schemes are rejected before CDP', async () => {
  const { browser, calls } = fixture();
  for (const invalid of [
    'https://product.test.evil/console/a',
    'https://product.test/console-other/a',
    'https://user:password@product.test/console/a',
    'javascript:alert(1)',
    'file:///tmp/console',
    'https://product.test/console/%2fadmin',
    'https://product.test/console/../admin',
  ]) {
    await assert.rejects(openBackgroundTab(browser, { url: invalid, environment }), /open_tab_/);
  }
  assert.deepEqual(calls, []);
});

test('unknown create delivery is not retried and detaches the logical session', async () => {
  const { browser, calls } = fixture({ createError: true });
  await assert.rejects(
    openBackgroundTab(browser, { url, environment }),
    /open_tab_delivery_unknown/,
  );
  assert.equal(calls.filter(([name]) => name === 'Target.createTarget').length, 1);
  assert.equal(calls.at(-1)[0], 'detach');
});

test('concurrent explicit opens cannot race into duplicate creates', async () => {
  let finish;
  const wait = new Promise((resolve) => {
    finish = resolve;
  });
  const { browser, calls } = fixture({ wait });
  const first = openBackgroundTab(browser, { url, environment });
  await assert.rejects(openBackgroundTab(browser, { url, environment }), /open_tab_in_progress/);
  finish();
  assert.equal((await first).created, true);
  assert.equal(calls.filter(([name]) => name === 'Target.createTarget').length, 1);
});
