/**
 * 公共原生文件上传：从本机路径流式校验文件，通过已绑定 Page 设置真实 file input。
 * 输入是固定文件指纹与当前候选票据；输出只证明文件已设置，不代表服务端上传或解析成功。
 * 持久预约按 uploadId 防止断线、超时或重启后重复上传；不连接浏览器、不打开文件选择窗。
 */
import fs from 'node:fs/promises';
import { constants } from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';

class UploadError extends Error {
  constructor(code) {
    super(code);
    this.code = code;
  }
}

const fail = (code) => {
  throw new UploadError(code);
};
const digest = (value) => crypto.createHash('sha256').update(value).digest('hex');
const signature = (stat) => [stat.dev, stat.ino, stat.size, stat.mtimeMs, stat.ctimeMs].join(':');
const publicFiles = (files) => files.map(({ name, size, sha256 }) => ({ name, size, sha256 }));

/** 逐块计算文件指纹，最多保留一个 1MiB 数据块，不向浏览器传递 base64。 */
async function inspectFiles(files, signal, checkDeadline) {
  if (!Array.isArray(files) || files.length < 1 || files.length > 32)
    fail('UPLOAD_INVALID_FILE_COUNT');
  const seen = new Set();
  const result = [];
  for (const expected of files) {
    checkDeadline();
    if (
      !expected ||
      typeof expected.path !== 'string' ||
      !path.isAbsolute(expected.path) ||
      !Number.isSafeInteger(expected.size) ||
      expected.size < 0 ||
      !/^[a-f0-9]{64}$/.test(expected.sha256 || '')
    )
      fail('UPLOAD_INVALID_FILE_DESCRIPTOR');
    const before = await fs.lstat(expected.path);
    if (!before.isFile() || before.isSymbolicLink()) fail('UPLOAD_NOT_REGULAR_FILE');
    const canonical = await fs.realpath(expected.path);
    if (seen.has(canonical)) fail('UPLOAD_DUPLICATE_FILE');
    seen.add(canonical);
    const handle = await fs.open(
      canonical,
      constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK,
    );
    try {
      const stat = await handle.stat();
      if (!stat.isFile() || signature(stat) !== signature(before)) fail('UPLOAD_FILE_CHANGED');
      if (stat.size !== expected.size) fail('UPLOAD_SIZE_MISMATCH');
      const hash = crypto.createHash('sha256');
      const stream = handle.createReadStream({
        autoClose: false,
        highWaterMark: 1024 * 1024,
        signal,
      });
      for await (const chunk of stream) {
        checkDeadline();
        hash.update(chunk);
      }
      if (signature(await handle.stat()) !== signature(stat)) fail('UPLOAD_FILE_CHANGED');
      if (hash.digest('hex') !== expected.sha256) fail('UPLOAD_HASH_MISMATCH');
      result.push({
        path: canonical,
        name: path.basename(expected.path),
        size: expected.size,
        sha256: expected.sha256,
        signature: signature(stat),
      });
    } finally {
      await handle.close();
    }
  }
  return result;
}

async function unchanged(files) {
  for (const file of files) {
    const stat = await fs.lstat(file.path);
    if (!stat.isFile() || stat.isSymbolicLink() || signature(stat) !== file.signature)
      fail('UPLOAD_FILE_CHANGED');
  }
}

/** 在页面内校验当次候选；隐藏 file input 是合法上传控件，不要求 pointer 可见。 */
export function guardFileInput({ target, observationToken, marker, count, mark = true }) {
  const record = window.__runnerAutoTargets?.get(target);
  const element = record?.element;
  if (
    !record ||
    record.token !== observationToken ||
    record.url !== location.href ||
    !element?.isConnected
  )
    return { ok: false, reason: 'UPLOAD_STALE_CANDIDATE' };
  if (element.tagName !== 'INPUT' || element.type !== 'file')
    return { ok: false, reason: 'UPLOAD_TARGET_NOT_FILE_INPUT' };
  if (
    element.disabled ||
    element.matches(':disabled') ||
    element.getAttribute('aria-disabled') === 'true'
  )
    return { ok: false, reason: 'UPLOAD_INPUT_DISABLED' };
  if (element.webkitdirectory) return { ok: false, reason: 'UPLOAD_DIRECTORY_UNSUPPORTED' };
  if (count > 1 && !element.multiple) return { ok: false, reason: 'UPLOAD_INPUT_NOT_MULTIPLE' };
  const label = element.innerText || element.getAttribute('aria-label') || record.field || '表单';
  if (label !== record.label) return { ok: false, reason: 'UPLOAD_LABEL_CHANGED' };
  if (mark) element.setAttribute('data-runner-upload-id', marker);
  return { ok: true, label, multiple: !!element.multiple, accept: element.accept || '' };
}

async function persist(file, value) {
  const temporary = file + '.' + crypto.randomUUID() + '.tmp';
  try {
    await fs.writeFile(temporary, JSON.stringify(value), { mode: 0o600, flag: 'wx' });
    await fs.rename(temporary, file);
  } finally {
    await fs.unlink(temporary).catch(() => {});
  }
}

/** 创建绑定当前本机证据目录的上传器；调用者必须先按 pin 选出同一 Page。 */
export function createNativeUploader({ outputRoot }) {
  if (typeof outputRoot !== 'string' || !path.isAbsolute(outputRoot))
    throw Error('UPLOAD_OUTPUT_ROOT_REQUIRED');
  const journalRoot = path.join(outputRoot, '.uploads');
  const inFlight = new Set();
  const activePages = new WeakSet();
  return async (page, args) => {
    const { uploadId, target, observationToken, files, timeoutMs = 30000 } = args;
    if (
      typeof uploadId !== 'string' ||
      uploadId.length < 1 ||
      uploadId.length > 256 ||
      typeof target !== 'string' ||
      !target ||
      typeof observationToken !== 'string' ||
      !observationToken ||
      !Number.isInteger(timeoutMs) ||
      timeoutMs < 100 ||
      timeoutMs > 60000
    )
      return { dispatched: false, terminal: true, reason: 'UPLOAD_INVALID_REQUEST' };
    if (inFlight.has(uploadId))
      return { dispatched: null, status: 'delivery_unknown', reason: 'UPLOAD_IN_PROGRESS' };
    if (activePages.has(page))
      return { dispatched: false, terminal: true, reason: 'UPLOAD_PAGE_BUSY' };
    inFlight.add(uploadId);
    activePages.add(page);
    const until = Date.now() + timeoutMs;
    const controller = new AbortController();
    let reserved = false;
    let expired = false;
    let journal;
    let fingerprint;
    let checked;
    const checkDeadline = () => {
      if (expired || Date.now() >= until) fail('UPLOAD_DEADLINE');
    };
    const failure = (reason) => ({
      dispatched: reserved ? null : false,
      ...(reserved ? { status: 'delivery_unknown' } : { terminal: true }),
      reason,
      upload_id: uploadId,
    });
    let timer;
    const work = async () => {
      try {
        checked = await inspectFiles(files, controller.signal, checkDeadline);
        checkDeadline();
        const url = page.url();
        fingerprint = digest(
          JSON.stringify({
            url,
            target,
            browserTargetId: args.browserTargetId || null,
            files: checked.map(({ signature, ...v }) => v),
          }),
        );
        await fs.mkdir(journalRoot, { recursive: true, mode: 0o700 });
        if (
          !(await fs.lstat(journalRoot)).isDirectory() ||
          (await fs.lstat(journalRoot)).isSymbolicLink()
        )
          fail('UPLOAD_JOURNAL_INVALID');
        journal = path.join(journalRoot, digest(uploadId) + '.json');
        try {
          const existing = JSON.parse(await fs.readFile(journal, 'utf8'));
          if (existing.fingerprint !== fingerprint) fail('UPLOAD_ID_CONFLICT');
          return existing.receipt
            ? { ...existing.receipt, reused: true }
            : { dispatched: null, status: 'delivery_unknown', upload_id: uploadId, reused: true };
        } catch (error) {
          if (error.code !== 'ENOENT') throw error;
        }
        const marker = crypto.randomUUID();
        const guardArgs = { target, observationToken, marker, count: checked.length };
        const guard = await page.evaluate(guardFileInput, guardArgs);
        if (!guard.ok) fail(guard.reason);
        await unchanged(checked);
        const finalGuard = await page.evaluate(guardFileInput, { ...guardArgs, mark: false });
        if (!finalGuard.ok || page.url() !== url) fail(finalGuard.reason || 'UPLOAD_PAGE_CHANGED');
        checkDeadline();
        // 排他创建即持久预约。进程在此后退出时也不能重放原上传。
        try {
          const handle = await fs.open(journal, 'wx', 0o600);
          reserved = true;
          try {
            await handle.writeFile(
              JSON.stringify({ upload_id: uploadId, fingerprint, state: 'armed' }),
            );
            await handle.sync();
          } finally {
            await handle.close();
          }
        } catch (error) {
          if (error.code === 'EEXIST')
            return {
              dispatched: null,
              status: 'delivery_unknown',
              reason: 'UPLOAD_ALREADY_RESERVED',
              upload_id: uploadId,
            };
          throw error;
        }
        checkDeadline();
        // Playwright 从本机路径设置文件；不触发系统文件选择窗，也不改浏览器下载策略。
        await page.locator('[data-runner-upload-id="' + marker + '"]').setInputFiles(
          checked.map((file) => file.path),
          { timeout: Math.max(1, until - Date.now()) },
        );
        checkDeadline();
        await unchanged(checked);
        const receipt = {
          dispatched: true,
          status: 'files_set',
          mode: 'native_file_input',
          upload_id: uploadId,
          files: publicFiles(checked),
          accept: guard.accept,
          multiple: guard.multiple,
          url,
          at: Date.now(),
        };
        await persist(journal, { upload_id: uploadId, fingerprint, state: 'files_set', receipt });
        return receipt;
      } catch (error) {
        const receipt = failure(
          error instanceof UploadError
            ? error.code
            : reserved
              ? 'UPLOAD_DELIVERY_UNKNOWN'
              : 'UPLOAD_PREFLIGHT_FAILED',
        );
        if (reserved && journal) {
          // 保存失败不改变未知送达结论；原 armed 文件仍能阻止重放。
          await persist(journal, {
            upload_id: uploadId,
            fingerprint,
            state: 'unknown',
            receipt,
          }).catch(() => {});
        }
        return receipt;
      }
    };
    // 超时回执返回后底层命令仍可能在途，直到命令结束前保持页级互斥。
    const pending = work().finally(() => {
      inFlight.delete(uploadId);
      activePages.delete(page);
    });
    try {
      return await Promise.race([
        pending,
        new Promise((resolve) => {
          timer = setTimeout(() => {
            expired = true;
            controller.abort();
            resolve(failure('UPLOAD_DEADLINE'));
          }, timeoutMs);
        }),
      ]);
    } finally {
      clearTimeout(timer);
    }
  };
}
