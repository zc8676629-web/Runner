/** 受信策略显式启用的外域后台任务页；仅复用传入 browser，不连接或激活窗口。 */
import fs from 'node:fs/promises';
import crypto from 'node:crypto';
import { createManagedOriginTabs } from './managed-origin-tabs.mjs';
import { createPinnedOps } from './pinned-session-ops.mjs';
import { ScreenshotQueue } from './screenshot_queue.mjs';

/** 策略仅从进程启动时本机配置加载，RPC 不能增改允许域或路径。 */
export function managedOriginAuthorizer(policy) {
  if (!policy || policy.version !== 1 || !policy.products || Array.isArray(policy.products))
    throw Error('MANAGED_POLICY_INVALID');
  const rules = new Map();
  for (const [product, entries] of Object.entries(policy.products)) {
    if (!/^[a-z][a-z0-9_-]*$/.test(product) || !Array.isArray(entries))
      throw Error('MANAGED_POLICY_INVALID');
    rules.set(
      product,
      entries.map((entry) => {
        const origin = new URL(entry.origin);
        if (
          origin.protocol !== 'https:' ||
          origin.href !== origin.origin + '/' ||
          origin.username ||
          origin.password ||
          typeof entry.path_prefix !== 'string' ||
          !/^\/(?:[A-Za-z0-9_-]+\/)+$/.test(entry.path_prefix) ||
          typeof entry.platform !== 'string' ||
          !entry.platform ||
          (entry.ignored_empty_query_keys !== undefined &&
            (!Array.isArray(entry.ignored_empty_query_keys) ||
              entry.ignored_empty_query_keys.length > 16 ||
              entry.ignored_empty_query_keys.some(
                (key) => typeof key !== 'string' || !/^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(key),
              ))) ||
          (entry.view_state_checkbox_rules !== undefined &&
            (!Array.isArray(entry.view_state_checkbox_rules) ||
              entry.view_state_checkbox_rules.length > 8 ||
              entry.view_state_checkbox_rules.some(
                (rule) =>
                  !rule ||
                  Object.keys(rule).sort().join(',') !== 'exact_label,label_selector' ||
                  typeof rule.label_selector !== 'string' ||
                  !/^label(?:\.[A-Za-z][A-Za-z0-9_-]*)+$/.test(rule.label_selector) ||
                  typeof rule.exact_label !== 'string' ||
                  !rule.exact_label.trim() ||
                  rule.exact_label.length > 80 ||
                  rule.exact_label !== rule.exact_label.replace(/\s+/g, ' ').trim(),
              )))
        )
          throw Error('MANAGED_POLICY_INVALID');
        return Object.freeze({
          origin: origin.origin,
          prefix: entry.path_prefix,
          platform: entry.platform,
          ignoredEmptyQueryKeys: Object.freeze([...(entry.ignored_empty_query_keys || [])]),
          viewStateCheckboxRules: Object.freeze(
            (entry.view_state_checkbox_rules || []).map((rule) => Object.freeze({ ...rule })),
          ),
        });
      }),
    );
  }
  const matchingRules = ({ product_id, url, platform }) => {
    const actual = new URL(url);
    return (rules.get(product_id) || []).filter(
      (rule) =>
        actual.origin === rule.origin &&
        platform === rule.platform &&
        actual.pathname.startsWith(rule.prefix) &&
        /^[A-Za-z0-9_-]+$/.test(actual.pathname.slice(rule.prefix.length)),
    );
  };
  const authorize = (request) => matchingRules(request).length > 0;
  authorize.viewStateCheckboxRules = (request) => {
    const candidates = matchingRules(request);
    return candidates.length
      ? candidates[0].viewStateCheckboxRules.filter((rule) =>
          candidates.every((entry) =>
            entry.viewStateCheckboxRules.some(
              (other) =>
                other.label_selector === rule.label_selector &&
                other.exact_label === rule.exact_label,
            ),
          ),
        )
      : [];
  };
  authorize.normalizeIdentity = (request) => {
    const actual = new URL(request.url);
    const candidates = matchingRules(request);
    // 重叠规则采用共同允许项，不能由宽松规则覆盖更严格的规则。
    const ignored = candidates.length
      ? candidates[0].ignoredEmptyQueryKeys.filter((key) =>
          candidates.every((rule) => rule.ignoredEmptyQueryKeys.includes(key)),
        )
      : [];
    if (!ignored.length || !actual.search) return actual.href;
    const parts = actual.search.slice(1).split('&');
    const kept = parts.filter((part) => {
      const separator = part.indexOf('=');
      const key = separator < 0 ? part : part.slice(0, separator);
      const value = separator < 0 ? '' : part.slice(separator + 1);
      try {
        return !(
          ignored.includes(decodeURIComponent(key.replace(/\+/g, ' '))) &&
          decodeURIComponent(value.replace(/\+/g, ' ')) === ''
        );
      } catch {
        return true;
      }
    });
    if (kept.length !== parts.length) actual.search = kept.length ? '?' + kept.join('&') : '';
    return actual.href;
  };
  return authorize;
}

/** 为每个租约创建独立 pin；根 pin 文件和已有用户页不进入租约拥有关系。 */
export async function createManagedOriginWorker({
  browser,
  policy,
  pinFile,
  rootTargetId,
  inventory,
  outputRoot,
  createOperations = createPinnedOps,
  mappingWaitMs = 5000,
  browserContextId = null,
}) {
  if (!Number.isInteger(mappingWaitMs) || mappingWaitMs < 0 || mappingWaitMs > 5000)
    throw Error('MANAGED_TAB_MAPPING_WAIT_INVALID');
  const authorize = managedOriginAuthorizer(policy);
  const operations = new Map();
  const guardSource = await fs.readFile(
    new URL('./runner_core/entry_guard_page.js', import.meta.url),
    'utf8',
  );
  const inspect = async (id) => (await inventory()).find((row) => row.target_id === id);
  const forTarget = async (id, expectedUrl) => {
    const row = await inspect(id);
    if (!row) throw Error('MANAGED_TAB_TARGET_MISSING');
    const wantedUrl = expectedUrl ?? row.url;
    const checkTarget = async () => {
      const actual = await inspect(id);
      if (!actual || actual.target_id !== id || actual.type !== 'page' || actual.url !== wantedUrl)
        throw Error('MANAGED_TAB_TARGET_CHANGED');
    };
    await checkTarget();
    if (operations.has(id)) return operations.get(id);
    const ops = createOperations({
      browser,
      shots: new ScreenshotQueue({ outputRoot }),
      setScreenshotPage: () => {},
      pinFile: pinFile + '.managed.' + id + '.json',
      environment: new URL(wantedUrl).origin + '/',
      requiredTargetId: id,
      forbiddenTargetIds: [rootTargetId],
    });
    const deadline = Date.now() + mappingWaitMs;
    while (true) {
      await checkTarget();
      try {
        await ops.pin({ expectedTargetId: id, expectedUrl: wantedUrl });
        break;
      } catch (error) {
        // CDP已知新target可能尚未出现在Playwright Page缓存；只等原目标，绝不猜同URL页面。
        if (error.message !== 'original_execution_marker_not_unique:0') throw error;
        await checkTarget();
        const remaining = deadline - Date.now();
        if (remaining <= 0) throw Error('MANAGED_TAB_TARGET_REGISTRATION_TIMEOUT');
        await new Promise((resolve) => setTimeout(resolve, Math.min(100, remaining)));
      }
    }
    await checkTarget();
    operations.set(id, ops);
    return ops;
  };
  const readSafety = async (id, context) => {
    const row = await inspect(id);
    if (!row) throw Error('MANAGED_TAB_TARGET_MISSING');
    const reply = await (
      await forTarget(id, row.url)
    ).eval({
      match: row.url,
      expr:
        '(' +
        guardSource +
        ')(' +
        JSON.stringify({
          operation: 'inspect',
          view_state_checkbox_rules: authorize.viewStateCheckboxRules({ ...context, url: row.url }),
        }) +
        ')',
    });
    return { row, facts: reply.result };
  };
  const safety = async (id, context) => {
    const { row, facts } = await readSafety(id, context);
    return {
      no_unsaved: facts?.safe === true && facts.url === row.url,
      no_pending: facts?.pending === false,
      url: facts?.url,
    };
  };
  const manager = await createManagedOriginTabs({
    ledgerPath: pinFile + '.managed-ledger.json',
    authorize,
    normalizeIdentity: authorize.normalizeIdentity,
    rootTargetId,
    listTargets: async () => (await inventory()).map((row) => row.target_id),
    inspectTarget: inspect,
    createBackground: async (url) => {
      const session = await browser.newBrowserCDPSession();
      try {
        const receipt = await session.send('Target.createTarget', {
          url,
          background: true,
          ...(browserContextId ? { browserContextId } : {}),
        });
        return { target_id: receipt.targetId, created: true, background: true };
      } finally {
        await session.detach();
      }
    },
    inspectCloseSafety: safety,
    inspectFixedSafety: async (id, context) => {
      const row = await inspect(id);
      if (!row) throw Error('MANAGED_TAB_TARGET_MISSING');
      const location = new URL(row.url);
      const base = { origin: location.origin, path: location.pathname };
      try {
        const { row: observed, facts } = await readSafety(id, context);
        if (
          !facts ||
          typeof facts !== 'object' ||
          typeof facts.safe !== 'boolean' ||
          typeof facts.pending !== 'boolean' ||
          typeof facts.url !== 'string'
        )
          return { ...base, inspection_available: false, reason: 'SAFETY_RESULT_INVALID' };
        const dirtyTypes = Object.create(null);
        for (const field of Array.isArray(facts.dirty_fields) ? facts.dirty_fields : []) {
          const tag = String(field.tag || '').toLowerCase();
          const type = String(field.type || '').toLowerCase();
          if (!/^[a-z]{1,24}$/.test(tag) || (type && !/^[a-z][a-z0-9-]{0,23}$/.test(type)))
            continue;
          const key = tag + (type ? ':' + type : '');
          dirtyTypes[key] = (dirtyTypes[key] || 0) + 1;
        }
        const actual = typeof facts.url === 'string' ? new URL(facts.url) : null;
        if (actual && actual.origin !== location.origin)
          return { ...base, inspection_available: false, reason: 'INSPECTION_ORIGIN_CHANGED' };
        return {
          ...base,
          inspection_available: true,
          actual_origin: actual?.origin || null,
          actual_path: actual?.pathname || null,
          url_matches_inventory: facts.url === observed.url,
          epoch: Number.isFinite(facts.epoch) ? facts.epoch : null,
          safe: facts.safe === true,
          dirty: facts.dirty === true,
          pending: facts.pending === true,
          login: facts.login === true,
          document_ready: facts.document_ready === true,
          visible_dialogs: Number.isSafeInteger(facts.visible_dialogs)
            ? facts.visible_dialogs
            : null,
          shadow_scan_complete: facts.shadow_scan_complete === true,
          dirty_control_types: dirtyTypes,
          view_state_checkbox_count: Number.isSafeInteger(facts.view_state_checkbox_count)
            ? facts.view_state_checkbox_count
            : 0,
        };
      } catch (error) {
        const mapping =
          /^original_execution_marker_not_unique:[0-9]+$/.test(error.message || '') ||
          error.message === 'MANAGED_TAB_TARGET_REGISTRATION_TIMEOUT';
        return {
          ...base,
          inspection_available: false,
          reason: mapping ? 'TARGET_PAGE_MAPPING_UNAVAILABLE' : 'FIXED_SAFETY_INSPECTION_FAILED',
        };
      }
    },
    navigateTarget: async (id, sourceUrl, targetUrl, context) => {
      // 目标URL已由租约层授权；派发前再次核对身份和草稿，不扩大普通入口导航权限。
      const row = await inspect(id);
      if (!row || row.url !== sourceUrl) return { dispatched: false };
      const checked = await safety(id, context);
      if (!checked.no_unsaved || !checked.no_pending || checked.url !== sourceUrl)
        return { dispatched: false };
      const ops = await forTarget(id, sourceUrl);
      const result = await ops.eval({
        match: sourceUrl,
        expr: `(() => {
          const checked = (${guardSource})(${JSON.stringify({
            operation: 'inspect',
            view_state_checkbox_rules: authorize.viewStateCheckboxRules({
              ...context,
              url: sourceUrl,
            }),
          })});
          if (location.href !== ${JSON.stringify(sourceUrl)} || !checked.safe || checked.pending) return false;
          location.assign(${JSON.stringify(targetUrl)}); return true; })()`,
      });
      if (result.result !== true) return { dispatched: false };
      // 现有Page的导航仍由同一连接观察，不能因暂未映射而另开同URL页。
      const deadline = Date.now() + 5000;
      while (Date.now() < deadline) {
        const actual = await inspect(id);
        if (actual?.url === targetUrl) {
          await ops.dispose();
          operations.delete(id);
          return { dispatched: true };
        }
        await new Promise((resolve) => setTimeout(resolve, 50));
      }
      return { dispatched: true };
    },
    recoverTarget: async (id, sourceUrl, targetUrl, context) => {
      const row = await inspect(id);
      if (!row || row.url !== sourceUrl) throw Error('MANAGED_TAB_TARGET_CHANGED');
      const reply = await (
        await forTarget(id, sourceUrl)
      ).eval({
        match: sourceUrl,
        expr:
          '(' +
          guardSource +
          ')(' +
          JSON.stringify({
            operation: 'navigate',
            source_url: sourceUrl,
            target_url: targetUrl,
            view_state_checkbox_rules: authorize.viewStateCheckboxRules({
              ...context,
              url: sourceUrl,
            }),
          }) +
          ')',
      });
      if (reply.result?.dispatched !== true) return { dispatched: false };
      // 同一次派发后有界读取同一目标；超时只保留未知状态，不另开页或再次导航。
      const deadline = Date.now() + 5000;
      while (Date.now() < deadline) {
        const actual = await inspect(id);
        if (
          actual &&
          authorize.normalizeIdentity({ ...context, url: actual.url }) ===
            authorize.normalizeIdentity({ ...context, url: targetUrl })
        )
          return { dispatched: true };
        await new Promise((resolve) => setTimeout(resolve, 100));
      }
      return { dispatched: true };
    },
    closeTarget: async (id, context) => {
      const state = await safety(id, context);
      if (!state.no_unsaved || !state.no_pending) throw Error('MANAGED_TAB_CLOSE_NOT_SAFE');
      if (
        context?.expected_url_hash &&
        crypto.createHash('sha256').update(state.url).digest('hex') !== context.expected_url_hash
      )
        throw Error('MANAGED_TAB_CLOSE_CONFIRMATION_CHANGED');
      const session = await browser.newBrowserCDPSession();
      try {
        const actual = await inspect(id);
        if (!actual || actual.target_id !== id || actual.url !== state.url)
          throw Error('MANAGED_TAB_TARGET_CHANGED');
        // 准备CDP会话和读取清单期间用户可能继续编辑；派发关闭前重新读取真实页面状态。
        const latest = await safety(id, context);
        if (!latest.no_unsaved || !latest.no_pending) throw Error('MANAGED_TAB_CLOSE_NOT_SAFE');
        if (latest.url !== actual.url) throw Error('MANAGED_TAB_TARGET_CHANGED');
        if (
          context?.expected_url_hash &&
          crypto.createHash('sha256').update(latest.url).digest('hex') !== context.expected_url_hash
        )
          throw Error('MANAGED_TAB_CLOSE_CONFIRMATION_CHANGED');
        const receipt = await session.send('Target.closeTarget', { targetId: id });
        if (!receipt.success) throw Error('MANAGED_TAB_CLOSE_RECEIPT_UNKNOWN');
        operations.delete(id);
        return { closed: true, target_id: id };
      } finally {
        await session.detach();
      }
    },
    dispatchTarget: async (id, operation, args, expected) => {
      const ops = await forTarget(id, expected.url);
      if (operation === 'status') return { ...(await ops.status()), status: 'connected' };
      return ops[operation](args);
    },
  });
  return manager;
}
