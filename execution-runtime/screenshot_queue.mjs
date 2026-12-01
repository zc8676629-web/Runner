/**
 * 异步截图队列：问题文字先落盘，截图单独进行，不拖住执行路线。
 * 只允许一个在途截图；超时后仍占用槽位，直到底层请求结束，避免后台积压。
 * 元数据保留超时、现场变化、超大小等缺图原因；只有截图成功才发布最终图片。
 */
// Nonblocking, bounded screenshot evidence. A stuck capture never accumulates a queue.
import fs from 'node:fs/promises';
import crypto from 'node:crypto';
import path from 'node:path';

/** 单在途截图任务，结果和缺图原因都保存在图片旁的 JSON 中。 */
export function createScreenshotQueue(
  { fs, path, crypto, monotonicNow = () => performance.now() },
  options,
) {
  class BoundedScreenshotQueue {
    /** 注入取景/现场函数与保存根目录；期限和字节上限由这里统一控制。 */
    constructor({ capture, epoch, outputRoot, deadlineMs = 1200, maxBytes = 1048576 }) {
      if (!Number.isFinite(deadlineMs) || deadlineMs <= 0)
        throw Error('invalid_screenshot_timeout');
      Object.assign(this, {
        capture,
        epoch,
        outputRoot: path.resolve(outputRoot),
        deadlineMs,
        maxBytes,
      });
      this.busy = false;
      this.last = null;
    }
    /** 立即返回 accepted，不等待截图；忙时丢弃新请求而不是积压。 */
    enqueue({ file, event, expectedUrl, captureTimeoutMs, captureDeadlineMs }) {
      if (
        captureTimeoutMs !== undefined &&
        (!Number.isInteger(captureTimeoutMs) || captureTimeoutMs < 1 || captureTimeoutMs > 30000)
      )
        throw Error('invalid_screenshot_timeout');
      if (
        captureDeadlineMs !== undefined &&
        (captureTimeoutMs === undefined ||
          !Number.isFinite(captureDeadlineMs) ||
          captureDeadlineMs <= 0)
      )
        throw Error('invalid_screenshot_deadline');
      const budget = captureTimeoutMs ?? this.deadlineMs;
      // 墙钟仅在入口投影一次，其后本侧只扣单调时间，回拨不会延长本侧预算。
      // 跨进程传输期间若发生墙钟回拨，最多仍只给本次预算；Python单调等待保持总门禁。
      const remaining =
        captureDeadlineMs === undefined
          ? budget
          : Math.max(0, Math.min(budget, captureDeadlineMs - Date.now()));
      let deadline;
      const target = path.resolve(file);
      if (!target.startsWith(this.outputRoot + path.sep) || !target.endsWith('.jpg'))
        throw new Error('screenshot_path_outside_output_root');
      const id = crypto.randomUUID();
      if (this.busy) return { accepted: false, id, status: 'dropped_busy' };
      this.busy = true;
      const record = {
        id,
        event,
        expectedUrl,
        file: target,
        status: 'pending',
        requestedAt: new Date().toISOString(),
        ...(captureTimeoutMs === undefined
          ? {}
          : { captureTimeoutMs, captureDeadlineMs, remainingAtEnqueueMs: remaining }),
      };
      this.last = record;
      const metadata = target + '.json';
      // 元数据原子发布，主流程可随时读取完整的 pending/完成/缺图状态。
      const persist = async () => {
        await fs.mkdir(path.dirname(target), { recursive: true });
        const tmp = metadata + '.tmp';
        await fs.writeFile(tmp, JSON.stringify(record, null, 2));
        await fs.rename(tmp, metadata);
      };
      let expired = false;
      // 只标记期限已过；直到底层返回才释放槽位，避免超时造成并发风暴。
      const expire = () => {
        expired = true;
        record.status = 'capture_timeout';
        record.finishedAt = new Date().toISOString();
      };
      const outOfTime = async () => {
        if (!expired && (await monotonicNow()) >= deadline) expire();
        return expired;
      };
      const timer = setTimeout(() => {
        expire();
        void persist().catch(() => {});
      }, remaining);
      void (async () => {
        try {
          deadline = (await monotonicNow()) + remaining;
          if (await outOfTime()) return;
          const before = await this.epoch();
          if (await outOfTime()) return;
          if (before.url !== expectedUrl) throw new Error('screenshot_identity_changed');
          const image = await this.capture({
            timeoutMs: Math.max(1, remaining),
            deadlineMs: deadline,
            explicitBudget: captureTimeoutMs !== undefined,
          });
          if (image.framing) record.framing = image.framing;
          if (await outOfTime()) return;
          const after = await this.epoch();
          if (await outOfTime()) return;
          if (JSON.stringify(before) !== JSON.stringify(after)) {
            record.status = 'discarded_page_changed';
            return;
          }
          if (image.length > this.maxBytes) {
            record.status = 'discarded_oversize';
            return;
          }
          if (image.framing) {
            record.sha256 = Buffer.from(await crypto.subtle.digest('SHA-256', image)).toString('hex');
          }
          await fs.mkdir(path.dirname(target), { recursive: true });
          if (await outOfTime()) return;
          const tmp = target + '.tmp';
          await fs.writeFile(tmp, image);
          if (await outOfTime()) {
            await fs.rm(tmp, { force: true });
            return;
          }
          await fs.rename(tmp, target);
          if (await outOfTime()) {
            await fs.rm(target, { force: true });
            return;
          }
          record.status = 'captured';
          record.bytes = image.length;
          // 这是截图前后稳定观察到的实际页面，不以调用方expectedUrl冒充捕获事实。
          record.capturedUrl = after.url;
          record.capturedEpoch = after;
          record.capturedAt = new Date().toISOString();
        } catch (error) {
          if (error.message === 'screenshot_capture_budget_exhausted') expire();
          if (!expired) {
            record.status = 'missing';
            record.errorType = error.name;
            record.reason = String(error.message).slice(0, 120);
          }
        } finally {
          clearTimeout(timer);
          this.busy = false;
          record.finishedAt = new Date().toISOString();
          await persist().catch(() => {});
        }
      })();
      return { accepted: true, id, status: 'pending', metadata };
    }
  }

  return new BoundedScreenshotQueue(options);
}

/** Node worker默认注入本机文件服务；MCP复用同一队列并注入鉴权存储桥。 */
export class ScreenshotQueue {
  constructor(options) {
    return createScreenshotQueue({ fs, path, crypto }, options);
  }
}
