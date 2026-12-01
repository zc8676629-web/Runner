/**
 * 页面变化监听函数：序列化后在既有 Page 内运行。
 * 首次安装 MutationObserver；后续等待版本号变化、地址变化或有界超时。
 * 信号只表示需要重新观察，具体就绪/成功仍由产品 Action 的条件判断。
 * 不调用网络、模型或输入操作；与 runner_core/browser.py 的条件等待配合。
 */
// One observer per retained Page; no focus, input, network or model operations.
(function pageEvents(policy, expectedUrl, revision, timeoutMs) {
  if (policy?.kind !== 'page_events') return null;
  const key = '__runnerPageEventsV1';
  let watch = window[key];
  if (!watch) {
    watch = { revision: 0, listeners: new Set() };
    watch.observer = new MutationObserver(() => {
      watch.revision++;
      for (const listener of [...watch.listeners]) listener();
    });
    // 新生标签可能尚无 body；Document 始终存在，也能观察 body 创建及替换。
    watch.observer.observe(document, {
      subtree: true,
      childList: true,
      characterData: true,
      attributes: true,
      attributeFilter: [
        'disabled',
        'aria-disabled',
        'aria-checked',
        'aria-selected',
        'class',
        'value',
      ],
    });
    window[key] = watch;
  }
  if (revision === undefined) return watch;
  if (location.href !== expectedUrl) return Promise.resolve({ reason: 'page_changed' });
  if (watch.revision !== revision) return Promise.resolve({ reason: 'changed' });
  return new Promise((resolve) => {
    let timer;
    const finish = (reason) => {
      clearTimeout(timer);
      watch.listeners.delete(changed);
      resolve({ reason, revision: watch.revision });
    };
    const changed = () => finish(location.href === expectedUrl ? 'changed' : 'page_changed');
    watch.listeners.add(changed);
    timer = setTimeout(
      () => finish(location.href === expectedUrl ? 'timeout' : 'page_changed'),
      Math.max(1, Math.min(timeoutMs, 1000)),
    );
  });
});
