/** 公共MCP兼容层回归：真实监听副作用、CDP与托管模式、版本漂移。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
const require = createRequire(import.meta.url);
const {
  chooserRegistration,
  preserveNativeFileDialogs,
} = require('../tools/mcp-native-file-dialog-preload.cjs');

function register(cdpEndpoint) {
  const page = new EventEmitter();
  let intercepted = false;
  page.on('newListener', (event) => {
    if (event === 'filechooser') intercepted = true;
  });
  const source = `return [${chooserRegistration}];`;
  const eventsHelper = {
    addEventListener: (target, name, listener) => {
      target.on(name, listener);
      return { name };
    },
  };
  let modals = 0;
  const attach = new Function(
    'p',
    'context',
    'eventsHelper',
    'uploadFile',
    preserveNativeFileDialogs(source),
  );
  attach.call(
    { setModalState: () => modals++ },
    page,
    { config: { browser: { cdpEndpoint } } },
    eventsHelper,
    { schema: { name: 'upload' } },
  );
  page.emit('filechooser', {});
  return { page, intercepted, modals };
}

test('CDP日常浏览器不注册吞窗监听，正常事件仍保留', () => {
  const result = register('ws://127.0.0.1/browser');
  assert.equal(result.page.listenerCount('filechooser'), 0);
  assert.equal(result.intercepted, false);
  assert.equal(result.modals, 0);
  let observed = false;
  result.page.on('response', () => {
    observed = true;
  });
  result.page.emit('response');
  assert.equal(observed, true);
});

test('独立托管浏览器保留官方文件上传模态处理', () => {
  const result = register(undefined);
  assert.equal(result.intercepted, true);
  assert.equal(result.modals, 1);
});

test('版本锚点缺失或不唯一时拒绝静默回退', () => {
  assert.throws(() => preserveNativeFileDialogs('changed'), /ANCHOR_CHANGED/);
  assert.throws(() => preserveNativeFileDialogs(chooserRegistration.repeat(2)), /ANCHOR_CHANGED/);
});

test('当前安装官方bundle锚点恰好一处，变换后仍可编译', () => {
  const bundle = process.env.RUNNER_MCP_CORE_BUNDLE;
  if (!bundle) return;
  const source = fs.readFileSync(bundle, 'utf8');
  const { boundHeaderMetadata } = require('../tools/mcp-native-file-dialog-preload.cjs');
  const result = boundHeaderMetadata(preserveNativeFileDialogs(source));
  new Function('require', 'module', 'exports', '__filename', '__dirname', result);
  assert.equal(result.includes('context.config.browser.cdpEndpoint ? []'), true);
});

const { headerReads, boundHeaderMetadata, readHeaderMetadata } =
  require('../tools/mcp-native-file-dialog-preload.cjs');

function header(cdpEndpoint, page) {
  const code = boundHeaderMetadata(`return async function () {
    let title;
    let consoleCounts;
${headerReads}
    return {title, consoleCounts};
  };`);
  const read = new Function(code)();
  return read.call({
    page,
    context: { config: { browser: { cdpEndpoint } } },
    _raceAgainstModalStates: async (action) => action(),
    consoleMessageCount: async () => ({ total: 2, errors: 0, warnings: 0 }),
  });
}

test('无响应标签不会拖住同批健康标签摘要，且明确标为不可用', async () => {
  const result = await Promise.all([
    header('ws://local/browser', { title: () => new Promise(() => {}) }),
    header('ws://local/browser', { title: async () => '正常页面' }),
  ]);
  assert.equal(result[0].title, '[metadata unavailable]');
  assert.equal(result[1].title, '正常页面');
  assert.equal(result[1].consoleCounts.total, 2);
});

test('附带信息错误可降级，托管模式仍保留原始错误', async () => {
  const page = { title: async () => { throw Error('closed'); } };
  assert.equal((await header('ws://local/browser', page)).title, '[metadata unavailable]');
  await assert.rejects(header(undefined, page), /closed/);
  assert.deepEqual(await readHeaderMetadata(() => new Promise(() => {}), { unavailable: true }, 5),
    { unavailable: true });
});

test('摘要兼容代码发生版本漂移必须报错', () => {
  assert.throws(() => boundHeaderMetadata('changed'), /ANCHOR_CHANGED/);
  assert.throws(() => boundHeaderMetadata(headerReads.repeat(2)), /ANCHOR_CHANGED/);
});
