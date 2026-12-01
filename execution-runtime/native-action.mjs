/**
 * 当前票据对应真实节点的原生操作。worker 与复用 MCP 传输共用此实现。
 * 不重连、不更改下载；普通操作不切前台，显示授权分支仅激活核对过的原pin。
 * 送达未知返回 null，由 Engine 只读核查。
 * 本函数自包含，供 MCP 在已有 Page 上执行同一套保护逻辑。
 */
export async function executeNativeAction(
  page,
  {
    target,
    dragTarget,
    observationToken,
    operation,
    value,
    timeoutMs,
    windowDisplay,
    navigationRecovery,
    documentReload,
  },
  webkit = null,
) {
  if (webkit && (windowDisplay || operation === 'recover_navigation'))
    return { dispatched: false, terminal: true, reason: 'WEBKIT_ACTION_UNSUPPORTED' };
  if (
    windowDisplay &&
    (operation !== 'click' ||
      windowDisplay.kind !== 'fullscreen' ||
      typeof windowDisplay.activatePinnedTarget !== 'string' ||
      !windowDisplay.activatePinnedTarget ||
      Object.keys(windowDisplay).some((key) => !['kind', 'activatePinnedTarget'].includes(key)))
  )
    return { dispatched: false, reason: 'invalid_window_display_activation' };
  if (operation === 'recover_navigation') {
    // 仅显式恢复已核查的匿名孤儿导航；从不跳过普通点击的可操作性检查。
    const recovery = navigationRecovery;
    if (
      windowDisplay ||
      !recovery ||
      recovery.version !== 'orphaned_navigation_v1' ||
      recovery.no_unknown_business_submission !== true ||
      typeof recovery.target_id !== 'string' ||
      !recovery.target_id ||
      typeof recovery.expected_url !== 'string' ||
      page.url() !== recovery.expected_url ||
      Object.keys(recovery).some(
        (key) =>
          !['version', 'no_unknown_business_submission', 'target_id', 'expected_url'].includes(key),
      )
    )
      return {
        dispatched: false,
        terminal: true,
        reason: 'navigation_recovery_identity_or_ack_required',
      };
    const toImpl = page._connection?.toImpl;
    if (typeof toImpl !== 'function')
      return {
        dispatched: false,
        terminal: true,
        reason: 'navigation_recovery_compatibility_unavailable',
      };
    let frame, manager, pending;
    try {
      frame = toImpl(page.mainFrame());
      manager = frame?._page?.frameManager;
      pending = frame?.pendingDocument?.();
      const source = String(manager?.frameAbortedNavigation);
      // 第三方私有接口不随版本静默降级；仅允许已核验的上游方法源码指纹。
      if (
        !globalThis.crypto?.subtle?.digest ||
        [...source].some((char) => char.charCodeAt(0) > 127)
      )
        return {
          dispatched: false,
          terminal: true,
          reason: 'navigation_recovery_compatibility_changed',
        };
      const digest = await crypto.subtle.digest(
        'SHA-256',
        Uint8Array.from(source, (char) => char.charCodeAt(0)),
      );
      const sourceHash = [...new Uint8Array(digest)]
        .map((value) => value.toString(16).padStart(2, '0'))
        .join('');
      if (sourceHash !== 'fa06382bad102873eeeba2c0a54888048c3d549af7dd03c9720539aea59d686e')
        return {
          dispatched: false,
          terminal: true,
          reason: 'navigation_recovery_compatibility_changed',
        };
      if (
        !frame ||
        typeof frame._id !== 'string' ||
        typeof frame._setPendingDocument !== 'function' ||
        typeof frame._inflightRequests?.[Symbol.iterator] !== 'function' ||
        manager?._frames?.get(frame._id) !== frame ||
        typeof manager?.frameAbortedNavigation !== 'function' ||
        !source.includes('_setPendingDocument') ||
        !source.includes('_fireInternalFrameNavigation')
      )
        return {
          dispatched: false,
          terminal: true,
          reason: 'navigation_recovery_compatibility_changed',
        };
    } catch {
      return {
        dispatched: false,
        terminal: true,
        reason: 'navigation_recovery_compatibility_changed',
      };
    }
    const noNavigationRequests = () =>
      [...frame._inflightRequests].every(
        (request) =>
          typeof request.isNavigationRequest === 'function' && !request.isNavigationRequest(),
      );
    if (!pending) return { dispatched: false, reason: 'navigation_recovery_not_needed' };
    if (Object.keys(pending).some((key) => !['documentId', 'request'].includes(key)))
      return {
        dispatched: false,
        terminal: true,
        reason: 'navigation_recovery_compatibility_changed',
      };
    if (
      pending.documentId !== undefined ||
      pending.request !== undefined ||
      !noNavigationRequests()
    )
      return {
        dispatched: false,
        terminal: true,
        reason: 'navigation_recovery_real_navigation_pending',
      };
    const allFramesIdle = () =>
      [...manager._frames.values()].every(
        (item) =>
          typeof item._inflightRequests?.[Symbol.iterator] === 'function' &&
          [...item._inflightRequests].length === 0,
      );
    if (!allFramesIdle())
      return { dispatched: false, terminal: true, reason: 'navigation_recovery_request_inflight' };
    const snapshot = () =>
      page.evaluate(() => {
        const visible = (e) => !!e?.isConnected && e.checkVisibility();
        const dialogs = [
          ...document.querySelectorAll('[role="dialog"],[role="alertdialog"]'),
        ].filter(visible);
        const files = [...document.querySelectorAll('input[type="file"]')].some(
          (e) => e.files?.length,
        );
        const fields = [
          ...document.querySelectorAll('input,textarea,[contenteditable="true"]'),
        ].filter(visible);
        const occupied = fields.some((e) => {
          if (
            e.tagName === 'INPUT' &&
            ['search', 'checkbox', 'radio', 'range', 'button', 'submit', 'file', 'hidden'].includes(
              (e.type || 'text').toLowerCase(),
            )
          )
            return false;
          return String(e.value ?? e.innerText ?? '').trim().length > 0;
        });
        return {
          url: location.href,
          ready: document.readyState,
          dialogs: dialogs.length,
          files,
          occupied,
        };
      });
    let session,
      sentStop = false;
    try {
      const first = await snapshot();
      if (
        first.url !== recovery.expected_url ||
        first.ready !== 'complete' ||
        first.dialogs ||
        first.files ||
        first.occupied
      )
        return { dispatched: false, terminal: true, reason: 'navigation_recovery_page_not_clean' };
      session = await page.context().newCDPSession(page);
      const info = (await session.send('Target.getTargetInfo')).targetInfo;
      const tree = (await session.send('Page.getFrameTree')).frameTree.frame;
      if (
        info.targetId !== recovery.target_id ||
        tree.id !== frame._id ||
        tree.url !== recovery.expected_url ||
        !tree.loaderId
      )
        return { dispatched: false, terminal: true, reason: 'navigation_recovery_target_changed' };
      // CDP身份读取期间如果又开始了请求或导航，必须在停止之前拒绝，避免中断保存。
      if (
        page.url() !== recovery.expected_url ||
        frame.pendingDocument() !== pending ||
        pending.documentId !== undefined ||
        pending.request !== undefined ||
        Object.keys(pending).some((key) => !['documentId', 'request'].includes(key)) ||
        !allFramesIdle()
      )
        return {
          dispatched: false,
          terminal: true,
          reason: 'navigation_recovery_state_changed_before_stop',
        };
      sentStop = true;
      await session.send('Page.stopLoading');
      await new Promise((resolve) => setTimeout(resolve, 350));
      const after = (await session.send('Page.getFrameTree')).frameTree.frame;
      const second = await snapshot();
      if (
        page.url() !== recovery.expected_url ||
        after.id !== tree.id ||
        after.url !== tree.url ||
        after.loaderId !== tree.loaderId ||
        second.url !== first.url ||
        second.ready !== 'complete' ||
        second.dialogs ||
        second.files ||
        second.occupied ||
        frame.pendingDocument() !== pending ||
        pending.documentId !== undefined ||
        pending.request !== undefined ||
        Object.keys(pending).some((key) => !['documentId', 'request'].includes(key)) ||
        !noNavigationRequests() ||
        !allFramesIdle()
      )
        return {
          dispatched: null,
          terminal: true,
          reason: 'navigation_recovery_state_changed_after_stop',
        };
      manager.frameAbortedNavigation(
        frame._id,
        'Recovered orphaned navigation after explicit browser stop',
      );
      return frame.pendingDocument() === undefined
        ? { dispatched: true, status: 'orphaned_navigation_cleared', url: page.url() }
        : { dispatched: null, terminal: true, reason: 'navigation_recovery_clear_unconfirmed' };
    } catch {
      return {
        dispatched: sentStop ? null : false,
        terminal: true,
        reason: sentStop
          ? 'navigation_recovery_result_unknown'
          : 'navigation_recovery_check_failed',
      };
    } finally {
      await session?.detach().catch(() => {});
    }
  }
  if (!['click', 'hover', 'drag', 'fill', 'key'].includes(operation))
    throw Error('unsupported_operation');
  const rangeKey =
    operation === 'key' &&
    ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'].includes(value);
  if (operation === 'key' && !rangeKey && !['Enter', 'Tab', 'Escape'].includes(value))
    return { dispatched: false, reason: 'unsupported_key' };
  if (operation === 'drag' && (!dragTarget || dragTarget === target))
    return { dispatched: false, reason: 'drag_destination_not_bound' };
  // 留在本步骤和12秒RPC预算内；没有显式预算的旧调用保留原超时。
  const budget = Number.isInteger(timeoutMs) ? Math.max(0, Math.min(timeoutMs, 3800)) : 1600;
  const deadline = Date.now() + budget;
  const remaining = () => Math.max(0, deadline - Date.now());
  const marker = crypto.randomUUID();
  const destinationMarker = operation === 'drag' ? crypto.randomUUID() : null;
  const scopeMarker = crypto.randomUUID();
  const guarded = await page.evaluate(
    ({
      target,
      dragTarget,
      observationToken,
      marker,
      destinationMarker,
      scopeMarker,
      rangeKey,
      modalClickAllowed,
    }) => {
      const r = window.__runnerAutoTargets?.get(target);
      if (
        !r ||
        r.token !== observationToken ||
        r.url !== location.href ||
        !r.element.isConnected ||
        !r.element.checkVisibility() ||
        r.element.disabled
      )
        return { ok: false, reason: 'stale_candidate' };
      if (r.scope_guard) {
        const { host, root, selector } = r.scope_guard;
        const hosts = typeof selector === 'string' ? [...document.querySelectorAll(selector)] : [];
        if (
          hosts.length !== 1 ||
          hosts[0] !== host ||
          !host?.isConnected ||
          host.shadowRoot !== root ||
          root?.host !== host ||
          r.element.getRootNode() !== root
        )
          return { ok: false, reason: 'stale_candidate_scope' };
        host.setAttribute('data-runner-scope-id', scopeMarker);
      }
      // 保留本次派发前的绑定快照；后续不能因票据删除或替换 scope_guard 而降级为普通节点。
      r.native_binding = Object.freeze({
        marker: scopeMarker,
        ticket: r,
        element: r.element,
        scope: r.scope_guard,
        host: r.scope_guard?.host,
        root: r.scope_guard?.root,
        selector: r.scope_guard?.selector,
      });
      const label =
        r.element.innerText || r.element.getAttribute('aria-label') || r.field || '表单';
      if (label !== r.label) return { ok: false, reason: 'label_changed' };
      const panel = r.modal_outside_panel;
      if (panel) {
        if (!modalClickAllowed || r.scope_guard)
          return { ok: false, reason: 'modal_outside_click_contract_required' };
        if (
          !panel.isConnected ||
          !panel.checkVisibility({ checkVisibilityCSS: true, opacityProperty: true }) ||
          panel === r.element ||
          !r.element.contains(panel)
        )
          return { ok: false, reason: 'stale_modal_panel' };
        const receiver = r.element.getBoundingClientRect();
        const bounds = panel.getBoundingClientRect();
        const left = Math.max(0, receiver.left);
        const right = Math.min(window.innerWidth, receiver.right);
        const top = Math.max(0, receiver.top);
        const bottom = Math.min(window.innerHeight, receiver.bottom);
        const panelLeft = Math.max(left, bounds.left);
        const panelRight = Math.min(right, bounds.right);
        // 从弹窗外的可见区域取点，只接受实际命中绑定接收节点的位置。
        for (const [x1, y1, x2, y2] of [
          [left, top, Math.min(right, bounds.left), bottom],
          [Math.max(left, bounds.right), top, right, bottom],
          [panelLeft, top, panelRight, Math.min(bottom, bounds.top)],
          [panelLeft, Math.max(top, bounds.bottom), panelRight, bottom],
        ]) {
          if (x2 <= x1 || y2 <= y1) continue;
          for (const xRatio of [0.5, 0.1, 0.9]) {
            for (const yRatio of [0.5, 0.1, 0.9]) {
              const x = Math.round(x1 + (x2 - x1) * xRatio);
              const y = Math.round(y1 + (y2 - y1) * yRatio);
              if (
                x > x1 &&
                x < x2 &&
                y > y1 &&
                y < y2 &&
                document.elementFromPoint(x, y) === r.element
              )
                return { ok: true, label, modalOutsidePoint: { x, y } };
            }
          }
        }
        return { ok: false, reason: 'modal_outside_point_missing' };
      }
      const range = rangeKey
        ? {
            role: r.element.getAttribute('role'),
            type: r.element.getAttribute('type'),
            min: r.element.getAttribute('min'),
            max: r.element.getAttribute('max'),
            step: r.element.getAttribute('step'),
            value:
              r.element.getAttribute('role') === 'slider'
                ? r.element.getAttribute('aria-valuenow')
                : r.element.value,
          }
        : null;
      if (
        rangeKey &&
        !((r.element.tagName === 'INPUT' && range.type === 'range') || range.role === 'slider')
      )
        return { ok: false, reason: 'range_key_requires_slider' };
      if (rangeKey && r.element.getAttribute('aria-disabled') === 'true')
        return { ok: false, reason: 'range_disabled' };
      const destination = dragTarget ? window.__runnerAutoTargets?.get(dragTarget) : null;
      if (destinationMarker) {
        const destinationLabel =
          destination?.element?.innerText ||
          destination?.element?.getAttribute('aria-label') ||
          destination?.field ||
          '表单';
        if (
          !destination ||
          destination.token !== observationToken ||
          destination.url !== location.href ||
          destination.product_id !== r.product_id ||
          destination.identity !== r.identity ||
          destination.object_id !== r.object_id ||
          !destination.element.isConnected ||
          !destination.element.checkVisibility() ||
          destination.element.disabled ||
          destination.element === r.element ||
          destinationLabel !== destination.label
        )
          return { ok: false, reason: 'stale_drag_destination' };
        destination.element.setAttribute('data-runner-execution-id', destinationMarker);
      }
      r.element.setAttribute('data-runner-execution-id', marker);
      return {
        ok: true,
        label: r.label,
        scoped: !!r.scope_guard,
        range,
        html5Drag: !!(r.element.draggable || r.element.closest?.('[draggable="true"]')),
      };
    },
    {
      target,
      dragTarget: operation === 'drag' ? dragTarget : null,
      observationToken,
      marker,
      destinationMarker,
      scopeMarker,
      rangeKey,
      modalClickAllowed: operation === 'click' && !windowDisplay && !documentReload,
    },
  );
  if (!guarded.ok) return { dispatched: false, reason: guarded.reason };
  if (guarded.modalOutsidePoint) {
    if (remaining() < 1) return { dispatched: false, reason: 'step_timeout' };
    const { x, y } = guarded.modalOutsidePoint;
    try {
      // 后台标签的动画帧可能暂停，此处直接发送已核对坐标的原生鼠标输入。
      await page.mouse.click(x, y);
    } catch (e) {
      return { dispatched: null, errorType: e.name };
    }
    return {
      dispatched: true,
      mode: 'native',
      label: guarded.label,
      at: Date.now(),
      url: page.url(),
    };
  }
  if (documentReload) {
    // 显式恢复同一已核清业务结果的页面文档；不能用React reset按钮代替真实重载。
    if (
      operation !== 'click' ||
      windowDisplay ||
      documentReload.version !== 1 ||
      documentReload.no_unknown_business_submission !== true ||
      documentReload.expected_url !== page.url() ||
      !documentReload.target_id ||
      Object.keys(documentReload).some(
        (key) =>
          !['version', 'expected_url', 'no_unknown_business_submission', 'target_id'].includes(key),
      )
    )
      return { dispatched: false, terminal: true, reason: 'document_reload_contract_required' };
    let session,
      started = false;
    try {
      const clean = await page.evaluate(
        () =>
          ![...document.querySelectorAll('[role="dialog"],[role="alertdialog"]')].some((element) =>
            element.checkVisibility(),
          ) &&
          ![...document.querySelectorAll('input[type="file"]')].some(
            (element) => element.files?.length,
          ) &&
          ![...document.querySelectorAll('input,textarea,[contenteditable="true"]')].some(
            (element) =>
              element.checkVisibility() && String(element.value ?? element.innerText ?? '').trim(),
          ),
      );
      if (!clean)
        return { dispatched: false, terminal: true, reason: 'document_reload_page_not_clean' };
      let actualTargetId;
      if (webkit) {
        actualTargetId = await webkit.targetId(page);
      } else {
        session = await page.context().newCDPSession(page);
        actualTargetId = (await session.send('Target.getTargetInfo')).targetInfo.targetId;
      }
      if (actualTargetId !== documentReload.target_id || page.url() !== documentReload.expected_url)
        return { dispatched: false, terminal: true, reason: 'document_reload_target_changed' };
      started = true;
      await page.reload({ waitUntil: 'domcontentloaded', timeout: Math.max(1, remaining()) });
      return { dispatched: true, mode: 'native-document-reload', url: page.url(), at: Date.now() };
    } catch (error) {
      return {
        dispatched: started ? null : false,
        terminal: true,
        reason: started ? 'document_reload_result_unknown' : 'document_reload_preflight_failed',
        errorType: error.name,
      };
    } finally {
      await session?.detach().catch(() => {});
    }
  }
  // 普通动作始终留在后台。仅授权文件明确允许全屏所需激活时，核对原pin后前置该页。
  if (windowDisplay) {
    let session;
    try {
      session = await page.context().newCDPSession(page);
      const { targetInfo } = await session.send('Target.getTargetInfo');
      if (targetInfo.targetId !== windowDisplay.activatePinnedTarget)
        return { dispatched: false, reason: 'window_display_target_mismatch' };
      await page.bringToFront();
    } catch {
      return { dispatched: false, terminal: true, reason: 'window_display_activation_failed' };
    } finally {
      await session?.detach();
    }
  }
  const locator = guarded.scoped
    ? page
        .locator('[data-runner-scope-id="' + scopeMarker + '"]')
        .locator('[data-runner-execution-id="' + marker + '"]')
    : page.locator('[data-runner-execution-id="' + marker + '"]');
  if (operation === 'click' || operation === 'hover' || operation === 'drag') {
    const destination =
      operation === 'drag'
        ? page.locator('[data-runner-execution-id="' + destinationMarker + '"]')
        : null;
    const available = remaining();
    if (available < 2) return { dispatched: false, reason: 'step_timeout' };
    const reserved = Math.min(800, Math.max(1, Math.floor(available / 2)));
    try {
      const trialOptions = { trial: true, timeout: Math.min(3000, available - reserved) };
      if (operation === 'drag' && guarded.html5Drag && !webkit) {
        await locator.hover(trialOptions);
        // 源素材的hover预览可能覆盖目标；先原生移出触发区，让目标试探等待预览关闭。
        await page.mouse.move(0, 0);
        await destination.hover({ ...trialOptions, timeout: Math.max(1, remaining() - reserved) });
      } else if (operation === 'drag') await locator.dragTo(destination, trialOptions);
      else await locator[operation](trialOptions);
    } catch (error) {
      // 仅记录固定分类，避免把Playwright日志中的页面内容写入回执。
      const errorType = error?.name === 'TimeoutError' ? 'TimeoutError' : 'ActionabilityError';
      return { dispatched: false, reason: 'not_actionable', errorType };
    }
    const current = await page.evaluate(
      ({ target, dragTarget, observationToken, scopeMarker }) => {
        const r = window.__runnerAutoTargets?.get(target);
        const binding = r?.native_binding;
        const scope = r?.scope_guard;
        if (
          binding?.marker !== scopeMarker ||
          binding.ticket !== r ||
          binding.element !== r.element ||
          binding.scope !== scope ||
          (scope &&
            (binding.host !== scope.host ||
              binding.root !== scope.root ||
              binding.selector !== scope.selector))
        )
          return false;
        const hosts =
          scope && typeof scope.selector === 'string'
            ? [...document.querySelectorAll(scope.selector)]
            : [];
        const scopeOk =
          !scope ||
          (hosts.length === 1 &&
            hosts[0] === scope.host &&
            scope.host?.isConnected &&
            scope.host.shadowRoot === scope.root &&
            scope.root?.host === scope.host &&
            r.element.getRootNode() === scope.root);
        const destination = dragTarget ? window.__runnerAutoTargets?.get(dragTarget) : null;
        const destinationOk =
          !dragTarget ||
          (!!destination &&
            destination.token === observationToken &&
            destination.url === location.href &&
            destination.product_id === r?.product_id &&
            destination.identity === r?.identity &&
            destination.object_id === r?.object_id &&
            destination.element.isConnected &&
            destination.element.checkVisibility() &&
            !destination.element.disabled &&
            destination.element !== r?.element &&
            (destination.element.innerText ||
              destination.element.getAttribute('aria-label') ||
              destination.field ||
              '表单') === destination.label);
        return (
          !!r &&
          scopeOk &&
          destinationOk &&
          r.token === observationToken &&
          r.url === location.href &&
          r.element.isConnected &&
          r.element.checkVisibility() &&
          !r.element.disabled &&
          (r.element.innerText || r.element.getAttribute('aria-label') || r.field || '表单') ===
            r.label
        );
      },
      {
        target,
        dragTarget: operation === 'drag' ? dragTarget : null,
        observationToken,
        scopeMarker,
      },
    );
    if (!current) return { dispatched: false, reason: 'changed_during_trial' };
    const clickTimeout = remaining();
    if (clickTimeout < 1) return { dispatched: false, reason: 'step_timeout' };
    try {
      // 分步移动让有位移阈值的拖拽组件先激活，再收到后续移动事件。
      if (operation === 'drag' && guarded.html5Drag && !webkit) {
        return await dragHtml5(locator, destination);
      } else if (operation === 'drag')
        await locator.dragTo(destination, { timeout: clickTimeout, steps: 10 });
      else await locator[operation]({ timeout: clickTimeout });
    } catch (e) {
      // 请求可能已经送达浏览器，只能先核查结果，不能直接重放点击。
      return { dispatched: null, errorType: e.name };
    }
  } else {
    if (guarded.scoped) {
      const currentScope = await page.evaluate(
        ({ target, observationToken, scopeMarker }) => {
          const r = window.__runnerAutoTargets?.get(target);
          const binding = r?.native_binding;
          const scope = r?.scope_guard;
          if (
            !scope ||
            binding?.marker !== scopeMarker ||
            binding.ticket !== r ||
            binding.element !== r.element ||
            binding.scope !== scope ||
            binding.host !== scope.host ||
            binding.root !== scope.root ||
            binding.selector !== scope.selector ||
            r.token !== observationToken ||
            r.url !== location.href
          )
            return false;
          const hosts = [...document.querySelectorAll(scope.selector)];
          return (
            hosts.length === 1 &&
            hosts[0] === scope.host &&
            scope.host.isConnected &&
            scope.host.shadowRoot === scope.root &&
            scope.root?.host === scope.host &&
            r.element.isConnected &&
            r.element.getRootNode() === scope.root
          );
        },
        { target, observationToken, scopeMarker },
      );
      if (!currentScope) return { dispatched: false, reason: 'stale_candidate_scope' };
    }
    if (operation === 'fill') {
      const inputTimeout = Math.min(800, remaining());
      if (inputTimeout < 1) return { dispatched: false, reason: 'step_timeout' };
      try {
        await locator.fill(value, { timeout: inputTimeout });
      } catch (e) {
        // 请求可能已经送达浏览器，只能先核查结果，不能直接重放点击。
        return { dispatched: null, errorType: e.name };
      }
    } else {
      if (rangeKey) {
        const unchangedRange = await page.evaluate(
          ({ target, observationToken, marker, expected }) => {
            const record = window.__runnerAutoTargets?.get(target);
            const element = record?.element;
            if (
              !element?.isConnected ||
              !element.checkVisibility() ||
              element.disabled ||
              element.getAttribute('aria-disabled') === 'true' ||
              record.token !== observationToken ||
              record.url !== location.href ||
              element.getAttribute('data-runner-execution-id') !== marker
            )
              return false;
            const current = {
              role: element.getAttribute('role'),
              type: element.getAttribute('type'),
              min: element.getAttribute('min'),
              max: element.getAttribute('max'),
              step: element.getAttribute('step'),
              value:
                element.getAttribute('role') === 'slider'
                  ? element.getAttribute('aria-valuenow')
                  : element.value,
            };
            return Object.keys(expected).every((key) => current[key] === expected[key]);
          },
          { target, observationToken, marker, expected: guarded.range },
        );
        if (!unchangedRange) return { dispatched: false, reason: 'range_changed_before_key' };
      }
      const keyTimeout = Math.min(800, remaining());
      if (keyTimeout < 1) return { dispatched: false, reason: 'step_timeout' };
      try {
        await locator.press(value, { timeout: keyTimeout });
      } catch (e) {
        // 请求可能已经送达浏览器，只能先核查结果，不能直接重放点击。
        return { dispatched: null, errorType: e.name };
      }
    }
  }
  return {
    dispatched: true,
    mode: 'native',
    ...(windowDisplay ? { window_display_activated: true } : {}),
    label: guarded.label,
    at: Date.now(),
    url: page.url(),
  };

  /** 从原生 dragstart 捕获真实载荷，再在同一连接完成 HTML5 drop；不构造 DOM 事件。 */
  async function dragHtml5(source, destination) {
    let session;
    let started = false;
    let dropped = false;
    let data;
    let timer;
    let listener;
    let cleanupError = false;
    let receipt;
    const bounded = (promise) =>
      Promise.race([
        promise,
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(Error('drag_timeout')), Math.max(1, remaining()));
        }),
      ]).finally(() => clearTimeout(timer));
    try {
      session = await page.context().newCDPSession(page);
      await bounded(session.send('Input.setInterceptDrags', { enabled: true }));
      await source.scrollIntoViewIfNeeded({ timeout: Math.max(1, remaining()) });
      const box = await source.boundingBox();
      if (!box || box.width < 2 || box.height < 2) throw Error('drag_source_not_visible');
      const intercepted = new Promise((resolve) => {
        listener = (event) => {
          data = event.data;
          resolve(data);
        };
        session.once('Input.dragIntercepted', listener);
      });
      const x = box.x + box.width / 2;
      const y = box.y + box.height / 2;
      await bounded(session.send('Input.dispatchMouseEvent', { type: 'mouseMoved', x, y }));
      // 从鼠标按下起，即使后续超时也不能宣称未派发或自动重试。
      started = true;
      await bounded(
        session.send('Input.dispatchMouseEvent', {
          type: 'mousePressed',
          x,
          y,
          button: 'left',
          buttons: 1,
          clickCount: 1,
        }),
      );
      for (let step = 1; step <= 5; step++) {
        await bounded(
          session.send('Input.dispatchMouseEvent', {
            type: 'mouseMoved',
            x: x + (Math.min(20, box.width / 3) * step) / 5,
            y: y + (8 * step) / 5,
            button: 'left',
            buttons: 1,
          }),
        );
      }
      await bounded(intercepted);
      // 真正按下后也可能再次出现源hover预览，移出源但保留原生拖动与原始载荷。
      await bounded(
        session.send('Input.dispatchMouseEvent', {
          type: 'mouseMoved',
          x: 0,
          y: 0,
          button: 'left',
          buttons: 1,
        }),
      );
      await destination.scrollIntoViewIfNeeded({ timeout: Math.max(1, remaining()) });
      await page.waitForFunction(
        ({ dragTarget, observationToken }) => {
          const record = window.__runnerAutoTargets?.get(dragTarget);
          const element = record?.element;
          if (record?.token !== observationToken || !element?.isConnected) return false;
          const box = element.getBoundingClientRect();
          const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
          return box.width >= 2 && box.height >= 2 && !!hit && element.contains(hit);
        },
        { dragTarget, observationToken },
        { timeout: Math.max(1, remaining()), polling: 50 },
      );
      const dest = await destination.boundingBox();
      // 滚动后重验两张票据；DOM 被替换时不向新节点发送 drop。
      const fresh = await page.evaluate(
        ({ target, dragTarget, observationToken, marker, destinationMarker }) => {
          const a = window.__runnerAutoTargets?.get(target);
          const b = window.__runnerAutoTargets?.get(dragTarget);
          return (
            !!a &&
            !!b &&
            [a, b].every(
              (r) =>
                r.token === observationToken &&
                r.url === location.href &&
                r.element.isConnected &&
                r.element.checkVisibility() &&
                !r.element.disabled &&
                (r.element.innerText ||
                  r.element.getAttribute('aria-label') ||
                  r.field ||
                  '表单') === r.label,
            ) &&
            b.element.contains(
              (() => {
                const box = b.element.getBoundingClientRect();
                return document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
              })(),
            ) &&
            a.identity === b.identity &&
            a.object_id === b.object_id &&
            a.product_id === b.product_id &&
            a.element.getAttribute('data-runner-execution-id') === marker &&
            b.element.getAttribute('data-runner-execution-id') === destinationMarker
          );
        },
        { target, dragTarget, observationToken, marker, destinationMarker },
      );
      if (!fresh || !dest || dest.width < 2 || dest.height < 2)
        throw Error('drag_changed_before_drop');
      const point = { x: dest.x + dest.width / 2, y: dest.y + dest.height / 2, data };
      for (const type of ['dragEnter', 'dragOver', 'drop'])
        await bounded(session.send('Input.dispatchDragEvent', { ...point, type }));
      dropped = true;
      receipt = {
        dispatched: true,
        mode: 'native-html5',
        label: guarded.label,
        at: Date.now(),
        url: page.url(),
      };
    } catch (error) {
      receipt = {
        dispatched: started ? null : false,
        reason: started ? 'drag_result_unknown' : 'drag_not_started',
        errorType: error.name,
      };
    } finally {
      clearTimeout(timer);
      if (session && listener) session.off('Input.dragIntercepted', listener);
      // 无论成功失败都解除本次短暂拦截，不把拖动监听留给用户后续操作。
      for (const cleanup of [
        async () => {
          if (session && data && !dropped)
            await session.send('Input.dispatchDragEvent', { type: 'dragCancel', x: 0, y: 0, data });
        },
        async () => {
          if (started && session)
            await session.send('Input.dispatchMouseEvent', {
              type: 'mouseReleased',
              x: 0,
              y: 0,
              button: 'left',
              buttons: 0,
              clickCount: 1,
            });
        },
        async () => {
          if (session) await session.send('Input.setInterceptDrags', { enabled: false });
        },
        async () => {
          if (session) await session.detach();
        },
      ]) {
        try {
          let cleanupTimer;
          try {
            await Promise.race([
              cleanup(),
              new Promise((_, reject) => {
                cleanupTimer = setTimeout(() => reject(Error('drag_cleanup_timeout')), 500);
              }),
            ]);
          } finally {
            clearTimeout(cleanupTimer);
          }
        } catch {
          cleanupError = true;
        }
      }
    }
    return { ...receipt, ...(cleanupError ? { cleanup_required: true } : {}) };
  }
}
