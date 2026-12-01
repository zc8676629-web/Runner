/** 单连接的标签池：持久化最多三个任务租约，按 scope 路由独立 Page 操作。 */
import fs from 'node:fs/promises';
import crypto from 'node:crypto';
import { matchesEnvironmentUrl, validateEnvironmentUrl } from './pinned-session-ops.mjs';

const validId = (value) => typeof value === 'string' && /^[\w.-]{1,160}$/.test(value);
const failure = (message) => Object.assign(Error(message), { dispatched: false });

/** 创建可恢复的标签池；工厂复用已有 browser，绝不建立连接或打开标签。 */
export async function createTaskTabPool({
  file,
  environment,
  inventory,
  createOperations,
  isReady = async () => true,
  readinessTimeoutMs = 1000,
}) {
  if (!Number.isInteger(readinessTimeoutMs) || readinessTimeoutMs < 10 || readinessTimeoutMs > 5000)
    throw failure('invalid_readiness_timeout');
  environment = validateEnvironmentUrl(environment);
  let state = { pool_id: null, target_ids: [], leases: {}, completed: {} };
  try {
    state = JSON.parse(await fs.readFile(file, 'utf8'));
    if (validateEnvironmentUrl(state.environment) !== environment)
      throw failure('pool_environment_conflict');
    if (
      !Array.isArray(state.target_ids) ||
      state.target_ids.length > 3 ||
      new Set(state.target_ids).size !== state.target_ids.length ||
      !state.target_ids.every(validId) ||
      !validId(state.pool_id) ||
      !state.leases ||
      typeof state.leases !== 'object' ||
      Array.isArray(state.leases)
    )
      throw failure('saved_task_pool_invalid');
    const tasks = new Set();
    const leaseIds = new Set();
    for (const [target, lease] of Object.entries(state.leases)) {
      if (
        !state.target_ids.includes(target) ||
        !lease ||
        !['pool_id', 'task_id', 'target_id', 'lease_id'].every((key) => validId(lease[key])) ||
        lease.pool_id !== state.pool_id ||
        lease.target_id !== target ||
        tasks.has(lease.task_id) ||
        leaseIds.has(lease.lease_id)
      )
        throw failure('saved_task_pool_invalid');
      tasks.add(lease.task_id);
      leaseIds.add(lease.lease_id);
    }
    if (state.completed && (typeof state.completed !== 'object' || Array.isArray(state.completed)))
      throw failure('saved_task_pool_invalid');
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  state.completed ||= {};
  const instances = new Map();
  const initializing = new Map();
  const busy = new Set();
  const readinessProbes = new Map();
  const readReady = async (target) => {
    // 挂起的 renderer 只能占用自己的检查。重复 status/acquire 复用同一检查，
    // 不叠加 CDP 请求；检查超时不释放租约、不重连，也不影响其他槽位。
    const cached = readinessProbes.get(target);
    if (cached?.completedAt !== undefined && performance.now() - cached.completedAt > 1000)
      readinessProbes.delete(target);
    if (!readinessProbes.has(target)) {
      const entry = {};
      const complete = (ready) => {
        entry.result = {
          ready: ready === true,
          reason: ready === true ? 'ready' : 'target_not_ready',
        };
        entry.completedAt = performance.now();
        return entry.result;
      };
      entry.promise = Promise.resolve()
        .then(() => isReady(target))
        .then(complete, () => complete(false));
      readinessProbes.set(target, entry);
    }
    const entry = readinessProbes.get(target);
    // 晚于单次预算完成的检查保留一秒供下轮使用，否则稳定但稍慢的页面会永久饿死。
    // 目标可用性、租约和业务前置条件仍在领取及每次动作时重新核验。
    if (entry.result) return entry.result;
    let timeout;
    try {
      return await Promise.race([
        entry.promise,
        new Promise((resolve) => {
          timeout = setTimeout(
            () => resolve({ ready: false, reason: 'target_readiness_timeout' }),
            readinessTimeoutMs,
          );
        }),
      ]);
    } finally {
      clearTimeout(timeout);
    }
  };
  let control = Promise.resolve();
  const serial = (fn) => {
    const pending = control.then(fn);
    control = pending.catch(() => {});
    return pending;
  };
  const save = async () => {
    const temp = file + '.tmp';
    await fs.writeFile(temp, JSON.stringify({ ...state, environment }, null, 2), { mode: 0o600 });
    await fs.rename(temp, file);
  };
  const scopeKey = (scope) => {
    if (
      !scope ||
      !['pool_id', 'task_id', 'target_id', 'lease_id'].every((key) => validId(scope[key]))
    )
      throw failure('task_scope_required');
    if (scope.pool_id !== state.pool_id) throw failure('task_pool_mismatch');
    const lease = state.leases[scope.target_id];
    if (!lease || ['task_id', 'target_id', 'lease_id'].some((key) => lease[key] !== scope[key]))
      throw failure('task_lease_mismatch');
    return scope.target_id;
  };
  const rows = async () => (await inventory()).targets;
  const available = (row) => row?.type === 'page' && matchesEnvironmentUrl(row.url, environment);
  const operationsFor = async (scope) => {
    const key = scopeKey(scope);
    if (!instances.has(key)) {
      if (!initializing.has(key)) {
        const pending = Promise.resolve().then(async () => {
          const operations = await createOperations(
            scope,
            file + '.' + crypto.createHash('sha256').update(scope.lease_id).digest('hex') + '.pin',
            state.target_ids.filter((target) => target !== scope.target_id),
          );
          instances.set(key, operations);
          return operations;
        });
        initializing.set(key, pending);
      }
      try {
        await initializing.get(key);
      } finally {
        initializing.delete(key);
      }
    }
    return instances.get(key);
  };
  return {
    hasLeases: () => Object.keys(state.leases).length > 0,
    isConfigured: () => state.target_ids.length > 0,
    /** 配置不创建页面；只有无活动租约时才能更换池。 */
    configure_pool(args) {
      return serial(async () => {
        const { pool_id, target_ids } = args;
        if (args.environment && validateEnvironmentUrl(args.environment) !== environment)
          throw failure('pool_environment_conflict');
        if (
          !validId(pool_id) ||
          !Array.isArray(target_ids) ||
          target_ids.length > 3 ||
          new Set(target_ids).size !== target_ids.length ||
          !target_ids.every(validId)
        )
          throw failure('invalid_task_pool');
        if (
          state.pool_id === pool_id &&
          JSON.stringify(state.target_ids) === JSON.stringify(target_ids)
        )
          return { pool_id, target_ids };
        if (Object.keys(state.leases).length) throw failure('task_pool_leased');
        const targets = await rows();
        if (target_ids.some((id) => !available(targets.find((row) => row.target_id === id))))
          throw failure('pool_target_unavailable');
        state = { pool_id, target_ids: [...target_ids], leases: {}, completed: {} };
        instances.clear();
        await save();
        return { pool_id, target_ids };
      });
    },
    /** 只读报告空闲目标；关闭或离开环境的页不再分派。 */
    async pool_status() {
      const targets = await rows();
      return {
        pool_id: state.pool_id,
        maximum: 3,
        slots: await Promise.all(
          state.target_ids.map(async (target_id) => {
            const row = targets.find((item) => item.target_id === target_id);
            const lease = state.leases[target_id] || null;
            let readiness = { ready: false, reason: 'target_not_ready' };
            if (available(row) && !lease) {
              readiness = await readReady(target_id);
            }
            return {
              target_id,
              ready: readiness.ready,
              available: available(row),
              lease,
              reason: lease ? 'leased' : readiness.reason,
              busy: busy.has(target_id),
            };
          }),
        ),
      };
    },
    /** 同一个租约可幂等恢复；不同任务不能抢占已有租约。 */
    acquire_task(scope) {
      return serial(async () => {
        if (
          !scope ||
          !['pool_id', 'task_id', 'target_id', 'lease_id'].every((key) => validId(scope[key]))
        )
          throw failure('task_scope_required');
        if (scope.pool_id !== state.pool_id || !state.target_ids.includes(scope.target_id))
          throw failure('task_pool_mismatch');
        const old = state.leases[scope.target_id];
        if (old) {
          scopeKey(scope);
          const targets = await rows();
          if (!available(targets.find((row) => row.target_id === scope.target_id)))
            throw failure('pool_target_unavailable');
          await operationsFor(scope);
          return { task_scope: { ...scope }, acquired: true };
        }
        if (state.completed[scope.lease_id]) throw failure('task_lease_completed');
        if (Object.values(state.leases).some((lease) => lease.task_id === scope.task_id))
          throw failure('task_already_leased');
        const targets = await rows();
        if (!available(targets.find((row) => row.target_id === scope.target_id)))
          throw failure('pool_target_unavailable');
        if (!(await readReady(scope.target_id)).ready) throw failure('pool_target_not_ready');
        // 先持久化占用；随后 pin 失败也不能让别的任务接管未知状态。
        state.leases[scope.target_id] = { ...scope };
        await save();
        await operationsFor(scope);
        return { task_scope: { ...scope }, acquired: true };
      });
    },
    /** 仅确认完成且没有在途请求的任务可以释放；失败任务保留原租约。 */
    release_task(args) {
      return serial(async () => {
        const scope = args.task_scope || args;
        const completed = state.completed[scope?.lease_id];
        if (
          completed &&
          ['pool_id', 'task_id', 'target_id', 'lease_id'].every(
            (key) => completed[key] === scope[key],
          )
        )
          return { released: true, target_id: scope.target_id, repeated: true };
        const key = scopeKey(scope);
        if (args.completed !== true) throw failure('task_release_not_safe');
        if (busy.has(key))
          return { released: false, reason: 'task_release_not_safe', target_id: key };
        const operations = instances.get(key);
        if (operations?.isBusy?.())
          return { released: false, reason: 'task_release_not_safe', target_id: key };
        delete state.leases[key];
        state.completed[scope.lease_id] = { ...scope };
        // 已完成回执按池保存，队列恢复可安全重复归还而不重放业务操作。
        await save();
        instances.delete(key);
        await operations?.dispose?.();
        return { released: true, target_id: key };
      });
    },
    /** 不修改全局 pin；同任务的在途请求互斥，不同标签可同时等待。 */
    async dispatch(scope, op, args) {
      const key = scopeKey(scope);
      if (busy.has(key)) throw failure('task_tab_busy');
      busy.add(key);
      try {
        const operations = await operationsFor(scope);
        if (op === 'pin') throw failure('task_rebinding_forbidden');
        if (!operations[op]) throw failure('unsupported_task_operation');
        return await operations[op](args);
      } finally {
        busy.delete(key);
      }
    },
  };
}
