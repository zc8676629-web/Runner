/** 在独立无界面 WebKit 中提供标签身份、后台开页和本地下载，供同一 Runner worker 使用。 */
import crypto from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { guardPinnedDialogs } from './chrome-download-policy.mjs';
import { matchesEnvironmentUrl } from './pinned-session-ops.mjs';

/** 只启动 Runner 拥有的 WebKit，不连接日常浏览器或借用其配置。 */
export async function launchRunnerWebKit(modulePath, profile, downloads) {
  const imported = await import(pathToFileURL(modulePath).href);
  const webkit = imported.webkit || imported.default?.webkit;
  if (!webkit?.launchPersistentContext) throw Error('WEBKIT_EXPORT_REQUIRED');
  await fs.mkdir(downloads, { recursive: true, mode: 0o700 });
  let context;
  try {
    context = await webkit.launchPersistentContext(profile, {
      headless: true,
      acceptDownloads: true,
      handleSIGTERM: false,
      timeout: 20000,
    });
  } catch (error) {
    if (error.message.includes("Executable doesn't exist")) throw Error('WEBKIT_NOT_INSTALLED');
    throw Error('WEBKIT_LAUNCH_FAILED', { cause: error });
  }

  const ids = new WeakMap();
  const targetId = (page) => {
    if (!ids.has(page)) ids.set(page, crypto.randomUUID());
    return ids.get(page);
  };
  const targetInfo = async (page) => {
    const opener = await page.opener();
    return {
      target_id: targetId(page),
      opener_id: opener ? targetId(opener) : null,
      opener_frame_id: null,
      browser_context_id: null,
    };
  };
  const targets = () =>
    context.pages().map((page) => ({
      target_id: targetId(page),
      type: 'page',
      url: page.url(),
    }));
  const createTarget = async (url) => {
    const page = await context.newPage();
    // 创建后导航送达不明时保留原页，调用方检查目标清单再决定如何处理。
    await page.goto(url, { waitUntil: 'commit', timeout: 8000 });
    return targetId(page);
  };
  const diagnose = async ({ target_id, environment }) => {
    const page = context.pages().find((candidate) => targetId(candidate) === target_id);
    if (!page || !matchesEnvironmentUrl(page.url(), environment))
      throw Error('diagnose_target_outside_environment');
    const runtime = await page.evaluate(() => ({
      href: location.href,
      title: document.title,
      ready: document.readyState,
    }));
    if (runtime.href !== page.url() || !matchesEnvironmentUrl(runtime.href, environment))
      throw Error('diagnose_target_runtime_identity_changed');
    return { read_only: true, runtime, navigation_performed: false };
  };
  const downloadPolicy = { mode: 'isolated-webkit', directory: downloads, last_error: null };
  const pendingDownloads = new Set();
  const observeDownloads = (page) =>
    page.on('download', (download) => {
      const name = download.suggestedFilename();
      const temporary = path.join(downloads, '.' + crypto.randomUUID() + '.download');
      const save = async () => {
        try {
          if (
            !name ||
            name === '.' ||
            name === '..' ||
            name !== path.basename(name) ||
            name.includes('\\')
          )
            throw Error('WEBKIT_DOWNLOAD_FILENAME_INVALID');
          await download.saveAs(temporary);
          // 保留站点文件名，已有同名文件时保留原件并标记下载结果。
          await fs.link(temporary, path.join(downloads, name));
        } catch (error) {
          downloadPolicy.last_error =
            error.code === 'EEXIST' ? 'WEBKIT_DOWNLOAD_FILE_EXISTS' : 'WEBKIT_DOWNLOAD_SAVE_FAILED';
        } finally {
          await fs.unlink(temporary).catch(() => {});
        }
      };
      const pending = save().finally(() => pendingDownloads.delete(pending));
      pendingDownloads.add(pending);
    });
  for (const page of context.pages()) observeDownloads(page);
  context.on('page', observeDownloads);
  return {
    browser: context.browser(),
    downloadPolicy,
    targets,
    createTarget,
    diagnose,
    targetInfo,
    enableBackground: async (page) => guardPinnedDialogs(page, { async detach() {} }),
    async close() {
      // 停止服务时给已开始保存的下载一个短暂的完成机会。
      let timer;
      try {
        await Promise.race([
          Promise.allSettled(pendingDownloads),
          new Promise((resolve) => {
            timer = setTimeout(resolve, 750);
          }),
        ]);
      } finally {
        clearTimeout(timer);
        await context.close();
      }
    },
  };
}
