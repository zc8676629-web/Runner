/** 版本化命名预览句柄：仅接管受信窗口名，复用外域租约后台创建/同步/回收。 */
import crypto from 'node:crypto';

/** 启动配置是权限来源；动作只能引用policy_id，不能增加域、路径或窗口名。 */
export function validateNamedPreviewPolicy(raw) {
  const invalid = () => {
    throw Error('NAMED_PREVIEW_POLICY_INVALID');
  };
  if (
    !raw ||
    raw.version !== 1 ||
    !/^[a-z][a-z0-9_-]*$/.test(raw.product_id) ||
    !raw.policies ||
    Array.isArray(raw.policies)
  )
    invalid();
  for (const [id, p] of Object.entries(raw.policies)) {
    if (
      !/^[\w.-]{1,100}$/.test(id) ||
      p.version !== 1 ||
      !/^[A-Za-z][\w.-]{0,100}$/.test(p.window_name) ||
      !Array.isArray(p.allowed_features) ||
      !p.allowed_features.length ||
      p.allowed_features.length > 4 ||
      p.allowed_features.some((x) => typeof x !== 'string' || x.length > 256) ||
      !p.source_script ||
      !/^\/[A-Za-z0-9_./-]+\.js$/.test(p.source_script.path) ||
      p.source_script.path.includes('..') ||
      !/^[a-f0-9]{64}$/.test(p.source_script.sha256) ||
      !Array.isArray(p.targets) ||
      !p.targets.length ||
      p.targets.length > 8
    )
      invalid();
    const source = new URL(p.source_origin);
    if (
      source.protocol !== 'https:' ||
      source.origin !== p.source_origin ||
      typeof p.source_path_prefix !== 'string' ||
      !p.source_path_prefix.startsWith('/') ||
      p.source_path_prefix.includes('..')
    )
      invalid();
    for (const t of p.targets) {
      const origin = new URL(t.origin);
      if (
        origin.protocol !== 'https:' ||
        origin.origin !== t.origin ||
        typeof t.platform !== 'string' ||
        !t.platform ||
        typeof t.path_prefix !== 'string' ||
        !/^\/(?:[A-Za-z0-9_-]+\/)+$/.test(t.path_prefix)
      )
        invalid();
    }
  }
  return JSON.parse(JSON.stringify(raw));
}

/** 浏览器内受控Window子集；不修改文件选择、下载、其它窗口或原生focus函数。 */
export function namedPreviewHook(args) {
  const key = '__runnerNamedPreviewV1';
  if (args.op === 'install') {
    if (window[key]) throw Error('NAMED_PREVIEW_HOOK_BUSY_OR_UNKNOWN_VERSION');
    if (window.__runnerPopupCapture) throw Error('NAMED_PREVIEW_OTHER_CAPTURE_BUSY');
    const original = window.open;
    const state = {
      version: 1,
      token: args.token,
      source: location.href,
      policy: args.policy,
      scope: {
        policy_id: args.policy_id,
        task_id: args.task_id,
        source_target_id: args.source_target_id,
      },
      queue: [],
      sequence: 0,
      generation: 0,
      current: null,
      error: null,
      focus_suppressed: 0,
      last_acked: 0,
      released: false,
    };
    const fail = (reason) => {
      state.error = reason;
      throw Error(reason);
    };
    const check = () => {
      if (location.href !== state.source) fail('NAMED_PREVIEW_SOURCE_IDENTITY_CHANGED');
      if (window.open !== capture) fail('NAMED_PREVIEW_HOOK_REPLACED');
      if (state.error) throw Error(state.error);
    };
    const enqueue = (command) => state.queue.push({ sequence: ++state.sequence, ...command });
    const capture = function (url, name, features = '') {
      if (name !== state.policy.window_name) return original.apply(this, arguments);
      check();
      const actual = new URL(String(url), location.href);
      const allowed =
        !actual.username &&
        !actual.password &&
        !actual.search &&
        !actual.hash &&
        !/%2f|%5c/i.test(actual.pathname) &&
        state.policy.targets.some(
          (t) =>
            actual.origin === t.origin &&
            actual.pathname.startsWith(t.path_prefix) &&
            /^[A-Za-z0-9_-]{1,160}$/.test(actual.pathname.slice(t.path_prefix.length)),
        );
      if (!allowed || !state.policy.allowed_features.includes(String(features)))
        return fail('NAMED_PREVIEW_URL_OR_FEATURES_FORBIDDEN');
      if (!state.current || state.current.closed) {
        const handle = {
          generation: ++state.generation,
          closed: false,
          pending: true,
          binding: null,
        };
        // 仅支持已声明的Window API子集；未知API不能静默模拟为真实WindowProxy。
        const facade = Object.freeze({
          get closed() {
            return handle.closed;
          },
          focus() {
            if (handle.closed || state.released) return;
            check();
            state.focus_suppressed++;
          },
          close() {
            if (handle.closed || state.released) return;
            check();
            if (!handle.closed) {
              handle.pending = true;
              enqueue({ op: 'close', generation: handle.generation });
            }
          },
        });
        state.current = handle;
        handle.facade = facade;
      }
      state.current.pending = true;
      enqueue({ op: 'open', generation: state.current.generation, url: actual.href });
      return state.current.facade;
    };
    window.open = capture;
    if (window.open !== capture) throw Error('NAMED_PREVIEW_HOOK_UNSUPPORTED');
    window[key] = { state, capture, original };
    return { installed: true, version: 1 };
  }
  const active = window[key];
  if (!active || active.state.version !== 1 || active.state.token !== args.token)
    throw Error('NAMED_PREVIEW_HOOK_SCOPE_MISMATCH');
  if (window.open !== active.capture) throw Error('NAMED_PREVIEW_HOOK_REPLACED');
  const state = active.state;
  if (args.op === 'poll') {
    if (location.href !== state.source) throw Error('NAMED_PREVIEW_SOURCE_IDENTITY_CHANGED');
    return {
      commands: state.queue.filter((x) => x.sequence > state.last_acked),
      generation: state.current?.generation,
      error: state.error,
      focus_suppressed: state.focus_suppressed,
    };
  }
  if (args.op === 'ack') {
    state.last_acked = Math.max(state.last_acked, args.sequence);
    state.queue = state.queue.filter((x) => x.sequence > state.last_acked);
    if (state.current?.generation === args.generation) {
      if (args.closed !== undefined) state.current.closed = args.closed;
      if (args.binding !== undefined) state.current.binding = args.binding;
      if (args.pending !== undefined)
        state.current.pending =
          args.pending || state.queue.some((x) => x.generation === state.current.generation);
      if (args.closed === true) {
        state.current.binding = null;
        state.current.pending = false;
      }
    }
    if (args.error) state.error = args.error;
    return { acknowledged: true };
  }
  if (args.op === 'restore') {
    if (args.close_handle && state.current) {
      state.current.closed = true;
      state.current.binding = null;
      state.current.pending = false;
    }
    state.released = true;
    window.open = active.original;
    if (window.open !== active.original) throw Error('NAMED_PREVIEW_RESTORE_FAILED');
    delete window[key];
    return { restored: true, focus_suppressed: state.focus_suppressed };
  }
  throw Error('NAMED_PREVIEW_HOOK_INVALID_OPERATION');
}

/** 核对实际加载的受信脚本及字节哈希；未知部署版本在安装hook前明确拒绝。 */
export async function verifyNamedPreviewFrontend(page, policy) {
  return page.evaluate(async ({ path, sha256 }) => {
    const loaded =
      [...document.scripts].some((s) => new URL(s.src || location.href).pathname === path) ||
      performance.getEntriesByType('resource').some((r) => new URL(r.name).pathname === path);
    if (!loaded) return false;
    const response = await fetch(path, { cache: 'force-cache', credentials: 'same-origin' });
    if (!response.ok) return false;
    const digest = await crypto.subtle.digest('SHA-256', await response.arrayBuffer());
    return (
      [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, '0')).join('') === sha256
    );
  }, policy.source_script);
}

/** 同一root pin下的异步同步器；backend必须是同连接的持久化managed-origin租约。 */
export async function createNamedPreviewController({
  page,
  sourceTargetId,
  policy,
  productId,
  policyId,
  taskId,
  backend,
  verifyVersion = verifyNamedPreviewFrontend,
  intervalMs = 50,
}) {
  const sourceUrl = page.url();
  const parsed = new URL(sourceUrl);
  if (
    parsed.origin !== policy.source_origin ||
    !parsed.pathname.startsWith(policy.source_path_prefix)
  )
    throw Error('NAMED_PREVIEW_SOURCE_FORBIDDEN');
  if (!(await verifyVersion(page, policy))) throw Error('NAMED_PREVIEW_FRONTEND_VERSION_UNKNOWN');
  const token = crypto.randomUUID();
  const sourceHash = crypto.createHash('sha256').update(sourceUrl).digest('hex');
  const call = (op, fields = {}) => page.evaluate(namedPreviewHook, { op, token, ...fields });
  await call('install', {
    policy,
    policy_id: policyId,
    task_id: taskId,
    source_target_id: sourceTargetId,
  });
  let lease = null,
    binding = null,
    generation = null,
    error = null,
    cleanupError = null,
    stopped = false,
    timer = null;
  let pending = null,
    released = false,
    releaseResult = null;
  const tick = async () => {
    if (stopped) return;
    try {
      if (page.isClosed() || page.url() !== sourceUrl)
        throw Error('NAMED_PREVIEW_SOURCE_IDENTITY_CHANGED');
      const result = await call('poll');
      if (result.error) throw Error(result.error);
      for (const command of result.commands) {
        if (command.op === 'open') {
          if (lease && generation !== command.generation) {
            // 外部关闭只核对自建target；不得猜测其它同名/同URL页。
            await backend.release(lease);
            lease = null;
          }
          const destination = new URL(command.url);
          const target =
            !destination.username &&
            !destination.password &&
            !destination.search &&
            !destination.hash &&
            !/%2f|%5c/i.test(destination.pathname) &&
            policy.targets.find(
              (t) =>
                destination.origin === t.origin &&
                destination.pathname.startsWith(t.path_prefix) &&
                /^[A-Za-z0-9_-]{1,160}$/.test(destination.pathname.slice(t.path_prefix.length)),
            );
          if (!target) throw Error('NAMED_PREVIEW_URL_FORBIDDEN');
          if (!lease) {
            generation = command.generation;
            lease = { task_id: taskId, lease_id: 'preview-' + token + '-' + generation };
            await backend.acquire(lease, {
              product_id: productId,
              platform: target.platform,
              url: command.url,
            });
          } else await backend.navigate(lease, command.url);
        } else if (command.op === 'close' && command.generation === generation) {
          if (lease) await backend.release(lease);
          lease = null;
          binding = null;
          await call('ack', { sequence: command.sequence, generation, closed: true });
          continue;
        } else throw Error('NAMED_PREVIEW_COMMAND_IDENTITY_CHANGED');
        binding = await backend.binding(lease);
        await call('ack', { sequence: command.sequence, generation, binding, pending: false });
      }
      if (lease) {
        const status = await backend.presence(lease);
        if (status.target_present === false) {
          await call('ack', {
            sequence: result.commands.at(-1)?.sequence || 0,
            generation,
            closed: true,
          });
          lease = null;
          binding = null;
        }
      }
    } catch (e) {
      error = e.message;
      // acquire可在inventory检查前失败。只有实际持久化的创建意图才需保留租约。
      if (lease && !binding) {
        try {
          if ((await backend.lookup(lease)).state === 'absent') lease = null;
        } catch {
          /* 读回未知继续保留意图，绝不能推断未创建。 */
        }
      }
      stopped = true;
      // 错误时不再创建/导航/重放；保留unsafe或未知子页供明确处理。
      try {
        await call('ack', {
          sequence: 0,
          generation,
          error,
          pending: false,
          ...(lease ? {} : { closed: true }),
        });
      } catch {}
    }
  };
  const pump = () => {
    if (!pending)
      pending = tick().finally(() => {
        pending = null;
      });
    return pending;
  };
  const flush = async () => {
    if (pending) await pending;
    await pump();
  };
  timer = setInterval(() => {
    if (!stopped) void pump();
  }, intervalMs);
  timer.unref?.();
  return {
    async flush() {
      await flush();
      return this.status();
    },
    status() {
      return {
        version: 1,
        policy_id: policyId,
        source_target_id: sourceTargetId,
        source_url_sha256: sourceHash,
        task_id: taskId,
        last_error: error,
        cleanup_error: cleanupError,
        active_lease: lease,
        binding,
        binding_state: error ? 'error' : binding ? 'bound' : 'closed',
        stopped,
        released,
      };
    },
    async release() {
      if (released) {
        if (lease) {
          try {
            await backend.release(lease);
            lease = null;
            binding = null;
          } catch (e) {
            cleanupError = e.message;
            error ??= cleanupError;
          }
          releaseResult = { ...this.status(), retained_owned_child: !!lease, restored: true };
        }
        return releaseResult;
      }
      clearInterval(timer);
      await flush();
      let retained = false;
      if (lease) {
        try {
          await backend.release(lease);
          lease = null;
          binding = null;
        } catch (e) {
          retained = true;
          cleanupError = e.message;
          error ??= cleanupError;
        }
      }
      // 根页面已导航时旧文档hook已销毁；同文档地址变化仍必须恢复原函数。
      let restore;
      try {
        if (!retained) await call('ack', { sequence: 0, generation, closed: true });
        restore = await call('restore', { close_handle: !retained });
      } catch (e) {
        const destroyed =
          page.isClosed() ||
          (page.url() !== sourceUrl &&
            (await page.evaluate(() => !window.__runnerNamedPreviewV1).catch(() => false)));
        if (!destroyed) {
          error = e.message;
          throw Error('NAMED_PREVIEW_RESTORE_UNCONFIRMED:' + error);
        }
        restore = { restored: true, original_document_destroyed: true };
      }
      stopped = true;
      released = true;
      releaseResult = {
        ...this.status(),
        retained_owned_child: retained,
        restored: restore.restored,
      };
      return releaseResult;
    },
  };
}
