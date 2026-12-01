#!/usr/bin/env node
/**
 * 上传能力真浏览器验收：显式启动自己拥有的 headless Chrome、worker 和本机收件服务。
 * 生成合法小 WebM 与大文件夹具，检查真实 multipart 名称/哈希、隐藏多选控件和未知回执接续。
 * 不连接日常 Chrome、不读取登录态/Key、不打开预览、不修改远端；运行结果写入显式目录。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import crypto from 'node:crypto';
import { spawn, execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { createRequire } from 'node:module';
import { pathToFileURL, fileURLToPath } from 'node:url';
import { createWorkerHarness } from './worker_acceptance.mjs';

const require = createRequire(import.meta.url);
const execute = promisify(execFile);
const sourceRoot = fileURLToPath(new URL('../', import.meta.url));
export const usage =
  'Usage: node tools/upload_acceptance.mjs --output <new-directory> [--chrome <executable>] [--python <executable>]';

/** 只接受公开路径参数；help 和参数校验均不启动浏览器。 */
export function parseArguments(argv) {
  if (argv.includes('--help') || argv.includes('-h')) return { help: true };
  const options = {};
  for (let index = 0; index < argv.length; index++) {
    const key = argv[index];
    if (
      !['--output', '--chrome', '--python'].includes(key) ||
      !argv[index + 1] ||
      argv[index + 1].startsWith('--')
    )
      throw Error(usage);
    options[key.slice(2)] = argv[++index];
  }
  if (!options.output) throw Error('Explicit --output directory is required');
  options.output = path.resolve(options.output);
  return options;
}

async function until(read, predicate, label, timeout = 15000) {
  const until = performance.now() + timeout;
  while (performance.now() < until) {
    let value;
    try {
      value = await read();
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
    if (predicate(value)) return value;
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
  throw Error('Acceptance timeout: ' + label);
}

const html = `<!doctype html><meta charset="utf-8"><title>Runner上传隔离验收</title>
<input id="media" type="file" multiple accept="video/*" style="display:none"><output id="result"></output>
<script>media.onchange=async()=>{ const files=[...media.files];let response;
if(files[0].name==='large-fixture.bin') response=await fetch('/large',{method:'POST',body:files[0]});
else {const body=new FormData();for(const file of files)body.append('media',file);response=await fetch('/upload',{method:'POST',body});}
result.textContent=await response.text();result.dataset.count=String(Number(result.dataset.count||0)+1); };</script>`;

/** 仅解析此工具生成的小视频multipart；大文件单独流式接收，避免验收工具本身攒大缓冲。 */
function multipartFiles(buffer, contentType) {
  const boundary = /boundary=(?:"([^"]+)"|([^;]+))/.exec(contentType);
  assert.ok(boundary, 'multipart boundary required');
  const separator = '--' + (boundary[1] || boundary[2]);
  return buffer
    .toString('latin1')
    .split(separator)
    .slice(1, -1)
    .map((part) => {
      const split = part.indexOf('\r\n\r\n');
      const header = part.slice(0, split);
      const name = /filename="([^"]+)"/.exec(header)?.[1];
      const content = Buffer.from(part.slice(split + 4, -2), 'latin1');
      return {
        name: Buffer.from(name, 'latin1').toString('utf8'),
        size: content.length,
        sha256: crypto.createHash('sha256').update(content).digest('hex'),
      };
    });
}

/** 运行完整生产worker传输验收；所有 Chrome/profile/会话均属于本次工具并在结束时清理。 */
export async function runAcceptance(options) {
  await fs.mkdir(options.output, { recursive: true });
  const reportPath = path.join(options.output, 'upload-acceptance.json');
  try {
    await fs.access(reportPath);
    throw Error('Existing evidence must not be overwritten');
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  const temporary = await fs.mkdtemp(path.join(os.tmpdir(), 'runner-upload-acceptance-'));
  const profile = path.join(temporary, 'owned-profile');
  await fs.mkdir(profile);
  const report = {
    status: 'RUNNING',
    scope: 'isolated local HTTP + owned headless Chrome + actual worker authenticated HTTP',
    started_at: new Date().toISOString(),
    checks: [],
    model_calls: 0,
    product_business_writes: 0,
    limits: [
      'Synthetic local endpoint, not 业务产品 product acceptance',
      'The 64MiB binary checks file transport, not video decoding or product analysis',
      'Transport-timeout exercise withholds the real worker response using a local proxy',
      'No OS foreground measurement; owned browser is headless and upload path does not activate targets',
      'Selecting an unchanged file list may not emit another change event; deliberate same-file reupload requires an explicit product action, never hidden clearing',
    ],
  };
  let server, chrome, harness, chromeExit;
  const results = [];
  let rpc, delayResolve;
  const record = (name, details) => report.checks.push({ name, result: 'PASS', ...details });
  try {
    server = http.createServer(async (req, res) => {
      try {
        if (req.url === '/upload' && req.method === 'POST') {
          const chunks = [];
          let size = 0;
          for await (const chunk of req) {
            size += chunk.length;
            if (size > 1048576) throw Error('fixture multipart too large');
            chunks.push(chunk);
          }
          const files = multipartFiles(Buffer.concat(chunks), req.headers['content-type'] || '');
          results.push({ kind: 'multipart', files });
          res.writeHead(200, { 'content-type': 'application/json' });
          res.end(JSON.stringify(files));
          return;
        }
        if (req.url === '/large' && req.method === 'POST') {
          const hash = crypto.createHash('sha256');
          let size = 0;
          for await (const chunk of req) {
            size += chunk.length;
            hash.update(chunk);
          }
          const files = [{ name: 'large-fixture.bin', size, sha256: hash.digest('hex') }];
          results.push({ kind: 'stream', files });
          res.writeHead(200, { 'content-type': 'application/json' });
          res.end(JSON.stringify(files));
          return;
        }
        if (req.url === '/delayed-rpc' && req.method === 'POST') {
          let body = '';
          for await (const chunk of req) body += chunk;
          const receipt = await rpc('native_upload', JSON.parse(body));
          delayResolve?.(receipt);
          setTimeout(() => {
            if (!res.destroyed) {
              res.writeHead(200, { 'content-type': 'application/json' });
              res.end(JSON.stringify(receipt));
            }
          }, 250);
          return;
        }
        res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
        res.end(html);
      } catch {
        res.writeHead(500);
        res.end('fixture request failed');
      }
    });
    await new Promise((resolve, reject) => {
      server.once('error', reject);
      server.listen(0, '127.0.0.1', resolve);
    });
    const origin = 'http://127.0.0.1:' + server.address().port;
    const executable =
      options.chrome ||
      process.env.CHROME_EXECUTABLE_PATH ||
      '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
    chrome = spawn(
      executable,
      [
        '--headless=new',
        '--disable-gpu',
        '--disable-background-networking',
        '--disable-component-update',
        '--no-first-run',
        '--no-default-browser-check',
        '--remote-debugging-port=0',
        '--user-data-dir=' + profile,
        origin + '/',
      ],
      { stdio: ['ignore', 'ignore', 'ignore'], detached: true },
    );
    chromeExit = new Promise((resolve) => {
      chrome.once('exit', resolve);
      chrome.once('error', resolve);
    });
    const devtools = await until(
      () => fs.readFile(path.join(profile, 'DevToolsActivePort'), 'utf8'),
      (value) => /^\d+\n/.test(value || ''),
      'owned Chrome endpoint',
    );
    const [port, browserPath] = devtools.trim().split('\n');
    harness = await createWorkerHarness({
      endpoint: 'ws://127.0.0.1:' + port + browserPath,
      environment: origin + '/',
      modulePath: require.resolve('playwright-core'),
      runId: 'upload-' + crypto.randomUUID(),
      python: options.python || process.env.RUNNER_ACCEPTANCE_PYTHON || 'python3',
    });
    // harness私有session仅在本机读取；输出报告绝不包含token或浏览器profile。
    const session = JSON.parse(
      await fs.readFile(path.join(path.dirname(harness.evidenceRoot), 'session.json'), 'utf8'),
    );
    rpc = async (op, args = {}) => {
      const response = await fetch('http://127.0.0.1:' + session.port + '/', {
        method: 'POST',
        headers: { 'content-type': 'application/json', 'x-runner-token': session.token },
        body: JSON.stringify({ op, args }),
        signal: AbortSignal.timeout(70000),
      });
      const body = await response.json();
      if (!response.ok || body.error) throw Error('Owned worker rejected ' + op);
      return body;
    };
    const initial = await harness.ops.status();
    const target = initial.pages.find((page) => page.url === origin + '/');
    assert.ok(target);
    await harness.pin(target.target_id);
    assert.ok((await harness.ops.status()).capabilities.includes('native_upload'));
    record(
      'one owned worker, explicit target pin, authenticated RPC and duplicate-start protection',
      harness.evidence,
    );
    const evaluate = async (expr) => (await rpc('eval', { match: origin, expr })).result;
    const mediaBytes = await evaluate(
      `(async()=>{const canvas=document.createElement('canvas');canvas.width=32;canvas.height=32;const stream=canvas.captureStream(10);const chunks=[];const recorder=new MediaRecorder(stream,{mimeType:'video/webm'});const done=new Promise(resolve=>recorder.onstop=resolve);recorder.ondataavailable=event=>chunks.push(event.data);recorder.start();const context=canvas.getContext('2d');for(let i=0;i<5;i++){context.fillStyle=i%2?'red':'blue';context.fillRect(0,0,32,32);await new Promise(resolve=>setTimeout(resolve,100));}recorder.stop();await done;stream.getTracks().forEach(track=>track.stop());return Array.from(new Uint8Array(await new Blob(chunks,{type:'video/webm'}).arrayBuffer()));})()`,
    );
    const media = Buffer.from(mediaBytes);
    assert.ok(media.length > 100);
    assert.equal(media.subarray(0, 4).toString('hex'), '1a45dfa3');
    const files = [];
    for (const name of ['视频一.webm', '视频二.webm']) {
      const file = path.join(temporary, name);
      await fs.writeFile(file, media);
      files.push({
        path: file,
        size: media.length,
        sha256: crypto.createHash('sha256').update(media).digest('hex'),
      });
    }
    const observe = () =>
      evaluate(
        `(()=>{const element=document.querySelector('#media');const token=crypto.randomUUID();window.__runnerAutoTargets=new Map([['media',{element,token,url:location.href,field:'上传素材',label:'上传素材'}]]);return{token,hidden:!element.checkVisibility()};})()`,
      );
    const observed = await observe();
    assert.equal(observed.hidden, true);
    const args = {
      match: origin,
      target: 'media',
      observationToken: observed.token,
      files,
      uploadId: 'acceptance:multiple:1',
      timeoutMs: 60000,
    };
    const receipt = await rpc('native_upload', args);
    assert.equal(receipt.dispatched, true);
    assert.equal(receipt.status, 'files_set');
    await until(
      async () => results,
      (items) => items.length === 1,
      'multipart received',
    );
    assert.deepEqual(
      results[0].files,
      files.map((file) => ({
        name: path.basename(file.path),
        size: file.size,
        sha256: file.sha256,
      })),
    );
    record(
      'hidden multiple input receives valid WebM files; real multipart names and hashes match',
      {
        files: results[0].files,
        receipt_state: receipt.status,
        business_upload_success_inferred_from_receipt: false,
      },
    );
    const repeat = await rpc('native_upload', args);
    assert.equal(repeat.reused, true);
    assert.equal(results.length, 1);
    record('repeated ID returns saved receipt without a second browser upload', {
      requests: results.length,
    });
    const largePath = path.join(temporary, 'large-fixture.bin');
    const large = await fs.open(largePath, 'w');
    await large.truncate(64 * 1024 * 1024);
    await large.close();
    const hash = crypto.createHash('sha256');
    const reader = await fs.open(largePath);
    for await (const chunk of reader.createReadStream()) hash.update(chunk);
    const largeFile = { path: largePath, size: 64 * 1024 * 1024, sha256: hash.digest('hex') };
    const largeObserved = await observe();
    const largeArgs = {
      ...args,
      uploadId: 'acceptance:large:2',
      observationToken: largeObserved.token,
      files: [largeFile],
    };
    const largeReceipt = await rpc('native_upload', largeArgs);
    assert.equal(largeReceipt.dispatched, true, JSON.stringify(largeReceipt));
    await until(
      async () => results,
      (items) => items.length === 2,
      'large stream received',
    );
    assert.deepEqual(results[1].files[0], {
      name: 'large-fixture.bin',
      size: largeFile.size,
      sha256: largeFile.sha256,
    });
    record('64MiB path-based transfer received with streaming size/hash verification', {
      files: results[1].files,
      serialized_command_bytes: Buffer.byteLength(JSON.stringify(largeArgs)),
    });
    const recoveryObserved = await observe();
    const recoveryArgs = {
      ...args,
      uploadId: 'acceptance:timeout:3',
      observationToken: recoveryObserved.token,
    };
    const delayedReady = new Promise((resolve) => {
      delayResolve = resolve;
    });
    const controller = new AbortController();
    const delayed = fetch(origin + '/delayed-rpc', {
      method: 'POST',
      body: JSON.stringify(recoveryArgs),
      signal: controller.signal,
    }).catch((error) => error);
    assert.equal((await delayedReady).dispatched, true);
    controller.abort();
    await delayed;
    await until(
      async () => results,
      (items) => items.length === 3,
      'timeout upload received',
    );
    const recovered = await rpc('native_upload', recoveryArgs);
    assert.equal(recovered.reused, true);
    assert.equal(results.length, 3);
    record('caller loses real worker receipt, then resumes same ID without replay', {
      recovered_state: recovered.status,
      receiver_requests: results.length,
      method: 'local proxy withholds HTTP receipt, caller aborts after worker responds',
    });
    // 通过真实 Python Engine/ExistingSession 执行，而不是在验收程序里直接代替引擎派发。
    const count = await evaluate(`Number(document.querySelector('#result').dataset.count || 0)`);
    const observer = `request=>{
      const element=document.querySelector('#media'),output=document.querySelector('#result');
      if(request.mode==='guard'){
        const record=window.__runnerAutoTargets?.get(request.target);
        return{guarded:!!record&&record.token===request.token&&record.url===location.href&&record.element===element&&!element.disabled};
      }
      const token=crypto.randomUUID();
      window.__runnerAutoTargets=new Map([['media',{element,token,url:location.href,field:'上传素材',label:'上传素材'}]]);
      let received=[];try{received=JSON.parse(output.textContent||'[]')}catch{}
      const expected=request.step.upload.files;
      const after=Number(output.dataset.count||0)>request.step.fixture_before_count&&received.length===expected.length&&received.every((file,index)=>file.name===expected[index].path.split('/').pop()&&file.size===expected[index].size&&file.sha256===expected[index].sha256);
      return{identity_ok:!request.identity||request.identity.url===location.href,identity:{url:location.href,object_id:'local_fixture'},url:location.href,token,ready:true,after,candidates:[{id:'media',label:'上传素材'}],page:{url:location.href},facts:{receiver_files:received}};
    }`;
    // 上一场景已选过同一组文件；新路线使用独立素材，不偷偷清空控件制造第二次change。
    const engineMedia = path.join(temporary, 'engine-video.webm');
    await fs.writeFile(engineMedia, media);
    const engineFiles = [
      {
        path: engineMedia,
        size: media.length,
        sha256: crypto.createHash('sha256').update(media).digest('hex'),
      },
    ];
    const engineInput = path.join(temporary, 'engine-input.json');
    await fs.writeFile(
      engineInput,
      JSON.stringify({
        origin,
        observer,
        session_file: path.join(path.dirname(harness.evidenceRoot), 'session.json'),
        files: engineFiles,
        fixture_before_count: count,
      }),
      { mode: 0o600 },
    );
    const pythonScript = path.join(temporary, 'engine-upload.py');
    await fs.writeFile(
      pythonScript,
      `import json,sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0,str(Path(sys.argv[2])/"execution-runtime"))
from runner_core.browser import ExistingSession
from runner_core.engine import Engine
value=json.loads(Path(sys.argv[1]).read_text())
step={"id":"upload","op":"upload","target":{"selector":"input[type=file]"},"upload":{"files":value["files"],"timeout_ms":30000},"after":"fixture_receiver_confirmed","timeout_ms":60000,"fixture_before_count":value["fixture_before_count"]}
plan={"project_id":"local_upload_fixture","inputs":{},"environment":value["origin"]+"/","start_url":value["origin"]+"/","steps":[step],"poll_ms":200}
session=ExistingSession.__new__(ExistingSession)
session.plan=plan;session.state_file=Path(value["session_file"]);session.header="x-runner-token";session.script=value["observer"];session.before=plan["start_url"]
session.project=SimpleNamespace(adapter=SimpleNamespace(legacy_session_aliases=lambda pages:{}))
session.preflight()
def judge(**kwargs):raise AssertionError("fixture upload must not call a model")
state_path=Path(sys.argv[1]).with_name("engine-state.json")
first=Engine(plan,session,judge,state_path).run()
second=Engine(plan,session,judge,state_path).run()
assert first["status"]==second["status"]=="completed"
action=second["actions"]["upload"]
assert action["status"]=="verified" and action["receipt"]["status"]=="files_set"
print(json.dumps({"status":second["status"],"action_status":action["status"],"receipt_status":action["receipt"]["status"],"resume_completed":True,"model_calls":0}))
`,
    );
    const engineRun = await execute(
      options.python || process.env.RUNNER_ACCEPTANCE_PYTHON || 'python3',
      [pythonScript, engineInput, sourceRoot],
      { timeout: 70000, maxBuffer: 1048576 },
    );
    const engineResult = JSON.parse(engineRun.stdout);
    assert.equal(engineResult.action_status, 'verified');
    assert.equal(results.length, 4);
    record(
      'real Engine and ExistingSession run upload through worker HTTP and independently verify receiver evidence',
      { ...engineResult, receiver_requests: results.length, product_registered: false },
    );
    const finalSession = JSON.parse(
      await fs.readFile(path.join(path.dirname(harness.evidenceRoot), 'session.json'), 'utf8'),
    );
    assert.equal(finalSession.pid, session.pid);
    assert.equal(finalSession.token, session.token);
    record('all uploads reuse the same worker and session', {
      same_pid: true,
      same_session: true,
      daily_chrome_touched: false,
      browser_headless: true,
    });
    report.status = 'PASS';
  } catch (error) {
    report.status = 'FAIL';
    report.error = {
      type: error.name,
      message: String(error.stderr || error.message)
        .replaceAll(temporary, '[temporary]')
        .slice(-2200),
    };
  } finally {
    try {
      await fs.copyFile(
        path.join(temporary, 'engine-state.json'),
        path.join(options.output, 'engine-state.json'),
      );
    } catch {}
    if (harness) {
      try {
        await harness.close();
      } catch {
        report.cleanup_warning = 'owned worker cleanup failed';
        report.status = 'FAIL';
      }
    }
    if (chrome && chrome.exitCode === null) {
      try {
        process.kill(-chrome.pid, 'SIGTERM');
      } catch {}
      await Promise.race([chromeExit, new Promise((resolve) => setTimeout(resolve, 3000))]);
      if (chrome.exitCode === null && chrome.signalCode === null) {
        try {
          process.kill(-chrome.pid, 'SIGKILL');
        } catch {}
      }
    }
    if (server) {
      server.closeAllConnections();
      await new Promise((resolve) => server.close(resolve));
    }
    try {
      await fs.rm(temporary, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 });
    } catch {
      report.cleanup_warning = 'owned temporary profile cleanup failed';
      report.status = 'FAIL';
    }
    report.finished_at = new Date().toISOString();
    await fs.writeFile(reportPath, JSON.stringify(report, null, 2) + '\n');
  }
  return report;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const options = parseArguments(process.argv.slice(2));
    if (options.help) console.log(usage);
    else {
      const report = await runAcceptance(options);
      console.log(
        JSON.stringify({
          status: report.status,
          evidence: path.join(options.output, 'upload-acceptance.json'),
        }),
      );
      process.exitCode = report.status === 'PASS' ? 0 : 1;
    }
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
