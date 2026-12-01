/**
 * 独立无界面Chrome夹具，经自己的CDP连接验证公共原生点击和全屏观察。
 * 只启动和关闭本工具创建的进程，不读取或连接用户Chrome，不验证真实产品全屏资格。
 */
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { parseArgs } from 'node:util';
import { chromium } from 'playwright-core';
import { executeNativeAction } from '../execution-runtime/native-action.mjs';

const { values } = parseArgs({
  options: { executable: { type: 'string' }, output: { type: 'string' } },
});
assert(values.executable && values.output, '--executable and --output are required');
const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'runner-headless-fullscreen-'));
const child = spawn(
  values.executable,
  [
    '--headless=new',
    '--no-first-run',
    '--no-default-browser-check',
    '--remote-debugging-port=0',
    `--user-data-dir=${directory}`,
    'about:blank',
  ],
  { stdio: 'ignore' },
);
let browser;
const report = {
  scope: 'isolated headless fixture; not product or user window acceptance',
  user_chrome_connected: false,
  headless: true,
  cases: [],
  attempts: [],
  browser: null,
};
try {
  let port;
  for (let i = 0; i < 100; i++) {
    if (child.exitCode !== null) throw Error('OWNED_HEADLESS_PROCESS_EXITED');
    try {
      port = (await fs.readFile(path.join(directory, 'DevToolsActivePort'), 'utf8')).split('\n')[0];
    } catch {}
    if (/^[1-9]\d*$/.test(port || '')) break;
    await delay(100);
  }
  assert(port, 'OWNED_HEADLESS_CDP_NOT_READY');
  browser = await chromium.connectOverCDP(`http://127.0.0.1:${port}`, {
    isLocal: true,
    noDefaults: true,
  });
  report.browser = browser.version();
  const pages = browser.contexts().flatMap((context) => context.pages());
  assert.equal(pages.length, 1, 'OWNED_HEADLESS_PAGE_NOT_UNIQUE');
  const page = pages[0];
  const identitySession = await page.context().newCDPSession(page);
  const { targetInfo } = await identitySession.send('Target.getTargetInfo');
  await identitySession.detach();
  await page.setContent(
    '<div id="player"><button type="button" aria-label="全屏">全屏</button></div>',
  );
  await page.evaluate(() => {
    const root = document.querySelector('#player');
    window.__fixtureEvents = [];
    root.querySelector('button').addEventListener('click', (event) => {
      window.__fixtureEvents.push({
        type: 'click',
        trusted: event.isTrusted,
        activation: navigator.userActivation.isActive,
        focused: document.hasFocus(),
      });
      const promise =
        document.fullscreenElement === root ? document.exitFullscreen() : root.requestFullscreen();
      promise.catch((error) =>
        window.__fixtureEvents.push({
          type: 'api-rejected',
          name: error.name,
          message: error.message,
        }),
      );
    });
  });
  const source = (
    await fs.readFile(
      new URL('../execution-runtime/runner_core/fullscreen_capture.js', import.meta.url),
      'utf8',
    )
  )
    .trim()
    .replace(/;$/, '');
  await page.evaluate(`window.__fixtureFullscreenHook = (${source});`);
  for (const product of ['neutral', 'example']) {
    const rows = [];
    for (const entering of [true, false]) {
      const intent = {
        owner: `${product}:fixture:1`,
        attempt: crypto.randomUUID().replaceAll('-', ''),
        before: String(!entering),
        desired: String(entering),
      };
      const token = crypto.randomUUID();
      const armed = await page.evaluate(
        ({ intent, token }) => {
          const root = document.querySelector('#player'),
            element = root.querySelector('button');
          window.__fixtureFullscreenArgs = { ...intent, root };
          window.__runnerAutoTargets = new Map([
            [
              'fixture-fullscreen',
              { element, token, url: location.href, label: '全屏', object_id: intent.owner },
            ],
          ]);
          return window.__fixtureFullscreenHook(window.__fixtureFullscreenArgs, true);
        },
        { intent, token },
      );
      assert.equal(armed.state, 'armed');
      const receipt = await executeNativeAction(page, {
        target: 'fixture-fullscreen',
        observationToken: token,
        operation: 'click',
        timeoutMs: 3800,
        windowDisplay: { kind: 'fullscreen', activatePinnedTarget: targetInfo.targetId },
      });
      const result = { product_fixture: product, entering, receipt };
      report.attempts.push(result);
      assert.equal(receipt.dispatched, true);
      try {
        await page.waitForFunction(
          () =>
            window.__fixtureFullscreenHook(window.__fixtureFullscreenArgs, false)?.state ===
              'received' ||
            window.__fixtureFullscreenHook(window.__fixtureFullscreenArgs, false)?.state ===
              'rejected',
          null,
          { timeout: 5000 },
        );
      } finally {
        Object.assign(
          result,
          await page.evaluate(() => ({
            capture: window.__fixtureFullscreenHook(window.__fixtureFullscreenArgs, false),
            events: window.__fixtureEvents,
            enabled: document.fullscreenEnabled,
            visible: document.visibilityState,
          })),
        );
      }
      const observed = await page.evaluate(() =>
        window.__fixtureFullscreenHook(window.__fixtureFullscreenArgs, false),
      );
      assert.equal(observed.state, 'received');
      assert.equal(observed.trusted_event, true);
      assert.equal(observed.root_matches, true);
      assert.equal(observed.active, false);
      assert.equal(observed.actual, entering ? 'target' : 'none');
      rows.push({ entering, receipt, observed });
    }
    report.cases.push({ product_fixture: product, transitions: rows });
  }
  report.status = 'PASS';
} catch (error) {
  const rejected = report.attempts.at(-1)?.capture?.state === 'rejected';
  report.status = rejected ? 'BROWSER_FULLSCREEN_REJECTED' : 'PROBE_FAILED';
  report.error_type = error.name;
  process.exitCode = 2;
} finally {
  if (browser) await browser.close().catch(() => {});
  if (child.exitCode === null) child.kill('SIGTERM');
  for (let i = 0; i < 50 && child.exitCode === null && child.signalCode === null; i++)
    await delay(100);
  if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL');
  report.owned_process_stopped = child.exitCode !== null || child.signalCode !== null;
  if (report.owned_process_stopped) await fs.rm(directory, { recursive: true, force: true });
  await fs.mkdir(path.dirname(values.output), { recursive: true });
  await fs.writeFile(values.output, JSON.stringify(report, null, 2) + '\n');
}
console.log(
  JSON.stringify({
    status: report.status,
    cases: report.cases.length,
    owned_process_stopped: report.owned_process_stopped,
    user_chrome_connected: false,
  }),
);
