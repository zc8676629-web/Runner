/** 单次上传子进程：私有stdin配置、现有broker RPC、canonical uploader；无CDP/HTTP监听。 */
import {
  createMcpNativeUploadBridge,
  MCP_UPLOAD_LIMIT_BYTES,
} from './mcp-native-upload-bridge.mjs';

let text = '';
try {
  // 流式UTF-8解码保留跨chunk的中文路径字符，输入仍受总字节上限约束。
  process.stdin.setEncoding('utf8');
  for await (const chunk of process.stdin) {
    text += chunk;
    if (Buffer.byteLength(text, 'utf8') > 1024 * 1024) throw Error('MCP_UPLOAD_STDIN_LIMIT');
  }
  const input = JSON.parse(text);
  if (input.mode === 'capabilities') {
    process.stdout.write(
      JSON.stringify({
        protocol: 1,
        upload_proxy: true,
        limit_exclusive_bytes: MCP_UPLOAD_LIMIT_BYTES,
      }) + '\n',
    );
  } else {
    const endpoint = new URL(input.endpoint);
    if (
      !['http:'].includes(endpoint.protocol) ||
      !['127.0.0.1', 'localhost', '[::1]'].includes(endpoint.hostname)
    )
      throw Error('MCP_UPLOAD_LOOPBACK_REQUIRED');
    let currentUrl = input.url;
    const upload = createMcpNativeUploadBridge({
      outputRoot: input.outputRoot,
      targetId: input.targetId,
      getCurrentUrl: () => currentUrl,
      rpc: async (op, args) => {
        const response = await fetch(new URL('/mcp/upload-rpc', endpoint), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'x-runner-token': input.token },
          body: JSON.stringify({ transaction_id: input.transaction_id, op, args }),
          signal: AbortSignal.timeout(input.timeoutMs + 1000),
        });
        if (!response.ok) throw Error('MCP_UPLOAD_RPC_REJECTED');
        const reply = await response.json();
        currentUrl = reply.url;
        return reply;
      },
    });
    process.stdout.write(JSON.stringify(await upload(input.upload)) + '\n');
  }
} catch {
  // 不回显私有配置、认证头、本机路径或原异常信息。
  process.stdout.write(
    JSON.stringify({ dispatched: null, reason: 'MCP_UPLOAD_HELPER_FAILURE' }) + '\n',
  );
  process.exitCode = 1;
}
