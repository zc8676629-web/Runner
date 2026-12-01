/** 通用下载观察适用于多个产品，保留原生锚点与文件名，失败不弹前台页。 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';
const source = fs
  .readFileSync(new URL('../runner_core/native_download_capture.js', import.meta.url), 'utf8')
  .trim()
  .replace(/;$/, '');
function scene(files, fail = false) {
  const opened = [],
    listeners = new Map(),
    requests = [];
  let sequence = 0;
  class BrowserURL extends URL {}
  BrowserURL.createObjectURL = () => `blob:https://example.test/${++sequence}`;
  const originalURL = BrowserURL.createObjectURL;
  const originalFetch = async (...args) => {
    requests.push(args);
    if (fail) throw Error('network failed');
    return {
      status: 200,
      blob: async () => new Blob(['fixture'], { type: 'application/octet-stream' }),
    };
  };
  const originalOpen = (...args) => {
    opened.push(args);
    return { native_popup: true };
  };
  const window = { fetch: originalFetch, open: originalOpen };
  const document = {
    addEventListener: (type, fn) => listeners.set(type, fn),
    removeEventListener: (type) => listeners.delete(type),
  };
  const capture = vm.runInNewContext(source, {
    window,
    document,
    URL: BrowserURL,
    queueMicrotask,
    location: new URL('https://example.test/product'),
  });
  const args = {
    op: 'install',
    intent_id: 'a'.repeat(64),
    page_url: 'https://example.test/product',
    files,
  };
  const click = async (file, name = file.suggested_filename) => {
    const opts = { headers: { 'x-fixture': 'unchanged' } };
    const response = await window.fetch(file.source_url, opts);
    const blob = await response.blob();
    const href = BrowserURL.createObjectURL(blob);
    let prevented = false;
    listeners.get('click')({
      target: { closest: () => ({ href, download: name, target: '' }) },
      preventDefault: () => {
        prevented = true;
      },
    });
    await Promise.resolve();
    return { prevented, opts };
  };
  return {
    capture,
    args,
    window,
    opened,
    listeners,
    requests,
    click,
    originalFetch,
    originalOpen,
    originalURL,
    BrowserURL,
  };
}

test('错误来源的下载、外链和弹页保留原生行为，诊断不改变固定文件状态', async () => {
  const file = {
    source_url: 'https://media.example.test/v2.png',
    suggested_filename: 'Onepage-v2.png',
    expected_bytes: 7,
  };
  const f = scene([file]);
  f.capture(f.args);
  const userDownload = await f.click({
    source_url: 'https://media.example.test/v3.png',
    suggested_filename: 'Onepage-v3.png',
  });
  assert.equal(userDownload.prevented, false);
  for (const anchor of [
    { href: 'https://outside.example.test/help', download: '', target: '_blank' },
    { href: file.source_url, download: 'direct.png', target: '' },
  ]) {
    f.listeners.get('click')({
      target: { closest: () => anchor },
      preventDefault: () => assert.fail('unmatched anchor must pass'),
    });
  }
  assert.deepEqual(f.window.open('https://outside.example.test/page', '_blank', 'noopener'), {
    native_popup: true,
  });
  assert.deepEqual(f.window.open(file.source_url), { native_popup: true });
  assert.deepEqual(f.opened, [
    ['https://outside.example.test/page', '_blank', 'noopener'],
    [file.source_url],
  ]);
  const state = f.capture({ op: 'read', intent_id: f.args.intent_id });
  assert.equal(state.error, null);
  assert.equal(state.files[0].state, 'armed');
  assert.deepEqual(
    { ...state.unmatched_activity },
    {
      download_anchors: 2,
      new_tab_anchors: 1,
      window_opens: 2,
    },
  );
  assert.equal((await f.click(file)).prevented, false);
  assert.equal(f.capture({ op: 'read', intent_id: f.args.intent_id }).listener_active, false);
});

test('已匹配但失败的地址可阻止空白目标兜底，其他相邻空白链接照常通过', async () => {
  const file = {
    source_url: 'https://media.example.test/file',
    suggested_filename: 'video.mp4',
    expected_bytes: 7,
  };
  const f = scene([file], true);
  f.capture(f.args);
  await assert.rejects(f.window.fetch(file.source_url));
  const clicks = [];
  for (const href of ['https://outside.example.test/help', file.source_url]) {
    f.listeners.get('click')({
      target: { closest: () => ({ href, download: '', target: '_blank' }) },
      preventDefault: () => clicks.push(href),
    });
  }
  await Promise.resolve();
  assert.deepEqual(clicks, [file.source_url]);
  const state = f.capture({ op: 'read', intent_id: f.args.intent_id });
  assert.equal(state.error, 'DOWNLOAD_FALLBACK_BLOCKED');
  assert.equal(state.listener_active, false);
});

test('仅明确已派发且从未命中来源的意图可收尾释放，原文件证据保持原状', async () => {
  const file = {
    source_url: 'https://media.example.test/file',
    suggested_filename: 'video.mp4',
    expected_bytes: 7,
  };
  const f = scene([file]);
  f.capture(f.args);
  const args = { op: 'release_unmatched', intent_id: f.args.intent_id };
  assert.equal(f.capture({ ...args, dispatched: null }).released, false);
  assert.equal(f.capture({ ...args, dispatched: true, intent_id: 'other' }).missing, true);
  const released = f.capture({ ...args, dispatched: true });
  assert.equal(released.released, true);
  assert.equal(released.files[0].state, 'armed');
  assert.equal(f.listeners.size, 0);
  assert.equal(f.window.open, f.originalOpen);

  const matched = scene([file]);
  matched.capture(matched.args);
  await matched.window.fetch(file.source_url);
  const retained = matched.capture({ ...args, dispatched: true });
  assert.equal(retained.released, false);
  assert.equal(retained.listener_active, true);
  assert.equal(retained.files[0].state, 'fetching');
});

for (const [product, name] of [
  ['CSV', 'report.csv'],
  ['MP4', '261106__成片_v1.mp4'],
  ['ZIP', '素材.zip'],
]) {
  test(`${product}正常下载保留站点文件名、原始请求和原生锚点，完成后释放本次观察`, async () => {
    const file = {
      source_url: 'https://media.example.test/file',
      suggested_filename: name,
      expected_bytes: 7,
    };
    const f = scene([file]);
    assert.equal(f.capture(f.args).armed, true);
    const out = await f.click(file);
    assert.equal(out.prevented, false);
    assert.equal(f.requests.length, 1);
    assert.equal(f.requests[0][1], out.opts);
    const result = f.capture({ op: 'read', intent_id: f.args.intent_id });
    assert.equal(result.files[0].download_name, name);
    assert.equal(result.files[0].blob_bytes, 7);
    assert.equal(result.files[0].state, 'anchor_clicked');
    assert.equal(result.listener_active, false);
    assert.equal(f.window.fetch, f.originalFetch);
    assert.equal(f.window.open, f.originalOpen);
    assert.equal(f.BrowserURL.createObjectURL, f.originalURL);
    assert.equal(f.opened.length, 0);
    assert.equal(f.listeners.size, 0);
  });
}
test('下载失败的window.open被明确阻止，不改成成功，也不启动新请求', async () => {
  const file = {
    source_url: 'https://media.example.test/file',
    suggested_filename: 'video.mp4',
    expected_bytes: 7,
  };
  const f = scene([file], true);
  f.capture(f.args);
  await assert.rejects(f.window.fetch(file.source_url));
  assert.equal(f.capture({ op: 'read', intent_id: f.args.intent_id }).listener_active, true);
  f.window.open(file.source_url, '_blank', 'noopener');
  const state = f.capture({ op: 'read', intent_id: f.args.intent_id });
  assert.equal(state.error, 'DOWNLOAD_FALLBACK_BLOCKED');
  assert.equal(state.files[0].state, 'fallback_blocked');
  assert.equal(state.listener_active, false);
  assert.equal(f.opened.length, 0);
  assert.equal(f.requests.length, 1);
});
test('批量下载一项完成时保护继续生效，错文件名不放行；未知请求不被自动取消', async () => {
  const files = [
    { source_url: 'https://media.example.test/a', suggested_filename: 'a.csv', expected_bytes: 7 },
    { source_url: 'https://media.example.test/b', suggested_filename: 'b.csv', expected_bytes: 7 },
  ];
  const f = scene(files);
  f.capture(f.args);
  await f.click(files[0]);
  assert.equal(f.capture({ op: 'read', intent_id: f.args.intent_id }).listener_active, true);
  assert.equal(
    f.capture({ op: 'cancel', intent_id: f.args.intent_id, dispatched: null }).cancelled,
    false,
  );
  const invalid = await f.click(files[1], 'different.csv');
  assert.equal(invalid.prevented, true);
  const state = f.capture({ op: 'read', intent_id: f.args.intent_id });
  assert.equal(state.error, 'DOWNLOAD_FILENAME_MISMATCH');
  assert.equal(state.listener_active, false);
});

test('站点文件名可作为实际输出，下载观察不自行补名或改名', async () => {
  const file = { source_url: 'https://media.example.test/file', expected_bytes: 7 };
  const f = scene([file]);
  f.capture(f.args);
  const result = await f.click(file, '站点自己的名字.mp4');
  assert.equal(result.prevented, false);
  const state = f.capture({ op: 'read', intent_id: f.args.intent_id });
  assert.equal(state.files[0].download_name, '站点自己的名字.mp4');
  assert.equal(state.listener_active, false);
});

test('批量接口XHR回执先绑定ZIP元数据，再由站点原生下载；错误选择不发出请求', async () => {
  const listeners = new Map(),
    sent = [];
  let sequence = 0;
  class BrowserURL extends URL {}
  BrowserURL.createObjectURL = () => `blob:https://example.test/${++sequence}`;
  const response = {
    success: true,
    data: {
      download_url: 'https://cdn.example.test/batch.zip',
      file_name: '站点打包.zip',
      file_size: 7,
    },
  };
  class Xhr {
    constructor() {
      this.listeners = new Map();
      this.readyState = 0;
    }
    open(method, url) {
      this.method = method;
      this.url = url;
    }
    addEventListener(type, fn) {
      this.listeners.set(type, fn);
    }
    removeEventListener(type) {
      this.listeners.delete(type);
    }
    send(body) {
      if (this.failSend) throw Error('native send refused');
      sent.push(body);
      this.status = 201;
      this.responseText = JSON.stringify(response);
      this.readyState = 4;
      this.listeners.get('readystatechange')?.();
      this.onloadend?.();
    }
  }
  const originalOpen = Xhr.prototype.open,
    originalSend = Xhr.prototype.send;
  const window = {
    open: () => {
      throw Error('must not open popup');
    },
    fetch: async () => ({ status: 200, blob: async () => new Blob(['fixture']) }),
  };
  const document = {
    addEventListener: (type, fn) => listeners.set(type, fn),
    removeEventListener: (type) => listeners.delete(type),
  };
  const capture = vm.runInNewContext(source, {
    window,
    document,
    URL: BrowserURL,
    XMLHttpRequest: Xhr,
    queueMicrotask,
    setTimeout,
    location: new URL('https://example.test/product'),
  });
  const args = {
    op: 'install',
    intent_id: 'b'.repeat(64),
    page_url: 'https://example.test/product',
    files: [],
    response_binding: {
      url: 'https://example.test/api/batch',
      method: 'POST',
      body: { export_ids: [22, 23] },
      statuses: [200, 201],
      success: { path: 'success', equals: true },
      fields: { url: 'data.download_url', name: 'data.file_name', bytes: 'data.file_size' },
    },
  };
  assert.equal(capture(args).armed, true);
  const xhr = new Xhr();
  xhr.open('POST', '/api/batch');
  let done;
  xhr.onloadend = () => {
    assert.equal(capture({ op: 'read', intent_id: args.intent_id }).files[0].expected_bytes, 7);
    done = (async () => {
      const r = await window.fetch(response.data.download_url);
      const blob = await r.blob();
      const href = BrowserURL.createObjectURL(blob);
      listeners.get('click')({
        target: { closest: () => ({ href, download: response.data.file_name, target: '' }) },
        preventDefault: () => {
          throw Error('valid anchor must pass');
        },
      });
    })();
  };
  xhr.send(JSON.stringify({ export_ids: [22, 23] }));
  await done;
  await Promise.resolve();
  const final = capture({ op: 'read', intent_id: args.intent_id });
  assert.equal(final.source_response.state, 'received');
  assert.equal(final.files[0].state, 'anchor_clicked');
  assert.equal(final.listener_active, false);
  assert.equal(sent.length, 1);
  assert.equal(Xhr.prototype.open, originalOpen);
  assert.equal(Xhr.prototype.send, originalSend);
  const bad = { ...args, intent_id: 'c'.repeat(64) };
  capture(bad);
  const wrong = new Xhr();
  wrong.open('POST', '/api/batch');
  assert.throws(() => wrong.send(JSON.stringify({ export_ids: [99] })), /REQUEST_MISMATCH/);
  assert.equal(sent.length, 1);
  assert.equal(capture({ op: 'read', intent_id: bad.intent_id }).listener_active, false);
  response.success = false;
  const invalid = { ...args, intent_id: 'd'.repeat(64) };
  capture(invalid);
  const rejected = new Xhr();
  rejected.open('POST', '/api/batch');
  rejected.send(JSON.stringify({ export_ids: [22, 23] }));
  const rejectedState = capture({ op: 'read', intent_id: invalid.intent_id });
  assert.equal(rejectedState.error, 'DOWNLOAD_SOURCE_RESPONSE_REJECTED');
  assert.equal(rejectedState.source_response.state, 'rejected');
  assert.equal(rejectedState.listener_active, false);
  assert.equal(listeners.size, 0);
  assert.equal(Xhr.prototype.open, originalOpen);
  assert.equal(Xhr.prototype.send, originalSend);
  const unavailable = { ...args, intent_id: 'e'.repeat(64) };
  capture(unavailable);
  const failed = new Xhr();
  failed.failSend = true;
  failed.open('POST', '/api/batch');
  assert.throws(() => failed.send(JSON.stringify({ export_ids: [22, 23] })), /native send refused/);
  const failedState = capture({ op: 'read', intent_id: unavailable.intent_id });
  assert.equal(failedState.source_response.state, 'unknown');
  assert.equal(failedState.listener_active, false);
  assert.equal(failed.listeners.size, 0);
  assert.equal(listeners.size, 0);
  assert.equal(Xhr.prototype.send, originalSend);
});
