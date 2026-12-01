/**
 * 固定执行标签的操作集合：把任务绑定到既有 Page 的稳定 target_id。
 * 用户另开标签不会改变绑定；原标签关闭或地址不符时明确停止。
 * 关联：browser-worker 注册本集合；适配器的观察器生成候选；此处再次核验后才原生操作。
 */
// Runtime operations bound to one existing Page. No reconnect/newPage; display activation is opt-in.
import fs from 'node:fs/promises';
import crypto from 'node:crypto';
import { executeNativeAction } from './native-action.mjs';
import { createPageHandoff } from './page_handoff.mjs';
import { enablePinnedBackgroundExecution } from './chrome-download-policy.mjs';
import { createBackgroundPopup } from './background-popup.mjs';
/** 校验产品根地址。 origin 与路径一起约束页面，不接受凭据、片段或查询串。 */
export function validateEnvironmentUrl(value) {
  let url;
  try {
    url = new URL(value);
  } catch {
    throw Error('invalid_product_environment_url');
  }
  if (
    !['http:', 'https:'].includes(url.protocol) ||
    !url.hostname ||
    url.username ||
    url.password ||
    url.search ||
    url.hash
  ) {
    throw Error('invalid_product_environment_url');
  }
  return url.href;
}

/** 路径以段为边界，/console 不匹配 /console-other，域名也必须完全一致。 */
export function matchesEnvironmentUrl(value, environment) {
  try {
    const current = new URL(value);
    const allowed = new URL(environment);
    const root = allowed.pathname.replace(/\/+$/, '');
    return (
      current.origin === allowed.origin &&
      (!root || current.pathname === root || current.pathname.startsWith(root + '/'))
    );
  } catch {
    return false;
  }
}

const bounded = (promise, ms, fallback) =>
  Promise.race([
    promise.catch(() => fallback),
    new Promise((resolve) => {
      const t = setTimeout(() => resolve(fallback), ms);
      t.unref?.();
    }),
  ]);
/** 创建同一固定标签的观察、原生动作及截图接口，供主/辅助页面共同复用。 */
export function createPinnedOps({
  browser,
  shots,
  setScreenshotPage,
  pinFile,
  environment,
  requiredTargetId = null,
  uploadHandler = null,
  forbiddenTargetIds = [],
  requireBackground = true,
  namedPreviewFactory = null,
  webkit = null,
}) {
  environment = validateEnvironmentUrl(environment);
  let namedPreview = null;
  if (
    requiredTargetId !== null &&
    (typeof requiredTargetId !== 'string' || !requiredTargetId.trim())
  ) {
    throw Error('invalid_saved_target_id');
  }
  let pinned = null,
    pin = null,
    backgroundSession = null,
    handoff = null,
    handoffBusy = false;
  const handoffAttempts = new Map();
  let binding = false;
  const ids = new WeakMap();
  const targetIds = new WeakMap();
  const targetInformation = new WeakMap();
  // 浏览器 target_id 在 URL 变化后仍代表同一标签，用于跨任务保持对象。
  const targetId = async (page) => {
    if (targetIds.has(page)) return targetIds.get(page);
    if (webkit) {
      const info = await webkit.targetInfo(page);
      targetInformation.set(page, info);
      targetIds.set(page, info.target_id);
      return info.target_id;
    }
    let session;
    try {
      session = await page.context().newCDPSession(page);
      const info = await session.send('Target.getTargetInfo');
      const value = info?.targetInfo?.targetId;
      if (typeof value !== 'string' || !value.trim()) throw Error('target_identity_unavailable');
      targetIds.set(page, value);
      targetInformation.set(page, {
        target_id: value,
        opener_id: info.targetInfo.openerId || null,
        opener_frame_id: info.targetInfo.openerFrameId || null,
        browser_context_id: info.targetInfo.browserContextId || null,
      });
      return value;
    } finally {
      if (session) await session.detach();
    }
  };
  const id = (page) => {
    if (!ids.has(page)) ids.set(page, crypto.randomUUID());
    return ids.get(page);
  };
  const pages = () => browser.contexts().flatMap((c) => c.pages());
  // 原子更新绑定文件，其他进程不会读到半截身份。
  const save = async (currentPage = pinned, currentPin = pin) => {
    const value = {
      ...currentPin,
      environment,
      url: currentPage?.url(),
      closed: currentPage?.isClosed(),
      worker_pid: process.pid,
      updated_at: new Date().toISOString(),
    };
    const tmp = pinFile + '.tmp';
    await fs.writeFile(tmp, JSON.stringify(value, null, 2), { mode: 0o600 });
    await fs.rename(tmp, pinFile);
    return value;
  };
  // 每次操作都复核固定 Page；不在多个同名标签中自动选择替代者。
  const selected = (match) => {
    if (!pinned || pinned.isClosed()) throw notDispatched('execution_tab_closed_or_not_pinned');
    if (handoffBusy) throw notDispatched('PAGE_HANDOFF_BUSY');
    const page = activePage();
    if (!page || page.isClosed()) throw notDispatched('execution_tab_closed_or_not_pinned');
    const allowed =
      page === pinned
        ? matchesEnvironmentUrl(page.url(), environment)
        : new URL(page.url()).origin === new URL(environment).origin || handoff.activeUrlAllowed();
    if (typeof match !== 'string' || !page.url().includes(match) || !allowed)
      throw notDispatched('pinned_tab_url_mismatch');
    return page;
  };
  const notDispatched = (message) => {
    const error = Error(message);
    error.dispatched = false;
    return error;
  };
  const activePage = () => handoff?.currentPage() || pinned;
  const identifyPage = async (page) => {
    if (!(await bounded(targetId(page), 1000, null)))
      throw Error('PAGE_HANDOFF_TARGET_IDENTITY_UNAVAILABLE');
    const information = targetInformation.get(page);
    if (forbiddenTargetIds.includes(information.target_id))
      throw Error('PAGE_HANDOFF_TARGET_RESERVED_BY_TASK_POOL');
    return information;
  };
  // 使用既有browser的逻辑CDP会话做创建围栏；不创建浏览器连接或目标。
  const listTargetIds = async () => {
    if (webkit) return webkit.targets().map((target) => target.target_id);
    let session;
    try {
      let expired = false;
      const pending = browser.newBrowserCDPSession();
      pending.then(
        (late) => {
          if (expired) void bounded(late.detach(), 150, null);
        },
        () => {},
      );
      session = await bounded(pending, 1500, null);
      if (!session) {
        expired = true;
        throw Error('PAGE_HANDOFF_TARGET_INVENTORY_UNAVAILABLE');
      }
      const result = await bounded(session.send('Target.getTargets'), 1500, null);
      if (!Array.isArray(result?.targetInfos))
        throw Error('PAGE_HANDOFF_TARGET_INVENTORY_UNAVAILABLE');
      const ids = result.targetInfos.map((target) => target.targetId);
      if (!ids.includes(pin.target_id) || ids.some((value) => typeof value !== 'string' || !value))
        throw Error('PAGE_HANDOFF_TARGET_INVENTORY_UNAVAILABLE');
      return ids;
    } finally {
      if (session) await bounded(session.detach(), 150, null);
    }
  };
  const enableBackground = webkit?.enableBackground || enablePinnedBackgroundExecution;
  const act = (page, args) => executeNativeAction(page, args, webkit ? { targetId } : undefined);
  const attemptHandoff = async (args, mode, perform) => {
    const intent = args.handoff_intent_id;
    if (typeof intent !== 'string' || !intent.trim() || intent.length > 128)
      throw notDispatched('PAGE_HANDOFF_PERSISTED_INTENT_REQUIRED');
    const signature = JSON.stringify({ mode, args });
    const previous = handoffAttempts.get(intent);
    if (previous) {
      if (previous.signature !== signature)
        throw notDispatched('PAGE_HANDOFF_INTENT_REUSE_MISMATCH');
      return previous.result
        ? { ...previous.result, handoff_receipt_reused: true }
        : { dispatched: null, reason: 'PAGE_HANDOFF_INTENT_ALREADY_ATTEMPTED' };
    }
    if (handoffBusy || shots.busy) throw notDispatched('PAGE_HANDOFF_BUSY');
    selected(args.match); // known before dispatch: root/active Page and explicit URL must match.
    const entry = { signature, result: null };
    handoffAttempts.set(intent, entry);
    handoffBusy = true;
    try {
      entry.result = await perform();
      return entry.result;
    } catch (error) {
      entry.result = {
        dispatched: error.dispatched === true ? true : error.dispatched === false ? false : null,
        reason: String(error.message).slice(0, 120),
        error_type: error.name,
      };
      return entry.result;
    } finally {
      handoffBusy = false;
    }
  };
  return {
    // 完成任务后释放逻辑CDP资源，不关闭用户标签或浏览器。
    async dispose() {
      if (namedPreview) await namedPreview.release();
      await handoff?.dispose?.();
      if (backgroundSession) await backgroundSession.detach();
      backgroundSession = null;
    },
    // 首次允许显式 target_id 或唯一完整 URL；旧调用仍可按唯一 Runner 标记恢复。
    async pin({ expectedUrl, expectedTargetId } = {}) {
      if (
        expectedTargetId !== undefined &&
        (typeof expectedTargetId !== 'string' || !expectedTargetId.trim())
      ) {
        throw Error('invalid_expected_target_id');
      }
      if (
        expectedUrl !== undefined &&
        (typeof expectedUrl !== 'string' || !matchesEnvironmentUrl(expectedUrl, environment))
      ) {
        throw Error('pin_url_outside_environment');
      }
      if (requiredTargetId && expectedTargetId && expectedTargetId !== requiredTargetId) {
        throw Error('saved_execution_target_conflict');
      }
      if (binding) throw Error('execution_pin_in_progress');
      if (pinned) {
        if (pinned.isClosed()) throw Error('execution_tab_closed_no_auto_rebind');
        if (!matchesEnvironmentUrl(pinned.url(), environment))
          throw Error('pinned_tab_url_mismatch');
        if (
          (expectedTargetId && expectedTargetId !== pin.target_id) ||
          (expectedUrl && expectedUrl !== pinned.url())
        ) {
          throw Error('execution_pin_conflict');
        }
        binding = true;
        try {
          return await save();
        } finally {
          binding = false;
        }
      }
      // 同一时刻只能进行一次首次绑定；失败后由调用者显式重试，不自动切换对象。
      binding = true;
      let candidateSession = null;
      try {
        const wantedTarget = requiredTargetId || expectedTargetId;
        const candidates = pages().filter(
          (page) => !page.isClosed() && matchesEnvironmentUrl(page.url(), environment),
        );
        let selectedPages;
        if (wantedTarget) {
          const inspected = await Promise.all(
            candidates.map(async (page) => {
              try {
                return { page, target: await targetId(page) };
              } catch {
                return { page, target: null };
              }
            }),
          );
          selectedPages = inspected
            .filter((entry) => entry.target === wantedTarget)
            .map((entry) => entry.page);
        } else if (expectedUrl) {
          selectedPages = candidates.filter((page) => page.url() === expectedUrl);
        } else {
          const marked = await Promise.all(
            candidates.map(async (page) => ({
              page,
              owned: await bounded(
                page.evaluate(
                  () => !!window.__runnerNoticeObserver && window.__runnerAutoTargets instanceof Map,
                ),
                1200,
                false,
              ),
            })),
          );
          selectedPages = marked.filter((entry) => entry.owned).map((entry) => entry.page);
        }
        if (selectedPages.length !== 1)
          throw Error('original_execution_marker_not_unique:' + selectedPages.length);
        const candidate = selectedPages[0];
        if (expectedUrl && candidate.url() !== expectedUrl) throw Error('execution_pin_conflict');
        const currentTarget = await targetId(candidate);
        if (candidate.isClosed() || !matchesEnvironmentUrl(candidate.url(), environment))
          throw Error('pin_target_changed');
        candidateSession = await enableBackground(candidate);
        if (
          candidate.isClosed() ||
          !matchesEnvironmentUrl(candidate.url(), environment) ||
          (expectedUrl && candidate.url() !== expectedUrl)
        )
          throw Error('pin_target_changed');
        const candidatePin = {
          page_id: id(candidate),
          target_id: currentTarget,
          bound_at: new Date().toISOString(),
          bound_by: requiredTargetId
            ? 'same_saved_browser_target'
            : expectedTargetId
              ? 'explicit_browser_target'
              : expectedUrl
                ? 'unique_explicit_url'
                : 'unique_existing_runner_DOM_marker',
          initial_url: candidate.url(),
          background_execution: {
            focus_emulation: !webkit,
            tab_activated: false,
            scope: 'pinned_page_only',
          },
        };
        // 只有身份、后台能力和原子持久化都成功，才发布可执行绑定。
        const record = await save(candidate, candidatePin);
        pinned = candidate;
        pin = candidatePin;
        backgroundSession = candidateSession;
        handoff = createPageHandoff({
          rootPage: pinned,
          rootTargetId: pin.target_id,
          identifyPage,
          listTargetIds,
          enableBackground,
          crossOriginRules: async (projectId) => {
            if (typeof projectId !== 'string' || !/^[a-z][a-z0-9_-]{0,63}$/.test(projectId))
              return [];
            const path = new URL('./projects/' + projectId + '/project.json', import.meta.url);
            const config = JSON.parse(await fs.readFile(path, 'utf8'));
            return config.id === projectId ? config.cross_origin_page_handoffs || [] : [];
          },
          backgroundPopup: createBackgroundPopup({
            browser,
            identifyPage,
            createTarget: webkit?.createTarget,
          }),
        });
        candidateSession = null;
        return record;
      } finally {
        binding = false;
        if (candidateSession) await candidateSession.detach();
      }
    },
    async status() {
      const active = activePage();
      const state = handoff?.describe();
      return {
        status: browser.isConnected() ? 'connected' : 'disconnected',
        version: browser.version(),
        ...(webkit ? { browser_engine: 'webkit', downloadPolicy: webkit.downloadPolicy } : {}),
        native_dialogs: backgroundSession?.nativeDialogs || null,
        capabilities: [
          'eval',
          ...(namedPreviewFactory ? ['named_preview_v1', 'named_preview_safe_cleanup_v1'] : []),
          'native_act',
          ...(webkit ? [] : ['navigation_recovery']),
          'native_document_reload',
          ...(webkit ? ['native_range_keys'] : ['native_display_activation']),
          'screenshot_async',
          'pinned_page',
          'page_handoff',
          'background_page_handoff',
          'owned_page_cleanup',
          ...(uploadHandler ? ['native_upload'] : []),
        ],
        environment,
        required_target_id: requiredTargetId,
        execution_anchor: pin
          ? {
              target_id: pin.target_id,
              page_id: pin.page_id,
              closed: pinned.isClosed(),
              url: pinned.url(),
            }
          : null,
        execution_pin: pin
          ? {
              ...pin,
              page_id: id(active),
              target_id: state?.active_target_id || pin.target_id,
              root_target_id: pin.target_id,
              closed: pinned.isClosed() || active.isClosed(),
              url: active.url(),
            }
          : null,
        owned_page_family: state?.family || [],
        last_handoff: state?.last_handoff || null,
        ...(state ? { page_binding: state } : {}),
        pageCount: pages().length,
        pages: await Promise.all(
          pages().map(async (page) => {
            const ownedEligible = !!(
              state?.family.some((item) => item.target_id === targetIds.get(page)) &&
              (new URL(page.url()).origin === new URL(environment).origin ||
                (page === active && handoff.activeUrlAllowed()))
            );
            const eligible =
              !page.isClosed() && (matchesEnvironmentUrl(page.url(), environment) || ownedEligible);
            let target = null;
            let targetError = null;
            if (eligible) {
              const identity = await bounded(
                targetId(page)
                  .then((value) => ({ value }))
                  .catch((error) => ({ error: error.name })),
                750,
                { error: 'TargetIdentityTimeout' },
              );
              target = identity.value || null;
              targetError = identity.error || null;
            }
            return {
              page_id: id(page),
              url: page.url(),
              pinned: page === active,
              execution_anchor: page === pinned,
              eligible,
              target_id: target,
              target_error: targetError,
              title: await bounded(page.title(), 750, '[title unavailable]'),
            };
          }),
        ),
      };
    },
    async eval({ match, expr }) {
      const page = selected(match);
      const result = await page.evaluate(expr);
      return { url: page.url(), result, page_binding: handoff.describe() };
    },
    // 上传也严格绑定原 target，不通过 URL 猜测另一个同站标签。
    async native_upload(args) {
      const page = selected(args.match);
      if (!uploadHandler) throw Error('native_upload_unavailable');
      return uploadHandler(page, { ...args, browserTargetId: handoff.describe().active_target_id });
    },
    // 操作失败要区分“未派发(false)”与“送达未知(null)”；后者交给 Engine 只读核查。
    async named_preview(args) {
      if (!namedPreviewFactory) throw notDispatched('NAMED_PREVIEW_WORKER_UPGRADE_REQUIRED');
      const fields =
        args.mode === 'arm' ? 'match,mode,policy_id,task_id,version' : 'mode,task_id,version';
      if (
        Object.keys(args).sort().join(',') !== fields ||
        args.version !== 1 ||
        !['arm', 'status', 'flush', 'release'].includes(args.mode) ||
        typeof args.task_id !== 'string' ||
        !/^[\w.-]{1,160}$/.test(args.task_id)
      )
        throw notDispatched('NAMED_PREVIEW_REQUEST_INVALID');
      if (namedPreview && namedPreview.status().task_id !== args.task_id)
        throw notDispatched('NAMED_PREVIEW_TASK_IDENTITY_CHANGED');
      if (args.mode === 'arm') {
        const page = selected(args.match);
        if (namedPreview) {
          if (
            namedPreview.status().policy_id !== args.policy_id ||
            namedPreview.status().source_url_sha256 !==
              crypto.createHash('sha256').update(page.url()).digest('hex')
          )
            throw notDispatched('NAMED_PREVIEW_SCOPE_CHANGED');
          const result = await namedPreview.flush();
          if (result.last_error) throw notDispatched(result.last_error);
          return result;
        }
        namedPreview = await namedPreviewFactory({
          page,
          sourceTargetId: pin.target_id,
          policyId: args.policy_id,
          taskId: args.task_id,
          pinFile,
          browserContextId: (await identifyPage(page)).browser_context_id,
        });
        return namedPreview.status();
      }
      if (!namedPreview) return { version: 1, released: true, active_lease: null };
      if (args.mode === 'status') return namedPreview.status();
      if (args.mode === 'flush') return namedPreview.flush();
      const result = await namedPreview.release();
      if (!result.retained_owned_child) namedPreview = null;
      return result;
    },
    async native_act(args) {
      if (args.page_handoff && (args.named_preview || namedPreview))
        throw notDispatched('NAMED_PREVIEW_RELEASE_REQUIRED_BEFORE_HANDOFF');
      if (args.named_preview) {
        const spec = args.named_preview;
        if (Object.keys(spec).sort().join(',') !== 'policy_id,task_id,version')
          throw notDispatched('NAMED_PREVIEW_REQUEST_INVALID');
        try {
          await this.named_preview({ ...spec, mode: 'arm', match: args.match });
        } catch (error) {
          // 策略、版本和接线均在当前原生点击前检查；不能把明确未派发写成未知。
          error.dispatched = false;
          throw error;
        }
      }
      if (args.page_handoff == null) {
        const receipt = await act(selected(args.match), args);
        if (namedPreview && !namedPreview.status().released) {
          const state = await namedPreview.flush();
          if (state.last_error)
            throw Object.assign(Error(state.last_error), { dispatched: receipt.dispatched });
          return { ...receipt, named_preview: state };
        }
        return receipt;
      }
      if (requireBackground && args.background_required !== true)
        throw notDispatched('BACKGROUND_HANDOFF_POLICY_REQUIRED');
      if (args.operation !== 'click') throw notDispatched('PAGE_HANDOFF_NATIVE_CLICK_REQUIRED');
      if (!handoff) throw notDispatched('execution_tab_closed_or_not_pinned');
      const page = activePage();
      let dispatchStarted = false;
      return attemptHandoff(args, 'new_child', async () => {
        try {
          const receipt = await handoff.runChild(
            args.page_handoff,
            () => {
              dispatchStarted = true;
              return act(page, args);
            },
            crypto.randomUUID(),
            args.handoff_intent_id,
            { background_required: args.background_required === true },
          );
          return { ...receipt, url: activePage().url(), page_binding: handoff.describe() };
        } catch (error) {
          if (!dispatchStarted) error.dispatched = false;
          throw error;
        }
      });
    },
    async page_handoff(args) {
      if (!handoff || args.mode !== 'return_parent')
        throw notDispatched('PAGE_HANDOFF_RETURN_REQUIRED');
      return attemptHandoff(args, 'return_parent', async () => {
        const state = handoff.describe();
        if (args.source_target_id !== state.active_target_id)
          throw notDispatched('PAGE_HANDOFF_SOURCE_MISMATCH');
        const child = state.family.find((item) => item.target_id === state.active_target_id);
        if (!child?.parent_target_id || child.parent_target_id !== args.expected_target_id)
          throw notDispatched('PAGE_HANDOFF_RETURN_TARGET_MISMATCH');
        const receipt = await handoff.returnParent(
          args.expected_target_id,
          crypto.randomUUID(),
          args.handoff_intent_id,
        );
        return { ...receipt, url: activePage().url(), page_binding: handoff.describe() };
      });
    },
    async close_owned_children(args) {
      if (!handoff) throw Error('execution_tab_closed_or_not_pinned');
      if (handoffBusy) throw Error('PAGE_HANDOFF_BUSY');
      handoffBusy = true;
      try {
        return await handoff.closeOwnedChildren(args.targets);
      } finally {
        handoffBusy = false;
      }
    },
    async screenshot_async({
      match,
      file,
      event,
      expectedUrl,
      captureTimeoutMs,
      captureDeadlineMs,
    }) {
      if (shots.busy) return { accepted: false, status: 'dropped_busy' };
      const page = selected(match);
      if (page.url() !== expectedUrl) throw Error('screenshot_identity_mismatch');
      setScreenshotPage(page);
      return shots.enqueue({ file, event, expectedUrl, captureTimeoutMs, captureDeadlineMs });
    },
  };
}
