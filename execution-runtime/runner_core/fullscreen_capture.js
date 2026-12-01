/**
 * 观察指定DOM容器的一次原生全屏变化。仅监听可信事件，不调用全屏、点击或焦点API。
 * 产品负责提供唯一播放器；公共层保留同一节点与尝试身份，完成或超时释放监听。
 */
({ root, owner, attempt, before, desired }, arm = false) => {
  const valid =
    root?.isConnected &&
    typeof owner === 'string' &&
    owner.length > 0 &&
    /^[0-9a-f]{32}$/.test(attempt || '') &&
    ['true', 'false'].includes(before) &&
    ['true', 'false'].includes(desired) &&
    before !== desired;
  if (!valid) return { state: 'invalid_fullscreen_intent' };
  let entry = window.__runnerFullscreenCapture;
  const snapshot = () => ({
    state: entry.state,
    attempt: entry.attempt,
    owner: entry.owner,
    active: entry.active,
    trusted_event: entry.trustedEvent === true,
    root_matches: entry.root === root && root.isConnected,
    actual:
      document.fullscreenElement === root
        ? 'target'
        : document.fullscreenElement === null
          ? 'none'
          : 'other',
  });
  if (entry?.attempt === attempt) {
    if (
      entry.owner !== owner ||
      entry.root !== root ||
      entry.before !== before ||
      entry.desired !== desired
    )
      return { state: 'fullscreen_identity_changed' };
    return snapshot();
  }
  if (!arm)
    return entry && ['armed', 'unknown'].includes(entry.state)
      ? { state: 'previous_fullscreen_attempt_unresolved' }
      : null;
  if (entry && ['armed', 'unknown'].includes(entry.state))
    return { state: 'previous_fullscreen_attempt_unresolved' };
  if (before === 'true' ? document.fullscreenElement !== root : document.fullscreenElement !== null)
    return { state: 'fullscreen_baseline_changed' };
  entry?.cleanup?.();
  entry = { root, owner, attempt, before, desired, state: 'armed', active: true };
  let timer;
  const cleanup = () => {
    entry.active = false;
    clearTimeout(timer);
    document.removeEventListener('fullscreenchange', onChange);
    document.removeEventListener('fullscreenerror', onError);
  };
  function onChange(event) {
    if (!entry.active || event.isTrusted !== true) return;
    entry.trustedEvent = true;
    const actual = document.fullscreenElement;
    const expected = desired === 'true' ? root : null;
    entry.state = root.isConnected && actual === expected ? 'received' : 'unexpected_transition';
    cleanup();
  }
  function onError(event) {
    if (!entry.active || event.isTrusted !== true) return;
    entry.state = 'rejected';
    entry.trustedEvent = true;
    cleanup();
  }
  entry.cleanup = cleanup;
  window.__runnerFullscreenCapture = entry;
  document.addEventListener('fullscreenchange', onChange);
  document.addEventListener('fullscreenerror', onError);
  timer = setTimeout(() => {
    entry.state = 'unknown';
    cleanup();
  }, 10000);
  return snapshot();
};
