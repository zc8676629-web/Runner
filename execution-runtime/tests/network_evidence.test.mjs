/** 用模拟 CDP 验证常驻录制、受控输出和标签归属，不连接 Chrome。 */
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {
  createNetworkEvidence,
  createTargetNetworkRecorder,
  summarizeBusinessJson,
  validateNetworkEvidencePolicy,
} from '../network-evidence.mjs';

const environment = 'https://test.example/app/';
const policy = {
  version: 1,
  target_ids: ['mine'],
  routes: ['/api/*', '/api/generate/:scheme_id', '/api/state/:scheme_id'],
  summarize_small_json: true,
};

class Session extends EventEmitter {
  constructor(targetId, page) {
    super();
    this.targetId = targetId;
    this.page = page;
    this.calls = [];
    this.detached = false;
  }

  async send(method, options) {
    this.calls.push([method, options]);
    if (method === 'Target.getTargetInfo')
      return { targetInfo: { targetId: this.targetId, url: this.page.url() } };
    if (method === 'Network.getResponseBody')
      return { body: '{"code":"RATE_LIMITED","message":"raw-private-content","token":"secret"}' };
    return {};
  }

  async detach() {
    this.detached = true;
  }
}

class Page extends EventEmitter {
  constructor(targetId, url = environment) {
    super();
    this.currentUrl = url;
    this.session = new Session(targetId, this);
  }

  url() {
    return this.currentUrl;
  }
  isClosed() {
    return false;
  }
  mainFrame() {
    return this;
  }
  context() {
    return { newCDPSession: async () => this.session };
  }
  navigate(url) {
    this.currentUrl = url;
    this.emit('framenavigated', this);
  }
}

function request(
  session,
  id,
  {
    url = 'https://test.example/api/generate/987654321?token=rawquery#private',
    mime = 'text/event-stream',
    length,
    type = 'Fetch',
    headers = {},
  } = {},
) {
  session.emit('Network.requestWillBeSent', {
    requestId: id,
    type,
    timestamp: 10,
    wallTime: 1780000000,
    request: { url, method: 'POST', postData: 'private-body', headers: { Cookie: 'private' } },
  });
  session.emit('Network.responseReceived', {
    requestId: id,
    timestamp: 10.1,
    response: {
      url,
      status: 200,
      mimeType: mime,
      timing: { receiveHeadersStart: 90 },
      headers: { ...headers, 'content-length': String(length ?? ''), 'set-cookie': 'private' },
    },
  });
  session.emit('Network.dataReceived', {
    requestId: id,
    timestamp: 10.2,
    dataLength: length ?? 64,
  });
}

test('fixed route templates and small business JSON discard private or unknown values', () => {
  assert.throws(() => validateNetworkEvidencePolicy({ ...policy, routes: [':tenant/api'] }));
  assert.throws(() => validateNetworkEvidencePolicy({ ...policy, routes: ['/api/*/gen'] }));
  assert.throws(() => validateNetworkEvidencePolicy({ ...policy, routes: ['/api?key=value'] }));
  assert.throws(() => validateNetworkEvidencePolicy({ ...policy, target_ids: ['mine', 'mine'] }));
  assert.deepEqual(
    summarizeBusinessJson('{"status":"error","code":"RAW_SECRET","error":{"data":"pii"}}'),
    {
      business_code: 'UNLISTED',
      business_status: 'ERROR',
      business_error_field_present: true,
    },
  );
  assert.deepEqual(
    summarizeBusinessJson('{"success":false,"errorCode":"30001","data":"private"}'),
    {
      business_code: 30001,
      business_success: false,
    },
  );
  assert.equal(summarizeBusinessJson('{"message":"arbitrary private fields"}'), null);
});

test('records same-origin response, SSE timing, and safe business fields from only short JSON', async () => {
  const page = new Page('mine');
  const session = page.session;
  const rows = [];
  const recorder = createTargetNetworkRecorder({
    session,
    page,
    environment,
    targetId: 'mine',
    policy: validateNetworkEvidencePolicy(policy),
    emit: (value) => rows.push(value),
  });
  await recorder.enable();
  request(session, 'stream', {
    type: 'EventSource',
    headers: { 'X-Request-ID': '5e12a610629eac3be8624cdec068ead8', 'X-Trace-Id': 'secret-raw' },
  });
  session.emit('Network.eventSourceMessageReceived', {
    requestId: 'stream',
    eventName: 'done',
    data: 'private-data',
    timestamp: 10.3,
  });
  session.emit('Network.eventSourceMessageReceived', {
    requestId: 'stream',
    eventName: 'raw-event-secret',
    timestamp: 10.4,
  });
  session.emit('Network.loadingFinished', {
    requestId: 'stream',
    timestamp: 10.5,
    encodedDataLength: 500,
  });
  request(session, 'short', {
    url: 'https://test.example/api/state/28469583765',
    mime: 'application/json',
    length: 64,
  });
  request(session, 'large', { mime: 'application/json', length: 9000 });
  request(session, 'catch-all', {
    url: 'https://test.example/api/login-token/raw-password',
    mime: 'application/json',
    length: 64,
  });
  request(session, 'third-party', { url: 'https://external.example/api/state/333', length: 20 });
  request(session, 'image', { type: 'Image' });
  for (const requestId of ['short', 'large', 'catch-all', 'third-party', 'image'])
    session.emit('Network.loadingFinished', { requestId, timestamp: 10.5 });
  request(session, 'reset');
  session.emit('Network.loadingFailed', {
    requestId: 'reset',
    timestamp: 10.45,
    errorText: 'net::ERR_CONNECTION_RESET',
  });
  await new Promise((resolve) => setImmediate(resolve));

  assert.deepEqual(
    rows.slice(0, 5).map((row) => row.phase),
    ['started', 'headers', 'sse_first_data', 'sse_event', 'finished'],
  );
  assert.equal(rows[1].route, '/api/generate/:scheme_id');
  assert.equal(rows[1].http_status, 200);
  assert.equal(rows[1].ttfb_ms, 90);
  assert.equal(rows[1].server_request_id, '5e12a610629eac3be8624cdec068ead8');
  assert.equal(rows[2].first_data_ms, 200);
  assert.equal(rows[4].elapsed_ms, 500);
  assert.equal(rows[4].received_data_chunks, 1);
  assert.equal(rows.find((row) => row.phase === 'business').business_code, 'RATE_LIMITED');
  assert.equal(
    rows.find((row) => row.phase === 'failed').transport_error,
    'net::ERR_CONNECTION_RESET',
  );
  assert.deepEqual(
    session.calls.filter(([method]) => method === 'Network.getResponseBody'),
    [['Network.getResponseBody', { requestId: 'short' }]],
  );
  assert.equal(rows.filter((row) => row.phase === 'started').length, 5);
  assert.doesNotMatch(JSON.stringify(rows), /private|secret|rawquery|987654321|28469583765|https:/);
  recorder.stop('operator_stopped');
  assert.equal(session.eventNames().length, 0);
});

test('configured target survives chapter navigation, ignores foreign page, releases on exit and stop', async (t) => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'runner-network-offline-'));
  t.after(() => fs.rm(directory, { recursive: true, force: true }));
  const own = new Page('mine');
  const other = new Page('another');
  const recorder = createNetworkEvidence({
    browser: { contexts: () => [{ pages: () => [other, own] }] },
    environment,
    outputRoot: directory,
    rawPolicy: policy,
  });
  assert.equal(recorder.status().state, 'stopped');
  const started = await recorder.start();
  assert.deepEqual(started.active_target_ids, ['mine']);
  assert.equal(other.session.detached, true);
  assert.deepEqual(
    other.session.calls.map(([command]) => command),
    ['Target.getTargetInfo'],
  );
  request(own.session, 'first');
  own.navigate(environment + 'chapter/2');
  request(own.session, 'second');
  assert.equal(recorder.status().state, 'recording');
  own.navigate('https://outside.example/');
  assert.equal(own.session.detached, true);
  assert.equal(recorder.status().state, 'no_active_targets');
  request(own.session, 'after-exit');
  const stopped = await recorder.stop();
  assert.equal(stopped.state, 'stopped');
  assert.equal(stopped.records, 8);
  const evidence = (await fs.readFile(stopped.output, 'utf8')).trim().split('\n').map(JSON.parse);
  assert.equal(evidence.length, 8);
  assert.equal(evidence.at(-1).reason, 'target_left_environment');
  assert.equal((await fs.stat(stopped.output)).mode & 0o777, 0o600);
});

test('missing target fails without enabling Network on any page', async () => {
  const page = new Page('mine');
  const recorder = createNetworkEvidence({
    browser: { contexts: () => [{ pages: () => [page] }] },
    environment,
    outputRoot: '/unused',
    rawPolicy: { ...policy, target_ids: ['mine', 'missing'] },
  });
  await assert.rejects(recorder.start(), /NETWORK_EVIDENCE_TARGET_NOT_IN_ENVIRONMENT/);
  assert.equal(page.session.detached, true);
  assert.deepEqual(
    page.session.calls.map(([command]) => command),
    ['Target.getTargetInfo'],
  );
  assert.equal(recorder.status().state, 'stopped');
});
