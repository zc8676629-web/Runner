/**
 * 在既有 Chromium 连接上被动观察已登记的测试标签，只发布限量脱敏 API 证据。
 * 请求和 SSE 正文从不读取，响应 JSON 仅提取小体积业务状态字段。
 */
import crypto from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';
import { matchesEnvironmentUrl } from './pinned-session-ops.mjs';

const MAX_IN_FLIGHT = 256;
const MAX_JSON_BYTES = 8192;
const MAX_BODY_READS = 4;
const METHODS = new Set(['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS']);
const API_TYPES = new Set(['Fetch', 'XHR', 'EventSource']);
const SSE_EVENTS = new Set([
  'error',
  'failed',
  'done',
  'finish',
  'finished',
  'completed',
  'response.completed',
  'response.failed',
  'stop',
]);
const BUSINESS_STATES = new Set([
  'OK',
  'SUCCESS',
  'ERROR',
  'FAILED',
  'FAILURE',
  'INVALID_ARGUMENT',
  'UNAUTHENTICATED',
  'UNAUTHORIZED',
  'FORBIDDEN',
  'NOT_FOUND',
  'CONFLICT',
  'RATE_LIMITED',
  'TOO_MANY_REQUESTS',
  'TIMEOUT',
  'INTERNAL_ERROR',
  'INTERNAL_SERVER_ERROR',
  'SERVICE_UNAVAILABLE',
  'UPSTREAM_TIMEOUT',
  'BAD_REQUEST',
  'PENDING',
  'RUNNING',
  'COMPLETED',
  'CANCELLED',
  'SUCCESSFUL',
]);
const TRACE_ID = /^(?:[a-f0-9]{16,64}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})$/i;
const TRACE_PARENT = /^[a-f0-9]{2}-[a-f0-9]{32}-[a-f0-9]{16}-[a-f0-9]{2}$/i;
const TRANSPORT_FAILURE = /^net::ERR_[A-Z0-9_]{1,60}$/;
const AUTH_ROUTE =
  /(?:^|[-_.])(?:auth|login|sign[-_]?in|token|otp|verify|captcha|password|credentials?)(?:$|[-_.])/i;

/** 只接受固定路由模板；任何动态路径、query 和 fragment 原值均不发布。 */
export function validateNetworkEvidencePolicy(raw) {
  const allowed = new Set([
    'version',
    'target_ids',
    'routes',
    'summarize_small_json',
    'max_records',
  ]);
  if (
    !raw ||
    typeof raw !== 'object' ||
    Object.keys(raw).some((key) => !allowed.has(key)) ||
    raw.version !== 1 ||
    !Array.isArray(raw.target_ids) ||
    !raw.target_ids.length ||
    raw.target_ids.length > 3 ||
    new Set(raw.target_ids).size !== raw.target_ids.length ||
    raw.target_ids.some((id) => typeof id !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(id)) ||
    !Array.isArray(raw.routes) ||
    !raw.routes.length ||
    raw.routes.length > 64 ||
    new Set(raw.routes).size !== raw.routes.length ||
    typeof (raw.summarize_small_json ?? false) !== 'boolean' ||
    !Number.isInteger(raw.max_records ?? 4000) ||
    (raw.max_records ?? 4000) < 1 ||
    (raw.max_records ?? 4000) > 20000
  )
    throw Error('NETWORK_EVIDENCE_POLICY_INVALID');
  const routes = raw.routes.map((template) => {
    if (typeof template !== 'string' || !template.startsWith('/') || template.length > 160)
      throw Error('NETWORK_EVIDENCE_ROUTE_INVALID');
    const segments = template.slice(1).split('/');
    const tail = segments.at(-1) === '*';
    if (tail) segments.pop();
    if (
      !segments.length ||
      segments[0].startsWith(':') ||
      segments.some((part) => !/^:?[A-Za-z][A-Za-z0-9_.-]{0,38}$/.test(part))
    )
      throw Error('NETWORK_EVIDENCE_ROUTE_INVALID');
    return {
      template,
      segments,
      tail,
      literals: segments.filter((part) => !part.startsWith(':')).length,
    };
  });
  routes.sort((a, b) => Number(a.tail) - Number(b.tail) || b.literals - a.literals);
  return {
    targetIds: [...raw.target_ids],
    routes,
    summarizeSmallJson: raw.summarize_small_json ?? false,
    maxRecords: raw.max_records ?? 4000,
  };
}

function approvedRoute(raw, origin, routes) {
  try {
    const url = new URL(raw);
    if (url.origin !== origin || url.username || url.password) return null;
    const segments = url.pathname.slice(1).split('/');
    return routes.find(
      ({ segments: named, tail }) =>
        (tail ? segments.length >= named.length : segments.length === named.length) &&
        named.every((expected, index) =>
          expected.startsWith(':') ? Boolean(segments[index]) : expected === segments[index],
        ),
    );
  } catch {
    return null;
  }
}

function header(headers, wanted) {
  for (const [name, value] of Object.entries(headers ?? {})) {
    if (name.toLowerCase() === wanted && typeof value === 'string') return value;
  }
  return '';
}

function responseIds(headers) {
  const selected = {};
  for (const [source, target, pattern] of [
    ['x-request-id', 'server_request_id', TRACE_ID],
    ['x-trace-id', 'server_trace_id', TRACE_ID],
    ['traceparent', 'traceparent', TRACE_PARENT],
  ]) {
    const value = header(headers, source);
    if (pattern.test(value)) selected[target] = value;
  }
  return selected;
}

function safeBusinessValue(value) {
  if (Number.isSafeInteger(value) && Math.abs(value) <= 999999999) return value;
  if (typeof value === 'string') {
    if (/^-?\d{1,9}$/.test(value)) return Number(value);
    if (BUSINESS_STATES.has(value.toUpperCase())) return value.toUpperCase();
    return 'UNLISTED';
  }
}

/** 业务摘要只接受固定顶层键、状态枚举或数字，不输出服务端自由文案或数据。 */
export function summarizeBusinessJson(raw) {
  if (typeof raw !== 'string' || Buffer.byteLength(raw) > MAX_JSON_BYTES) return null;
  try {
    const data = JSON.parse(raw);
    if (!data || typeof data !== 'object' || Array.isArray(data)) return null;
    const result = {};
    const code = safeBusinessValue(
      data.code ?? data.errorCode ?? data.error_code ?? data.error?.code,
    );
    const status = safeBusinessValue(data.status);
    if (code !== undefined) result.business_code = code;
    if (status !== undefined) result.business_status = status;
    if (typeof data.success === 'boolean') result.business_success = data.success;
    if (data.error != null) result.business_error_field_present = true;
    return Object.keys(result).length ? result : null;
  } catch {
    return null;
  }
}

function elapsed(start, end) {
  return Number.isFinite(start) && Number.isFinite(end) && end >= start
    ? Math.round((end - start) * 10000) / 10
    : null;
}

// 超时只影响采集层；打开较晚的逻辑会话仍会释放。
async function boundedCommand(pending, disposeLate) {
  let timer;
  let expired = false;
  if (disposeLate) {
    void pending.then(
      (value) => {
        if (expired) disposeLate(value);
      },
      () => {},
    );
  }
  try {
    return await Promise.race([
      pending,
      new Promise((_, reject) => {
        timer = setTimeout(() => {
          expired = true;
          reject(Error('NETWORK_EVIDENCE_CDP_TIMEOUT'));
        }, 1200);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

function requestHeaderFacts(response) {
  const mime = response.mimeType?.toLowerCase()?.split(';', 1)[0];
  return {
    http_status: Number.isInteger(response.status) ? response.status : null,
    response_kind:
      mime === 'text/event-stream'
        ? 'sse'
        : mime === 'application/json' || mime?.endsWith('+json')
          ? 'json'
          : 'other',
    browser_cache: Boolean(response.fromDiskCache || response.fromPrefetchCache),
    service_worker: Boolean(response.fromServiceWorker),
    ...responseIds(response.headers),
  };
}

/** 每个测试 target 自有一个逻辑 CDP 会话，记录跨 Action 的连续网络生命周期。 */
export function createTargetNetworkRecorder({
  session,
  page,
  targetId,
  environment,
  policy,
  emit,
}) {
  const pending = new Map();
  const origin = new URL(environment).origin;
  const hooks = [];
  let sequence = 0;
  let accepting = true;
  let bodyReaders = 0;

  const event = (entry, phase, detail = {}) =>
    emit({
      schema: 1,
      target_id: targetId,
      request_seq: entry.sequence,
      method: entry.method,
      route: entry.route.template,
      resource_type: entry.type,
      phase,
      ...detail,
    });
  const bind = (name, listener) => {
    session.on(name, listener);
    hooks.push([name, listener]);
  };
  const timestampDetails = (entry, timestamp) => {
    const elapsed_ms = elapsed(entry.started, timestamp);
    return {
      elapsed_ms,
      observed_at:
        elapsed_ms !== null && Number.isFinite(entry.wall)
          ? new Date(entry.wall * 1000 + elapsed_ms).toISOString()
          : null,
    };
  };
  const responseFacts = (entry, response, timestamp) => {
    const firstHeader = response.timing?.receiveHeadersStart;
    return {
      ...requestHeaderFacts(response),
      ...timestampDetails(entry, timestamp),
      ttfb_ms:
        Number.isFinite(firstHeader) && firstHeader >= 0 ? Math.round(firstHeader * 10) / 10 : null,
    };
  };

  bind(
    'Network.requestWillBeSent',
    ({ requestId, request, type, timestamp, wallTime, redirectResponse }) => {
      if (!accepting) return;
      const previous = pending.get(requestId);
      if (previous && redirectResponse) {
        event(previous, 'redirected', responseFacts(previous, redirectResponse, timestamp));
        pending.delete(requestId);
      }
      if (
        !matchesEnvironmentUrl(page.url(), environment) ||
        !METHODS.has(request?.method) ||
        !API_TYPES.has(type) ||
        pending.size >= MAX_IN_FLIGHT
      )
        return;
      const route = approvedRoute(request.url, origin, policy.routes);
      if (!route) return;
      const entry = {
        sequence: ++sequence,
        method: request.method,
        type,
        route,
        started: timestamp,
        wall: wallTime,
        decodedBytes: 0,
        chunks: 0,
        firstData: null,
        lastData: null,
        sseEvents: new Set(),
      };
      pending.set(requestId, entry);
      event(entry, 'started', timestampDetails(entry, timestamp));
    },
  );

  bind('Network.responseReceived', ({ requestId, response, timestamp }) => {
    const entry = pending.get(requestId);
    if (!entry) return;
    if (!approvedRoute(response.url, origin, policy.routes)) {
      event(entry, 'response_outside_scope', timestampDetails(entry, timestamp));
      pending.delete(requestId);
      return;
    }
    entry.response = responseFacts(entry, response, timestamp);
    // 仅业务路由的小 JSON 可读，结束时还须核对已解压的数据大小。
    const declared = header(response.headers, 'content-length');
    entry.canReadBody =
      policy.summarizeSmallJson &&
      !entry.route.tail &&
      !entry.route.segments.some((part) => AUTH_ROUTE.test(part)) &&
      entry.response.response_kind === 'json' &&
      (!declared || (/^\d{1,5}$/.test(declared) && Number(declared) <= MAX_JSON_BYTES));
    event(entry, 'headers', entry.response);
  });

  bind('Network.dataReceived', ({ requestId, dataLength, timestamp }) => {
    const entry = pending.get(requestId);
    if (!entry || !Number.isFinite(dataLength) || dataLength <= 0) return;
    entry.decodedBytes += dataLength;
    entry.chunks++;
    entry.lastData = elapsed(entry.started, timestamp);
    if (entry.firstData === null) {
      entry.firstData = entry.lastData;
      if (entry.response?.response_kind === 'sse')
        event(entry, 'sse_first_data', {
          ...timestampDetails(entry, timestamp),
          first_data_ms: entry.firstData,
        });
    }
  });

  bind('Network.eventSourceMessageReceived', ({ requestId, eventName, timestamp }) => {
    const entry = pending.get(requestId);
    if (!entry || !SSE_EVENTS.has(eventName) || entry.sseEvents.has(eventName)) return;
    entry.sseEvents.add(eventName);
    event(entry, 'sse_event', { ...timestampDetails(entry, timestamp), sse_event: eventName });
  });

  bind('Network.loadingFinished', ({ requestId, timestamp, encodedDataLength }) => {
    const entry = pending.get(requestId);
    if (!entry) return;
    pending.delete(requestId);
    const result = {
      ...timestampDetails(entry, timestamp),
      encoded_bytes: Number.isFinite(encodedDataLength) ? encodedDataLength : null,
      received_data_bytes: entry.decodedBytes,
      received_data_chunks: entry.chunks,
      first_data_ms: entry.firstData,
      last_data_ms: entry.lastData,
    };
    event(entry, 'finished', result);
    if (
      !entry.canReadBody ||
      !entry.decodedBytes ||
      entry.decodedBytes > MAX_JSON_BYTES ||
      bodyReaders >= MAX_BODY_READS
    )
      return;
    bodyReaders++;
    void boundedCommand(session.send('Network.getResponseBody', { requestId }))
      .then((data) => {
        const summary = !data.base64Encoded && summarizeBusinessJson(data.body);
        if (summary && accepting) event(entry, 'business', summary);
      })
      .catch(() => {})
      .finally(() => {
        bodyReaders--;
      });
  });

  bind('Network.loadingFailed', ({ requestId, timestamp, errorText, canceled }) => {
    const entry = pending.get(requestId);
    if (!entry) return;
    pending.delete(requestId);
    event(entry, 'failed', {
      ...timestampDetails(entry, timestamp),
      canceled: canceled === true,
      transport_error: TRANSPORT_FAILURE.test(errorText)
        ? errorText
        : 'UNRECOGNIZED_NETWORK_FAILURE',
      received_data_bytes: entry.decodedBytes,
      first_data_ms: entry.firstData,
    });
  });

  return {
    pendingCount() {
      return pending.size;
    },
    async enable() {
      await session.send('Network.enable', {
        maxPostDataSize: 0,
        maxResourceBufferSize: MAX_JSON_BYTES,
        maxTotalBufferSize: policy.summarizeSmallJson ? 1_048_576 : MAX_JSON_BYTES,
      });
    },
    stop(reason) {
      if (!accepting) return;
      accepting = false;
      for (const entry of pending.values()) event(entry, 'capture_ended', { reason });
      pending.clear();
      for (const [name, listener] of hooks) session.off(name, listener);
    },
  };
}

/** 启停仅控制已有标签上的观察会话，不连接 Chrome、切换焦点或改变资源请求。 */
export function createNetworkEvidence({ browser, environment, outputRoot, rawPolicy }) {
  const policy = validateNetworkEvidencePolicy(rawPolicy);
  let active = new Map();
  let sink = null;
  let lastReceipt = null;
  let transition = false;

  const status = () => ({
    state: transition
      ? 'changing'
      : active.size
        ? 'recording'
        : sink
          ? 'no_active_targets'
          : 'stopped',
    target_ids: policy.targetIds,
    active_target_ids: [...active.keys()],
    pending_requests: [...active.values()].reduce(
      (total, target) => total + (target.recorder?.pendingCount() ?? 0),
      0,
    ),
    ...(sink?.status() ?? lastReceipt ?? {}),
  });

  async function closeTarget(targetId, reason) {
    const target = active.get(targetId);
    if (!target) return;
    active.delete(targetId);
    target.page.off('close', target.closed);
    target.page.off('framenavigated', target.navigated);
    target.recorder.stop(reason);
    await boundedCommand(target.session.detach()).catch(() => {});
  }

  return {
    status,
    async start() {
      if (transition) throw Error('NETWORK_EVIDENCE_TRANSITION_ACTIVE');
      if (sink) return status();
      transition = true;
      try {
        const targets = new Map();
        const pages = browser.contexts().flatMap((context) => context.pages());
        for (const page of pages) {
          if (targets.size === policy.targetIds.length) break;
          if (page.isClosed() || !matchesEnvironmentUrl(page.url(), environment)) continue;
          let session;
          try {
            session = await boundedCommand(page.context().newCDPSession(page), (late) => {
              void late.detach().catch(() => {});
            });
            const { targetInfo } = await boundedCommand(session.send('Target.getTargetInfo'));
            const targetId = targetInfo?.targetId;
            if (
              policy.targetIds.includes(targetId) &&
              matchesEnvironmentUrl(targetInfo.url, environment)
            )
              targets.set(targetId, { page, session });
            else await boundedCommand(session.detach());
          } catch {
            if (session) await boundedCommand(session.detach()).catch(() => {});
          }
        }
        // No domain is enabled until all declared IDs are mapped to the original pages.
        if (targets.size !== policy.targetIds.length) {
          await Promise.all(
            [...targets.values()].map(({ session }) =>
              boundedCommand(session.detach()).catch(() => {}),
            ),
          );
          throw Error('NETWORK_EVIDENCE_TARGET_NOT_IN_ENVIRONMENT');
        }
        active = targets;
        sink = await createSink(outputRoot, policy.maxRecords);
        for (const [targetId, target] of active) {
          const { page, session } = target;
          target.recorder = createTargetNetworkRecorder({
            session,
            page,
            targetId,
            environment,
            policy,
            emit: sink.emit,
          });
          target.closed = () => {
            void closeTarget(targetId, 'target_closed');
          };
          target.navigated = (frame) => {
            if (frame === page.mainFrame() && !matchesEnvironmentUrl(page.url(), environment))
              void closeTarget(targetId, 'target_left_environment');
          };
          page.on('close', target.closed);
          page.on('framenavigated', target.navigated);
          if (page.isClosed() || !matchesEnvironmentUrl(page.url(), environment))
            throw Error('NETWORK_EVIDENCE_TARGET_NOT_IN_ENVIRONMENT');
          await boundedCommand(target.recorder.enable());
        }
      } catch (error) {
        for (const [targetId, target] of active) {
          if (target.recorder) await closeTarget(targetId, 'failed_to_start');
          else await boundedCommand(target.session.detach()).catch(() => {});
        }
        active.clear();
        if (sink) {
          await sink.close();
          lastReceipt = sink.status();
          sink = null;
        }
        // CDP diagnostic strings may include full URLs. Publish only local fixed reasons.
        throw Error(
          error.message === 'NETWORK_EVIDENCE_TARGET_NOT_IN_ENVIRONMENT'
            ? error.message
            : 'NETWORK_EVIDENCE_START_FAILED',
        );
      } finally {
        transition = false;
      }
      return status();
    },
    async stop(reason = 'operator_stopped') {
      if (transition) throw Error('NETWORK_EVIDENCE_TRANSITION_ACTIVE');
      transition = true;
      try {
        await Promise.all([...active.keys()].map((targetId) => closeTarget(targetId, reason)));
        if (sink) {
          await sink.close();
          lastReceipt = sink.status();
          sink = null;
        }
      } finally {
        transition = false;
      }
      return status();
    },
  };
}

async function createSink(outputRoot, limit) {
  const root = path.join(outputRoot, 'network-evidence');
  await fs.mkdir(root, { recursive: true, mode: 0o700 });
  if (!(await fs.lstat(root)).isDirectory()) throw Error('NETWORK_EVIDENCE_OUTPUT_NOT_DIRECTORY');
  const output = path.join(
    root,
    new Date().toISOString().replaceAll(':', '-') + '-' + crypto.randomUUID() + '.jsonl',
  );
  const handle = await fs.open(output, 'wx', 0o600);
  const stream = handle.createWriteStream({ highWaterMark: 65536 });
  let written = 0;
  let dropped = 0;
  let blocked = false;
  let failed = false;
  stream.on('error', () => {
    failed = true;
  });
  stream.on('drain', () => {
    blocked = false;
  });
  return {
    emit(event) {
      if (failed || blocked || written >= limit) {
        dropped++;
        return;
      }
      written++;
      blocked = !stream.write(JSON.stringify(event) + '\n');
    },
    status() {
      return { output, records: written, dropped, write_failed: failed, max_records: limit };
    },
    async close() {
      if (stream.closed) return;
      await new Promise((resolve) => {
        stream.once('close', resolve);
        stream.end();
      });
    },
  };
}
