// 入口契约测试不启动浏览器；真实浏览器记录由 tools/browser_acceptance.mjs 单独产生。
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { parseArguments, runAcceptance } from '../tools/browser_acceptance.mjs';

test('acceptance entry requires explicit output and rejects unknown or incomplete options', () => {
  for (const args of [[], ['--output'], ['--unknown', 'x'], ['--output', '/tmp/x', '--chrome']]) {
    assert.throws(() => parseArguments(args));
  }
});

test('explicit paths are preserved and output resolves to an absolute location', () => {
  const options = parseArguments([
    '--output',
    './fixture-evidence',
    '--chrome',
    '/fixture/chrome',
    '--playwright-module',
    '/fixture/playwright.mjs',
  ]);
  assert.equal(options.output, path.resolve('./fixture-evidence'));
  assert.equal(options.chrome, '/fixture/chrome');
  assert.equal(options['playwright-module'], '/fixture/playwright.mjs');
});

test('failed dependency discovery still writes evidence and removes owned temporary profile', async () => {
  const output = await fs.mkdtemp(path.join(os.tmpdir(), 'runner-acceptance-entry-'));
  try {
    const report = await runAcceptance({
      output,
      'playwright-module': path.join(output, 'missing-playwright.mjs'),
      chrome: path.join(output, 'missing-chrome'),
    });
    assert.equal(report.status, 'FAIL');
    assert.equal(report.model_calls, 0);
    assert.equal(report.user_browser_connected, false);
    assert.equal(report.user_profile_read, false);
    assert.equal(report.cleanup.owned_browser_stopped, true);
    assert.equal(report.cleanup.fixture_server_stopped, true);
    assert.equal(report.cleanup.temporary_profile_removed, true);
    assert.deepEqual(
      JSON.parse(await fs.readFile(path.join(output, 'browser-acceptance.json'), 'utf8')),
      report,
    );
  } finally {
    await fs.rm(output, { recursive: true, force: true });
  }
});

test('standard help exits zero without output directory or browser launch', () => {
  for (const file of ['browser_acceptance.mjs', 'worker_acceptance.mjs']) {
    const command = fileURLToPath(new URL('../tools/' + file, import.meta.url));
    const result = spawnSync(process.execPath, [command, '--help'], {
      encoding: 'utf8',
      timeout: 5000,
    });
    assert.equal(result.status, 0);
    assert.match(result.stdout, /Usage:/);
    assert.equal(result.stderr, '');
  }
});

test('full-worker boolean and explicit interpreter coexist with ordinary options', () => {
  const options = parseArguments([
    '--full-worker',
    '--output',
    '/tmp/fixture-evidence',
    '--python',
    '/fixture/python',
  ]);
  assert.equal(options['full-worker'], true);
  assert.equal(options.python, '/fixture/python');
});
