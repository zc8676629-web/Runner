#!/usr/bin/env node
/**
 * 真浏览器离线验收：启动自己拥有的临时 headless Chrome 和本地 fixture。
 * 复用 Runner 的真实连接、首绑、原生动作、页面事件及截图组件；不读用户 profile。
 * 不操作 业务产品、不调用模型、不连接用户 Chrome；无论成功失败，都关闭本工具创建的服务。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import crypto from 'node:crypto';
import { spawn } from 'node:child_process';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';
import { connectDailyChrome } from '../execution-runtime/chrome-download-policy.mjs';
import { installPinnedSession } from '../execution-runtime/browser-worker.mjs';
import { ScreenshotQueue } from '../execution-runtime/screenshot_queue.mjs';
import { createEvidenceCapture } from '../execution-runtime/evidence_capture.mjs';

const require = createRequire(import.meta.url);
const fixtureHtml = `<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>Runner 独立浏览器验收</title><style>
body{font:18px system-ui;margin:40px;background:#f5f7fa;color:#182230}
main{max-width:760px;padding:32px;background:white;border:1px solid #ccd3df;border-radius:12px}
label,input,button,a{display:block;margin:14px 0}input,button{font:inherit;padding:10px}
</style><body><main><h1>Runner 独立浏览器验收</h1>
<div class="ant-conversations-item-active">本地固定方案</div>
<button id="new-plan">新建方案</button><label for="name">名称</label>
<input id="name" aria-label="名称"><button id="save" disabled>保存</button>
<p id="result" data-state="empty">尚未保存</p>
<a id="download" href="/download">下载验收文件</a></main>
<script>const input=document.querySelector('#name'),save=document.querySelector('#save');
input.addEventListener('input',()=>{save.disabled=!input.value.trim()});
save.addEventListener('click',()=>{const result=document.querySelector('#result');
result.textContent='已保存：'+input.value;result.dataset.state='saved';
result.dataset.count=String(Number(result.dataset.count||0)+1)});</script></body></html>`;
const downloadName = 'runner-fixture-download.txt';
const downloadText = 'Runner real-browser acceptance: native Chrome download preserved.\n';

export const usage =
  'Usage: node tools/browser_acceptance.mjs --output <directory> [--playwright-module <module>] [--chrome <executable>] [--full-worker] [--python <executable>]\n--full-worker verifies the actual worker HTTP transport and Python browser CLI using an owned temporary headless Chrome';

/** 只接受显式参数和公开运行路径，不读取任何产品账号、Key 或浏览器登录态。 */
export function parseArguments(argv) {
  if (argv.includes('--help') || argv.includes('-h')) return { help: true };
  const options = {};
  const known = new Set(['--output', '--playwright-module', '--chrome', '--python']);
  for (let index = 0; index < argv.length; index++) {
    const key = argv[index];
    if (key === '--full-worker') {
      options['full-worker'] = true;
      continue;
    }
    if (!known.has(key) || !argv[index + 1] || argv[index + 1].startsWith('--')) {
      throw Error(usage);
    }
    options[key.slice(2)] = argv[++index];
  }
  if (!options.output) throw Error('Explicit --output directory is required');
  options.output = path.resolve(options.output);
  options['playwright-module'] ||=
    process.env.PLAYWRIGHT_MODULE || process.env.RUNNER_PLAYWRIGHT_MODULE;
  options.chrome ||= process.env.CHROME_EXECUTABLE_PATH;
  return options;
}

/** 文件/条件轮询由普通程序执行；超时保留现场，不自动重复启动或点击。 */
async function until(read, predicate, timeoutMs, label) {
  const deadline = performance.now() + timeoutMs;
  let last;
  while (performance.now() < deadline) {
    try {
      last = await read();
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
    if (predicate(last)) return last;
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
  throw Error('Acceptance timeout: ' + label);
}

/** 有期限的收尾等待会清除自己的计时器，避免成功结束后仍空等数秒。 */
async function bounded(promise, timeoutMs, fallback) {
  let timer;
  try {
    return await Promise.race([
      promise,
      new Promise((resolve) => {
        timer = setTimeout(() => resolve(fallback), timeoutMs);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

async function chromiumModule(options) {
  let modulePath = options['playwright-module'];
  if (!modulePath) modulePath = require.resolve('playwright-core');
  const imported = await import(pathToFileURL(path.resolve(modulePath)).href);
  const chromium = imported.chromium || imported.default?.chromium;
  if (!chromium) throw Error('The provided module does not export chromium');
  return chromium;
}

async function chromeExecutable(options) {
  const candidates = [
    options.chrome,
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/google-chrome',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
  ].filter(Boolean);
  for (const candidate of candidates) {
    try {
      await fs.access(candidate, fs.constants.X_OK);
      return candidate;
    } catch {}
  }
  throw Error('No Chrome executable found; provide --chrome or CHROME_EXECUTABLE_PATH');
}

/** 真实页面观察：候选票据绑定当前 DOM 节点，与正式 worker 的 native_act 契约一致。 */
function observation() {
  const token = crypto.randomUUID();
  const targets = new Map();
  const selectors = [
    ['name', '#name', 'fill'],
    ['save', '#save', 'click'],
    ['download', '#download', 'click'],
  ];
  const candidates = selectors.map(([id, selector, kind]) => {
    const element = document.querySelector(selector);
    const label = element.innerText || element.getAttribute('aria-label') || '表单';
    targets.set(id, { element, label, field: label, token, url: location.href });
    return { id, kind, label, enabled: !element.disabled };
  });
  window.__runnerAutoTargets = targets;
  return {
    token,
    url: location.href,
    candidates,
    value: document.querySelector('#name').value,
    state: document.querySelector('#result').dataset.state,
    save_count: Number(document.querySelector('#result').dataset.count || 0),
  };
}

/** 输出是一份真实浏览器证据，不代表任何 业务产品 用例或付费 Jev 判断通过。 */
export async function runAcceptance(options) {
  await fs.mkdir(options.output, { recursive: true });
  const runId = crypto.randomUUID();
  const runRoot = path.join(options.output, 'runs', runId);
  await fs.mkdir(runRoot, { recursive: true });
  const report = {
    run_id: runId,
    scope: 'isolated local fixture with real headless Chrome and real Runner components',
    started_at: new Date().toISOString(),
    status: 'RUNNING',
    checks: [],
    model_calls: 0,
    user_browser_connected: false,
    user_profile_read: false,
    limits: [
      'No 业务产品 business flow, authentication, model quality or remote service acceptance',
      'Uses the real worker operations factory, not the worker HTTP transport',
    ],
    artifacts: {},
  };
  const work = await fs.mkdtemp(path.join(os.tmpdir(), 'runner-real-browser-'));
  const profile = path.join(work, 'profile');
  const downloads = path.join(runRoot, 'downloads');
  let server,
    child,
    browser,
    childExited,
    chromeLog = '';
  let workerHarness = null;
  const record = async (name, action, evidenceOf = (value) => value) => {
    const start = performance.now();
    try {
      const evidence = await action();
      report.checks.push({
        name,
        status: 'PASS',
        elapsed_ms: Math.round(performance.now() - start),
        evidence: evidenceOf(evidence),
      });
      return evidence;
    } catch (error) {
      report.checks.push({
        name,
        status: 'FAIL',
        elapsed_ms: Math.round(performance.now() - start),
        error: error.message,
      });
      throw error;
    }
  };
  try {
    const chromium = await chromiumModule(options);
    const executable = await chromeExecutable(options);
    await fs.mkdir(path.join(profile, 'Default'), { recursive: true });
    await fs.mkdir(downloads, { recursive: true });
    // 这是本工具新建 profile 的正常 Chrome 下载首选项，不覆盖日常 Chrome 设置。
    await fs.writeFile(
      path.join(profile, 'Default', 'Preferences'),
      JSON.stringify({
        download: {
          default_directory: downloads,
          prompt_for_download: false,
          directory_upgrade: true,
        },
      }),
    );
    server = http.createServer((request, response) => {
      if (request.url === '/download') {
        response.writeHead(200, {
          'Content-Type': 'text/plain; charset=utf-8',
          'Content-Disposition': 'attachment; filename="' + downloadName + '"',
          'Content-Length': Buffer.byteLength(downloadText),
        });
        response.end(downloadText);
      } else if (request.url?.startsWith('/fixture')) {
        response.writeHead(200, {
          'Content-Type': 'text/html; charset=utf-8',
          'Cache-Control': 'no-store',
        });
        response.end(fixtureHtml);
      } else {
        response.writeHead(404);
        response.end();
      }
    });
    await new Promise((resolve, reject) => {
      server.once('error', reject);
      server.listen(0, '127.0.0.1', resolve);
    });
    const origin = 'http://127.0.0.1:' + server.address().port;
    const url = origin + '/fixture';
    const args = [
      '--headless=new',
      '--disable-gpu',
      '--disable-background-networking',
      '--disable-component-update',
      '--no-first-run',
      '--no-default-browser-check',
      '--remote-debugging-port=0',
      '--user-data-dir=' + profile,
      '--window-size=1200,900',
      'about:blank',
    ];
    child = spawn(executable, args, { stdio: ['ignore', 'ignore', 'pipe'] });
    childExited = new Promise((resolve) => {
      child.once('exit', (code, signal) => resolve({ code, signal }));
      child.once('error', (error) => resolve({ error: error.message }));
    });
    child.stderr.on('data', (chunk) => {
      chromeLog = (chromeLog + chunk.toString()).slice(-12000);
    });
    const devtools = await until(
      () => fs.readFile(path.join(profile, 'DevToolsActivePort'), 'utf8'),
      (text) => /^\d+\n/.test(text || ''),
      15000,
      'owned Chrome DevToolsActivePort',
    );
    const port = Number(devtools.split('\n')[0]);
    assert.ok(port > 0 && port < 65536);
    const connection = await connectDailyChrome(chromium, 'http://127.0.0.1:' + port, 15000);
    browser = connection.browser;
    report.browser = {
      version: browser.version(),
      pid: child.pid,
      executable,
      headless: true,
      profile_kind: 'new temporary isolated profile',
      download_policy: connection.downloadPolicy.mode,
    };
    const context = browser.contexts()[0];
    const first = await context.newPage(),
      second = await context.newPage();
    await Promise.all([first.goto(url), second.goto(url)]);
    let ops;
    let evidenceRoot = runRoot;
    if (options['full-worker']) {
      const createWorkerHarness =
        options.workerFactory || (await import('./worker_acceptance.mjs')).createWorkerHarness;
      workerHarness = await record(
        'real worker authenticated HTTP and Python CLI start/status/reuse',
        () =>
          createWorkerHarness({
            endpoint: 'http://127.0.0.1:' + port,
            environment: origin + '/',
            modulePath: options['playwright-module'],
            runId,
            python: options.python || process.env.RUNNER_ACCEPTANCE_PYTHON || 'python3',
          }),
        (value) => value.evidence,
      );
      ops = workerHarness.ops;
      evidenceRoot = workerHarness.evidenceRoot;
      report.limits = report.limits.filter(
        (item) => !item.includes('not the worker HTTP transport'),
      );
      report.worker_integration = workerHarness.evidence;
    } else {
      let screenshotPage;
      const shots = new ScreenshotQueue({
        outputRoot: runRoot,
        ...createEvidenceCapture(() => screenshotPage),
      });
      ops = {};
      const installed = await installPinnedSession({
        ops,
        browser,
        shots,
        setScreenshotPage: (page) => {
          screenshotPage = page;
        },
        pinFile: path.join(work, 'pin.json'),
        environment: origin + '/',
      });
      assert.equal(installed.restoreError, null);
    }
    let selectedTarget, initialSnapshot;
    await record(
      'first startup lists two same-URL real tabs and binds explicit target',
      async () => {
        const status = await ops.status();
        assert.equal(status.execution_pin, null);
        const rows = status.pages.filter((page) => page.url === url);
        assert.equal(rows.length, 2);
        assert.ok(rows.every((page) => page.target_id));
        assert.notEqual(rows[0].target_id, rows[1].target_id);
        selectedTarget = rows[0].target_id;
        const bound = workerHarness
          ? await workerHarness.pin(selectedTarget)
          : await ops.pin({ expectedTargetId: selectedTarget, expectedUrl: url });
        assert.equal(bound.bound_by, 'explicit_browser_target');
        assert.equal(bound.background_execution.tab_activated, false);
        return { same_url_count: rows.length, target_id: selectedTarget, binding: bound.bound_by };
      },
    );
    const observe = async () =>
      (await ops.eval({ match: origin, expr: '(' + observation.toString() + ')()' })).result;
    initialSnapshot = await observe();
    await record('native fill changes real input and enables actual next action', async () => {
      assert.equal(initialSnapshot.candidates.find((item) => item.id === 'save').enabled, false);
      const receipt = await ops.native_act({
        match: origin,
        target: 'name',
        observationToken: initialSnapshot.token,
        operation: 'fill',
        value: '真实浏览器验收文本',
      });
      assert.equal(receipt.dispatched, true);
      const fresh = await observe();
      assert.equal(fresh.value, '真实浏览器验收文本');
      assert.equal(fresh.candidates.find((item) => item.id === 'save').enabled, true);
      return { dispatched: receipt.dispatched, value: fresh.value, save_enabled: true };
    });
    await record('native click triggers actual DOM postcondition and page-event wake', async () => {
      const eventsSource = (
        await fs.readFile(
          new URL('../execution-runtime/runner_core/page_events.js', import.meta.url),
          'utf8',
        )
      )
        .trim()
        .replace(/;$/, '');
      const start = await ops.eval({
        match: origin,
        expr:
          '(async()=>{const watch=(' +
          eventsSource +
          ')({kind:"page_events"});return{revision:watch.revision}})()',
      });
      const waiting = ops.eval({
        match: origin,
        expr:
          '(' +
          eventsSource +
          ')({kind:"page_events"},' +
          JSON.stringify(url) +
          ',' +
          start.result.revision +
          ',1000)',
      });
      const snap = await observe();
      const receipt = await ops.native_act({
        match: origin,
        target: 'save',
        observationToken: snap.token,
        operation: 'click',
      });
      assert.equal(receipt.dispatched, true);
      const signal = (await waiting).result;
      assert.equal(signal.reason, 'changed');
      const saved = await observe();
      assert.equal(saved.state, 'saved');
      assert.equal(saved.save_count, 1);
      return {
        dispatched: true,
        wake_reason: signal.reason,
        state: saved.state,
        save_count: saved.save_count,
      };
    });
    await record('stale real DOM candidate is rejected before dispatch', async () => {
      const stale = await observe();
      await ops.eval({
        match: origin,
        expr: 'document.querySelector("#save").replaceWith(document.querySelector("#save").cloneNode(true))',
      });
      const result = await ops.native_act({
        match: origin,
        target: 'save',
        observationToken: stale.token,
        operation: 'click',
      });
      assert.equal(result.dispatched, false);
      assert.equal(result.reason, 'stale_candidate');
      assert.equal((await observe()).save_count, 1);
      return result;
    });
    await record('asynchronous real JPEG evidence completes without blocking request', async () => {
      const file = path.join(evidenceRoot, 'fixture-evidence.jpg');
      const started = performance.now();
      const accepted = await ops.screenshot_async({
        match: origin,
        file,
        event: 'real-browser-acceptance',
        expectedUrl: url,
      });
      const enqueueMs = performance.now() - started;
      assert.equal(accepted.accepted, true);
      const metadata = await until(
        () => fs.readFile(file + '.json', 'utf8').then(JSON.parse),
        (value) => value && value.status !== 'pending',
        4000,
        'bounded screenshot evidence',
      );
      assert.equal(metadata.status, 'captured');
      const image = await fs.readFile(file);
      assert.equal(image[0], 0xff);
      assert.equal(image[1], 0xd8);
      assert.ok(image.length <= 1048576);
      const retainedFile = path.join(runRoot, 'fixture-evidence.jpg');
      if (file !== retainedFile) {
        await fs.copyFile(file, retainedFile);
        await fs.copyFile(file + '.json', retainedFile + '.json');
      }
      report.artifacts.screenshot = retainedFile;
      report.artifacts.screenshot_metadata = retainedFile + '.json';
      return {
        accepted: true,
        enqueue_ms: Number(enqueueMs.toFixed(3)),
        bytes: image.length,
        status: metadata.status,
        context_complete: metadata.framing?.contextComplete,
      };
    });
    await record(
      'native Chrome download keeps filename extension content and configured directory',
      async () => {
        const snap = await observe();
        const receipt = await ops.native_act({
          match: origin,
          target: 'download',
          observationToken: snap.token,
          operation: 'click',
        });
        assert.equal(receipt.dispatched, true);
        const file = path.join(downloads, downloadName);
        const content = await until(
          () => fs.readFile(file, 'utf8'),
          (text) => text === downloadText,
          10000,
          'native download original filename',
        );
        assert.equal(content, downloadText);
        const files = await fs.readdir(downloads);
        assert.deepEqual(files, [downloadName]);
        report.artifacts.download = file;
        return {
          filename: downloadName,
          directory: downloads,
          bytes: Buffer.byteLength(content),
          sha256: crypto.createHash('sha256').update(content).digest('hex'),
          policy: 'chrome-default; no allowAndName or temporary Playwright artifacts',
        };
      },
    );
    await record('closing pinned real tab does not drift to the other same-URL page', async () => {
      const status = await ops.status();
      const pinned = status.pages.find((page) => page.pinned);
      const active = [];
      for (const page of [first, second]) {
        const session = await page.context().newCDPSession(page);
        const target = (await session.send('Target.getTargetInfo')).targetInfo.targetId;
        await session.detach();
        active.push({ page, target });
      }
      const selected = active.find((item) => item.target === pinned.target_id);
      const other = active.find((item) => item.target !== pinned.target_id);
      assert.equal(await other.page.locator('#name').inputValue(), '');
      await selected.page.close();
      await assert.rejects(ops.eval({ match: origin, expr: '1' }), /closed_or_not_pinned/);
      await assert.rejects(ops.pin({ expectedTargetId: other.target }), /closed_no_auto_rebind/);
      const after = await ops.status();
      assert.equal(after.execution_pin.closed, true);
      assert.equal(after.execution_pin.target_id, selectedTarget);
      assert.equal(await other.page.locator('#name').inputValue(), '');
      return { original_closed: true, pinned_target_retained: true, other_page_untouched: true };
    });
    if (workerHarness) {
      await record(
        'Python CLI stop closes only its worker and preserves owned Chrome',
        async () => {
          const result = await workerHarness.close();
          assert.equal(browser.isConnected(), true);
          return {
            ...result,
            owned_chrome_still_connected: true,
            local_worker_directory_removed: true,
          };
        },
      );
    }
    report.status = 'PASS';
  } catch (error) {
    report.status = 'FAIL';
    report.error = { name: error.name, message: error.message };
    // 日志只来自本工具自己的空白 profile Chrome，不包含用户页面、请求或凭据。
    report.browser_log_tail = chromeLog.slice(-3000);
  } finally {
    if (workerHarness) {
      try {
        await workerHarness.close();
        report.owned_worker_stopped = true;
      } catch (error) {
        report.owned_worker_stopped = false;
        report.status = 'FAIL';
        report.worker_cleanup_error = error.message;
      }
    }
    if (browser) {
      try {
        const closed = await bounded(
          browser.close().then(() => true),
          5000,
          false,
        );
        if (!closed) report.browser_close_error = 'Owned browser close exceeded 5000 ms';
      } catch (error) {
        report.browser_close_error = error.message;
      }
    }
    if (child && child.exitCode === null && child.signalCode === null) {
      child.kill('SIGTERM');
      const stopped = await bounded(childExited, 5000, null);
      if (!stopped) {
        child.kill('SIGKILL');
        await childExited;
      }
    }
    if (server) {
      server.closeAllConnections();
      await new Promise((resolve) => server.close(resolve));
    }
    const download = report.artifacts.download;
    report.cleanup = {
      owned_browser_stopped: !child || child.exitCode !== null || child.signalCode !== null,
      fixture_server_stopped: !server?.listening,
      temporary_profile_removed: false,
      download_preserved_after_browser_exit: download
        ? await fs.access(download).then(
            () => true,
            () => false,
          )
        : false,
    };
    await fs.rm(work, { recursive: true, force: true });
    report.cleanup.temporary_profile_removed = true;
    report.finished_at = new Date().toISOString();
    await fs.writeFile(
      path.join(runRoot, 'browser-acceptance.json'),
      JSON.stringify(report, null, 2) + '\n',
    );
    const target = path.join(options.output, 'browser-acceptance.json');
    await fs.writeFile(target + '.tmp', JSON.stringify(report, null, 2) + '\n');
    await fs.rename(target + '.tmp', target);
  }
  return report;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const options = parseArguments(process.argv.slice(2));
    if (options.help) {
      console.log(usage);
    } else {
      const report = await runAcceptance(options);
      console.log(
        JSON.stringify({
          status: report.status,
          checks: report.checks.length,
          evidence: path.join(options.output, 'browser-acceptance.json'),
        }),
      );
      process.exitCode = report.status === 'PASS' ? 0 : 1;
    }
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
