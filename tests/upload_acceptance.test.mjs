/** 上传验收命令的离线入口检查；不会启动Chrome或发送上传请求。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { parseArguments, runAcceptance } from '../tools/upload_acceptance.mjs';

test('upload acceptance requires explicit output and accepts only known options', () => {
  assert.throws(() => parseArguments([]), /Explicit --output/);
  assert.throws(() => parseArguments(['--output']), /Usage/);
  assert.throws(() => parseArguments(['--unknown', 'x']), /Usage/);
  assert.equal(parseArguments(['--help']).help, true);
  const options = parseArguments([
    '--output',
    'fixture-out',
    '--python',
    '/fixture/python',
    '--chrome',
    '/fixture/chrome',
  ]);
  assert.equal(options.output, path.resolve('fixture-out'));
  assert.equal(options.python, '/fixture/python');
  assert.equal(options.chrome, '/fixture/chrome');
});

test('existing upload evidence is preserved before any browser or worker launch', async (t) => {
  const output = await fs.mkdtemp(path.join(os.tmpdir(), 'upload-evidence-'));
  t.after(() => fs.rm(output, { recursive: true, force: true }));
  const file = path.join(output, 'upload-acceptance.json');
  await fs.writeFile(file, 'original');
  await assert.rejects(runAcceptance({ output }), /must not be overwritten/);
  assert.equal(await fs.readFile(file, 'utf8'), 'original');
});
