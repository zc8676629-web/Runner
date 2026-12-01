/**
 * 浏览器控制服务：持有一个既有 Chrome 的 CDP 连接，供 Python 执行器复用。
 * 输入：本机鉴权 HTTP 请求；输出：观察结果、原生动作回执或异步截图接收状态。
 * 关联：chrome-download-policy 恢复正常下载；pinned-session-ops 固定执行标签；
 * evidence_capture + screenshot_queue 负责不阻塞操作的真实截图。
 * 测试动作在后台执行，工作台可由用户显式切换已存在的标签。
 */
import http from 'node:http';
import fs from 'node:fs/promises';
import crypto from 'node:crypto';
import { pathToFileURL } from 'node:url';
import { createNativeUploader } from './file-upload.mjs';
import { ScreenshotQueue } from './screenshot_queue.mjs';
import { createEvidenceCapture } from './evidence_capture.mjs';
import {
  createPinnedOps,
  validateEnvironmentUrl,
  matchesEnvironmentUrl,
} from './pinned-session-ops.mjs';
import { createSecondaryOps } from './secondary-session-ops.mjs';
import { connectDailyChrome, restoreNativeDownloads } from './chrome-download-policy.mjs';
import { executeNativeAction } from './native-action.mjs';
import { createTaskTabPool } from './task-tab-pool.mjs';
import { createManagedOriginWorker, managedOriginAuthorizer } from './managed-origin-worker.mjs';
import { createNamedPreviewController, validateNamedPreviewPolicy } from './named-preview.mjs';
import { createNetworkEvidence, validateNetworkEvidencePolicy } from './network-evidence.mjs';
import { launchRunnerWebKit } from './webkit-browser.mjs';

/** HTTP只传递显式派发三态；交接回执缺失不伪装成未执行。 */
export function workerErrorPayload(error, operation) {
  return {
    error: error.name,
    reason: String(error.message).slice(0, 120),
    ...(['native_act', 'page_handoff'].includes(operation)
      ? { dispatched: error.dispatched === true ? true : error.dispatched === false ? false : null }
      : {}),
  };
}

/** 同一 HTTP 路由的可测试派发器；scope 与旧版动作互斥在连接边界执行。 */
export function createWorkerRequestDispatcher({
  ops,
  getTaskPool,
  isScreenshotBusy,
  getOriginTabs = () => null,
}) {
  let legacyBusy = 0;
  return async ({ op, args, task_scope, origin_scope }) => {
    if (origin_scope) {
      const origins = await getOriginTabs();
      if (task_scope || !origins) throw Error('MANAGED_TAB_SCOPE_UNAVAILABLE');
      return origins.dispatch(origin_scope, op, args || {});
    }
    if (task_scope) {
      if (!getTaskPool()) throw Error('task_pool_unavailable');
      return getTaskPool().dispatch(task_scope, op, args || {});
    }
    const taskOperations = [
      'pin',
      'eval',
      'native_act',
      'named_preview',
      'screenshot_async',
      'page_handoff',
      'native_upload',
      'close_owned_children',
      'open_tab',
      'recover_target',
      'upload',
    ];
    if (['configure_pool', 'acquire_task'].includes(op) && (legacyBusy || isScreenshotBusy()))
      throw Error('legacy_execution_busy');
    if (getTaskPool()?.isConfigured() && taskOperations.includes(op))
      throw Object.assign(Error('task_scope_required'), { dispatched: false });
    if (!ops[op]) throw Object.assign(Error('unknown_operation'), { httpCode: 400 });
    const legacyOperation = taskOperations.includes(op);
    if (legacyOperation) legacyBusy += 1;
    try {
      return await ops[op](args || {});
    } finally {
      if (legacyOperation) legacyBusy -= 1;
    }
  };
}

/** CDP 命令可能因 renderer 挂起而永不返回；本地时限与协议内 timeout 分别保护宿主和页面。 */
function diagnosticBudget() {
  return { until: Date.now() + 1500 };
}

async function boundedCdp(promise, budget, phase, maximum = 650) {
  const remaining = Math.min(maximum, budget.until - Date.now());
  if (remaining <= 0) {
    const error = Error('CDP_COMMAND_TIMEOUT');
    error.code = 'CDP_COMMAND_TIMEOUT';
    error.phase = phase;
    throw error;
  }
  let timer;
  try {
    return await Promise.race([
      promise,
      new Promise((_, reject) => {
        timer = setTimeout(() => {
          const error = Error('CDP_COMMAND_TIMEOUT');
          error.code = 'CDP_COMMAND_TIMEOUT';
          error.phase = phase;
          reject(error);
        }, remaining);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

/** detach 也有时限；会话晚到时仍释放，避免诊断失败留下额外逻辑会话。 */
async function detachDiagnosticSession(session) {
  if (!session) return;
  await boundedCdp(
    Promise.resolve().then(() => session.detach()),
    { until: Date.now() + 100 },
    'detach',
    100,
  ).catch(() => {});
}

async function diagnosticSession(create, budget) {
  let expired = false;
  const pending = Promise.resolve().then(create);
  pending.then(
    (session) => {
      if (expired) void detachDiagnosticSession(session);
    },
    () => {},
  );
  try {
    return await boundedCdp(pending, budget, 'page_session');
  } catch (error) {
    expired = true;
    throw error;
  }
}

function rawTarget(target) {
  return {
    target_id: target.targetId,
    type: target.type,
    url: target.url,
    title: target.title,
    attached: target.attached,
    browser_context_id: target.browserContextId || null,
  };
}

function playwrightMetadata(page) {
  return { cached_url: page.url(), closed: page.isClosed() };
}

/** 同一浏览器 socket 上只读枚举原始目标；不等待 Page.title，不激活目标。 */
export async function readBrowserTargets(browser, budget = diagnosticBudget()) {
  let session;
  try {
    session = await diagnosticSession(() => browser.newBrowserCDPSession(), budget);
    const result = await boundedCdp(session.send('Target.getTargets'), budget, 'target_inventory');
    return {
      source: 'existing_socket_Target.getTargets',
      read_only: true,
      targets: (result.targetInfos || []).map(rawTarget),
    };
  } finally {
    await detachDiagnosticSession(session);
  }
}

/** 工作台点击后才调用。直接切换已核对的原标签，不打开网址或改变执行绑定。 */
export async function switchWorkbenchTab(browser, targetId, environment) {
  if (typeof targetId !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(targetId))
    throw Error('workbench_tab_unavailable');
  const budget = diagnosticBudget();
  const session = await diagnosticSession(() => browser.newBrowserCDPSession(), budget);
  try {
    const { targetInfos } = await boundedCdp(
      session.send('Target.getTargets'),
      budget,
      'workbench_tabs',
    );
    const target = targetInfos.find((item) => item.targetId === targetId);
    if (target?.type !== 'page' || !matchesEnvironmentUrl(target.url, environment))
      throw Error('workbench_tab_unavailable');
    try {
      await boundedCdp(
        session.send('Target.activateTarget', { targetId }),
        budget,
        'workbench_tab',
      );
    } catch (error) {
      throw Error('workbench_tab_result_unknown', { cause: error });
    }
    return { target_id: targetId, switched: true };
  } finally {
    await detachDiagnosticSession(session);
  }
}

/**
 * 固定只读诊断：按真实 target_id 查找既有 Page，绕开 page.url/title/evaluate 缓存。
 * 每条命令和总读取预算均有界；只读 storage 键名，绝不读取值或运行调用者脚本。
 */
export async function diagnoseBrowserTarget(browser, { target_id, environment }) {
  if (typeof target_id !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(target_id))
    throw Error('diagnose_target_invalid_id');
  environment = validateEnvironmentUrl(environment);
  const budget = diagnosticBudget();
  const inventory = await readBrowserTargets(browser, budget);
  const target = inventory.targets.find((entry) => entry.target_id === target_id);
  if (!target || target.type !== 'page') throw Error('diagnose_target_not_found');
  if (!matchesEnvironmentUrl(target.url, environment))
    throw Error('diagnose_target_outside_environment');
  const pages = browser.contexts().flatMap((context) => context.pages());
  const errors = [];
  let mapped = false;
  for (const page of pages) {
    if (Date.now() >= budget.until) break;
    let session;
    let phase = 'page_session';
    try {
      if (page.isClosed()) continue;
      session = await diagnosticSession(() => page.context().newCDPSession(page), budget);
      phase = 'target_identity';
      const info = await boundedCdp(session.send('Target.getTargetInfo'), budget, phase);
      if (info.targetInfo?.targetId !== target_id) continue;
      mapped = true;
      if (info.targetInfo.url !== target.url)
        throw Error('diagnose_target_runtime_identity_changed');
      phase = 'fixed_runtime_read';
      const runtime = await boundedCdp(
        session.send('Runtime.evaluate', {
          expression:
            '(()=>{let storageKeys=null;try{storageKeys=Object.keys(sessionStorage).slice(0,100).map(key=>key.slice(0,256))}catch{}return{href:location.href,title:document.title,ready:document.readyState,storageKeys}})()',
          returnByValue: true,
          awaitPromise: false,
          timeout: 1000,
        }),
        budget,
        phase,
      );
      if (runtime.exceptionDetails) throw Error('diagnose_target_runtime_failed');
      const value = runtime.result?.value;
      if (!value || value.href !== target.url || !matchesEnvironmentUrl(value.href, environment))
        throw Error('diagnose_target_runtime_identity_changed');
      phase = 'frame_tree_read';
      const tree = await boundedCdp(session.send('Page.getFrameTree'), budget, phase);
      return {
        read_only: true,
        target,
        playwright_page_mapped: true,
        playwright: playwrightMetadata(page),
        runtime: value,
        main_frame: tree.frameTree?.frame
          ? { id: tree.frameTree.frame.id, url: tree.frameTree.frame.url }
          : null,
        storage_values_read: false,
        navigation_performed: false,
      };
    } catch (error) {
      errors.push({ phase, error_type: error.name, code: error.code || null });
      // 已找到目标但 renderer 不响应时保留此事实；不试别的对象、不偷偷恢复。
      if (mapped) break;
    } finally {
      await detachDiagnosticSession(session);
    }
  }
  return {
    read_only: true,
    target,
    playwright_page_mapped: mapped,
    diagnosis: mapped
      ? 'TARGET_PAGE_DIRECT_READ_FAILED'
      : 'TARGET_PRESENT_BUT_PAGE_DIRECT_READ_UNAVAILABLE',
    errors,
    storage_values_read: false,
    navigation_performed: false,
  };
}

const rendererRecoveryRequests = new WeakMap();

/**
 * 人/Agent 明确请求的一次 renderer 恢复尝试；只解除 debugger 等待，不刷新/导航/输入。
 * CDP 回执不代表页面已经恢复。送达未知及重复请求都不会重放，之后应重新只读诊断。
 */
export async function recoverBrowserTarget(
  browser,
  { target_id, expected_url, mode, environment },
) {
  if (mode !== 'resume_renderer') throw Error('recover_target_unsupported_mode');
  if (typeof target_id !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(target_id))
    throw Error('recover_target_invalid_id');
  environment = validateEnvironmentUrl(environment);
  let destination;
  try {
    destination = new URL(expected_url);
  } catch {
    throw Error('recover_target_invalid_url');
  }
  if (
    !['http:', 'https:'].includes(destination.protocol) ||
    destination.username ||
    destination.password ||
    /%2f|%5c/i.test(destination.pathname) ||
    !matchesEnvironmentUrl(destination.href, environment)
  )
    throw Error('recover_target_outside_environment');
  const budget = diagnosticBudget();
  const inventory = await readBrowserTargets(browser, budget);
  const target = inventory.targets.find((entry) => entry.target_id === target_id);
  if (!target || target.type !== 'page') throw Error('recover_target_not_found');
  if (target.url !== expected_url) throw Error('recover_target_identity_changed');
  let requests = rendererRecoveryRequests.get(browser);
  if (!requests) {
    requests = new Map();
    rendererRecoveryRequests.set(browser, requests);
  }
  const key = JSON.stringify([target_id, expected_url, mode]);
  if (requests.has(key)) return { ...requests.get(key), repeated_request: true };
  const pages = browser.contexts().flatMap((context) => context.pages());
  for (const page of pages) {
    if (Date.now() >= budget.until) break;
    if (page.isClosed()) continue;
    let session;
    try {
      session = await diagnosticSession(() => page.context().newCDPSession(page), budget);
      const info = await boundedCdp(
        session.send('Target.getTargetInfo'),
        budget,
        'target_identity',
      );
      if (info.targetInfo?.targetId !== target_id) continue;
      if (info.targetInfo.type !== 'page' || info.targetInfo.url !== expected_url)
        throw Error('recover_target_identity_changed');
      // 异步映射期间可能有另一请求抢先发送；发送前再次检查与记账，避免并发重放。
      if (requests.has(key)) return { ...requests.get(key), repeated_request: true };
      const receipt = {
        target_id,
        expected_url,
        mode,
        method: 'Runtime.runIfWaitingForDebugger',
        requested_at: new Date().toISOString(),
        attempt_count: 1,
        delivery: 'unknown',
        acknowledged: false,
        recovery_confirmed: false,
        target_before: rawTarget(info.targetInfo),
        playwright_before: playwrightMetadata(page),
        navigation_performed: false,
        storage_values_read: false,
      };
      requests.set(key, receipt);
      try {
        await boundedCdp(
          session.send('Runtime.runIfWaitingForDebugger'),
          budget,
          'resume_renderer',
        );
        receipt.delivery = 'acknowledged';
        receipt.acknowledged = true;
      } catch (error) {
        receipt.error_type = error.name;
        receipt.error_code = error.code || 'CDP_COMMAND_REJECTED';
      }
      receipt.playwright_after = playwrightMetadata(page);
      try {
        const after = await boundedCdp(
          session.send('Target.getTargetInfo'),
          budget,
          'target_after',
        );
        receipt.target_after = rawTarget(after.targetInfo);
        receipt.identity_still_matches =
          after.targetInfo?.targetId === target_id && after.targetInfo?.url === expected_url;
      } catch (error) {
        receipt.target_after_unavailable = error.code || error.name;
      }
      return { ...receipt, repeated_request: false };
    } catch (error) {
      if (error.message === 'recover_target_identity_changed') throw error;
      if (Date.now() >= budget.until) break;
    } finally {
      await detachDiagnosticSession(session);
    }
  }
  throw Error('recover_target_page_unavailable');
}

const openingTabs = new WeakSet();

/** 明确请求时才调用：复用同 URL 目标，否则在同一 socket 后台创建一次页面。 */
export async function openBackgroundTab(browser, { url, environment, exclude = [] }, webkit = null) {
  environment = validateEnvironmentUrl(environment);
  let destination;
  try {
    destination = new URL(url);
  } catch {
    throw Error('open_tab_invalid_url');
  }
  if (
    !['http:', 'https:'].includes(destination.protocol) ||
    destination.username ||
    destination.password ||
    /%2f|%5c/i.test(destination.pathname) ||
    !matchesEnvironmentUrl(destination.href, environment)
  ) {
    throw Error('open_tab_url_outside_environment');
  }
  if (openingTabs.has(browser)) throw Error('open_tab_in_progress');
  openingTabs.add(browser);
  let session;
  try {
    let targets;
    if (webkit) {
      targets = webkit.targets().map(({ target_id, ...row }) => ({ ...row, targetId: target_id }));
    } else {
      session = await browser.newBrowserCDPSession();
      targets = (await session.send('Target.getTargets')).targetInfos || [];
    }
    const existing = targets.filter(
      (target) => target.type === 'page' && target.url === destination.href && !exclude.includes(target.targetId),
    );
    if (existing.length > 1) throw Error('open_tab_existing_target_not_unique');
    if (existing.length === 1)
      return {
        created: false,
        reused: true,
        target_id: existing[0].targetId,
        url: destination.href,
      };
    let targetId;
    try {
      targetId = webkit
        ? await webkit.createTarget(destination.href)
        : (await session.send('Target.createTarget', { url: destination.href, background: true }))
            ?.targetId;
    } catch {
      throw Error('open_tab_delivery_unknown');
    }
    if (typeof targetId !== 'string' || !targetId) throw Error('open_tab_delivery_unknown');
    return {
      created: true,
      reused: false,
      target_id: targetId,
      url: destination.href,
      background: true,
    };
  } finally {
    openingTabs.delete(browser);
    if (session) await session.detach().catch(() => {});
  }
}

/** 正式worker命名预览接线：目标诊断为结构化快照，租约只接收经校验的targets数组。 */
export function createWorkerNamedPreviewFactory({
  browser,
  policy: raw,
  outputRoot,
  readTargets = readBrowserTargets,
}) {
  if (!raw) return null;
  const policy = validateNamedPreviewPolicy(raw);
  return async ({ page, sourceTargetId, policyId, taskId, pinFile, browserContextId }) => {
    const selected = Object.hasOwn(policy.policies, policyId) ? policy.policies[policyId] : null;
    if (!selected) throw Error('NAMED_PREVIEW_POLICY_UNKNOWN');
    const inventory = async () => {
      const snapshot = await readTargets(browser);
      if (
        !snapshot ||
        snapshot.read_only !== true ||
        !Array.isArray(snapshot.targets) ||
        snapshot.targets.some(
          (row) =>
            !row ||
            typeof row.target_id !== 'string' ||
            typeof row.type !== 'string' ||
            typeof row.url !== 'string',
        ) ||
        snapshot.targets.filter((row) => row.target_id === sourceTargetId && row.type === 'page')
          .length !== 1
      )
        throw Error('NAMED_PREVIEW_TARGET_INVENTORY_INVALID');
      return snapshot.targets;
    };
    // 接线/协议错误须在hook安装和原生点击之前失败，不能等业务按钮派发后才发现。
    await inventory();
    const backend = await createManagedOriginWorker({
      browser,
      policy: { version: 1, products: { [policy.product_id]: selected.targets } },
      pinFile: pinFile + '.preview.' + taskId,
      rootTargetId: sourceTargetId,
      browserContextId,
      inventory,
      outputRoot,
    });
    return createNamedPreviewController({
      page,
      sourceTargetId,
      policy: selected,
      productId: policy.product_id,
      policyId,
      taskId,
      backend,
    });
  };
}

/**
 * 无论是否已有绑定文件，都安装 pin/status 接口。
 * 旧 target 存在时只恢复同一对象；失败保留 required_target_id，供 Agent 诊断，禁止换标签兜底。
 * 此函数仅复用传入的 browser，不连接 Chrome，便于用真实导出接口进行离线回归。
 */
export async function installPinnedSession({
  ops,
  browser,
  shots,
  setScreenshotPage,
  pinFile,
  environment,
  uploadHandler = null,
  namedPreviewFactory = null,
  webkit = null,
}) {
  environment = validateEnvironmentUrl(environment);
  let savedPin = null;
  try {
    savedPin = JSON.parse(await fs.readFile(pinFile, 'utf8'));
    if (!savedPin || typeof savedPin.target_id !== 'string' || !savedPin.target_id.trim())
      throw Error('saved_execution_pin_invalid');
    if (savedPin.environment && validateEnvironmentUrl(savedPin.environment) !== environment)
      throw Error('saved_execution_environment_conflict');
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  const pinnedOps = createPinnedOps({
    browser,
    shots,
    setScreenshotPage,
    pinFile,
    environment,
    requiredTargetId: savedPin?.target_id || null,
    namedPreviewFactory,
    webkit,
    uploadHandler,
  });
  Object.assign(ops, pinnedOps);
  let restoreError = null;
  if (savedPin) {
    try {
      await pinnedOps.pin({ expectedTargetId: savedPin.target_id });
    } catch {
      restoreError = 'ORIGINAL_EXECUTION_TAB_NOT_BOUND';
    }
  }
  return { operations: pinnedOps, restoreError };
}

/** 兼容 ESM 命名导出与 CommonJS 默认导出；加载模块不建立任何浏览器连接。 */
export async function loadPlaywrightChromium(modulePath) {
  const imported = await import(pathToFileURL(modulePath).href);
  const chromium = imported.chromium || imported.default?.chromium;
  if (!chromium?.connectOverCDP) throw Error('playwright_chromium_export_required');
  return chromium;
}

/** 启动本机控制服务。导入模块只提供工厂，只有显式调用或直接运行本文件才启动。 */
export async function runBrowserWorker() {
  const playwrightModule = process.env.RUNNER_PLAYWRIGHT_MODULE;
  if (!playwrightModule) throw new Error('existing_playwright_module_required');
  const browserEngine = process.env.RUNNER_BROWSER_ENGINE || 'chrome';
  const useWebKit = browserEngine === 'webkit';
  const endpoint = useWebKit ? null : process.env.RUNNER_CDP || 'ws://127.0.0.1:9222/devtools/browser';
  let webkit = null;
  let webkitStarting = null;
  const port = Number(process.env.RUNNER_PORT || 58617);
  const stateFile = process.env.RUNNER_SESSION_FILE || '/tmp/runner_session.json';
  const environment = validateEnvironmentUrl(process.env.RUNNER_ENVIRONMENT);
  const feedbackSetting = process.env.RUNNER_FEEDBACK_URL ?? null;
  const feedbackUrl = feedbackSetting === null ? null : validateEnvironmentUrl(feedbackSetting);
  const outputRoot = process.env.RUNNER_OUTPUT_ROOT;
  if (!outputRoot) throw new Error('RUNNER_OUTPUT_ROOT_required');
  const originPolicy = process.env.RUNNER_MANAGED_ORIGIN_POLICY
    ? JSON.parse(await fs.readFile(process.env.RUNNER_MANAGED_ORIGIN_POLICY, 'utf8'))
    : null;
  if (originPolicy) managedOriginAuthorizer(originPolicy);
  const networkPolicy = process.env.RUNNER_NETWORK_EVIDENCE_POLICY
    ? JSON.parse(await fs.readFile(process.env.RUNNER_NETWORK_EVIDENCE_POLICY, 'utf8'))
    : null;
  if (networkPolicy) validateNetworkEvidencePolicy(networkPolicy);
  // 权限来自启动时固定的产品配置字节，不接受RPC中的URL规则或临时plan扩权。
  let previewPolicy = null;
  if (process.env.RUNNER_NAMED_PREVIEW_PROJECT_FILE) {
    const raw = await fs.readFile(process.env.RUNNER_NAMED_PREVIEW_PROJECT_FILE);
    if (
      crypto.createHash('sha256').update(raw).digest('hex') !==
      process.env.RUNNER_NAMED_PREVIEW_PROJECT_SHA256
    )
      throw Error('NAMED_PREVIEW_PROJECT_HASH_MISMATCH');
    const project = JSON.parse(raw);
    previewPolicy = validateNamedPreviewPolicy(project.named_preview_policy);
    if (project.id !== previewPolicy.product_id) throw Error('NAMED_PREVIEW_PRODUCT_MISMATCH');
  }
  let namedPreviewFactory = null;
  let networkEvidence = null;
  let networkEvidenceError = null;
  const token = crypto.randomBytes(24).toString('hex');
  let browser,
    status = 'connecting',
    connectedAt,
    lastError = null,
    downloadPolicy = null;
  const pages = () => (browser ? browser.contexts().flatMap((context) => context.pages()) : []);
  const pageFor = (match) => {
    if (status !== 'connected') throw new Error('session_disconnected');
    const matches = pages().filter((page) => page.url().includes(match));
    if (matches.length !== 1) throw new Error('page_not_unique');
    return matches[0];
  };
  let screenshotPage;
  const shots = new ScreenshotQueue({ outputRoot, ...createEvidenceCapture(() => screenshotPage) });
  // 受鉴权 HTTP 服务暴露的操作表：只执行白名单 op，不接收任意模块路径。
  const ops = {
    // 读取会话和页面清单，不改变用户前台。
    async status() {
      return {
        status,
        browser_engine: browserEngine,
        connectedAt,
        lastError,
        downloadPolicy,
        environment,
        version: browser?.version(),
        capabilities: [
          'eval',
          'native_act',
          'screenshot_async',
          'native_range_keys',
          'navigation_recovery',
          'native_document_reload',
        ],
        pageCount: pages().length,
        pages: await Promise.all(
          pages().map(async (page) => ({ url: page.url(), title: await page.title() })),
        ),
      };
    },
    // 用原始 Target 列表与 Playwright Page 缓存对照，区分目标不可见与 Page 尚未就绪。
    async targets() {
      if (status !== 'connected') throw new Error('session_disconnected');
      if (webkit)
        return { source: 'owned_webkit_context', read_only: true, targets: webkit.targets() };
      return readBrowserTargets(browser);
    },
    async switch_workbench_tab({ target_id }) {
      if (status !== 'connected') throw Error('session_disconnected');
      if (webkit) throw Error('WEBKIT_OPERATION_UNSUPPORTED');
      return switchWorkbenchTab(browser, target_id, environment);
    },
    async diagnose_target({ target_id }) {
      if (status !== 'connected') throw new Error('session_disconnected');
      if (webkit) return webkit.diagnose({ target_id, environment });
      return diagnoseBrowserTarget(browser, { target_id, environment });
    },
    // 明确的单次恢复请求；不由 status/diagnose/执行失败自动触发。
    async recover_target({ target_id, expected_url, mode }) {
      if (status !== 'connected') throw new Error('session_disconnected');
      if (webkit) throw Error('WEBKIT_OPERATION_UNSUPPORTED');
      const result = await recoverBrowserTarget(browser, {
        target_id,
        expected_url,
        mode,
        environment,
      });
      console.log(
        JSON.stringify({
          operation: 'recover_target',
          target_id,
          mode,
          delivery: result.delivery,
          repeated_request: result.repeated_request,
        }),
      );
      return result;
    },
    // 仅由明确的 open RPC 派发，不作为连接、定位失败或等待的隐藏兜底。
    async open_tab({ url, exclude }) {
      if (status !== 'connected') throw new Error('session_disconnected');
      const result = await openBackgroundTab(browser, { url, environment, exclude }, webkit);
      console.log(
        JSON.stringify({
          operation: 'open_tab',
          created: result.created,
          target_id: result.target_id,
        }),
      );
      return result;
    },
    async restore_native_downloads() {
      if (status !== 'connected') throw new Error('session_disconnected');
      if (webkit) throw Error('WEBKIT_OPERATION_UNSUPPORTED');
      downloadPolicy = await restoreNativeDownloads(browser);
      return downloadPolicy;
    },
    async download_policy_status() {
      return { status, downloadPolicy, lastError };
    },
    // 执行已经准备好的观察表达式；传输层不自行规划业务步骤。
    async eval({ match, expr }) {
      const page = pageFor(match);
      return { url: page.url(), result: await page.evaluate(expr) };
    },
    // 候选票据 → 当前真实节点 → 试点击 → 再核对 → 单次派发。
    async native_act(args) {
      return executeNativeAction(pageFor(args.match), args);
    },
    // 只登记异步请求；截图是否成功通过元数据另行读取。
    async screenshot_async({
      match,
      file,
      event,
      expectedUrl,
      captureTimeoutMs,
      captureDeadlineMs,
    }) {
      if (shots.busy) return { accepted: false, status: 'dropped_busy' };
      screenshotPage = pageFor(match);
      return shots.enqueue({ file, event, expectedUrl, captureTimeoutMs, captureDeadlineMs });
    },
  };
  let taskPool = null;
  let originTabs = null;
  let initializeOriginTabs = null;
  const dispatchRequest = createWorkerRequestDispatcher({
    ops,
    getTaskPool: () => taskPool,
    getOriginTabs: async () =>
      originTabs || (initializeOriginTabs ? await initializeOriginTabs() : null),
    isScreenshotBusy: () => shots.busy,
  });
  // 仅监听本机地址，使用随机 token 鉴权；端口先绑定，重复进程不会再次请求 Chrome 授权。
  const server = http.createServer((req, res) => {
    const send = (code, value) => {
      res.writeHead(code, { 'content-type': 'application/json' });
      res.end(JSON.stringify(value));
    };
    if (req.headers['x-runner-token'] !== token) return send(403, { error: 'forbidden' });
    let body = '';
    req.on('data', (chunk) => {
      body += chunk;
      if (body.length > 2097152) req.destroy();
    });
    req.on('end', async () => {
      let operation;
      try {
        const { op, args, task_scope, origin_scope } = JSON.parse(body);
        operation = op;
        send(200, await dispatchRequest({ op, args, task_scope, origin_scope }));
      } catch (error) {
        send(error.httpCode || 500, workerErrorPayload(error, operation));
      }
    });
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, '127.0.0.1', resolve);
  });
  await fs.writeFile(
    stateFile,
    JSON.stringify(
      {
        pid: process.pid,
        port,
        token,
        endpoint,
        browser_engine: browserEngine,
        startedAt: new Date().toISOString(),
        owner: 'runner-browser-worker',
        script: process.argv[1],
        evidence_root: outputRoot,
      },
      null,
      2,
    ),
    { mode: 0o600 },
  );
  // 停止时只关闭本工具启动的 WebKit，Chrome 仍只断开控制服务。
  process.once('SIGTERM', () => {
    if (useWebKit) {
      const deadline = setTimeout(() => process.exit(0), 2000);
      void Promise.resolve(webkitStarting)
        .then((controller) => controller?.close())
        .catch(() => {})
        .finally(() => {
          server.close(() => {
            clearTimeout(deadline);
            process.exit(0);
          });
        });
      return;
    }
    if (!networkEvidence) return server.close(() => process.exit(0));
    const deadline = setTimeout(() => process.exit(0), 1000);
    void networkEvidence
      .stop('worker_stopped')
      .catch(() => {})
      .finally(() => {
        clearTimeout(deadline);
        server.close(() => process.exit(0));
      });
  });
  // Bind the local port before connecting: a duplicate instance fails without
  // asking Chrome for another debugging approval.
  try {
    // Keep one approval request alive instead of expiring it and repeatedly
    // reconnecting when a user is away. Still never retries automatically.
    if (useWebKit) {
      if (originPolicy || previewPolicy || networkPolicy || process.env.RUNNER_FEEDBACK_URL)
        throw Error('WEBKIT_POLICY_UNSUPPORTED');
      webkitStarting = launchRunnerWebKit(
        playwrightModule,
        process.env.RUNNER_WEBKIT_PROFILE,
        process.env.RUNNER_WEBKIT_DOWNLOADS,
      );
      webkit = await webkitStarting;
      ({ browser, downloadPolicy } = webkit);
    } else {
      const chromium = await loadPlaywrightChromium(playwrightModule);
      ({ browser, downloadPolicy } = await connectDailyChrome(
        chromium,
        endpoint,
        Number(process.env.RUNNER_CONNECT_TIMEOUT_MS || 0),
      ));
    }
    browser.on('disconnected', () => {
      status = 'disconnected';
      lastError = useWebKit ? 'WEBKIT_DISCONNECTED' : 'CDP_DISCONNECTED';
      if (networkEvidence) void networkEvidence.stop('browser_disconnected').catch(() => {});
    });
    // 初次部署也提供 pin/status；没有旧文件时由 Agent 明确指定现有 target 或完整 URL。
    const pinFile = process.env.RUNNER_PIN_FILE || '/tmp/runner_execution_tab.json';
    namedPreviewFactory = createWorkerNamedPreviewFactory({
      browser,
      policy: previewPolicy,
      outputRoot,
    });
    const installed = await installPinnedSession({
      ops,
      browser,
      shots,
      setScreenshotPage: (page) => {
        screenshotPage = page;
      },
      pinFile,
      environment,
      uploadHandler: createNativeUploader({ outputRoot }),
      namedPreviewFactory,
      webkit,
    });
    if (installed.restoreError) lastError = installed.restoreError;
    taskPool = await createTaskTabPool({
      file: pinFile + '.pool.json',
      environment,
      inventory: () => ops.targets(),
      isReady: async (target_id) => {
        const diagnosis = await ops.diagnose_target({ target_id });
        return diagnosis.runtime?.ready === 'complete';
      },
      createOperations: async (scope, taskPinFile, forbiddenTargetIds) => {
        let taskScreenshotPage;
        const taskShots = new ScreenshotQueue({
          outputRoot,
          ...createEvidenceCapture(() => taskScreenshotPage),
        });
        const taskOps = createPinnedOps({
          browser,
          shots: taskShots,
          setScreenshotPage: (page) => {
            taskScreenshotPage = page;
          },
          pinFile: taskPinFile,
          environment,
          requiredTargetId: scope.target_id,
          forbiddenTargetIds,
          namedPreviewFactory,
          webkit,
          uploadHandler: createNativeUploader({ outputRoot }),
        });
        await taskOps.pin({ expectedTargetId: scope.target_id });
        return { ...taskOps, isBusy: () => taskShots.busy };
      },
    });
    for (const op of ['configure_pool', 'pool_status', 'acquire_task', 'release_task'])
      ops[op] = (...args) => taskPool[op](...args);

    // 默认关闭；只能读取宿主在启动时指定的可信本机策略，RPC 不接收域白名单。
    if (originPolicy) {
      const policy = originPolicy;
      let initializing = null;
      const ensureOrigins = async () => {
        if (!initializing)
          initializing = (async () => {
            const root = (await installed.operations.status()).execution_pin?.target_id;
            if (!root) throw Error('MANAGED_TAB_ROOT_PIN_REQUIRED');
            originTabs = await createManagedOriginWorker({
              browser,
              policy,
              pinFile,
              rootTargetId: root,
              outputRoot,
              inventory: async () => (await readBrowserTargets(browser)).targets,
            });
            return originTabs;
          })();
        return initializing;
      };
      initializeOriginTabs = ensureOrigins;
      ops.acquire_origin_task = async ({ scope, request }) => {
        if (taskPool.isConfigured()) throw Error('MANAGED_TAB_PARALLEL_POOL_CONFLICT');
        return (await ensureOrigins()).acquire(scope, request);
      };
      ops.release_origin_task = async ({ scope }) => (await ensureOrigins()).release(scope);
      ops.recover_origin_task = async ({ scope, url }) =>
        (await ensureOrigins()).recover(scope, url);
      ops.inspect_origin_task = async ({ scope }) => (await ensureOrigins()).inspect(scope);
      ops.release_redirected_origin_task = async ({ scope, expected_url_hash }) =>
        (await ensureOrigins()).releaseRedirected(scope, expected_url_hash);
    }

    // 固定页面的状态增加原连接健康信息，保留启动/断线诊断。
    if (networkPolicy) {
      networkEvidence = createNetworkEvidence({
        browser,
        environment,
        outputRoot,
        rawPolicy: networkPolicy,
      });
      const networkStatus = () => ({ ...networkEvidence.status(), error: networkEvidenceError });
      ops.network_evidence_status = networkStatus;
      ops.network_evidence_start = () => {
        if (status !== 'connected') throw Error('NETWORK_EVIDENCE_BROWSER_DISCONNECTED');
        if (networkEvidence.status().state === 'changing') return networkStatus();
        networkEvidenceError = null;
        void networkEvidence.start().catch((error) => {
          networkEvidenceError = error.message;
        });
        return networkStatus();
      };
      ops.network_evidence_stop = () => {
        if (networkEvidence.status().state === 'changing') return networkStatus();
        void networkEvidence.stop().catch(() => {
          networkEvidenceError = 'NETWORK_EVIDENCE_STOP_FAILED';
        });
        return networkStatus();
      };
    }
    ops.status = async () => {
      const pinnedState = await installed.operations.status();
      return {
        ...pinnedState,
        capabilities: [
          ...pinnedState.capabilities,
          ...(!webkit ? ['native_range_keys'] : []),
          'task_tab_pool',
          ...(!webkit ? ['workbench_tab_switch'] : []),
          ...(initializeOriginTabs ? ['managed_origin_tabs'] : []),
          ...(networkEvidence ? ['passive_network_evidence_v1'] : []),
        ],
        task_pool_configured: taskPool.isConfigured(),
        status,
        connectedAt,
        browser_engine: browserEngine,
        lastError,
        downloadPolicy,
        ...(networkEvidence ? { network_evidence: ops.network_evidence_status() } : {}),
      };
    };
    if (feedbackUrl && !webkit) {
      Object.assign(
        ops,
        createSecondaryOps({
          browser,
          shots,
          setScreenshotPage: (p) => {
            screenshotPage = p;
          },
          pinFile: pinFile + '.feedback-backend',
          allowedUrl: feedbackUrl,
        }),
      );
    }
    // 只有完整 pin/上传操作表安装后才发布已连接，避免启动查询误报配置不符。
    if (!browser.isConnected()) throw Error('CDP_DISCONNECTED_DURING_SETUP');
    connectedAt = new Date().toISOString();
    status = 'connected';
    if (networkEvidence) ops.network_evidence_start();
  } catch (error) {
    status = 'failed';
    lastError = useWebKit && /^WEBKIT_[A-Z_]+$/.test(error.message) ? error.message : error.name;
  }
  console.log(
    JSON.stringify({ status, port, connectedAt, capabilities: ['native_act', 'screenshot_async'] }),
  );
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  await runBrowserWorker();
}
