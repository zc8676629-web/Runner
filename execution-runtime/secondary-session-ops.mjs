/**
 * 辅助后台页面的独立绑定，例如核验反馈工单。
 * 复用主 worker 的同一浏览器连接，只使用允许地址中唯一的既有标签。
 * 主任务与辅助页面各自保存身份；操作前再次检查地址，避免把后台动作发到方案页。
 */
// A separately pinned, explicitly authorized existing page on the SAME socket.
// No newPage, connect, bringToFront or arbitrary-origin fallback.
import fs from 'node:fs/promises';
import { createPinnedOps } from './pinned-session-ops.mjs';

/** 为受授权的辅助后台创建独立身份绑定，复用现有 socket 与截图队列。 */
export function createSecondaryOps({ browser, shots, setScreenshotPage, pinFile, allowedUrl }) {
  let ops = null,
    page = null,
    identity = null;
  const urlMatches = (url) => {
    try {
      const a = new URL(url),
        b = new URL(allowedUrl);
      return a.origin === b.origin && a.pathname === b.pathname;
    } catch {
      return false;
    }
  };
  const requirePage = () => {
    if (!page || page.isClosed()) throw Error('secondary_tab_closed_no_auto_rebind');
    if (!urlMatches(page.url())) throw Error('secondary_tab_url_changed');
    return page;
  };
  return {
    // 固定已有后台 target，保存文件存在时必须继续匹配原 target。
    async secondary_bind() {
      if (ops) {
        requirePage();
        return identity;
      }
      let saved;
      try {
        saved = JSON.parse(await fs.readFile(pinFile, 'utf8'));
      } catch {}
      const possible = browser
        .contexts()
        .flatMap((c) => c.pages())
        .filter((p) => urlMatches(p.url()));
      const candidates = [];
      for (const candidate of possible) {
        let session;
        try {
          session = await candidate.context().newCDPSession(candidate);
          const info = await session.send('Target.getTargetInfo');
          if (!saved?.target_id || saved.target_id === info.targetInfo.targetId)
            candidates.push({ page: candidate, target: info.targetInfo.targetId });
        } finally {
          if (session) await session.detach();
        }
      }
      if (candidates.length !== 1)
        throw Error('secondary_existing_tab_not_unique:' + candidates.length);
      page = candidates[0].page;
      ops = createPinnedOps({
        browser,
        shots,
        setScreenshotPage,
        pinFile,
        environment: allowedUrl,
      });
      identity = await ops.pin({ expectedTargetId: candidates[0].target });
      return identity;
    },
    async secondary_status() {
      return {
        bound: !!ops,
        url: page?.url() || null,
        closed: page?.isClosed() || false,
        identity,
      };
    },
    async secondary_eval(args) {
      requirePage();
      return ops.eval({ ...args, match: allowedUrl });
    },
    async secondary_native_act(args) {
      requirePage();
      return ops.native_act({ ...args, match: allowedUrl });
    },
    // 工单后台需要刷新后才能看到新记录；刷新前后都检查同一绑定页面。
    async secondary_reload() {
      const p = requirePage();
      await p.reload({ waitUntil: 'domcontentloaded', timeout: 15000 });
      requirePage();
      return { reloaded: true, url: p.url(), at: new Date().toISOString() };
    },
    async secondary_screenshot_async(args) {
      requirePage();
      return ops.screenshot_async({ ...args, match: allowedUrl });
    },
  };
}
