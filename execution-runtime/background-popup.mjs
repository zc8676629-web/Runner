/** 单次受控弹页：原生点击只捕获声明URL，再经同一连接创建后台target。 */
import crypto from 'node:crypto';

function popupCapture(args) {
  const key = '__runnerPopupCapture';
  if (args.op === 'install') {
    if (window[key]) throw Error('BACKGROUND_POPUP_CAPTURE_BUSY');
    const original = window.open;
    const record = { token: args.token, original, requests: [] };
    const capture = (url, target = '_blank', features = '') => {
      const address = new URL(String(url || 'about:blank'), location.href).href;
      record.requests.push({ url: address, target: String(target), features: String(features) });
      return null;
    };
    const anchor = (event) => {
      const link = event.target?.closest?.('a[target="_blank"]');
      if (!link) return;
      event.preventDefault();
      capture(link.href, '_blank', link.rel || '');
    };
    window[key] = { record, capture, anchor };
    window.open = capture;
    if (window.open !== capture) {
      delete window[key];
      throw Error('BACKGROUND_POPUP_CAPTURE_UNSUPPORTED');
    }
    document.addEventListener('click', anchor, true);
    return { installed: true };
  }
  const active = window[key];
  if (!active || active.record.token !== args.token)
    throw Error('BACKGROUND_POPUP_CAPTURE_CHANGED');
  if (args.op === 'read') return { requests: [...active.record.requests] };
  if (args.op !== 'restore') throw Error('BACKGROUND_POPUP_CAPTURE_INVALID_OPERATION');
  if (window.open !== active.capture) throw Error('BACKGROUND_POPUP_CAPTURE_REPLACED');
  window.open = active.record.original;
  document.removeEventListener('click', active.anchor, true);
  const requests = [...active.record.requests];
  delete window[key];
  return { restored: true, requests };
}

/** 注入既有browser和身份查询，整个生命周期不建立浏览器连接。 */
export function createBackgroundPopup({ browser, identifyPage, createTarget }) {
  return async (source, contract, dispatch) => {
    const token = crypto.randomUUID();
    let receipt;
    let restored;
    await source.evaluate(popupCapture, { op: 'install', token });
    try {
      receipt = await dispatch();
      if (receipt.dispatched === false) return { receipt, target_id: null };
      const deadline = Date.now() + contract.timeout_ms;
      while (Date.now() < deadline) {
        const state = await source.evaluate(popupCapture, { op: 'read', token });
        if (state.requests.length) break;
        await new Promise((resolve) => setTimeout(resolve, 20));
      }
    } finally {
      restored = await source.evaluate(popupCapture, { op: 'restore', token });
    }
    if (receipt.dispatched === false) return { receipt, target_id: null };
    const requests = restored.requests;
    const actual = requests.length === 1 ? new URL(requests[0].url) : null;
    const expected = new URL(contract.expected_url);
    const matches =
      actual &&
      !actual.username &&
      !actual.password &&
      actual.origin === expected.origin &&
      actual.pathname === expected.pathname &&
      (!contract.source_url ||
        (!actual.hash && [...actual.searchParams].length === [...expected.searchParams].length)) &&
      [...expected.searchParams].every(
        ([key, value]) =>
          actual.searchParams.getAll(key).length === 1 && actual.searchParams.get(key) === value,
      );
    if (requests.length !== 1 || requests[0].target !== '_blank' || !matches)
      throw Object.assign(Error('BACKGROUND_POPUP_REQUEST_NOT_UNIQUE_OR_EXPECTED'), {
        dispatched: receipt.dispatched,
      });
    const sourceInfo = await identifyPage(source);
    let session;
    try {
      let targetId;
      if (createTarget) {
        targetId = await createTarget(requests[0].url);
      } else {
        session = await browser.newBrowserCDPSession();
        const created = await session.send('Target.createTarget', {
          url: requests[0].url,
          background: true,
          ...(sourceInfo.browser_context_id
            ? { browserContextId: sourceInfo.browser_context_id }
            : {}),
        });
        targetId = created?.targetId;
      }
      if (!targetId) throw Error('BACKGROUND_POPUP_CREATE_DELIVERY_UNKNOWN');
      return {
        receipt,
        target_id: targetId,
        source_target_id: sourceInfo.target_id || sourceInfo,
        expected_url: requests[0].url,
        background: true,
      };
    } catch (error) {
      error.dispatched = receipt.dispatched;
      throw error;
    } finally {
      if (session) await session.detach();
    }
  };
}

export { popupCapture };
