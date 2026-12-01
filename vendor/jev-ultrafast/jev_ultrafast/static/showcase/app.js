const $ = (id) => document.getElementById(id);
const token = document.querySelector('meta[name="demo-token"]').content;
const shareLink = document.querySelector('#share-link');
if(shareLink?.value?.startsWith('/?invite=')){
  shareLink.value=new URL(shareLink.value,location.origin).href;
  $('copy-share-link').onclick=async()=>{
    try{
      await navigator.clipboard.writeText(shareLink.value);
      $('copy-share-link').textContent='已复制完整链接';
    }catch{
      shareLink.focus();shareLink.select();
      $('copy-share-link').textContent='请复制已选中的完整链接';
    }
  };
}
let state = null,
  busy = false,
  automatic = false;
const presets={flower:'搜索里斯本的设计型住宿，勾选免费取消，并打开花庭旅舍。',glass:'搜索哥本哈根的设计型住宿，勾选免费取消，并打开玻璃花房酒店。',mountain:'搜索里斯本的自然型住宿，并打开山岚旅居。'};
const goals={travel:presets.flower,research:'打开阅读室中讲解如何用有限选项控制浏览器的文章。'};
const operations={CLICK:'点击',TYPE_TEXT:'填写',SELECT:'下拉选择',SCROLL_UP:'向上滚动',SCROLL_DOWN:'向下滚动',WAIT:'等待',DONE:'完成',BLOCKED:'阻塞'};
const roles={link:'链接',button:'按钮',textbox:'输入框',searchbox:'搜索框',combobox:'下拉框',checkbox:'复选框'};
let mode='jev',humanRun=null,humanResult=null,jevResult=null,humanTimer=null,humanReady=false;
let clockAnchor=null,clockRunId=null,clockScope='unavailable',requestInFlight=false;
function clockMs(){return clockAnchor?clockAnchor.elapsed+(clockAnchor.at===null?0:performance.now()-clockAnchor.at):0}
function paintClock(){if(clockAnchor)$('live-clock').textContent=(clockMs()/1000).toFixed(2)+' 秒'}
function pauseClock(){if(clockAnchor){clockAnchor={elapsed:clockMs(),at:null};paintClock()}}
function resetClock(runId=null,scope='unavailable'){clockAnchor=null;clockRunId=runId;clockScope=scope}
function ensureClockRun(){if((state?.run_id??null)!==clockRunId)resetClock(state?.run_id??null)}
function startClock(){
  ensureClockRun();
  if(clockScope==='unavailable')clockScope=state?.started_at==null?'complete':'continuation';
  if(clockAnchor?.at!=null)return;
  clockAnchor={elapsed:clockMs(),at:performance.now()};paintClock();
}
function clientTiming(){
  return {run_id:clockRunId,elapsed_ms:Math.round(clockMs()),scope:clockScope,
    basis:'browser_monotonic_active_wall',backend_elapsed_ms:state?.elapsed_ms??0,
    includes:['request_round_trips','model_calls','browser_operations','automatic_step_intervals'],
    excludes:['initial_page_preparation','manual_pauses','manual_step_inspection']};
}
setInterval(paintClock,100);
const identity=()=>({goal:$('goal').value.trim(),scenario:$('scenario').value,seed:$('seed').value});
const errorText=message=>{const text=String(message);if(text.includes('Text helper connection failed')){const kind=text.match(/\((\w+);/)?.[1];const reason={ConnectError:'无法建立到 DeepSeek 的网络连接',ConnectTimeout:'连接 DeepSeek 超时',ReadTimeout:'等待 DeepSeek 返回文字超时',ReadError:'读取 DeepSeek 响应时连接中断',RemoteProtocolError:'DeepSeek 连接意外断开',PoolTimeout:'文字请求连接繁忙'}[kind]||'文字服务连接失败';return reason+'；本次未填写文字，计时已暂停。检查网络后可手动继续。'}if(text.includes('Model connection failed'))return '模型连接失败，尚未执行本次操作。请检查网络后手动继续。';if(text.includes('provider returned HTTP')||text.includes('Text helper returned HTTP'))return '模型服务返回错误：'+text.match(/HTTP \d+/)?.[0]+'；尚未执行本次操作。';if(text.includes('页面已变化')||text.includes('Document changed'))return '页面已变化，本次选择已失效。请重新选择下一步，不会重放已执行操作。';if(text.includes('selected page'))return '受控页面已关闭，请开始新一轮演示。';if(text.includes('timed out')||text.includes('Timeout'))return '连接或模型请求超时，已停止；请检查连接状态，不会自动重新提交。';return text;};
const escape = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const percent = (value) => `${(value * 100).toFixed(value < 0.01 ? 1 : 0)}%`;
async function call(name, body = {}) {
  if(name==='reset'){resetClock(null,'complete');$('live-clock').textContent='页面准备中…'}
  else startClock();
  let succeeded=false;
  requestInFlight=true;
  try {
  const response = await fetch(`/api/${name}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Demo-Token": token },
    body: JSON.stringify(body),
  });
  const data = await response.json();
  if (!response.ok) {
    const message = data.error || "请求失败";
    throw Error(message.includes('Model provider returned HTTP 451')
      ? 'Jev 服务提示当前网络所在地区不可用（HTTP 451）。需要可正常访问 TypeSafe 的网络；人工操作仍可使用。'
      : errorText(message));
  }
  state = data;
  if(name==='reset')resetClock(state.run_id,'complete');
  if(['done','blocked'].includes(state.status))pauseClock();
  render();
  succeeded=true;
  return data;
  } finally {
    requestInFlight=false;
    if(!succeeded||!automatic||['done','blocked'].includes(state?.status))pauseClock();
  }
}
function controls() {
  const live = state?.page && !["done", "blocked"].includes(state.status);
  $("start").disabled = busy || mode==='human';
  for(const id of ['mode-human','mode-jev','preset','seed'])$(id).disabled=busy||Boolean(humanRun?.running);
  $('human-start').disabled=busy||Boolean(humanRun?.running)||!humanReady;
  $('human-finish').disabled=!humanRun?.running;
  $('human-reset').disabled=busy||Boolean(humanRun?.running);
  $("scenario").disabled = busy || Boolean(humanRun?.running);
  $("goal").disabled = busy || Boolean(humanRun?.running);
  $("choose").disabled = busy || !live;
  $("execute").disabled = busy || !state?.decision || !live;
  $("auto").disabled = busy || !live;
  $("auto").hidden = automatic;
  $("stop").hidden = !automatic;
  $("download").disabled = !state?.history?.length && !state?.failures?.length;
}
async function perform(fn, label) {
  if (busy) return;
  busy = true;
  $("error").hidden = true;
  controls();
  $("status").textContent = label;
  try {
    await fn();
  } catch (error) {
    automatic = false;
    try {
      state = await fetch("/api/state").then((r) => r.json());
      render();
    } catch {
      /* Preserve the original failure if the server disconnected. */
    }
    $("error").textContent = error.message;
    $("error").hidden = false;
    $("status").textContent = "已暂停，请检查问题";
  } finally {
    pauseClock();
    busy = false;
    controls();
  }
}
function render() {
  if (!state) return;
  // Backend execution and client wall time have different boundaries. A
  // response must never replace the running client clock with server time.
  ensureClockRun();
  if(clockAnchor)paintClock();
  else $('live-clock').textContent=state.started_at==null?'尚未开始':'未在本页计时';
  $('backend-clock').textContent='后台执行 '+((state.elapsed_ms||0)/1000).toFixed(2)+' 秒';
  $('jev-calls').textContent=(state.decisions?.length||0)+' 次';
  const helperFailures=(state.failures||[]).filter(f=>f.text_helper);
  $('helper-calls').textContent=((state.text_calls?.length||0)+helperFailures.length)+' 次'+(helperFailures.length?'（失败 '+helperFailures.length+'）':'');
  $('helper-time').textContent=(((state.text_calls||[]).reduce((n,h)=>n+(h.latency_ms||0),0)+helperFailures.reduce((n,f)=>n+f.text_helper.latency_ms,0))/1000).toFixed(2)+' 秒';
  $("helper").textContent = `文字辅助模型：${state.text_model} · ${state.text_reasoning==='none'?'思考关闭':'思考设置：'+state.text_reasoning} · 仅填写时调用`;
  $("plan").innerHTML = (state.plan || [])
    .map(
      (goal, i) =>
        `<div class="plan-step ${i === state.plan_index ? "current" : ""}"><span>${i < state.plan_index ? "✓" : i + 1}</span>${escape(goal)}</div>`,
    )
    .join("");
  const page = state.page,
    d =
      state.decision ||
      (state.status === "done" ? state.decisions?.at(-1) : null);
  const labels = {
    idle: "准备就绪",
    ready: "页面已观察，可以选择下一步",
    predicted: "选择已返回，可以查看或执行",
    paused: "已暂停，可检查问题后继续",
    done: "Jev 已报告完成，最终页面已保存",
    blocked: "已停止，当前没有可继续的操作",
  };
  $("status").textContent = labels[state.status] || state.status;
  if (!page) {
    controls();
    return;
  }
  $("empty").hidden = true;
  $("screenshot").hidden = false;
  $("screenshot").src = `data:image/jpeg;base64,${page.screenshot}`;
  $("url").textContent = page.url;
  $("page-title").textContent = page.title;
  $("action-count").textContent = `${state.elements.length} 个元素`;
  const chosen = page.actions.find((a) => a.id === d?.choice);
  $("choice-title").textContent = d
    ? chosen?.label || operations[d.operation] || d.choice
    : "选择下一步操作";
  $("latency").textContent = d ? `${d.latency_ms} ms` : "—";
  $("confidence").textContent = d?.target_confidence != null ? percent(d.target_confidence) : "—";
  $("completion").textContent = d ? operations[d.operation] || d.operation : "—";
  $("ranking-note").textContent = d ? "按 Jev 选择排序" : "尚未选择";
  const op = Object.entries(d?.operation_probabilities || {}).sort((a,b)=>b[1]-a[1]);
  $("operation-choices").innerHTML = op.map(([name,p]) =>
    `<span class="operation-choice ${name === d.operation ? 'best' : ''}">${escape(operations[name]||name)} <b>${percent(p)}</b></span>`).join('');
  const probability = e => d?.target_probabilities[e.index] ??
    Math.max(-1, ...(e.options || []).map(o=>d?.target_probabilities[o.index] ?? -1));
  const selectedIndex = d?.target?.split(':')[0];
  const elements = [...state.elements];
  if (d) elements.sort((a,b)=>probability(b)-probability(a));
  $("choices").innerHTML = elements.map(e => {
    const p = probability(e);
    return `<div class="choice ${selectedIndex === e.index ? 'best' : ''}" data-action="${escape(e.index)}"><span class="choice-id">[${escape(e.index)}]</span><div class="choice-label">${escape(e.label)}<small>${escape(roles[e.role]||e.role)} · ${escape(e.operations.map(x=>operations[x]||x).join(' / '))}${e.value ? ' · '+escape(e.value) : ''}${e.checked !== undefined ? ' · '+(e.checked==='true'?'已勾选':'未勾选') : ''}</small>${p >= 0 ? `<div class="bar" style="--probability:${p*100}%"></div>` : ''}</div><span class="probability">${p >= 0 ? percent(p) : '—'}</span></div>`;
  }).join('');
  const targets = new Map();
  for (const a of page.actions) if (a.rect && !targets.has(a.node)) targets.set(a.node, a);
  $("targets").innerHTML = [...targets.values()].map((a,i) => {
    const index=String(i+1);
    return `<div class="target ${index === selectedIndex ? 'selected' : ''}" data-action="${index}" style="left:${100*a.rect.x/page.w}%;top:${100*a.rect.y/page.h}%;width:${100*a.rect.w/page.w}%;height:${100*a.rect.h/page.h}%"><span>${index}</span></div>`;
  }).join('');
  $("targets").hidden = !$("overlays").checked;
  $("history").innerHTML = state.history.length
    ? state.history
        .map(
          (h) =>
            `<div class="trace-row"><span class="number">${String(h.step).padStart(2, "0")}</span><div>${escape(h.action)}${h.text ? ` <b>“${escape(h.text)}”</b><small>文字辅助：${escape(h.text_helper)} · ${h.text_latency_ms} ms</small>` : ""}</div><span class="time">Jev ${h.latency_ms} ms · ${percent(h.probability)}</span><span class="effect">${h.page_changed ? "页面已变化" : "尚未观察到变化"}</span></div>`,
        )
        .join("")
    : '<p class="muted">每次操作后记录页面的实际变化。</p>';
  $("step-count").textContent = `${state.history.length} 个操作 · 后台执行 ${(state.elapsed_ms / 1000).toFixed(2)} 秒`;
  $("model-state").textContent = JSON.stringify(
    d?.request || {
      goal: state.goal,
      url: page.url,
      text: page.text,
      actions: page.actions.map(({ rect, node, ...rest }) => rest),
    },
    null,
    2,
  );
  if(state.status==='done'&&state.run_id){const timing=clientTiming();jevResult={...state.identity,run_id:state.run_id,elapsed_ms:timing.scope==='complete'?timing.elapsed_ms:null,backend_elapsed_ms:state.elapsed_ms,timing,actions:state.history.length,verification:state.verification,decisions:state.decisions.length,text_calls:state.text_calls?.length||0};renderComparison()}
  controls();
}
$("task-form").addEventListener("submit", (event) => {
  event.preventDefault();
  automatic = false;
  if(mode==='human')return;
  jevResult=null;renderComparison();
  perform(
    () =>
      call("reset", { scenario: $("scenario").value, goal: $("goal").value, seed: $("seed").value }),
    "正在打开新的后台演示页面…",
  );
});
$("scenario").addEventListener("change", () => {
  $("goal").value = goals[$("scenario").value];
  $('preset').value=$('scenario').value==='travel'?'flower':'custom';
  if(mode==='human')loadHuman();
});
$("choose").addEventListener("click", () =>
  perform(() => call("predict"), "Jev 正在比较当前操作…"),
);
$("execute").addEventListener("click", () =>
  perform(
    () => call("act", { fingerprint: state.page.fingerprint }),
    "正在执行本次选择…",
  ),
);
$("auto").addEventListener("click", () =>
  perform(async () => {
    automatic = true;
    controls();
    for (let i = 0; i < state.max_steps * 2 && automatic; i++) {
      $("status").textContent = "正在执行…";
      if ($("pace").checked) {
        await call("predict");
        await new Promise(resolve => setTimeout(resolve, 450));
        if (!automatic) break;
        if(["done","blocked"].includes(state.status))break;
        await call("act", {fingerprint: state.page.fingerprint});
      } else {
        await call("tick");
      }
      if (["done", "blocked"].includes(state.status)) break;
    }
    automatic = false;
    if(!['done','blocked'].includes(state.status))$('status').textContent='已暂停，可继续自动运行或分步执行';
  }, "正在连续操作浏览器…"),
);
$("stop").addEventListener("click", () => {
  automatic = false;
  // An in-flight action settles once; its actual request time is still charged.
  if(!requestInFlight)pauseClock();
  $("status").textContent = requestInFlight?"当前请求完成后暂停…":"已暂停，可以继续执行";
  controls();
});
$("overlays").addEventListener("change", () => {
  $("targets").hidden = !$("overlays").checked;
});
$("choices").addEventListener("pointerover", (event) => {
  const id = event.target.closest("[data-action]")?.dataset.action;
  document
    .querySelectorAll(".target")
    .forEach((t) =>
      t.classList.toggle(
        "selected",
        t.dataset.action === id || t.dataset.action === state?.decision?.target?.split(':')[0],
      ),
    );
});
$("choices").addEventListener("pointerleave", () =>
  document
    .querySelectorAll(".target")
    .forEach((t) =>
      t.classList.toggle(
        "selected",
        t.dataset.action === state?.decision?.target?.split(':')[0],
      ),
    ),
);
$("download").addEventListener("click", () => {
  const { page, ...rest } = state;
  const blob = new Blob(
    [
      JSON.stringify(
        { ...rest, page: { ...page, screenshot: undefined }, client_timing:clientTiming(), human:humanResult, comparison:comparisonData() },
        null,
        2,
      ),
    ],
    { type: "application/json" },
  );
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "Jev中文实时对比记录.json";
  a.click();
  URL.revokeObjectURL(url);
});
fetch("/api/state")
  .then((r) => r.json())
  .then((s) => {
    if(busy||state?.run_id)return;
    state = s;
    if(s.identity){$('goal').value=s.identity.goal;$('scenario').value=s.identity.scenario;$('seed').value=s.identity.seed;$('preset').value=Object.keys(presets).find(k=>presets[k]===s.identity.goal)||'custom'}
    render();
  })
  .catch(() => {
    $("status").textContent = "无法连接本地演示服务";
  });

function checkHuman(snapshot,task){if(task.scenario==='research'&&task.goal===goals.research)return {passed:snapshot.view==='article'&&snapshot.article==='choices',observed:snapshot};const key=Object.keys(presets).find(k=>presets[k]===task.goal);if(!key)return {passed:null,observed:snapshot};const expect={flower:{name:'花庭旅舍',city:'里斯本',category:'设计型',free:true},glass:{name:'玻璃花房酒店',city:'哥本哈根',category:'设计型',free:true},mountain:{name:'山岚旅居',city:'里斯本',category:'自然型'}}[key];const checks={detail:snapshot.view==='detail',name:snapshot.selected?.name===expect.name,city:snapshot.query===expect.city&&snapshot.searched,category:snapshot.category===expect.category,...(expect.free?{free:snapshot.free===true}:{})};return {passed:Object.values(checks).every(Boolean),checks,observed:snapshot}}
function loadHuman(){humanReady=false;$('human-frame').src='/fixture.html?scenario='+$('scenario').value+'&seed='+$('seed').value+'&human='+Date.now();$('human-clock').textContent='等待页面加载';controls()}
function setMode(next){if(busy||humanRun?.running)return;automatic=false;mode=next;document.body.classList.toggle('human',mode==='human');$('mode-jev').classList.toggle('primary',mode==='jev');$('mode-human').classList.toggle('primary',mode==='human');$('mode-jev').setAttribute('aria-pressed',String(mode==='jev'));$('mode-human').setAttribute('aria-pressed',String(mode==='human'));$('human-frame').hidden=mode!=='human';$('human-tools').hidden=mode!=='human';$('jev-tools').hidden=mode!=='jev';$('start').hidden=mode==='human';if(mode==='human'){loadHuman();$('url').textContent='人工可操作页面';$('choice-title').textContent='人工操作模式'}else if(state?.page)render();else {$('url').textContent='本地示例页面';$('choice-title').textContent='等待页面';}controls()}
function comparisonData(){const same=humanResult&&jevResult&&['goal','scenario','seed'].every(k=>humanResult[k]===jevResult[k]);const comparable=Boolean(same&&Number.isFinite(jevResult.elapsed_ms)&&jevResult.timing?.scope==='complete');return {same_task:Boolean(same),timing_comparable:comparable,human:humanResult,jev:jevResult,difference_ms:comparable?humanResult.elapsed_ms-jevResult.elapsed_ms:null}}
function resultText(v){return v?.passed===true?'目标状态核对通过':v?.passed===false?'目标状态尚未满足':'自定义任务，请核对最终页面'}
function renderComparison(){if(!humanResult){$('human-result').textContent='尚未完成';$('human-outcome').textContent='亲手操作后，点击完成并记录'}if(!jevResult){$('jev-result').textContent='尚未完成';$('jev-outcome').textContent='显示真实调用、操作和最终状态'}if(humanResult){$('human-result').textContent=(humanResult.elapsed_ms/1000).toFixed(2)+' 秒';$('human-outcome').textContent=humanResult.actions.length+' 个操作 · '+resultText(humanResult.verification)}if(jevResult){$('jev-result').textContent=Number.isFinite(jevResult.elapsed_ms)?(jevResult.elapsed_ms/1000).toFixed(2)+' 秒':'未在本页完整计时';$('jev-outcome').textContent=jevResult.actions+' 个操作 · '+jevResult.decisions+' 次 Jev 判断 · '+resultText(jevResult.verification)}const c=comparisonData();if(c.timing_comparable){$('difference').textContent=Math.abs(c.difference_ms/1000).toFixed(2)+' 秒';$('difference-note').textContent=c.difference_ms>=0?'本轮 Jev 用时更少':'本轮人工用时更少'}else{$('difference').textContent='—';$('difference-note').textContent=c.same_task?'本轮未记录完整客户端耗时，暂不比较速度':humanResult&&jevResult?'两轮目标或排列不同，请使用相同条件重测':'完成两种模式后显示'}}
$('mode-human').onclick=()=>setMode('human');$('mode-jev').onclick=()=>setMode('jev');$('human-reset').onclick=loadHuman;
$('human-start').onclick=()=>{humanResult=null;renderComparison();humanRun={...identity(),running:true,started:performance.now(),actions:[],observed:$('human-frame').contentWindow.demoState()};$('human-clock').textContent='0.00 秒';$('human-count').textContent='0 个操作';humanTimer=setInterval(()=>{$('human-clock').textContent=((performance.now()-humanRun.started)/1000).toFixed(2)+' 秒'},50);controls()};
$('human-finish').onclick=()=>{if(!humanRun?.running)return;const elapsed=performance.now()-humanRun.started;humanRun.running=false;clearInterval(humanTimer);const observed=$('human-frame').contentWindow.demoState();humanResult={goal:humanRun.goal,scenario:humanRun.scenario,seed:humanRun.seed,elapsed_ms:Math.round(elapsed),actions:humanRun.actions,verification:checkHuman(observed,humanRun)};$('human-clock').textContent=(elapsed/1000).toFixed(2)+' 秒';renderComparison();controls()};
window.addEventListener('message',e=>{if(e.origin!==location.origin||e.source!==$('human-frame').contentWindow||e.data?.type!=='jev-fixture'||e.data.page_key!==new URL($('human-frame').src).search)return;if(e.data.action==='ready'){humanReady=true;$('human-clock').textContent='页面就绪，可以开始计时';controls();return}if(humanRun?.running){humanRun.actions.push({action:e.data.action,elapsed_ms:Math.round(performance.now()-humanRun.started),state:e.data.state});humanRun.observed=e.data.state;$('human-count').textContent=humanRun.actions.length+' 个操作'}});
$('preset').onchange=()=>{const key=$('preset').value;if(key!=='custom'){$('scenario').value='travel';$('goal').value=presets[key]}if(mode==='human')loadHuman()};$('goal').oninput=()=>{$('preset').value='custom'};$('seed').onchange=()=>{if(mode==='human')loadHuman()};

window.showcase={getComparison:comparisonData};
