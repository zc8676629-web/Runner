/** 仅测试模块加载，防止CommonJS导出误识别让worker连接前就失败。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { loadPlaywrightChromium } from '../browser-worker.mjs';

test('worker loads both ESM and CommonJS Playwright exports without invoking connect', async (t) => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'worker-module-'));
  t.after(() => fs.rm(directory, { recursive: true, force: true }));
  for (const [name, source] of [
    [
      'esm.mjs',
      "export const chromium={kind:'esm',connectOverCDP(){throw Error('must not connect')}};",
    ],
    [
      'common.cjs',
      "const value={chromium:{kind:'cjs',connectOverCDP(){throw Error('must not connect')}}};module.exports=value;",
    ],
  ]) {
    const file = path.join(directory, name);
    await fs.writeFile(file, source);
    assert.equal((await loadPlaywrightChromium(file)).kind, name.startsWith('esm') ? 'esm' : 'cjs');
  }
  const invalid = path.join(directory, 'invalid.mjs');
  await fs.writeFile(invalid, 'export const chromium = {};');
  await assert.rejects(loadPlaywrightChromium(invalid), /playwright_chromium_export_required/);
});
