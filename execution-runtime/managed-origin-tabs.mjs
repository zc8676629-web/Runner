/**
 * 外域任务页租约原语：只管理可信调用方明确创建的后台目标，不连接或激活浏览器。
 * worker 注入可信产品策略和现有连接操作；任务状态持久化后才能派发创建、恢复或关闭。
 */
import crypto from 'node:crypto';
import fs from 'node:fs/promises';

const hash = (value) => crypto.createHash('sha256').update(value).digest('hex');
const validId = (value) => typeof value === 'string' && /^[\w.-]{1,160}$/.test(value);
const fail = (reason) => Object.assign(Error(reason), { dispatched: false });
const unknown = (reason) => Object.assign(Error(reason), { dispatched: null });

/** 创建带持久意图和未知回执保护的独立租约管理器。 */
export async function createManagedOriginTabs({
  ledgerPath,
  authorize,
  listTargets,
  createBackground,
  inspectTarget,
  inspectCloseSafety,
  closeTarget,
  dispatchTarget,
  recoverTarget = null,
  navigateTarget = null,
  inspectFixedSafety = null,
  normalizeIdentity = ({ url }) => new URL(url).href,
  rootTargetId,
}) {
  if (
    !validId(rootTargetId) ||
    !ledgerPath ||
    [
      authorize,
      listTargets,
      createBackground,
      inspectTarget,
      inspectCloseSafety,
      closeTarget,
      dispatchTarget,
    ].some((fn) => typeof fn !== 'function')
  )
    throw fail('MANAGED_TAB_CONFIG_INVALID');
  let ledger;
  const reload = async () => {
    try {
      ledger = JSON.parse(await fs.readFile(ledgerPath, 'utf8'));
      if (
        ledger.version !== 1 ||
        ledger.root_target_id !== rootTargetId ||
        !ledger.leases ||
        typeof ledger.leases !== 'object' ||
        Array.isArray(ledger.leases)
      )
        throw fail('MANAGED_TAB_LEDGER_INVALID');
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
      ledger = { version: 1, root_target_id: rootTargetId, leases: {} };
    }
  };
  await reload();
  const identityHash = (lease, url) =>
    hash(
      normalizeIdentity({
        product_id: lease.product_id,
        platform: lease.platform,
        url,
      }),
    );
  let serial = Promise.resolve();
  const exclusive = (operation) => {
    const next = serial.then(async () => {
      let lock;
      try {
        // 跨实例排他；崩溃后锁文件保留，人工核对未知派发前不自动破锁。
        lock = await fs.open(ledgerPath + '.lock', 'wx', 0o600);
      } catch (error) {
        if (error.code === 'EEXIST') throw fail('MANAGED_TAB_LOCK_BUSY');
        throw error;
      }
      try {
        await reload();
        return await operation();
      } finally {
        await lock.close();
        await fs.rm(ledgerPath + '.lock', { force: true });
      }
    });
    serial = next.catch(() => {});
    return next;
  };
  const save = async () => {
    const temp = ledgerPath + '.' + crypto.randomUUID() + '.tmp';
    try {
      await fs.writeFile(temp, JSON.stringify(ledger), { mode: 0o600, flag: 'wx' });
      await fs.rename(temp, ledgerPath);
    } finally {
      await fs.rm(temp, { force: true });
    }
  };
  const get = (scope) => {
    if (!scope || !validId(scope.lease_id) || !validId(scope.task_id))
      throw fail('MANAGED_TAB_SCOPE_REQUIRED');
    const lease = ledger.leases[scope.lease_id];
    if (!lease || lease.task_id !== scope.task_id) throw fail('MANAGED_TAB_SCOPE_MISMATCH');
    return lease;
  };
  const verifyTarget = async (lease, scope) => {
    if (lease.state !== 'ready' || !validId(lease.target_id) || lease.target_id === rootTargetId)
      throw fail('MANAGED_TAB_NOT_READY');
    const actual = await inspectTarget(lease.target_id);
    if (
      !actual ||
      actual.target_id !== lease.target_id ||
      actual.type !== 'page' ||
      typeof actual.url !== 'string' ||
      identityHash(lease, actual.url) !== lease.url_hash
    )
      throw fail('MANAGED_TAB_TARGET_CHANGED');
    if (
      (await authorize({
        product_id: lease.product_id,
        url: actual.url,
        platform: lease.platform,
        scope,
      })) !== true
    )
      throw fail('MANAGED_TAB_POLICY_CHANGED');
    return actual;
  };
  return {
    /** 调用方的 authorize 必须来自可信产品配置，不得相信请求方传入的域白名单。 */
    acquire(scope, request) {
      return exclusive(async () => {
        if (
          !scope ||
          !validId(scope.lease_id) ||
          !validId(scope.task_id) ||
          !request ||
          typeof request.url !== 'string' ||
          !validId(request.product_id) ||
          (request.platform !== undefined &&
            (typeof request.platform !== 'string' ||
              !request.platform ||
              request.platform.length > 64))
        )
          throw fail('MANAGED_TAB_REQUEST_INVALID');
        let parsed;
        try {
          parsed = new URL(request.url);
        } catch {
          throw fail('MANAGED_TAB_URL_INVALID');
        }
        if (
          parsed.protocol !== 'https:' ||
          parsed.username ||
          parsed.password ||
          parsed.hash ||
          /%2f|%5c/i.test(parsed.pathname) ||
          (await authorize({
            product_id: request.product_id,
            url: parsed.href,
            platform: request.platform,
            scope,
          })) !== true
        )
          throw fail('MANAGED_TAB_URL_FORBIDDEN');
        const urlHash = identityHash(request, parsed.href);
        const old = ledger.leases[scope.lease_id];
        if (old) {
          if (
            old.task_id !== scope.task_id ||
            old.url_hash !== urlHash ||
            old.product_id !== request.product_id ||
            old.platform !== request.platform
          )
            throw fail('MANAGED_TAB_SCOPE_MISMATCH');
          if (old.state !== 'ready') throw fail('MANAGED_TAB_PREVIOUS_DISPATCH_UNRESOLVED');
          await verifyTarget(old, scope);
          return { target_id: old.target_id, created: true, recovered: true };
        }
        if (
          Object.values(ledger.leases).some(
            (item) => item.task_id === scope.task_id && item.state !== 'closed',
          )
        )
          throw fail('MANAGED_TAB_TASK_ALREADY_LEASED');
        if (Object.values(ledger.leases).filter((item) => item.state !== 'closed').length >= 3)
          throw fail('MANAGED_TAB_LIMIT_REACHED');
        const targetsBefore = await listTargets();
        if (!Array.isArray(targetsBefore) || !targetsBefore.every(validId))
          throw fail('MANAGED_TAB_INVENTORY_UNAVAILABLE');
        const lease = {
          task_id: scope.task_id,
          product_id: request.product_id,
          platform: request.platform,
          origin: parsed.origin,
          url_hash: urlHash,
          state: 'creating',
        };
        ledger.leases[scope.lease_id] = lease;
        await save();
        // 创建结果未知时保留 creating，重试不能再调用创建或猜测同 URL 用户页。
        let receipt;
        try {
          receipt = await createBackground(parsed.href);
        } catch {
          throw unknown('MANAGED_TAB_CREATE_RECEIPT_UNKNOWN');
        }
        if (
          !receipt ||
          receipt.created !== true ||
          receipt.background !== true ||
          !validId(receipt.target_id) ||
          receipt.target_id === rootTargetId ||
          targetsBefore.includes(receipt.target_id)
        )
          throw unknown('MANAGED_TAB_CREATE_RECEIPT_UNKNOWN');
        lease.target_id = receipt.target_id;
        lease.state = 'ready';
        try {
          await save();
        } catch (error) {
          // 目标已创建但持久回执未知，进程内也必须停在不可重放状态。
          lease.state = 'creating';
          throw error;
        }
        await verifyTarget(lease, scope);
        return { target_id: lease.target_id, created: true, recovered: false };
      });
    },
    /** 对同一自建目标安全同步到受信策略允许的新URL，未知派发不重放。 */
    navigate(scope, url) {
      return exclusive(async () => {
        if (typeof navigateTarget !== 'function') throw fail('MANAGED_TAB_NAVIGATE_UNAVAILABLE');
        const lease = get(scope);
        const current = await verifyTarget(lease, scope);
        let destination;
        try {
          destination = new URL(url);
        } catch {
          throw fail('MANAGED_TAB_URL_INVALID');
        }
        if (
          destination.protocol !== 'https:' ||
          destination.username ||
          destination.password ||
          destination.hash ||
          /%2f|%5c/i.test(destination.pathname) ||
          !(await authorize({
            product_id: lease.product_id,
            platform: lease.platform,
            url: destination.href,
            scope,
          }))
        )
          throw fail('MANAGED_TAB_URL_FORBIDDEN');
        if (identityHash(lease, destination.href) === lease.url_hash)
          return { target_id: lease.target_id, navigated: false };
        const context = { product_id: lease.product_id, platform: lease.platform };
        const safety = await inspectCloseSafety(lease.target_id, context);
        if (!safety?.no_unsaved || !safety?.no_pending) throw fail('MANAGED_TAB_NAVIGATE_NOT_SAFE');
        lease.state = 'navigating';
        lease.pending_url_hash = identityHash(lease, destination.href);
        await save();
        let receipt;
        try {
          receipt = await navigateTarget(lease.target_id, current.url, destination.href, context);
        } catch {
          throw unknown('MANAGED_TAB_NAVIGATE_RECEIPT_UNKNOWN');
        }
        if (receipt?.dispatched === false) {
          lease.state = 'ready';
          delete lease.pending_url_hash;
          await save();
          throw fail('MANAGED_TAB_NAVIGATE_NOT_DISPATCHED');
        }
        const actual = await inspectTarget(lease.target_id);
        if (
          receipt?.dispatched !== true ||
          actual?.target_id !== lease.target_id ||
          actual.type !== 'page' ||
          identityHash(lease, actual.url) !== lease.pending_url_hash
        )
          throw unknown('MANAGED_TAB_NAVIGATE_RECEIPT_UNKNOWN');
        lease.origin = destination.origin;
        lease.url_hash = lease.pending_url_hash;
        delete lease.pending_url_hash;
        lease.state = 'ready';
        await save();
        return { target_id: lease.target_id, navigated: true };
      });
    },
    dispatch(scope, operation, args) {
      return exclusive(async () => {
        // 上传、下载、任意关闭和页面交接都不属于该原语的可执行表。
        if (!['status', 'eval', 'native_act'].includes(operation))
          throw fail('MANAGED_TAB_OPERATION_FORBIDDEN');
        const lease = get(scope);
        const actual = await verifyTarget(lease, scope);
        return dispatchTarget(lease.target_id, operation, args, actual);
      });
    },
    release(scope) {
      return exclusive(async () => {
        const lease = get(scope);
        if (lease.state === 'closed') return { closed: true, repeated: true };
        await verifyTarget(lease, scope);
        const context = { product_id: lease.product_id, platform: lease.platform };
        const safety = await inspectCloseSafety(lease.target_id, context);
        if (!safety || safety.no_unsaved !== true || safety.no_pending !== true)
          throw fail('MANAGED_TAB_CLOSE_NOT_SAFE');
        lease.state = 'closing';
        await save();
        // 关闭未知时保留 closing，不能第二次派发或关闭其他同 URL 标签。
        let receipt;
        try {
          receipt = await closeTarget(lease.target_id, context);
        } catch {
          throw unknown('MANAGED_TAB_CLOSE_RECEIPT_UNKNOWN');
        }
        if (!receipt || receipt.closed !== true || receipt.target_id !== lease.target_id)
          throw unknown('MANAGED_TAB_CLOSE_RECEIPT_UNKNOWN');
        lease.state = 'closed';
        await save();
        return { closed: true, repeated: false };
      });
    },
    /** 显式确认当前完整URL哈希后，只安全回收同origin的自建漂移页；不授予该页业务操作。 */
    releaseRedirected(scope, expectedUrlHash) {
      return exclusive(async () => {
        const lease = get(scope);
        if (typeof expectedUrlHash !== 'string' || !/^[a-f0-9]{64}$/.test(expectedUrlHash))
          throw fail('MANAGED_TAB_CLOSE_CONFIRMATION_INVALID');
        if (lease.state === 'closed' && lease.close_confirmation_hash === expectedUrlHash)
          return { closed: true, repeated: true };
        if (
          lease.state !== 'ready' ||
          !validId(lease.target_id) ||
          lease.target_id === rootTargetId
        )
          throw fail('MANAGED_TAB_NOT_READY');
        const current = await inspectTarget(lease.target_id);
        if (
          !current ||
          current.type !== 'page' ||
          current.target_id !== lease.target_id ||
          new URL(current.url).origin !== lease.origin ||
          hash(current.url) !== expectedUrlHash
        )
          throw fail('MANAGED_TAB_CLOSE_CONFIRMATION_CHANGED');
        const context = {
          product_id: lease.product_id,
          platform: lease.platform,
          expected_url_hash: expectedUrlHash,
        };
        const safety = await inspectCloseSafety(lease.target_id, context);
        if (!safety || safety.no_unsaved !== true || safety.no_pending !== true)
          throw fail('MANAGED_TAB_CLOSE_NOT_SAFE');
        lease.state = 'closing';
        lease.close_confirmation_hash = expectedUrlHash;
        await save();
        let receipt;
        try {
          receipt = await closeTarget(lease.target_id, context);
        } catch {
          throw unknown('MANAGED_TAB_CLOSE_RECEIPT_UNKNOWN');
        }
        if (!receipt || receipt.closed !== true || receipt.target_id !== lease.target_id)
          throw unknown('MANAGED_TAB_CLOSE_RECEIPT_UNKNOWN');
        lease.state = 'closed';
        await save();
        return { closed: true, repeated: false };
      });
    },
    /** 明确请求才恢复自建页到首次批准的完整URL；未知派发仅核查，永不重复导航。 */
    recover(scope, url) {
      return exclusive(async () => {
        const lease = get(scope);
        let destination;
        try {
          destination = new URL(url);
        } catch {
          throw fail('MANAGED_TAB_RECOVERY_URL_INVALID');
        }
        if (
          typeof url !== 'string' ||
          identityHash(lease, destination.href) !== lease.url_hash ||
          lease.state !== 'ready' ||
          !validId(lease.target_id) ||
          lease.target_id === rootTargetId ||
          destination.origin !== lease.origin ||
          destination.username ||
          destination.password ||
          destination.hash
        )
          throw fail('MANAGED_TAB_RECOVERY_URL_FORBIDDEN');
        if (
          (await authorize({
            product_id: lease.product_id,
            platform: lease.platform,
            url: destination.href,
            scope,
          })) !== true
        )
          throw fail('MANAGED_TAB_POLICY_CHANGED');
        const current = await inspectTarget(lease.target_id);
        if (
          !current ||
          current.type !== 'page' ||
          current.target_id !== lease.target_id ||
          new URL(current.url).origin !== lease.origin
        )
          throw fail('MANAGED_TAB_RECOVERY_TARGET_CHANGED');
        if (identityHash(lease, current.url) === lease.url_hash) {
          if (lease.recovery) {
            lease.recovery.state = 'confirmed';
            await save();
          }
          return { recovered: true, dispatched: false, target_id: lease.target_id };
        }
        if (lease.recovery) throw fail('MANAGED_TAB_RECOVERY_PREVIOUS_DISPATCH_UNRESOLVED');
        if (typeof recoverTarget !== 'function') throw fail('MANAGED_TAB_RECOVERY_UNAVAILABLE');
        const safety = await inspectCloseSafety(lease.target_id, {
          product_id: lease.product_id,
          platform: lease.platform,
        });
        if (!safety || safety.no_unsaved !== true || safety.no_pending !== true)
          throw fail('MANAGED_TAB_RECOVERY_NOT_SAFE');
        lease.recovery = { state: 'armed', source_url_hash: hash(current.url) };
        await save();
        let receipt;
        try {
          receipt = await recoverTarget(lease.target_id, current.url, destination.href, {
            product_id: lease.product_id,
            platform: lease.platform,
          });
        } catch {
          throw unknown('MANAGED_TAB_RECOVERY_RECEIPT_UNKNOWN');
        }
        if (!receipt || receipt.dispatched !== true)
          throw unknown('MANAGED_TAB_RECOVERY_RECEIPT_UNKNOWN');
        const actual = await inspectTarget(lease.target_id);
        if (
          !actual ||
          actual.target_id !== lease.target_id ||
          actual.type !== 'page' ||
          identityHash(lease, actual.url) !== lease.url_hash
        )
          throw unknown('MANAGED_TAB_RECOVERY_UNRESOLVED');
        lease.recovery.state = 'confirmed';
        await save();
        return { recovered: true, dispatched: true, target_id: lease.target_id };
      });
    },
    /** 漂移页固定诊断仍只访问本租约自建target，不提供调用者脚本或业务操作入口。 */
    inspect(scope) {
      return exclusive(async () => {
        const lease = get(scope);
        if (
          !['ready', 'closing'].includes(lease.state) ||
          !validId(lease.target_id) ||
          lease.target_id === rootTargetId ||
          typeof inspectFixedSafety !== 'function'
        )
          throw fail('MANAGED_TAB_INSPECTION_UNAVAILABLE');
        const current = await inspectTarget(lease.target_id);
        if (
          !current ||
          current.type !== 'page' ||
          current.target_id !== lease.target_id ||
          new URL(current.url).origin !== lease.origin
        )
          throw fail('MANAGED_TAB_INSPECTION_TARGET_CHANGED');
        return {
          owned: true,
          target_id: lease.target_id,
          root_target_id: rootTargetId,
          lease_state: lease.state,
          current_url_hash: hash(current.url),
          ...(await inspectFixedSafety(lease.target_id, {
            product_id: lease.product_id,
            platform: lease.platform,
          })),
        };
      });
    },
    /** 只读核对创建意图是否真正落盘；缺租约不等于存在待回收的子页。 */
    lookup(scope) {
      return exclusive(async () => {
        if (!scope || !validId(scope.lease_id) || !validId(scope.task_id))
          throw fail('MANAGED_TAB_SCOPE_REQUIRED');
        const lease = ledger.leases[scope.lease_id];
        if (!lease) return { state: 'absent', target_id: null };
        if (lease.task_id !== scope.task_id) throw fail('MANAGED_TAB_SCOPE_MISMATCH');
        return { state: lease.state, target_id: lease.target_id || null };
      });
    },
    /** 返回实际复核过的租约目标身份；调用方不能用期望URL替代观察值。 */
    binding(scope) {
      return exclusive(async () => {
        const lease = get(scope);
        const actual = await verifyTarget(lease, scope);
        return { target_id: lease.target_id, url: actual.url };
      });
    },
    /** 仅观察原自建target是否仍存在，不搜索相同URL的其它页面。 */
    presence(scope) {
      return exclusive(async () => {
        const lease = get(scope);
        const actual = lease.target_id ? await inspectTarget(lease.target_id) : null;
        if (actual && lease.state === 'ready') {
          if (
            actual.target_id !== lease.target_id ||
            actual.type !== 'page' ||
            identityHash(lease, actual.url) !== lease.url_hash
          )
            throw fail('MANAGED_TAB_TARGET_CHANGED');
          if (
            !(await authorize({
              product_id: lease.product_id,
              platform: lease.platform,
              url: actual.url,
              scope,
            }))
          )
            throw fail('MANAGED_TAB_POLICY_CHANGED');
        }
        if (!actual && lease.state === 'ready') {
          lease.state = 'closed';
          lease.externally_closed = true;
          await save();
        }
        return { target_present: !!actual, target_id: lease.target_id || null };
      });
    },
    status(scope) {
      return exclusive(async () => {
        const lease = get(scope);
        return {
          state: lease.state,
          target_id: lease.target_id || null,
          origin: lease.origin,
          ...(lease.recovery ? { recovery_state: lease.recovery.state } : {}),
        };
      });
    },
  };
}
