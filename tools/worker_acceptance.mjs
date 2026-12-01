#!/usr/bin/env node
/**
 * 真 worker / HTTP / Python CLI 验收适配层。
 * 仅接入 browser_acceptance 自己启动的 headless Chrome；所有文件位于本轮 local 子目录。
 * 不运行 业务产品 或模型。可直接执行本文件，等价于 verify-browser --full-worker。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import net from 'node:net';
import path from 'node:path';
import { spawn, execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';

const execute = promisify(execFile);
const require = createRequire(import.meta.url);
const root = fileURLToPath(new URL('../', import.meta.url));

async function freePort() {
  const probe = net.createServer();
  await new Promise((resolve, reject) => {
    probe.once('error', reject);
    probe.listen(0, '127.0.0.1', resolve);
  });
  const port = probe.address().port;
  await new Promise((resolve) => probe.close(resolve));
  return port;
}

/** CLI 只解析脱敏 JSON，原始会话 token 始终留在本轮私有 session 文件。 */
export async function createWorkerHarness({
  endpoint,
  environment,
  modulePath,
  runId,
  python = 'python3',
  browserEngine = 'chrome',
}) {
  const local = path.join(root, 'local', 'acceptance-' + runId);
  await fs.mkdir(local, { recursive: true, mode: 0o700 });
  await fs.chmod(local, 0o700);
  const configPath = path.join(local, 'runner.local.json');
  const config = {
    python,
    node: process.execPath,
    playwright_module: modulePath ? path.resolve(modulePath) : require.resolve('playwright-core'),
    browser_engine: browserEngine,
    cdp: endpoint,
    environment,
    port: await freePort(),
    session_file: path.join(local, 'session.json'),
    pin_file: path.join(local, 'pin.json'),
    output_root: path.join(local, 'evidence'),
  };
  await fs.writeFile(configPath, JSON.stringify(config, null, 2), { mode: 0o600 });
  let stopped = false;
  const cli = async (action, args = []) => {
    const command = [
      path.join(root, 'runner.py'),
      'browser',
      action,
      '--config',
      configPath,
      ...args,
    ];
    let result;
    try {
      result = await execute(python, command, { cwd: root, timeout: 15000, maxBuffer: 1048576 });
    } catch (error) {
      let status;
      try {
        status = JSON.parse(error.stdout || '{}').status;
      } catch {}
      throw Error('Owned fixture browser CLI failed: ' + (status || error.code || 'unknown'));
    }
    try {
      return JSON.parse(result.stdout);
    } catch {
      throw Error('Owned fixture browser CLI returned invalid JSON');
    }
  };
  const close = async () => {
    if (stopped) return { status: 'ALREADY_STOPPED' };
    const result = await cli('stop');
    assert.equal(result.status, 'STOPPED');
    assert.equal(result.chrome_closed, false);
    assert.equal((await cli('status')).status, 'NEEDS_START');
    stopped = true;
    await fs.rm(local, { recursive: true, force: true });
    return result;
  };
  try {
    const initial = await cli('status');
    assert.equal(initial.status, 'NEEDS_START');
    const started = await cli('start');
    assert.equal(started.spawned, true);
    let current = started;
    const deadline = performance.now() + 15000;
    while (
      ['STARTING', 'WAITING_FOR_BROWSER_APPROVAL'].includes(current.status) &&
      performance.now() < deadline
    ) {
      await new Promise((resolve) => setTimeout(resolve, 50));
      current = await cli('status');
    }
    assert.equal(current.status, 'NEEDS_PIN');
    const session = JSON.parse(await fs.readFile(config.session_file, 'utf8'));
    const rpc = async (op, args = {}, token = session.token) => {
      const response = await fetch('http://127.0.0.1:' + session.port + '/', {
        method: 'POST',
        headers: { 'content-type': 'application/json', 'x-runner-token': token },
        body: JSON.stringify({ op, args }),
        signal: AbortSignal.timeout(15000),
      });
      const body = await response.json();
      if (!response.ok || body.error) {
        const reason =
          typeof body.reason === 'string' &&
          /^(execution_|pinned_|stale_|unsupported_|label_|changed_)[a-z_]+$/.test(body.reason)
            ? body.reason
            : 'rejected';
        throw Error('Owned worker RPC rejected ' + op + ': ' + response.status + ' ' + reason);
      }
      return body;
    };
    const wrongToken = await fetch('http://127.0.0.1:' + session.port + '/', {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-runner-token': 'not-the-token' },
      body: JSON.stringify({ op: 'status', args: {} }),
      signal: AbortSignal.timeout(2000),
    });
    assert.equal(wrongToken.status, 403);
    await wrongToken.text();
    const reused = await cli('start');
    assert.equal(reused.reused, true);
    assert.equal(reused.spawned, false);
    assert.equal(reused.pid, session.pid);
    const afterReuse = JSON.parse(await fs.readFile(config.session_file, 'utf8'));
    assert.equal(afterReuse.token, session.token);
    assert.equal(afterReuse.pid, session.pid);
    // 同端口的第二个 worker 必须先 bind 失败，不再向独立 Chrome 发起连接。
    const duplicateFile = path.join(local, 'duplicate-session.json');
    const duplicate = spawn(
      process.execPath,
      [path.join(root, 'execution-runtime/browser-worker.mjs')],
      {
        cwd: root,
        stdio: ['ignore', 'pipe', 'pipe'],
        env: {
          ...process.env,
          RUNNER_PLAYWRIGHT_MODULE: config.playwright_module,
          ...(endpoint ? { RUNNER_CDP: endpoint } : {}),
          RUNNER_BROWSER_ENGINE: browserEngine,
          RUNNER_ENVIRONMENT: environment,
          RUNNER_PORT: String(session.port),
          RUNNER_SESSION_FILE: duplicateFile,
          RUNNER_PIN_FILE: path.join(local, 'duplicate-pin.json'),
          RUNNER_OUTPUT_ROOT: config.output_root,
          RUNNER_CONNECT_TIMEOUT_MS: '0',
        },
      },
    );
    let duplicateLog = '';
    duplicate.stdout.on('data', (chunk) => {
      duplicateLog += chunk;
    });
    duplicate.stderr.on('data', (chunk) => {
      duplicateLog += chunk;
    });
    let timer;
    const duplicateExit = await new Promise((resolve, reject) => {
      timer = setTimeout(() => {
        duplicate.kill('SIGTERM');
        reject(Error('Owned duplicate worker did not reject occupied port'));
      }, 5000);
      duplicate.once('error', reject);
      duplicate.once('exit', (code) => resolve(code));
    }).finally(() => clearTimeout(timer));
    assert.notEqual(duplicateExit, 0);
    assert.match(duplicateLog, /EADDRINUSE/);
    await assert.rejects(fs.access(duplicateFile), /ENOENT/);
    assert.equal((await rpc('status')).status, 'connected');
    const operations = Object.fromEntries(
      ['status', 'pin', 'eval', 'native_act', 'screenshot_async'].map((op) => [
        op,
        (args) => rpc(op, args),
      ]),
    );
    return {
      ops: operations,
      rpc,
      cli,
      local,
      evidenceRoot: config.output_root,
      close,
      async pin(targetId) {
        const result = await cli('pin', ['--target-id', targetId]);
        assert.equal(result.status, 'RUNNING');
        assert.equal(result.business_identity.target_id, targetId);
        return (await rpc('status')).execution_pin;
      },
      evidence: {
        transport: 'real authenticated HTTP to real worker subprocess',
        cli: 'python runner.py browser status/start/pin/stop',
        worker_pid: session.pid,
        wrong_token_status: wrongToken.status,
        repeated_start: { reused: true, spawned: false, same_pid: true, same_session: true },
        duplicate_worker: { rejected: 'EADDRINUSE', session_file_not_created: true },
        connection_limit:
          'No direct Chrome connection-count measurement; duplicate rejects at local bind before worker connect path',
        model_calls: 0,
      },
    };
  } catch (error) {
    try {
      await close();
    } catch {
      error.message += '; owned worker cleanup requires local owner-record review at ' + local;
    }
    throw error;
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const { parseArguments, runAcceptance, usage } = await import('./browser_acceptance.mjs');
  try {
    const options = parseArguments(process.argv.slice(2));
    if (options.help) console.log(usage);
    else {
      const report = await runAcceptance({
        ...options,
        'full-worker': true,
        workerFactory: createWorkerHarness,
      });
      console.log(
        JSON.stringify({
          status: report.status,
          evidence: path.join(options.output, 'browser-acceptance.json'),
        }),
      );
      process.exitCode = report.status === 'PASS' ? 0 : 1;
    }
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
