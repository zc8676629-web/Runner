/**
 * 浏览器接管策略：保留用户日常 Chrome 的正常下载行为。
 * noDefaults 避免 Playwright 接管全局下载；default 恢复浏览器原文件名和下载目录。
 * 后台执行只在固定 Page 上启用焦点仿真，不切换系统前台或激活浏览器标签。
 */
// Attach to the user's daily Chrome without taking ownership of its downloads.
// noDefaults prevents allowAndName/temp artifacts on new attaches. Restoring
// `default` separately also removes an override left by a previous controller.
/** 清除自动化下载覆盖策略，让 Chrome 自己保存文件名与日常下载位置。 */
export async function restoreNativeDownloads(browser) {
  const session = await browser.newBrowserCDPSession();
  try {
    await session.send('Browser.setDownloadBehavior', { behavior: 'default' });
    return { mode: 'chrome-default', restoredAt: new Date().toISOString() };
  } finally {
    await session.detach();
  }
}

/** 仅尝试一次连接；下载策略恢复失败就报错，不关闭用户 Chrome 或循环请求授权。 */
export async function connectDailyChrome(chromium, endpoint, timeout = 0) {
  let loopback = false;
  try {
    const address = new URL(endpoint);
    loopback =
      ['http:', 'https:', 'ws:', 'wss:'].includes(address.protocol) &&
      ['127.0.0.1', 'localhost', '[::1]'].includes(address.hostname);
  } catch {
    /* 由 Playwright 保留原来的地址校验错误。 */
  }
  // 同机 CDP 必须显式声明共用文件系统，原生上传超过50MiB时才可直接引用本机路径。
  // 只对明确回环地址启用；远端浏览器不能假定能读取此电脑的文件。
  const browser = await chromium.connectOverCDP(endpoint, {
    timeout,
    noDefaults: true,
    ...(loopback ? { isLocal: true } : {}),
  });
  // Fail closed for automation if restoring native downloads fails. Do not
  // retry, change download directories, or close the user's browser/context.
  const downloadPolicy = await restoreNativeDownloads(browser);
  return { browser, downloadPolicy };
}

// noDefaults also disables Playwright's usual focus emulation. Restore that
// capability only for our pinned page, so background rAF/actionability works.
// This does not activate a Chrome tab or move OS focus. Keep the logical
// session alive: Chromium ties emulation settings to its CDP session lifetime.
/** 为固定页面维持后台可操作性；返回的逻辑 CDP session 必须由调用者保留。 */
export async function enablePinnedBackgroundExecution(page) {
  const session = await page.context().newCDPSession(page);
  try {
    await session.send('Emulation.setFocusEmulationEnabled', { enabled: true });
    return guardPinnedDialogs(page, session);
  } catch (error) {
    await session.detach();
    throw error;
  }
}

/** 绑定期间拦住意外离开当前页面的请求，释放绑定时移除监听。 */
export function guardPinnedDialogs(page, session) {
  session.nativeDialogs = { beforeunload_cancelled: 0, last_error: null };
  const handleDialog = (dialog) => {
    const beforeunload = dialog.type() === 'beforeunload';
    if (!beforeunload && page.listenerCount('dialog') > 1) return;
    dialog.dismiss().then(
      () => {
        if (beforeunload) session.nativeDialogs.beforeunload_cancelled++;
      },
      () => {
        session.nativeDialogs.last_error = 'native_dialog_dismiss_failed';
      },
    );
  };
  page.on('dialog', handleDialog);
  const detach = session.detach.bind(session);
  session.detach = async () => {
    page.off('dialog', handleDialog);
    await detach();
  };
  return session;
}
