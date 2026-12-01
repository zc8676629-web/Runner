/** 隔离headless验证真实命名句柄、跨站同target同步和安全回收；不连接用户Chrome。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import crypto from 'node:crypto';
import https from 'node:https';
import { execFileSync } from 'node:child_process';
import { chromium } from 'playwright-core';
import { createWorkerNamedPreviewFactory, readBrowserTargets } from '../browser-worker.mjs';

test(
  'real frontend Window subset stays connected across automatic sync, never invokes native focus and closes only its child',
  { timeout: 30000 },
  async (t) => {
    const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'named-preview-headless-'));
    const browser = await chromium.launch({
      channel: 'chrome',
      headless: true,
      args: ['--ignore-certificate-errors'],
    });
    t.after(async () => {
      await browser.close();
      await fs.rm(dir, { recursive: true, force: true });
    });
    const context = await browser.newContext();
    const script = 'window.frontendVersion = 1;';
    // CDP后台target的首个请求早于Playwright路由装配，使用真实本地HTTPS避免伪造网络成功。
    const key = path.join(dir, 'key.pem'),
      cert = path.join(dir, 'cert.pem');
    execFileSync(
      'openssl',
      [
        'req',
        '-x509',
        '-newkey',
        'rsa:2048',
        '-nodes',
        '-keyout',
        key,
        '-out',
        cert,
        '-subj',
        '/CN=localhost',
        '-days',
        '1',
      ],
      { stdio: 'ignore' },
    );
    const server = https.createServer(
      { key: await fs.readFile(key), cert: await fs.readFile(cert) },
      (req, res) => {
        res.setHeader(
          'Content-Type',
          req.url.endsWith('.js') ? 'application/javascript' : 'text/html',
        );
        res.end(
          req.url.endsWith('.js')
            ? script
            : '<script src="/assets/review-v1.js"></script><main>Read only profile</main>',
        );
      },
    );
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    t.after(() => new Promise((resolve) => server.close(resolve)));
    const port = server.address().port;
    const sourceOrigin = `https://source.localhost:${port}`;
    const profileOrigin = `https://profile.localhost:${port}`;
    const anotherOrigin = `https://another.localhost:${port}`;
    const root = await context.newPage();
    await root.goto(sourceOrigin + '/tasks/one');
    const user = await context.newPage();
    await user.goto(profileOrigin + '/person/a');
    const cdp = await browser.newBrowserCDPSession();
    t.after(() => cdp.detach().catch(() => {}));
    const getInfo = async (page) => {
      const session = await context.newCDPSession(page);
      try {
        return (await session.send('Target.getTargetInfo')).targetInfo;
      } finally {
        await session.detach();
      }
    };
    const info = await getInfo(root);
    const targets = async () =>
      (await cdp.send('Target.getTargets')).targetInfos.map((x) => ({
        target_id: x.targetId,
        type: x.type,
        url: x.url,
      }));
    const rules = [
      { origin: profileOrigin, path_prefix: '/person/', platform: 'neutral' },
      { origin: anotherOrigin, path_prefix: '/people/', platform: 'neutral' },
    ];
    const policy = {
      version: 1,
      window_name: 'neutral-review',
      allowed_features: ['width=100,height=80', ''],
      source_origin: sourceOrigin,
      source_path_prefix: '/tasks/',
      targets: rules,
      source_script: {
        path: '/assets/review-v1.js',
        sha256: crypto.createHash('sha256').update(script).digest('hex'),
      },
    };
    // 如果错误地调用原生open/focus，测试立即可见；合法非目标窗口仍保留原实现引用。
    await root.evaluate(() => {
      window.originalFocus = window.focus;
      window.nativeFocusCalls = 0;
      window.focus = () => {
        window.nativeFocusCalls++;
      };
      window.originalOpen = window.open;
      window.nativeOpenCalls = 0;
      window.open = () => {
        window.nativeOpenCalls++;
        throw Error('NATIVE_OPEN_MUST_NOT_RUN');
      };
    });
    // 使用正式worker工厂及真实结构化Target.getTargets快照，不能再用数组fake绕过接线。
    const workerPolicy = { version: 1, product_id: 'neutral', policies: { review: policy } };
    const factory = createWorkerNamedPreviewFactory({
      browser,
      policy: workerPolicy,
      outputRoot: dir,
    });
    const source = {
      page: root,
      sourceTargetId: info.targetId,
      policyId: 'review',
      pinFile: path.join(dir, 'root.json'),
      browserContextId: info.browserContextId,
    };
    const controller = await factory({ ...source, taskId: 'isolated-run-one' });
    t.after(() => controller.release().catch(() => {}));
    await root.evaluate((origin) => {
      window.previewHandle = window.open(
        origin + '/person/a',
        'neutral-review',
        'width=100,height=80',
      );
      window.connected = !!window.previewHandle;
      window.previewHandle.focus();
    }, profileOrigin);
    assert.equal(
      (await controller.flush()).last_error,
      null,
      JSON.stringify({ pages: context.pages().map((p) => p.url()), targets: await targets() }),
    );
    const owned = (await targets()).filter(
      (x) => x.url === profileOrigin + '/person/a' && x.target_id !== info.targetId,
    );
    assert.equal(owned.length, 2); // 一页属于用户，一页属于本任务。
    const lease = controller.status().active_lease;
    const childId = controller.status().binding.target_id;
    assert.notEqual(childId, (await getInfo(user)).targetId);
    // sync使用空features，与真实前端的同名window.open(url,name)一致。
    await root.evaluate((origin) => {
      window.syncedHandle = window.open(origin + '/people/b', 'neutral-review');
    }, anotherOrigin);
    await root.waitForFunction(() => window.__runnerNamedPreviewV1.state.queue.length === 0, null, {
      timeout: 5000,
    });
    assert.equal((await controller.flush()).last_error, null);
    assert.equal(controller.status().binding.target_id, childId);
    assert.equal(controller.status().binding.target_id, childId);
    assert.equal(controller.status().binding.url, anotherOrigin + '/people/b');
    assert.equal(
      await root.evaluate(
        () =>
          !window.__runnerNamedPreviewV1.state.current.pending &&
          window.__runnerNamedPreviewV1.state.current.binding.target_id.length > 0,
      ),
      true,
    );
    assert.equal(
      (await targets()).find((x) => x.target_id === childId).url,
      anotherOrigin + '/people/b',
    );
    assert.equal(
      await root.evaluate(
        () =>
          window.previewHandle === window.syncedHandle &&
          !window.previewHandle.closed &&
          window.connected,
      ),
      true,
    );
    assert.equal(await root.evaluate(() => window.nativeOpenCalls + window.nativeFocusCalls), 0);
    await root.evaluate(() => window.previewHandle.close());
    assert.equal((await controller.flush()).last_error, null);
    assert.equal(await root.evaluate(() => window.previewHandle.closed), true);
    assert.equal(
      (await targets()).some((x) => x.target_id === childId),
      false,
    );
    assert.equal(user.isClosed(), false);
    assert.equal(root.isClosed(), false);
    const released = await controller.release();
    assert.equal(released.restored, true);
    assert.equal(
      await root.evaluate(() => window.open.toString().includes('NATIVE_OPEN_MUST_NOT_RUN')),
      true,
    );
    let reads = 0;
    const failingFactory = createWorkerNamedPreviewFactory({
      browser,
      policy: workerPolicy,
      outputRoot: dir,
      readTargets: async (value) =>
        ++reads === 2
          ? { read_only: true, targets: 'unexpected shape' }
          : readBrowserTargets(value),
    });
    const failed = await failingFactory({ ...source, taskId: 'late-inventory-failure' });
    await root.evaluate((origin) => {
      const modal = document.createElement('div');
      modal.id = 'fixture-review';
      document.body.append(modal);
      window.failedHandle = window.open(
        origin + '/person/d',
        'neutral-review',
        'width=100,height=80',
      );
      window.connected = !!window.failedHandle;
      window.failedHandle.focus();
    }, profileOrigin);
    assert.equal((await failed.flush()).last_error, 'NAMED_PREVIEW_TARGET_INVENTORY_INVALID');
    assert.equal(failed.status().active_lease, null);
    const failedRelease = await failed.release();
    assert.equal(failedRelease.retained_owned_child, false);
    assert.equal(failedRelease.restored, true);
    assert.equal(failedRelease.last_error, 'NAMED_PREVIEW_TARGET_INVENTORY_INVALID');
    assert.equal(await root.evaluate(() => window.failedHandle.closed), true);
    // 正常邻接modal onCancel不调用新open、不读取React内部，并且close/focus均可幂等。
    await root.evaluate(() => {
      window.failedHandle.close();
      window.failedHandle.focus();
      if (window.failedHandle && !window.failedHandle.closed) window.failedHandle.close();
      window.failedHandle = null;
      window.connected = false;
      document.getElementById('fixture-review').remove();
    });
    assert.equal(
      await root.evaluate(
        () => document.getElementById('fixture-review') === null && !window.connected,
      ),
      true,
    );
    assert.equal(
      (await targets()).some((x) => x.url === profileOrigin + '/person/d'),
      false,
    );
    assert.equal(await root.evaluate(() => window.nativeOpenCalls + window.nativeFocusCalls), 0);
    const second = await factory({ ...source, taskId: 'isolated-run-two' });
    await root.evaluate((origin) => {
      window.dirtyHandle = window.open(origin + '/person/c', 'neutral-review');
    }, profileOrigin);
    assert.equal((await second.flush()).last_error, null);
    const secondLease = second.status().active_lease;
    const secondId = second.status().binding.target_id;
    const dirty = context.pages().find((p) => p.url() === profileOrigin + '/person/c');
    await dirty.waitForLoadState();
    await dirty.evaluate(() => {
      const input = document.createElement('input');
      input.value = 'unsaved';
      document.body.append(input);
    });
    const retained = await second.release();
    assert.equal(retained.retained_owned_child, true);
    assert.equal(retained.restored, true);
    assert.equal(
      (await targets()).some((x) => x.target_id === secondId),
      true,
    );
    assert.equal(user.isClosed(), false);
    assert.equal(root.isClosed(), false);
  },
);
