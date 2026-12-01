/**
 * 在已授权 MCP 的 Page 上连续领取本机 Runner 指令，不再建立 CDP 连接。
 * self-contained 函数由 tools/mcp_session.py 与共享 native-action 拼成私有入口。
 * 一个 pump 只绑定一个 target，异常即结束；不自动改绑、重连或激活窗口。
 */
export async function pumpMcpSession(
  anchorPage,
  config,
  executeNativeAction,
  enablePinnedBackgroundExecution,
  createScreenshotQueue,
  createEvidenceCapture,
  createPageHandoff,
  createBackgroundPopup,
) {
  const call = async (path, value) => {
    const response = await fetch(config.endpoint + path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'x-runner-token': config.token },
      body: JSON.stringify(value),
      signal: AbortSignal.timeout(6000),
    });
    if (!response.ok) throw Error('MCP_REUSE_BROKER_HTTP_' + response.status);
    return response.json();
  };
  const contexts = anchorPage.context().browser()?.contexts() || [anchorPage.context()];
  let selected = null;
  for (const page of contexts.flatMap((context) => context.pages())) {
    if (page.isClosed() || page.url() !== config.url) continue;
    const session = await page.context().newCDPSession(page);
    try {
      const { targetInfo } = await session.send('Target.getTargetInfo');
      if (targetInfo.targetId === config.target_id) selected = page;
    } finally {
      await session.detach();
    }
  }
  if (!selected) throw Error('MCP_REUSE_ORIGINAL_TARGET_NOT_FOUND');
  const allowedUrl = (value) => {
    if (value === config.url) return true;
    if (!config.allow_same_origin_navigation) return false;
    const candidate = new URL(value);
    return (
      !candidate.username && !candidate.password && candidate.origin === new URL(config.url).origin
    );
  };
  const rootSelected = selected;
  const knownUrls = new Set([config.url]);
  let handoff = null;
  let shots = null;
  const clockSessions = new Map();
  // unsafe VM不暴露Node performance；复用当前Page已有后台CDP会话的单调Timestamp。
  const monotonicNow = async () => {
    const page = selected;
    const session = clockSessions.get(page);
    if (!session || page.isClosed()) throw Error('screenshot_monotonic_clock_unavailable');
    const { metrics } = await session.send('Performance.getMetrics');
    const timestamp = metrics.find((item) => item.name === 'Timestamp')?.value;
    if (page !== selected || page.isClosed() || !Number.isFinite(timestamp))
      throw Error('screenshot_monotonic_clock_invalid');
    return timestamp * 1000;
  };
  const backgroundForPage = async (page) => {
    const session = await enablePinnedBackgroundExecution(page);
    if (shots) {
      try {
        await session.send('Performance.enable');
        clockSessions.set(page, session);
      } catch (error) {
        await session.detach();
        throw error;
      }
    }
    return session;
  };
  if (config.evidence_root) {
    const root = config.evidence_root;
    const path = {
      sep: config.path_separator,
      resolve: (value) => {
        if (
          typeof value !== 'string' ||
          !(value === root || value.startsWith(root + config.path_separator))
        )
          throw Error('evidence_path_outside_root');
        return value;
      },
      dirname: (value) => value.slice(0, value.lastIndexOf(config.path_separator)),
    };
    const fs = {
      mkdir: async () => {}, // 目录由受鉴权的宿主写入操作按需创建。
      writeFile: (file, data) =>
        call('/mcp/evidence', {
          operation: 'write',
          file,
          encoding: typeof data === 'string' ? 'utf8' : 'base64',
          data: typeof data === 'string' ? data : Buffer.from(data).toString('base64'),
        }),
      rename: (file, target) => call('/mcp/evidence', { operation: 'rename', file, target }),
      rm: (file) => call('/mcp/evidence', { operation: 'remove', file }),
    };
    shots = createScreenshotQueue(
      { fs, path, crypto, monotonicNow },
      {
        outputRoot: root,
        ...createEvidenceCapture(() => selected, {
          ...(config.capture_options || {}),
          monotonicNow,
        }),
      },
    );
  }
  if (config.page_handoff === true && typeof createPageHandoff === 'function') {
    const identifyPage = async (page) => {
      const session = await page.context().newCDPSession(page);
      try {
        const { targetInfo } = await session.send('Target.getTargetInfo');
        return {
          target_id: targetInfo.targetId,
          opener_id: targetInfo.openerId || null,
          opener_frame_id: targetInfo.openerFrameId || null,
          browser_context_id: targetInfo.browserContextId || null,
        };
      } finally {
        await session.detach();
      }
    };
    handoff = createPageHandoff({
      rootPage: selected,
      rootTargetId: config.target_id,
      enableBackground: backgroundForPage,
      listTargetIds: async () => {
        const session = await rootSelected.context().newCDPSession(rootSelected);
        try {
          const { targetInfos } = await session.send('Target.getTargets');
          return targetInfos.map((info) => info.targetId);
        } finally {
          await session.detach();
        }
      },
      identifyPage,
      backgroundPopup:
        typeof createBackgroundPopup === 'function'
          ? createBackgroundPopup({ browser: selected.context().browser(), identifyPage })
          : null,
      crossOriginRules: async (productId) =>
        productId === config.page_handoff_project ? config.cross_origin_routes || [] : [],
    });
  }
  // 与标准 worker 的 pin 共用后台能力，并将逻辑 session 保留到本批结束。
  const backgroundSession = await backgroundForPage(selected);
  let attached = false;
  const deadline = Date.now() + config.maximum_ms;
  let commands = 0;
  let reason = 'session_deadline';
  try {
    const hello = await call('/mcp/hello', {
      target_id: config.target_id,
      url: selected.url(),
      title: await selected.title(),
      upload_proxy: config.upload_proxy === true,
      native_range_keys: config.native_range_keys === true,
      navigation_recovery: true,
      native_document_reload: true,
      native_display_activation: true,
      page_handoff: handoff !== null,
      background_page_handoff: handoff !== null && typeof createBackgroundPopup === 'function',
      owned_page_cleanup: handoff !== null && typeof createBackgroundPopup === 'function',
    });
    if (!hello.accepted) throw Error('MCP_REUSE_ALREADY_ATTACHED');
    attached = true;
    while (Date.now() < deadline) {
      if (
        rootSelected.isClosed() ||
        selected.isClosed() ||
        !(
          allowedUrl(selected.url()) ||
          handoff?.activeUrlAllowed?.() ||
          (handoff &&
            knownUrls.has(selected.url()) &&
            new URL(selected.url()).origin === new URL(config.url).origin)
        )
      ) {
        reason = 'original_target_closed_or_navigated';
        break;
      }
      knownUrls.add(selected.url());
      const item = await call('/mcp/next', { target_id: config.target_id });
      if (item.stop) {
        reason = 'explicit_stop';
        break;
      }
      if (!item.command) continue;
      const { id, op, args } = item.command;
      let result;
      try {
        const root = new URL(config.url).origin;
        if (
          op !== 'close_owned_children' &&
          !knownUrls.has(args.match) &&
          !(config.allow_same_origin_navigation && [root, root + '/'].includes(args.match))
        )
          throw Error('MCP_REUSE_URL_MISMATCH');
        if ((args.page_handoff || op === 'page_handoff') && shots?.busy) {
          const drainDeadline = Date.now() + 1500;
          while (shots.busy && Date.now() < drainDeadline)
            await new Promise((resolve) => setTimeout(resolve, 20));
          if (shots.busy) {
            const error = Error('PAGE_HANDOFF_EVIDENCE_BUSY');
            error.dispatched = false;
            throw error;
          }
        }
        if (op === 'eval') {
          result = { url: selected.url(), result: await selected.evaluate(args.expr) };
        } else if (op === 'native_act') {
          if (args.page_handoff && !handoff) throw Error('PAGE_HANDOFF_CAPABILITY_REQUIRED');
          const receipt = args.page_handoff
            ? await handoff.runChild(
                args.page_handoff,
                () => executeNativeAction(selected, args),
                id,
                args.handoff_intent_id || null,
                { background_required: args.background_required === true },
              )
            : await executeNativeAction(selected, args);
          if (handoff) selected = handoff.currentPage();
          knownUrls.add(selected.url());
          result = { ...receipt, url: selected.url() };
        } else if (op === 'page_handoff' && handoff) {
          if (args.mode !== 'return_parent' || args.source_target_id !== handoff.state().target_id)
            throw Error('PAGE_HANDOFF_SOURCE_MISMATCH');
          result = await handoff.returnParent(
            args.expected_target_id,
            id,
            args.handoff_intent_id || null,
          );
          selected = handoff.currentPage();
          knownUrls.add(selected.url());
          result.url = selected.url();
        } else if (op === 'close_owned_children' && handoff) {
          result = await handoff.closeOwnedChildren(args.targets);
        } else if (
          ['upload_eval', 'upload_set_files'].includes(op) &&
          config.upload_proxy === true
        ) {
          if (
            args.targetId !== (handoff?.state().target_id || config.target_id) ||
            args.url !== selected.url()
          )
            throw Error('MCP_UPLOAD_PIN_OR_URL_CHANGED');
          await call('/mcp/upload-authorize', {
            transaction_id: args.transaction_id,
            targetId: args.targetId,
            url: args.url,
          });
          if (op === 'upload_eval') {
            result = {
              url: selected.url(),
              result: await selected.evaluate(
                '(' + args.functionSource + ')(' + JSON.stringify(args.arg) + ')',
              ),
            };
          } else {
            if (!/^\[data-runner-upload-id="[a-f0-9-]+"\]$/.test(args.selector))
              throw Error('MCP_UPLOAD_MARKER_REQUIRED');
            await selected
              .locator(args.selector)
              .setInputFiles(args.files, { timeout: args.timeoutMs });
            result = { url: selected.url(), result: { filesSet: true } };
          }
        } else if (op === 'screenshot_async' && shots) {
          result = shots.enqueue(args);
        } else {
          throw Error('MCP_REUSE_UNSUPPORTED_OPERATION');
        }
      } catch (error) {
        result = {
          error: error.name,
          reason: String(error.message).slice(0, 120),
          ...(op === 'native_act' ? { dispatched: error.dispatched === false ? false : null } : {}),
        };
      }
      if (backgroundSession.nativeDialogs)
        result.native_dialogs = { ...backgroundSession.nativeDialogs };
      if (handoff) result.page_binding = handoff.describe();
      commands++;
      const reply = await call('/mcp/reply', { id, result, target_id: config.target_id });
      if (
        result.page_handoff &&
        ['bound', 'returned_parent'].includes(result.page_handoff.status) &&
        reply.accepted !== true &&
        reply.reconciled !== true
      ) {
        reason = 'page_handoff_receipt_not_accepted';
        break;
      }
    }
  } finally {
    // 已接受的截图短暂收尾；不延长或重放普通业务动作。
    if (shots?.busy) {
      const end = Date.now() + 1500;
      while (shots.busy && Date.now() < end)
        await new Promise((resolve) => setTimeout(resolve, 20));
    }
    if (attached)
      await call('/mcp/goodbye', { reason, commands, target_id: config.target_id }).catch(() => {});
    await handoff?.dispose();
    await backgroundSession.detach();
  }
  return { status: 'mcp_reuse_stopped', reason, commands, target_id: config.target_id };
}
