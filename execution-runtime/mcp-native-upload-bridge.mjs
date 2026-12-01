/**
 * 已有MCP Page的上传代理：复用canonical uploader的文件校验、预约和送达三态。
 * rpc仅传递DOM guard与原生setInputFiles指令；不连接CDP、不创建HTTP或常驻服务。
 * 当前MCP连接未声明isLocal，累计达到50MiB的文件在任何文件读取/派发前拒绝。
 */
import { createNativeUploader } from './file-upload.mjs';

export const MCP_UPLOAD_LIMIT_BYTES = 50 * 1024 * 1024;

/** 创建单一原target的代理；rpc必须在浏览器操作前再次核验传入targetId与url。 */
export function createMcpNativeUploadBridge({ rpc, outputRoot, targetId, getCurrentUrl }) {
  if (
    typeof rpc !== 'function' ||
    typeof getCurrentUrl !== 'function' ||
    typeof targetId !== 'string' ||
    !targetId
  ) {
    throw Error('MCP_UPLOAD_BINDING_REQUIRED');
  }
  const uploader = createNativeUploader({ outputRoot });
  const currentUrl = () => {
    const url = getCurrentUrl();
    if (typeof url !== 'string' || !url) throw Error('MCP_UPLOAD_URL_REQUIRED');
    return url;
  };
  const invoke = async (operation, args) => {
    const url = currentUrl();
    const reply = await rpc(operation, { targetId, url, ...args });
    if (!reply || reply.targetId !== targetId || reply.url !== url || currentUrl() !== url) {
      throw Error('MCP_UPLOAD_PIN_OR_URL_CHANGED');
    }
    return reply.result;
  };
  const page = {
    url: currentUrl,
    evaluate: (fn, arg) => invoke('eval', { functionSource: fn.toString(), arg }),
    locator: (selector) => ({
      setInputFiles: async (files, options) => {
        const result = await invoke('set_files', { selector, files, timeoutMs: options.timeout });
        if (result?.filesSet !== true) throw Error('MCP_UPLOAD_FILES_SET_RECEIPT_REQUIRED');
      },
    }),
  };
  return async (args) => {
    // 此限制反映当前真实MCP连接能力，不更改Playwright私有collocation标志。
    if (Array.isArray(args?.files)) {
      let size = 0;
      for (const file of args.files) {
        if (!Number.isSafeInteger(file?.size) || file.size < 0) {
          return { dispatched: false, terminal: true, reason: 'UPLOAD_INVALID_FILE_DESCRIPTOR' };
        }
        size += file.size;
        if (size >= MCP_UPLOAD_LIMIT_BYTES) {
          return {
            dispatched: false,
            terminal: true,
            reason: 'MCP_UPLOAD_REQUIRES_LOCAL_WORKER',
            limit_exclusive_bytes: MCP_UPLOAD_LIMIT_BYTES,
          };
        }
      }
    }
    return uploader(page, { ...args, browserTargetId: targetId });
  };
}
