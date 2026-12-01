// 展示本地队列快照，保持筛选和选中的任务，并在可见时自动刷新。
'use strict';

const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
const $ = (id) => document.getElementById(id);
const elements = {
  connection: $('connection'),
  metrics: $('metrics'),
  project: $('project'),
  queue: $('queue'),
  search: $('search'),
  rows: $('rows'),
  detail: $('detail-body'),
  more: $('more'),
};
const labels = {
  running: '执行中',
  ready: '待执行',
  completed: '已完成',
  archived: '已归档',
  incomplete: '已结束 · 有未完成段',
  paused: '已暂停',
  draft: '草稿',
  blocked: '待处理',
  cancelled: '已取消',
  attention: '待处理',
  leased: '审核中',
};
const stepPhases = {
  waiting: '等待结果',
  armed: '准备派发',
  dispatched: '已派发，等待核验',
  reobserving: '重新观察',
  uncertain: '待确认是否已派发',
};
let productNames = new Map();
const metricItems = [
  ['all', '全部'],
  ['running', '执行中'],
  ['attention', '需处理'],
  ['ready', '待执行'],
  ['completed', '已完成'],
  ['archived', '已归档'],
  ['reconciled', '接续已核清'],
  ['draft', '草稿'],
  ['cancelled', '已取消'],
  ['other', '其他'],
];
const optionalMetrics = new Set(['reconciled', 'draft', 'cancelled', 'other']);
const activityLabels = {
  step_verified: '步骤已核验',
  action_armed: '准备派发',
  action_receipt: '收到派发回执',
  wait_state_changed: '等待状态变化',
  wait_path_mismatch: '等待条件不匹配',
  product_validation_block: '产品校验拦截',
  blocked: '保存暂停结果',
  target_recovery_expanded: '重新查找当前区域的控件',
  block_review_waiting: '等待页面变化后再核查',
  jev_decision: '已判断当前候选控件',
  block_review_started: '开始 Jev 复核',
  block_review_finished: '完成 Jev 复核',
  jev_target_request: '请求 Jev 定位页面控件',
  jev_block_request: '请求 Jev 判断页面状态',
  jev_block_response: '收到 Jev 页面判断',
  completed: '执行完成',
  subflow_started: '进入子流程',
  subflow_completed: '子流程完成',
};
const reasons = {
  BROWSER_TARGET_MISMATCH: '当前标签地址与路线环境不符',
  CHILD_EXITED: '执行进程已退出',
  HEARTBEAT_STALE: '长时间未收到执行心跳',
  HEARTBEAT_MISSING: '启动后未收到执行心跳',
  HEARTBEAT_UNAVAILABLE: '当前读不到执行心跳',
  QUEUE_OWNER_EXITED: '队列调度进程已退出',
  TIMEOUT: '超过当前步骤的等待上限',
  USER_STOP: '任务收到停止指令',
  PAGE_ERROR: '业务页面出现错误',
  RPC_HTTP_ERROR: '与执行服务的请求失败',
  ENTRY_GUARD_UNSAVED_OR_BUSY_PAGE: '页面仍在处理或有未保存内容',
  ENTRY_GUARD_TARGET_NOT_READY: '目标页面尚未就绪',
  PROCESS_EXIT_WITHOUT_FRESH_RESULT: '执行进程已退出，未留下本次结果',
  ENTRY_GUARD_CONTEXT_WOULD_BE_LOST: '切换入口可能丢失当前页面内容',
  NO_ACTIONABLE_TARGET: '当前步骤没有找到可操作的控件',
  IDENTITY_CHANGED: '页面上的对象与任务绑定的对象不一致',
  AUTH_REQUIRED: '测试账号需要重新登录',
  JEV_UNRESOLVED: 'Jev 未能确定该选哪个控件',
  GUARD_BLOCKED: '当前页面未满足执行条件',
  RUNNER_INTERRUPTED: '执行中断，需要核对现场后再继续',
  UNSTRUCTURED_REASON: '原始记录没有可展示的错误码',
};
const clock = new Intl.DateTimeFormat('zh-CN', {
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hour12: false,
});
const dateClock = new Intl.DateTimeFormat('zh-CN', {
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
});
const limit = 20;
let queues = [];
let workflowChains = [];
let activeFilter = 'all';
let selected = null;
let rowLimit = limit;
let syncing = false;
let hasSnapshot = false;
let listVersion;
let briefVersion;
let detailVersion;
let detailRequest = 0;
let openedFlow;
let flowVersion;
let showTaskDiagnostics = false;
let workspaceProject = '';
const workbench = Boolean($('workbench'));
const viewKey = 'runner-workspace-task-view';
let pendingView;
let pendingBatchPick;
const taskViews = new Map();
const taskLink = new URLSearchParams(location.search);
let pendingTaskLink =
  taskLink.has('batch') && taskLink.has('task')
    ? {
        project: taskLink.get('project') || '',
        queue: taskLink.get('batch'),
        task: taskLink.get('task'),
      }
    : undefined;

function node(tag, className = '', content) {
  const result = document.createElement(tag);
  if (className) result.className = className;
  if (content !== undefined && content !== null) result.textContent = content;
  return result;
}

function fmt(value, format = clock) {
  const date = new Date(value);
  return value && !Number.isNaN(date.getTime()) ? format.format(date) : '—';
}

function duration(seconds) {
  const value = Math.max(0, Math.floor(seconds));
  if (value < 60) return `${value} 秒`;
  const minutes = Math.floor(value / 60);
  return minutes < 60
    ? `${minutes} 分 ${value % 60} 秒`
    : `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分`;
}

function productLabel(id) {
  return productNames.get(id) || '未登记产品';
}

function category(task) {
  if (task.status === 'archived') return 'archived';
  if (task.status === 'completed')
    return task.reconciled && task.run_status !== 'completed' ? 'reconciled' : 'completed';
  if (task.attention || ['blocked', 'incomplete', 'paused', 'attention'].includes(task.status))
    return 'attention';
  return ['running', 'ready', 'draft', 'cancelled'].includes(task.status) ? task.status : 'other';
}

function blockLabel(review, resolution) {
  if (resolution?.decision === 'leave_blocked') return '保留阻塞 · 未完成';
  if (review?.state === 'judged' && review.decision === 'blocked') return '已卡住';
  if (review?.state === 'judged' && review.decision === 'ready') return '已暂停 · Jev 判断可继续';
  if (review?.state === 'judged' && review.decision === 'wait') return '已暂停 · Jev 判断需等待';
  if (review?.state === 'mechanical') return '技术暂停';
  if (review?.decision === 'uncertain') return 'Jev 无法判定 · 待执行方核查';
  if (!review || review.state === 'historical') return '历史暂停 · 缺少 Jev 记录';
  return '待 Jev 复核';
}

function taskLabel(task) {
  if (task.status === 'archived') return labels.archived;
  if (task.status === 'running' && task.operator_pause) return '正在暂停';
  if (task.status === 'blocked') return blockLabel(task.block_review, task.block_resolution);
  if (task.reconciled) return '接续已核清';
  if (task.status === 'incomplete' && task.total > task.advanced)
    return `已结束 · ${task.total - task.advanced} 步未完成`;
  if (task.attention) return '执行异常';
  if (
    task.status === 'running' &&
    task.block_review?.state === 'awaiting_jev' &&
    !task.block_review.decision
  ) {
    return 'Jev 复核中';
  }
  if (task.status === 'ready' && task.blocked_by?.length) return '等本批恢复';
  if (task.status === 'ready' && task.waiting_for?.length) return '等前置任务';
  return labels[task.status] || '状态待核对';
}

function taskKey(queue, task) {
  return JSON.stringify([queue.id, task.id]);
}

function workflowFor(queue, task) {
  return workflowChains.find((chain) =>
    chain.segments.some(([batch, name]) => batch === queue && name === task),
  );
}

function badge(task) {
  return node('span', `badge ${category(task)}`, taskLabel(task));
}

function progressLabel(task) {
  if (task.total) return `已推进 ${task.advanced} / ${task.total} 步`;
  if (Number.isInteger(task.advanced)) return `已推进 ${task.advanced} 步`;
  if (task.status === 'ready') return '还未开始';
  if (task.status === 'completed') return '执行完毕';
  return '暂无进度记录';
}

function stepPositionLabel(task) {
  if (task.status !== 'running') return '';
  const position = task.step_position;
  if (position) {
    const phase = stepPhases[task.step_state] || '执行中';
    const prefix = position.segment_only ? '本段第' : '当前第';
    return `${prefix} ${position.step} / ${position.total} 步 · ${phase}`;
  }
  return task.total && task.advanced === task.total ? '步骤已执行，正在收尾' : '';
}

function stepLabel(task) {
  if (task.status === 'completed') return '任务已执行完毕';
  if (task.status === 'incomplete') return '最后一段已结束，前面仍有未完成记录';
  if (task.status === 'ready' && task.blocked_by?.length) return '本批仍有阻塞';
  if (task.status === 'ready' && task.waiting_for?.length) return '前置任务还未完成';
  if (task.status === 'ready') return '等待开始';
  return task.step_title || (task.step ? '此步骤没有名称' : '暂无步骤记录');
}

let runningTabs = new Map();

function casePage(keys) {
  const query = new URLSearchParams({ project: workspaceProject, tab: 'cases' });
  for (const key of new Set(keys.filter(Boolean))) query.append('case', key);
  return '/?' + query;
}

const caseOutcomeLabels = { PASS: '通过', FAIL: '未通过' };

function decidedCases(results) {
  return (results || []).filter((item) => Object.hasOwn(caseOutcomeLabels, item.result));
}

function caseOutcome(outcome, label) {
  const badge = node('span', 'case-outcome', label);
  badge.dataset.outcome = outcome.toLowerCase();
  return badge;
}

/** 展开区和诊断详情使用同一份用例状态与覆盖说明。 */
function caseResultList(results) {
  const list = node('ul', 'case-result-list');
  for (const item of results) {
    const row = node('li', 'case-result-item');
    const title = node('div', 'case-result-name');
    title.append(node('span', 'case-result-code', item.case_code || item.case_id));
    if (item.title) title.append(node('span', '', item.title));
    row.append(title, caseOutcome(item.result, caseOutcomeLabels[item.result] || item.result));
    if (workspaceProject) {
      const link = node('a', 'case-result-link', '查看用例');
      link.href = casePage([item.case_link || item.case_id]);
      row.append(link);
    }
    const note = item.review_note || item.coverage;
    if (note) row.append(node('small', 'quiet case-coverage', note));
    list.append(row);
  }
  return list;
}

function renderTaskResults(cell, panel, task) {
  const results = decidedCases(task.case_results);
  const version = JSON.stringify([task.status, results]);
  if (cell.dataset.version === version) return;
  cell.dataset.version = version;
  const wasExpanded = !panel.hidden;
  cell.replaceChildren();
  panel.replaceChildren();
  panel.hidden = true;
  if (!results.length) return;
  const passed = results.filter((item) => item.result === 'PASS').length;
  const failed = results.filter((item) => item.result === 'FAIL').length;
  const counts = node('button', 'case-result-counts');
  counts.append(caseOutcome('PASS', `通过 ${passed}`), caseOutcome('FAIL', `未通过 ${failed}`));
  cell.append(counts);
  counts.type = 'button';
  counts.setAttribute('aria-controls', panel.id);
  counts.setAttribute('aria-expanded', String(wasExpanded));
  const chevron = node('span', 'case-result-chevron');
  chevron.setAttribute('aria-hidden', 'true');
  counts.append(chevron);
  counts.addEventListener('click', () => {
    panel.hidden = !panel.hidden;
    counts.setAttribute('aria-expanded', String(!panel.hidden));
  });
  panel.append(caseResultList(results));
  panel.hidden = !wasExpanded;
}

function taskTabButton(project, tab) {
  const button = node('button', 'button', '切换到标签页');
  button.type = 'button';
  button.disabled = !tab.can_switch;
  if (button.disabled) button.title = '标签不可用，或当前 Runner 浏览器连接需要更新';
  const feedback = node('span', 'quiet');
  feedback.setAttribute('role', 'alert');
  button.addEventListener('click', async (event) => {
    event.stopPropagation();
    if (!event.isTrusted || button.disabled) return;
    button.disabled = true;
    feedback.textContent = '';
    try {
      const route = '/api/projects/' + encodeURIComponent(project) + '/browser/switch-tab';
      const response = await fetch(route + '?queue=' + encodeURIComponent(tab.queue), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ target: tab.target }),
      });
      const result = await response.json();
      if (!response.ok) {
        feedback.textContent = result.error || '暂时无法切换标签页';
      }
    } catch {
      feedback.textContent = '暂时无法切换标签页';
    } finally {
      button.disabled = false;
    }
  });
  return [button, feedback];
}

function taskRow(queue, task) {
  const key = taskKey(queue, task);
  const expanded = selected?.key === key;
  const browserRef = JSON.stringify([task.live_batch || queue.id, task.live_task || task.id]);
  const browserTab = task.status === 'running' ? runningTabs.get(browserRef) : undefined;
  const version = JSON.stringify([queue.named_batch, task, expanded, browserTab]);
  let row = taskViews.get(key);
  if (!row) {
    row = node('div', 'task');
    row.dataset.key = key;
    const name = node('button', 'task-open');
    name.type = 'button';
    name.append(node('strong'), node('small'));
    const status = node('span', 'status-cell');
    const badge = node('span');
    const bugTip = node('span', 'flow-case-popover');
    bugTip.id = 'task-bugs-' + encodeURIComponent(key);
    bindTooltip(badge, bugTip);
    status.append(badge, node('small'), bugTip);
    const progress = node('span', 'progress-cell');
    const bar = node('progress');
    bar.setAttribute('aria-label', '已推进步骤');
    progress.append(node('span', 'progress-position'), node('span', 'progress-readout'), bar);
    const casePanel = node('div', 'task-case-panel');
    casePanel.id = 'task-cases-' + encodeURIComponent(key);
    casePanel.hidden = true;
    row.append(
      name,
      status,
      node('span', 'current-step'),
      progress,
      node('span', 'task-result'),
      node('div', 'task-browser'),
      casePanel,
    );
    taskViews.set(key, row);
  }
  if (row.dataset.version === version) return row;
  row.dataset.version = version;
  row.children[0].setAttribute('aria-expanded', String(expanded));
  if (expanded) {
    row.setAttribute('aria-current', 'true');
    row.children[0].setAttribute('aria-controls', 'opened-task-flow');
  } else {
    row.removeAttribute('aria-current');
    row.children[0].removeAttribute('aria-controls');
  }
  const [name, status, step, progress, result, browser, casePanel] = row.children;
  name.children[0].textContent = task.title;
  name.children[1].textContent = [
    task.object_name,
    task.segment_count ? `含 ${task.segment_count - 1} 段接续` : task.variant,
  ]
    .filter(Boolean)
    .join(' · ');
  name.title = task.description || task.title;
  renderTaskResults(result, casePanel, task);
  browser.replaceChildren();
  const resumable = task.status === 'paused' && task.operator_pause;
  browser.hidden = !(workbench && workspaceProject && (task.status === 'running' || resumable));
  if (!browser.hidden) {
    if (browserTab) {
      browser.append(
        node('code', '', browserTab.url),
        ...taskTabButton(workspaceProject, browserTab),
      );
    } else if (!resumable) {
      browser.append(node('small', 'quiet', '等待核对执行标签地址'));
    }
    const control = node('button', 'button', resumable ? '恢复到待执行' : '暂停任务');
    control.type = 'button';
    control.disabled = task.status === 'running' && !!task.operator_pause;
    const project = workspaceProject;
    const [batch, id] = JSON.parse(browserRef).map(encodeURIComponent);
    control.addEventListener('click', async (event) => {
      event.stopPropagation();
      control.disabled = true;
      try {
        const response = await fetch(
          '/api/projects/' + encodeURIComponent(project) + '/queues/' + batch + '/tasks/' + id + '/pause',
          { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ paused: !resumable }) },
        );
        if (!response.ok) throw Error((await response.json()).error || '任务状态已变化');
        window.dispatchEvent(new Event('runner-workspace-request'));
      } catch (error) {
        browser.append(node('small', 'quiet', error.message || '未能更新任务状态'));
        control.disabled = false;
      }
    });
    browser.append(control);
  }
  const badge = status.children[0];
  const bugTip = status.children[2];
  const bugs = task.bugs || [];
  const statusGroup = category(task);
  const showBugStatus = bugs.length && statusGroup !== 'archived';
  const nextStatus = showBugStatus ? '疑似 Bug' : taskLabel(task);
  const nextStep = stepLabel(task);
  if (row.isConnected && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
    for (const [element, nextText] of [
      [badge, nextStatus],
      [step, nextStep],
    ]) {
      if (element.textContent !== nextText) {
        element.animate([{ translate: '0 3px' }, { translate: '0 0' }], {
          duration: 160,
          easing: 'ease-out',
        });
      }
    }
  }
  badge.className = `badge ${showBugStatus ? 'suspected-bug' : statusGroup}`;
  badge.textContent = nextStatus;
  if (bugs.length) {
    badge.tabIndex = 0;
    badge.setAttribute('aria-describedby', bugTip.id);
    bugTip.replaceChildren(
      ...bugs.map(({ number, status }) =>
        node('span', '', `Bug ${String(number).padStart(3, '0')} · ${status}`),
      ),
    );
  } else {
    badge.removeAttribute('tabindex');
    badge.removeAttribute('aria-describedby');
    bugTip.replaceChildren();
    if (bugTip.matches(':popover-open')) bugTip.hidePopover();
  }
  status.children[1].textContent =
    task.status === 'running' && task.lane ? `并行任务 ${task.lane}` : '';
  step.textContent = nextStep;
  row.dataset.cardTitle = name.children[0].textContent;
  const position = stepPositionLabel(task);
  const readout = progressLabel(task);
  row.dataset.cardSummary = [nextStatus, stepLabel(task), position, readout]
    .filter(Boolean)
    .join(' · ');
  progress.children[0].textContent = position;
  progress.children[0].hidden = !position;
  progress.children[1].textContent = readout;
  const bar = progress.children[2];
  const visible = task.total > 0 && Number.isInteger(task.advanced) && task.advanced <= task.total;
  if (visible) {
    const from = bar.value / bar.max;
    const advance =
      row.isConnected &&
      !bar.hidden &&
      bar.hasAttribute('value') &&
      bar.max === task.total &&
      task.advanced > bar.value;
    bar.max = task.total;
    bar.value = task.advanced;
    if (advance && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
      bar.style.setProperty('--progress-from', `${from * 100}%`);
      bar.style.setProperty('--progress-to', `${(bar.value / bar.max) * 100}%`);
      bar.classList.remove('progress-advanced');
      requestAnimationFrame(() => bar.classList.add('progress-advanced'));
    } else {
      bar.classList.remove('progress-advanced');
    }
  }
  bar.hidden = !visible;
  return row;
}

// 用原节点更新任务和展开区，后台刷新时保住正在阅读的内容。
function updateRows(rows) {
  const focused = document.activeElement;
  const anchor = Array.from(elements.rows.children).find(
    (child) => child.dataset.key && child.getBoundingClientRect().bottom > 0,
  );
  const anchorTop = anchor?.getBoundingClientRect().top;
  const keep = new Set(rows);
  for (const child of Array.from(elements.rows.children)) {
    if (!keep.has(child)) child.remove();
  }
  rows.forEach((row, index) => {
    const current = elements.rows.children[index];
    if (current !== row) elements.rows.insertBefore(row, current || null);
  });
  if (focused?.isConnected && elements.rows.contains(focused) && document.activeElement !== focused)
    focused.focus({ preventScroll: true });
  if (window.scrollY > 0 && anchor?.isConnected && anchorTop < innerHeight)
    window.scrollBy(0, anchor.getBoundingClientRect().top - anchorTop);
}

function setOptions(select, options) {
  const version = JSON.stringify(options);
  if (select.dataset.version === version) return;
  const current = select.value;
  select.replaceChildren(...options.map(([value, label]) => new Option(label, value)));
  if (options.some(([value]) => value === current)) select.value = current;
  select.dataset.version = version;
}

function countByCategory(tasks) {
  const counts = new Map();
  for (const { task } of tasks) {
    const status = category(task);
    counts.set(status, (counts.get(status) || 0) + 1);
  }
  return counts;
}

function renderMetrics(tasks, counts) {
  for (const button of elements.metrics.children) {
    const key = button.dataset.filter;
    button.setAttribute('aria-pressed', String(key === activeFilter));
    button.hidden = optionalMetrics.has(key) && !counts.get(key) && key !== activeFilter;
    const score = button.querySelector(':scope > .metric-count');
    const next = String(key === 'all' ? tasks.length : counts.get(key) || 0);
    if (score.textContent === next) continue;
    if (score.textContent !== '—' && !reducedMotion.matches) {
      score.animate(
        [
          { translate: '0 45%', opacity: 0.35 },
          { translate: '0 0', opacity: 1 },
        ],
        {
          duration: 220,
          easing: 'ease-out',
        },
      );
    }
    score.textContent = next;
  }
}

const loginReasons = new Set(['AUTH_REQUIRED', 'LOGIN_REQUIRED']);
const approvalReasons = new Set([
  'USER_STOP',
  'OPERATION_GRANT_REQUIRED',
  'OPERATION_BUDGET_EXHAUSTED',
]);

const dispatchLabels = {
  sent: '已派发，需核对结果',
  not_sent: '确认未派发',
  unknown: '派发结果待核对',
};

function attentionAdvice(code) {
  if (loginReasons.has(code)) return ['需要你登录', '请在原测试页面登录，再让执行方从原任务接续。'];
  if (['OPERATION_GRANT_REQUIRED', 'OPERATION_BUDGET_EXHAUSTED'].includes(code))
    return ['等待授权', '本轮操作缺少授权或已用完次数。请确认是否继续，再由执行方接续。'];
  if (code === 'USER_STOP')
    return ['等待决定', '任务已按停止指令暂停。确认还要继续时，把接续信息交给执行方。'];
  if (['IDENTITY_CHANGED', 'ENTRY_GUARD_CONTEXT_WOULD_BE_LOST'].includes(code))
    return ['待执行方核查', '请执行方核对原标签页和测试对象，再从原步骤接续。'];
  if (['PROCESS_EXIT_WITHOUT_FRESH_RESULT', 'RPC_HTTP_ERROR', 'TIMEOUT'].includes(code))
    return ['待执行方核查', '请执行方先核对原操作是否已生效，再决定是否重试。'];
  return ['待执行方核查', '查看停止位置和最后回执，可复制接续信息交给执行方排查。'];
}

function renderBrief(inQueue, tasks, counts) {
  const panel = $('execution-brief');
  if (!panel) return;
  const scope = elements.queue.value;
  const total = tasks.length;
  const stopped = tasks.filter(
    ({ task }) =>
      (category(task) === 'attention' || task.status === 'paused') &&
      task.block_resolution?.decision !== 'leave_blocked',
  );
  const live = tasks.filter(({ task }) => category(task) === 'running');
  const completed = counts.get('completed') || 0;
  const archived = tasks.filter(({ task }) => category(task) === 'archived');
  const resumed = tasks.filter(
    ({ task }) => category(task) === 'completed' && task.first_failure,
  );
  const readable = inQueue.every((queue) => !queue.status.startsWith('QUEUE_'));
  const version = JSON.stringify([
    workspaceProject,
    scope,
    inQueue.map((q) => [q.id, q.title, q.status]),
    tasks.map(({ queue, task }) => [queue.id, task]),
    hasSnapshot,
  ]);
  if (briefVersion === version) return;
  briefVersion = version;
  const title = !hasSnapshot
    ? '正在读取批次'
    : !readable
      ? '部分批次读取异常，进度待核对'
      : !total
        ? inQueue.length
          ? '批次内暂无任务'
          : '近 3 天暂无测试批次'
        : stopped.length
          ? `${stopped.length} 条任务需要处理${live.length ? `，另有 ${live.length} 条仍在执行` : ''}`
          : completed === total
            ? `${total} 条任务全部执行完成`
            : live.length
              ? `${live.length} 条任务正在执行`
              : '当前没有任务在执行';
  const intro = node('header', 'brief-header');
  intro.append(
    node(
      'span',
      'brief-scope',
      inQueue.length === 1 ? inQueue[0].title : scope === '*' ? '近 3 天批次汇总' : '当前执行概况',
    ),
    node('h2', '', title),
  );
  const waiting = tasks.filter(
    ({ task }) => task.status === 'ready' && (task.waiting_for?.length || task.blocked_by?.length),
  );
  const goals = new Set(tasks.map(({ task }) => task.description).filter(Boolean));
  if (inQueue.length === 1 && goals.size === 1) intro.append(node('p', '', [...goals][0]));
  const note = [
    total > completed &&
      metricItems
        .filter(([key]) => key === 'completed' || counts.get(key))
        .map(([key, label]) => `${label} ${counts.get(key) || 0} 条`)
        .join(' · '),
    !workbench && total > 0 && completed === total && '本批没有待处理的执行任务',
    waiting.length && `${waiting.length} 条在等前置任务或批次恢复`,
    resumed.length && `${resumed.length} 条曾暂停，后来已完成`,
  ].filter(Boolean);
  if (note.length) intro.append(node('p', 'quiet', note.join(' · ')));
  panel.replaceChildren(intro);
  function addGroup(label, items, mode) {
    if (!items.length) return;
    const history = mode === 'history' || mode === 'archive';
    const section = node(history ? 'details' : 'section', 'brief-group');
    section.append(node(history ? 'summary' : 'h3', '', `${label} · ${items.length} 条`));
    const buildRow = ({ queue, task, currentQueue = queue, currentId = task.id }) => {
      const row = node('article', 'brief-task');
      const text = node('div');
      const reason = task.attention || task.reason;
      const [state, advice] = task.status === 'paused' && task.operator_pause
        ? ['已手动暂停', '在任务明细中点击「恢复到待执行」，即可从原断点接续。']
        : attentionAdvice(reason);
      const point =
        mode === 'stop'
          ? [state, reason && reasonText(reason), stepLabel(task)].filter(Boolean).join(' · ')
          : mode === 'history'
            ? `首次暂停 · ${reasonText(task.first_failure)}`
            : mode === 'archive'
              ? [task.archive_reason, task.first_failure && `首次异常 · ${reasonText(task.first_failure)}`]
                  .filter(Boolean)
                  .join(' · ') || labels.archived
              : [taskLabel(task), stepLabel(task), progressLabel(task)].join(' · ');
      text.append(
        node('strong', '', task.object_name || task.variant || task.title),
        node('p', '', point),
      );
      if (mode === 'stop') {
        const affected = waiting.filter(
          (item) =>
            (item.currentQueue || item.queue).id === currentQueue.id &&
            [...(item.task.blocked_by || []), ...(item.task.waiting_for || [])].includes(currentId),
        );
        text.append(
          node('p', 'quiet', dispatchLabels[task.dispatch] || '暂无当前步骤的派发回执'),
          node(
            'p',
            'quiet',
            advice + (affected.length ? ` 关联等待任务 ${affected.length} 条。` : ''),
          ),
        );
      }
      const controls = node('div', 'brief-actions');
      const label = history ? '查看经过' : mode === 'stop' ? '定位卡点' : '查看任务';
      const open = node('button', 'button', label);
      open.type = 'button';
      open.onclick = () => {
        activeFilter = 'all';
        elements.search.value = '';
        showTask(queue.id, task.id, mode === 'stop');
        $('opened-task-flow')?.scrollIntoView({ block: 'nearest' });
      };
      controls.append(open);
      if (mode === 'stop')
        controls.append(copyDiagnostic({ ...task, id: currentId }, currentQueue, advice));
      row.append(text, controls);
      return row;
    };
    const renderItems = (values) => values.map(buildRow);
    section.append(...renderItems(items.slice(0, 4)));
    if (items.length > 4) {
      const more = node('details', 'brief-more');
      more.append(node('summary', '', `其余 ${items.length - 4} 条`));
      more.addEventListener('toggle', () => {
        if (more.open && more.childElementCount === 1) more.append(...renderItems(items.slice(4)));
      });
      section.append(more);
    }
    panel.append(section);
  }
  const needsLogin = ({ task }) => loginReasons.has(task.attention || task.reason);
  const needsApproval = ({ task }) => approvalReasons.has(task.attention || task.reason);
  addGroup('需要你登录', stopped.filter(needsLogin), 'stop');
  addGroup('需要你授权或确认', stopped.filter(needsApproval), 'stop');
  addGroup(
    '待执行方核查',
    stopped.filter((item) => !needsLogin(item) && !needsApproval(item)),
    'stop',
  );
  addGroup('正在进行', live, 'live');
  addGroup('已归档', archived, 'archive');
  addGroup('查看已恢复任务的首次暂停原因', resumed, 'history');
}

// 批次以北京时间归日，同一标签页跨过午夜后也要立即换日。
const dayMs = 24 * 60 * 60 * 1000;
const chinaOffsetMs = 8 * 60 * 60 * 1000;
const chinaDay = (ms) => Math.floor((ms + chinaOffsetMs) / dayMs);
function recentBatch(queue) {
  const stamp = queue.activity ?? queue.modified;
  const age = chinaDay(Date.now()) - chinaDay(stamp * 1000);
  return (
    (stamp && age >= 0 && age < 3) ||
    queue.tasks.some((task) => task.status === 'running' && task.pid && !task.attention)
  );
}

function scheduleDayChange() {
  setTimeout(
    () => {
      render();
      scheduleDayChange();
    },
    dayMs - ((Date.now() + chinaOffsetMs) % dayMs) + 10,
  );
}
if (workbench) scheduleDayChange();

function render(animateFilter = false) {
  const view = hasSnapshot ? pendingView : undefined;
  if (view) pendingView = undefined;
  const productIds = new Set([...productNames.keys(), ...queues.map((queue) => queue.project)]);
  elements.project.closest('label').hidden = Boolean(workspaceProject);
  setOptions(elements.project, [
    ['', '全部产品'],
    ...Array.from(productIds)
      .sort()
      .map((id) => [id, productLabel(id)]),
  ]);
  if (view && !workspaceProject && productIds.has(view.product))
    elements.project.value = view.product;
  const inProduct = queues.filter(
    (queue) => !elements.project.value || queue.project === elements.project.value,
  );
  const available = workbench ? inProduct.filter(recentBatch) : inProduct;
  setOptions(elements.queue, [
    ...(workbench
      ? [
          ['', '跟随当前执行'],
          ['*', '查看近 3 天全部批次'],
        ]
      : [['', '全部批次']]),
    ...available.map((queue) => [
      queue.id,
      `${queue.title}${queue.status.startsWith('QUEUE_') ? '（读取异常）' : ''}`,
    ]),
  ]);
  if (view && (view.queue === '*' || available.some((queue) => queue.id === view.queue)))
    elements.queue.value = view.queue;
  if (pendingBatchPick && available.some((queue) => queue.id === pendingBatchPick)) {
    elements.queue.value = pendingBatchPick;
    pendingBatchPick = undefined;
  }
  const choice = elements.queue.value;
  let inQueue = available;
  if (choice && choice !== '*') inQueue = available.filter((queue) => queue.id === choice);
  if (workbench && !choice) {
    const active = available.filter((queue) =>
      queue.tasks.some((task) => task.status === 'running'),
    );
    inQueue = active.length ? active : available;
  }
  if (workbench)
    window.dispatchEvent(
      new CustomEvent('runner-visible-batch', {
        detail: {
          project: workspaceProject,
          queue: inQueue.length === 1 ? inQueue[0].id : '',
          available: available.length,
        },
      }),
    );
  const batchIds = new Set(inQueue.map((queue) => queue.id));
  const tasks = inProduct.flatMap((queue) =>
    queue.tasks.flatMap((task) => {
      const chain = workflowFor(queue.id, task.id);
      if (!chain) return batchIds.has(queue.id) ? [{ queue, task }] : [];
      if (
        chain.root[0] !== queue.id ||
        chain.root[1] !== task.id ||
        !chain.segments.some(([batch]) => batchIds.has(batch))
      )
        return [];
      const [batch, id] = chain.current;
      const currentQueue = queues.find((item) => item.id === batch);
      const current = currentQueue?.tasks.find((item) => item.id === id);
      if (!current) return [{ queue, task }];
      const segments = chain.segments
        .map(([part, name]) =>
          queues.find((q) => q.id === part)?.tasks.find((row) => row.id === name),
        )
        .filter(Boolean);
      const results = new Map();
      const bugs = new Map();
      for (const segment of segments)
        for (const item of segment.case_results || []) results.set(item.case_id, item);
      for (const segment of segments)
        for (const bug of segment.bugs || []) bugs.set(bug.number, bug);
      return [
        {
          queue,
          currentQueue,
          currentId: id,
          task: {
            ...current,
            id: task.id,
            title: task.title,
            variant: task.variant,
            description: task.description,
            segment_count: chain.segments.length,
            live_batch: batch,
            live_task: id,
            ...chain.progress,
            case_results: [...results.values()],
            bugs: [...bugs.values()].sort((left, right) => left.number - right.number),
          },
        },
      ];
    }),
  );
  if (
    workbench &&
    hasSnapshot &&
    selected &&
    !tasks.some(({ queue, task }) => taskKey(queue, task) === selected.key)
  )
    resetTaskDetail();
  const failures = inQueue.filter((queue) => queue.status.startsWith('QUEUE_')).length;
  $('scope').textContent = hasSnapshot
    ? `${inQueue.length} 个测试批次 · ${tasks.length} 条任务${failures ? ` · ${failures} 个批次读取异常` : ''}`
    : '正在读取测试记录';
  if (hasSnapshot && workbench && !choice && inQueue.length) {
    $('scope').textContent = inQueue.some((q) => q.tasks.some((t) => t.status === 'running'))
      ? `正在跟随 ${inQueue.length} 个执行中的批次`
      : '近 3 天的批次';
  }
  const counts = countByCategory(tasks);
  renderBrief(inQueue, tasks, counts);
  if (workbench)
    $('monitor').classList.toggle('has-task-detail', Boolean(selected && showTaskDiagnostics));
  renderMetrics(tasks, counts);
  const search = elements.search.value.trim().toLocaleLowerCase();
  const order = { attention: 0, running: 1, ready: 2, completed: 3, reconciled: 4, archived: 5 };
  const list = tasks.filter(({ queue, task }) => {
    const matches = [
      task.title,
      task.description,
      task.object_name,
      task.id,
      task.step_title,
      task.step,
      task.action,
      queue.title,
      queue.name,
    ].some((value) => value && String(value).toLocaleLowerCase().includes(search));
    return matches && (activeFilter === 'all' || category(task) === activeFilter);
  });
  list.sort((left, right) => {
    const rank = (order[category(left.task)] ?? 6) - (order[category(right.task)] ?? 6);
    if (rank || category(left.task) !== 'completed' || category(right.task) !== 'completed')
      return rank;
    const time = (task) => Date.parse(task.finished || task.started) || 0;
    return time(right.task) - time(left.task);
  });
  const selectedIndex = list.findIndex(({ queue, task }) => selected?.key === taskKey(queue, task));
  const shown = list.slice(0, Math.max(rowLimit, selectedIndex + 1));
  $('row-count').textContent = hasSnapshot ? `显示 ${shown.length} / ${list.length} 条` : '';
  elements.more.hidden = shown.length >= list.length;
  const visible = shown.map(({ queue, task }) => [
    queue.id,
    queue.title,
    queue.named_batch,
    productLabel(queue.project),
    task,
  ]);
  const version = JSON.stringify([visible, selected?.key, hasSnapshot, failures, [...runningTabs]]);
  if (version === listVersion) return;
  listVersion = version;
  const oldHeadings = new Map(
    Array.from(elements.rows.querySelectorAll('.batch-heading'), (heading) => [
      heading.dataset.queue,
      heading,
    ]),
  );
  const rows = [];
  const grouped = new Map();
  for (const item of shown) {
    if (!grouped.has(item.queue.id)) grouped.set(item.queue.id, []);
    grouped.get(item.queue.id).push(item);
  }
  for (const group of grouped.values()) {
    const queue = group[0].queue;
    const batch = oldHeadings.get(queue.id) || node('div', 'batch-heading');
    batch.dataset.queue = queue.id;
    if (batch.lastElementChild?.textContent !== queue.title)
      batch.replaceChildren(node('span', '', '测试批次'), node('strong', '', queue.title));
    rows.push(batch);
    for (const { task } of group) {
      rows.push(taskRow(queue, task));
      if (selected?.key === taskKey(queue, task)) {
        const key = taskKey(queue, task);
        const previous = $('opened-task-flow');
        const flow = previous?.dataset.task === key ? previous : node('section', 'task-flow');
        flow.dataset.task = key;
        flow.id = 'opened-task-flow';
        flow.setAttribute('aria-label', '完整任务流程');
        rows.push(flow);
      }
    }
  }
  if (!rows.length) {
    const message = !hasSnapshot
      ? '正在读取任务…'
      : failures
        ? '这个批次的记录暂时无法读取。'
        : tasks.length
          ? '没有符合筛选条件的任务。'
          : elements.project.value
            ? `${productLabel(elements.project.value)} 暂无测试记录。`
            : '这里还没有测试记录。';
    rows.push(node('p', 'empty', message));
  }
  const oldPositions =
    animateFilter && !matchMedia('(prefers-reduced-motion: reduce)').matches
      ? new Map(
          Array.from(elements.rows.children)
            .filter((row) => row.dataset.key)
            .map((row) => [row, row.getBoundingClientRect().top]),
        )
      : undefined;
  updateRows(rows);
  if (oldPositions) {
    for (const row of rows) {
      const previous = oldPositions.get(row);
      if (previous === undefined) continue;
      const shift = previous - row.getBoundingClientRect().top;
      if (shift)
        row.animate(
          [{ translate: `0 ${Math.max(-30, Math.min(30, shift))}px` }, { translate: '0 0' }],
          { duration: 160, easing: 'ease-out' },
        );
    }
  }
  const visibleRows = new Set(rows);
  for (const [key, row] of taskViews) {
    if (!visibleRows.has(row)) taskViews.delete(key);
  }
  renderFlow();
}

function addField(list, title, content) {
  if (content === undefined || content === null || content === '') return;
  list.append(node('dt', '', title), node('dd', '', content));
}

function reasonText(code) {
  return reasons[code] || '具体原因需要核对技术记录';
}

const flowLabels = {
  completed: '已完成',
  skipped: '已跳过',
  recovered: '已在接续中完成',
  not_applicable: '旧路线无需执行',
  running: '执行到这里',
  pending: '未执行',
  archived: '原步骤已归档',
  unverified: '缺少执行记录',
};

function renderFlow() {
  const panel = $('opened-task-flow');
  if (!panel) return;
  const version = JSON.stringify(openedFlow);
  if (version === flowVersion && panel.childElementCount) return;
  flowVersion = version;
  const heading = node('h3', '', '任务全流程');
  if (!openedFlow || openedFlow.error) {
    panel.replaceChildren(heading, node('p', 'quiet', openedFlow?.error || '正在读取步骤…'));
    return;
  }
  const {
    flow,
    segments,
    attention,
    reason,
    dispatch,
    blockReview,
    blockResolution,
    archiveReason,
  } = openedFlow;
  const parts = segments?.length
    ? segments
    : [
        {
          flow,
          current: true,
          reason: reason || attention,
          dispatch,
          block_review: blockReview,
          block_resolution: blockResolution,
          archive_reason: archiveReason,
        },
      ];
  const all = parts.flatMap((part) => part.flow?.steps || []);
  if (!all.length) {
    panel.replaceChildren(heading, node('p', 'quiet', '这条任务没有保存步骤清单。'));
    return;
  }
  const previous = panel.querySelector('.flow-window');
  const startHeight = panel.getBoundingClientRect().height;
  const scrollTop = previous?.scrollTop || 0;
  const expandedImages = new Set(
    Array.from(
      panel.querySelectorAll('.flow-screenshots[open]'),
      (details) => details.dataset.step,
    ),
  );
  const done = all.filter((step) => step.status === 'completed').length;
  const skipped = all.filter((step) => step.status === 'skipped').length;
  const reconciled = all.filter((step) =>
    ['recovered', 'not_applicable'].includes(step.status),
  ).length;
  const archived = all.filter((step) => step.status === 'archived').length;
  const unfinished = all.length - done - skipped - reconciled - archived;
  const estimated = parts.some((part) => part.flow?.source !== 'compiled');
  const top = node('div', 'flow-heading');
  top.append(
    heading,
    node(
      'span',
      'quiet',
      `${estimated ? '已记录 ' : '共 '}${all.length} 步 · 已完成 ${done}${skipped ? ` · 已跳过 ${skipped}` : ''}${reconciled ? ` · 接续已核清 ${reconciled}` : ''}${archived ? ` · 历史归档 ${archived}` : ''}${unfinished ? ` · 未完成 ${unfinished}` : ''}`,
    ),
  );
  const viewport = node('div', 'flow-window');
  viewport.tabIndex = 0;
  viewport.setAttribute('aria-label', '滚动查看全部执行步骤');
  let offset = 0;
  for (const section of parts) {
    const steps = section.flow?.steps || [];
    if (!steps.length) continue;
    const part = node('section', 'flow-segment');
    if (parts.length > 1)
      part.append(node('h4', '', `${offset + 1}–${offset + steps.length} · ${section.title}`));
    if (section.archive_reason) part.append(node('p', 'quiet', section.archive_reason));
    part.append(flowList(steps, section, offset));
    viewport.append(part);
    offset += steps.length;
  }
  const active = viewport.querySelector('[aria-current="step"]');
  if (active) {
    const locate = node('button', 'button', '定位当前步骤');
    locate.type = 'button';
    locate.addEventListener('click', () => {
      viewport.scrollTop +=
        active.getBoundingClientRect().top - viewport.getBoundingClientRect().top - 12;
      active.tabIndex = -1;
      active.focus({ preventScroll: true });
    });
    top.append(locate);
  }
  if (workbench) {
    const logs = node('button', 'button', '执行日志与证据');
    logs.type = 'button';
    logs.addEventListener('click', () => {
      showTaskDiagnostics = !showTaskDiagnostics;
      $('detail').classList.toggle('detail-drawer-open', showTaskDiagnostics);
      render();
    });
    top.append(logs);
  }
  panel.replaceChildren(top, viewport);
  for (const details of viewport.querySelectorAll('.flow-screenshots')) {
    details.open = expandedImages.has(details.dataset.step);
  }
  viewport.scrollTop = scrollTop;
  if (!previous && !reducedMotion.matches && !panel.dataset.closing)
    animateTaskFlow(panel, true, startHeight);
}

function animateTaskFlow(panel, opening, collapsedHeight = 0) {
  const height = panel.getBoundingClientRect().height;
  const css = getComputedStyle(panel);
  const expanded = {
    height: `${height}px`,
    opacity: 1,
    paddingTop: css.paddingTop,
    paddingBottom: css.paddingBottom,
    borderBottomWidth: css.borderBottomWidth,
    overflow: 'clip',
  };
  const collapsed = {
    ...expanded,
    height: `${collapsedHeight}px`,
    opacity: opening ? 0.45 : 0,
    paddingTop: collapsedHeight ? css.paddingTop : '0px',
    paddingBottom: collapsedHeight ? css.paddingBottom : '0px',
    borderBottomWidth: collapsedHeight ? css.borderBottomWidth : '0px',
  };
  for (const animation of panel.getAnimations()) animation.cancel();
  return panel.animate(opening ? [collapsed, expanded] : [expanded, collapsed], {
    duration: opening ? 240 : 190,
    easing: 'cubic-bezier(0.2, 0.75, 0.3, 1)',
    fill: opening ? 'none' : 'forwards',
  });
}

let stepScreenshotPreview;

function openStepScreenshot(shot) {
  if (!stepScreenshotPreview) {
    const dialog = node('dialog', 'step-shot-preview');
    dialog.setAttribute('aria-label', '步骤截图预览');
    const header = node('header', 'step-shot-preview-bar');
    const title = node('h2');
    const close = node('button', 'button', '关闭预览');
    close.type = 'button';
    close.autofocus = true;
    close.addEventListener('click', () => dialog.close());
    header.append(title, close);
    const image = node('img');
    const error = node('p', 'step-shot-preview-error', '暂时无法读取这张截图。');
    error.setAttribute('role', 'status');
    image.addEventListener('error', () => {
      image.hidden = true;
      error.hidden = false;
    });
    dialog.addEventListener('click', (event) => {
      if (event.target === dialog) dialog.close();
    });
    dialog.append(header, image, error);
    document.body.append(dialog);
    stepScreenshotPreview = { dialog, title, image, error };
  }
  const { dialog, title, image, error } = stepScreenshotPreview;
  title.textContent = shot.label;
  title.title = shot.label;
  error.hidden = true;
  image.hidden = false;
  image.alt = shot.label;
  image.src = shot.url;
  dialog.showModal();
}

function locateItem(item) {
  if (!item) return;
  item.tabIndex = -1;
  item.focus({ preventScroll: true });
  item.scrollIntoView({ block: 'center' });
}

function flowList(steps, section, offset) {
  const { reason, current, dispatch, block_review: review, block_resolution: resolution } = section;
  const list = node('ol', 'flow-steps');
  steps.forEach((step, index) => {
    const item = node('li', `flow-step ${step.status}`);
    item.dataset.step = String(offset + index);
    const number = node('span', 'flow-number', offset + index + 1);
    number.setAttribute('aria-hidden', 'true');
    const content = node('div', 'flow-text');
    content.append(node('strong', '', step.title));
    if (step.target) content.append(node('span', 'flow-context', `页面选项 · ${step.target}`));
    if (step.checks?.length) content.append(casePreview(step.checks, offset + index));
    for (const judgment of Object.values(step.jev || {})) {
      const names = {
        selected: '选定控件',
        review: '待复核',
        none_match: '没有匹配控件',
        reobserve: '页面变化，需重新观察',
        insufficient_evidence: '证据不足',
        ready: '页面可继续',
        wait: '页面仍在变化，继续等待',
        blocked: '确认页面受阻',
        uncertain: '无法确认页面状态',
      };
      const confidence = Number.isInteger(judgment.confidence)
        ? ` · 置信度 ${judgment.confidence}%`
        : '';
      const target = judgment.target ? `「${judgment.target}」` : '';
      const reason =
        { provider_error: ' · 调用失败', probability_gate_not_met: ' · 置信度未达条件' }[
          judgment.reason
        ] || '';
      content.append(
        node(
          'span',
          'flow-jev',
          `${resolution?.decision === 'leave_blocked' ? '历史 Jev' : 'Jev'} · ${names[judgment.status]}${target}${confidence}${reason}${judgment.ordered_fallback ? ' · Runner 按既定顺序选择' : ''}`,
        ),
      );
    }
    if (step.screenshots?.length) {
      const images = node('details', 'flow-screenshots');
      images.dataset.step = item.dataset.step;
      images.append(node('summary', '', `步骤截图 · ${step.screenshots.length} 张`));
      for (const shot of step.screenshots) {
        const button = node('button', 'step-shot-button');
        button.type = 'button';
        button.setAttribute('aria-haspopup', 'dialog');
        button.addEventListener('click', () => openStepScreenshot(shot));
        const preview = node('img');
        preview.loading = 'lazy';
        preview.src = shot.url;
        preview.alt = '';
        button.append(preview, node('span', '', shot.label));
        images.append(button);
      }
      const temporary = step.screenshots.find((shot) => shot.temporary);
      if (temporary && workspaceProject) images.append(screenshotArchive(step, temporary));
      content.append(images);
    }
    if (step.status === 'blocked') {
      if (reason) content.append(node('small', '', reasonText(reason)));
      if (current && !resolution) {
        content.append(
          node('span', 'flow-context', dispatchLabels[dispatch] || '暂无当前步骤的派发回执'),
          node('span', 'flow-context', attentionAdvice(reason)[1]),
        );
      }
      if (resolution?.at)
        content.append(node('span', 'flow-context', `处置记录 · ${fmt(resolution.at, dateClock)}`));
    }
    if (step.resolution_reason) content.append(node('small', '', step.resolution_reason));
    item.append(
      number,
      content,
      node(
        'span',
        'flow-badge',
        step.status === 'blocked'
          ? blockLabel(review, resolution)
          : step.status === 'running'
            ? stepPhases[step.phase] || flowLabels[step.status]
            : flowLabels[step.status],
      ),
    );
    if (current && (step.status === 'running' || step.status === 'blocked'))
      item.setAttribute('aria-current', 'step');
    list.append(item);
  });
  return list;
}

function casePreview(checks, ordinal) {
  const unique = [...new Map(checks.map((item) => [item.case_id, item])).values()];
  const keys = unique.map((item) => item.case_link).filter(Boolean);
  const trigger = node(keys.length ? 'a' : 'button', 'flow-case-link', `关联用例 ${unique.length}`);
  if (keys.length) trigger.href = casePage(keys);
  else trigger.type = 'button';
  const host = node('span', 'flow-case-host');
  const popup = node('span', 'flow-case-popover');
  popup.id = `step-cases-${ordinal}`;
  trigger.setAttribute('aria-describedby', popup.id);
  for (const item of unique) {
    popup.append(
      node('span', '', [item.case_code || item.case_id, item.title].filter(Boolean).join(' · ')),
    );
  }
  const show = bindTooltip(trigger, popup);
  if (!keys.length) trigger.addEventListener('click', show);
  host.append(trigger, popup);
  return host;
}

function bindTooltip(trigger, popup) {
  popup.setAttribute('popover', 'manual');
  popup.setAttribute('role', 'tooltip');
  const show = () => {
    if (!popup.childElementCount) return;
    if (!popup.matches(':popover-open')) popup.showPopover();
    const rect = trigger.getBoundingClientRect();
    popup.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - popup.offsetWidth - 8))}px`;
    popup.style.top = `${
      rect.bottom + popup.offsetHeight + 8 < window.innerHeight
        ? rect.bottom + 5
        : Math.max(8, rect.top - popup.offsetHeight - 5)
    }px`;
  };
  const hide = () => {
    if (popup.matches(':popover-open')) popup.hidePopover();
  };
  trigger.addEventListener('pointerenter', show);
  trigger.addEventListener('pointerleave', hide);
  trigger.addEventListener('focus', show);
  trigger.addEventListener('blur', hide);
  trigger.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') hide();
  });
  return show;
}

function screenshotArchive(step, shot) {
  const panel = node('details', 'screenshot-archive');
  panel.append(node('summary', '', '保留到 Bug 草稿'));
  const drafts = node('select');
  drafts.setAttribute('aria-label', 'Bug 草稿');
  const save = node('button', 'button', '保存截图');
  save.type = 'button';
  save.disabled = true;
  const note = node('p', 'quiet');
  const query = new URL(shot.url, location.origin).searchParams;
  query.delete('image');
  panel.addEventListener('toggle', async () => {
    if (!panel.open || drafts.options.length) return;
    try {
      const items = await getJson(
        '/api/task-screenshot/drafts?' + new URLSearchParams({ workspace: query.get('workspace') }),
      );
      for (const draft of items) drafts.append(new Option(draft.title || '未命名草稿', draft.id));
      save.disabled = !items.length;
      if (!items.length) note.textContent = '先在本项目的 Bug 清单中创建草稿。';
    } catch {
      note.textContent = '暂时无法读取 Bug 草稿。';
    }
  });
  save.addEventListener('click', async () => {
    save.disabled = true;
    try {
      const response = await fetch('/api/task-screenshot/archive?' + query, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ step: step.id, bug: drafts.value }),
      });
      if (!response.ok) throw new Error((await response.json()).error);
      await updateDetail();
    } catch (error) {
      note.textContent = error.message || '截图暂时无法保存。';
      save.disabled = false;
    }
  });
  panel.append(drafts, save, note);
  return panel;
}

function copyTaskLink(task) {
  const copy = node('button', 'button', '复制任务链接');
  copy.type = 'button';
  copy.addEventListener('click', async () => {
    const link = new URL(location.pathname, location.origin);
    const params = new URLSearchParams({ batch: task.queue, task: task.task });
    if (workspaceProject) params.set('project', workspaceProject);
    link.search = params.toString();
    try {
      await navigator.clipboard.writeText(link.href);
      copy.textContent = '已复制本机链接';
    } catch {
      copy.textContent = '复制失败';
    }
  });
  return copy;
}

function copyDiagnostic(data, queue, advice) {
  const copy = node('button', 'button', advice ? '复制接续信息' : '复制诊断');
  copy.type = 'button';
  copy.addEventListener('click', async () => {
    const details = [
      `产品 ${productLabel(queue.project)}`,
      `队列 ${data.source_batch_name || queue.name}`,
      `任务 ${data.title}（${data.id}）`,
      `状态 ${taskLabel(data)}`,
      `进度 ${progressLabel(data)}`,
      data.step && `步骤 ${data.step_title || data.step}（${data.step}）`,
      advice && `下一步：${advice}`,
      advice &&
        `${location.origin}${location.pathname}?${new URLSearchParams({ project: workspaceProject, batch: queue.id, task: data.id })}`,
      data.attention && `执行异常 ${reasonText(data.attention)}（${data.attention}）`,
      data.reason && `暂停原因 ${reasonText(data.reason)}（${data.reason}）`,
      dispatchLabels[data.dispatch],
    ].filter(Boolean);
    try {
      await navigator.clipboard.writeText(details.join('\n'));
      copy.textContent = '已复制';
    } catch {
      copy.textContent = '复制失败';
    }
  });
  return copy;
}

function renderDetail(data, queue) {
  const version = JSON.stringify([data, queue.lanes, queue.reviews]);
  if (detailVersion === version) return;
  detailVersion = version;
  const title = node('section', 'detail-top');
  title.append(
    badge(data),
    node('h3', '', data.title),
    node('p', '', `${productLabel(queue.project)} · ${queue.title}`),
  );

  if (selected) title.append(copyTaskLink(selected));
  if (data.screenshot_review === 'clean') {
    title.append(node('p', 'quiet', '已复核无 Bug，临时截图已清理。'));
  } else if (data.screenshot_review === 'bugs') {
    title.append(node('p', 'quiet', '已归档 Bug 截图，并清理其余临时截图。'));
  } else if (data.screenshot_review === 'bugs_without_images') {
    title.append(node('p', 'quiet', '已确认有 Bug，对应步骤没有可归档的截图。'));
  } else if (data.screenshot_review_action && selected) {
    const reviewed = data.screenshot_review_action;
    const clean = reviewed === 'clean';
    const clear = node('button', 'button', clean ? '确认无 Bug 并清理截图' : '清理未归档截图');
    clear.type = 'button';
    const notice = node('p', 'quiet');
    const query = new URLSearchParams({
      queue: data.source_queue || selected.queue,
      task: data.source_task || selected.task,
      workspace: workspaceProject,
    });
    clear.addEventListener('click', async () => {
      const prompt = clean
        ? '已完成这条路线的测试结果复核，确认无 Bug 并清理临时截图？'
        : '已保存需要保留的 Bug 截图，确认清理这条路线的其他临时截图？';
      if (!window.confirm(prompt)) return;
      clear.disabled = true;
      try {
        const response = await fetch('/api/task-screenshot/review?' + query, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ reviewed }),
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error);
        await updateDetail();
      } catch (error) {
        notice.textContent = error.message || '截图暂时未能清理';
        clear.disabled = false;
      }
    });
    title.append(clear, notice);
  }

  const status = node('section', 'detail-section');
  const fields = node('dl', 'details');
  addField(fields, '进度', progressLabel(data));
  addField(fields, '当前做到', stepLabel(data));
  addField(fields, '测试内容', data.description);
  if (data.lane) addField(fields, '并行位置', `第 ${data.lane} 个，共 ${queue.lanes} 个`);
  if (data.started) addField(fields, '领取时间', fmt(data.started, dateClock));
  if (data.finished) addField(fields, '结束时间', fmt(data.finished, dateClock));
  if (data.started && (data.finished || data.status === 'running')) {
    const finished = data.finished ? Date.parse(data.finished) : Date.now();
    const seconds = (finished - Date.parse(data.started)) / 1000;
    if (Number.isFinite(seconds)) addField(fields, '本次耗时', duration(seconds));
  }
  if (data.heartbeat) addField(fields, '最后心跳', fmt(data.heartbeat));
  if (Number.isFinite(data.page_unchanged_s)) {
    addField(fields, '页面未变化', duration(data.page_unchanged_s));
  }
  const phases = {
    waiting: '等待步骤条件',
    verified: '步骤已核验',
    skipped: '步骤已跳过',
    reobserving: '重新观察',
  };
  if (data.status !== 'completed') {
    const phase =
      data.operation === 'wait' && data.step_state === 'waiting'
        ? '等待页面满足条件'
        : phases[data.step_state];
    addField(fields, '步骤状态', phase);
    if (Number.isFinite(data.step_elapsed)) {
      addField(fields, '步骤已用时', duration(data.step_elapsed));
    }
    const deliveries = {
      sent: '操作已发出',
      not_sent: '操作还未发出',
      unknown: '是否已操作需要核对',
    };
    addField(fields, '操作记录', deliveries[data.dispatch]);
  }
  const taskNames = (ids) =>
    ids.map((id) => queue.tasks.find((task) => task.id === id)?.title || '未命名任务').join('、');
  if (data.waiting_for?.length) addField(fields, '正在等待', taskNames(data.waiting_for));
  if (data.blocked_by?.length) addField(fields, '本批因这些任务暂停', taskNames(data.blocked_by));
  if (data.block_scope) {
    addField(
      fields,
      '影响范围',
      { global: '整个批次', dependency: '依赖这个任务的后续任务' }[data.block_scope],
    );
  }
  if (Number.isInteger(data.jev_model_calls))
    addField(fields, 'Jev 请求次数', String(data.jev_model_calls));
  status.append(fields);
  const content = [title];
  const verdicts = decidedCases(data.case_results);
  if (verdicts.length) {
    const results = node('section', 'detail-section');
    results.append(node('h3', '', '用例结果'));
    results.append(caseResultList(verdicts));
    content.push(results);
  }
  if (workspaceProject && data.linked_bugs?.length) {
    const related = node('section', 'detail-section');
    related.append(node('h3', '', '关联 Bug'));
    for (const bug of data.linked_bugs) {
      const button = node('button', 'button', bug.title || '未命名草稿');
      button.type = 'button';
      button.addEventListener('click', () =>
        window.dispatchEvent(new CustomEvent('runner-workspace-open-bug', { detail: bug.id })),
      );
      related.append(button);
    }
    content.push(related);
  }
  if (data.reason || data.attention || data.first_failure || data.dispatch === 'unknown') {
    const problem = node('section', 'detail-section callout');
    problem.append(
      node(
        'h3',
        '',
        data.attention || data.reason || data.dispatch === 'unknown' ? '需要核查' : '首次异常',
      ),
    );
    for (const code of new Set([data.attention, data.reason].filter(Boolean))) {
      problem.append(node('p', '', reasonText(code)));
    }
    if (data.first_failure && data.first_failure !== data.reason) {
      problem.append(node('p', '', `首次异常 · ${reasonText(data.first_failure)}`));
    }
    if (data.status === 'blocked' || data.attention) {
      problem.append(
        node('p', '', dispatchLabels[data.dispatch] || '暂无当前步骤的派发回执'),
        node('p', '', attentionAdvice(data.attention || data.reason)[1]),
      );
    }
    problem.tabIndex = -1;
    if (data.first_failure) problem.dataset.firstFailure = '';
    problem.append(copyDiagnostic(data, queue));
    content.splice(1, 0, problem);
  }
  content.splice(content[1]?.matches('.callout') ? 2 : 1, 0, status);
  const activity = node('details', 'detail-section');
  activity.dataset.activity = '';
  activity.open = elements.detail.querySelector('[data-activity]')?.open || false;
  activity.append(node('summary', '', '查看执行日志'));
  const timeline = node('ol', 'timeline');
  for (const event of data.events) {
    const line = node('li');
    const when = node('time', '', fmt(event.at));
    if (event.at) when.dateTime = event.at;
    const description = node('div', '', activityLabels[event.event] || '执行记录');
    const detail = [
      event.step_title,
      event.selected === true && 'Jev 已选中控件',
      event.dispatched === true && '动作已发出',
      event.dispatched === false && '动作未发出',
      event.reason && reasonText(event.reason),
      event.block_review?.decision &&
        {
          blocked: blockLabel(event.block_review),
          ready: '页面已就绪',
          wait: '页面仍需等待',
          uncertain: '待补充证据',
        }[event.block_review.decision],
      Number.isFinite(event.elapsed_ms) && duration(event.elapsed_ms / 1000),
    ].filter(Boolean);
    if (detail.length) description.append(node('span', '', detail.join(' · ')));
    line.append(when, description);
    timeline.append(line);
  }
  activity.append(data.events.length ? timeline : node('p', 'quiet', '还没有可展示的执行事件。'));
  content.push(activity);

  if (queue.reviews.length) {
    const reviews = node('section', 'detail-section');
    reviews.append(node('h3', '', `批次审核（${queue.reviews.length}）`));
    for (const [index, job] of queue.reviews.entries()) {
      reviews.append(
        node(
          'p',
          'review-item',
          `审核任务 ${index + 1} · ${labels[job.status] || '状态待核对'}${job.reason ? ` · ${reasonText(job.reason)}` : ''}`,
        ),
      );
    }
    content.push(reviews);
  }
  const technical = node('details', 'detail-section');
  technical.dataset.technical = '';
  technical.open = elements.detail.querySelector('[data-technical]')?.open || false;
  technical.append(node('summary', '', '技术详情'));
  const identifiers = node('dl', 'details');
  addField(identifiers, '批次目录', data.source_batch_name || queue.name);
  addField(identifiers, '任务 ID', data.id);
  addField(identifiers, '步骤 ID', data.step);
  addField(identifiers, '动作 ID', data.action);
  addField(identifiers, '进程 PID', data.pid);
  addField(identifiers, '等待信号', data.wait_reason);
  addField(
    identifiers,
    '异常代码',
    [data.attention, data.reason, data.first_failure].filter(Boolean).join('、'),
  );
  technical.append(identifiers);
  const entering = !elements.detail.querySelector('.detail-top');
  elements.detail.replaceChildren(...content, technical);
  if (entering) title.classList.add('detail-body-enter');
}

async function getJson(url) {
  const response = await fetch(url, { cache: 'no-store', signal: AbortSignal.timeout(8000) });
  if (!response.ok) throw new Error(String(response.status));
  return response.json();
}

async function updateDetail() {
  if (!selected) return;
  const request = ++detailRequest;
  const queue = queues.find(({ id }) => id === selected.queue);
  if (!queue?.tasks.some(({ id }) => selected.task === id)) {
    detailVersion = undefined;
    elements.detail.replaceChildren(node('p', 'empty', '这条任务已不在看板范围内。'));
    return;
  }
  try {
    const query = new URLSearchParams({ queue: selected.queue, task: selected.task });
    if (workspaceProject) query.set('workspace', workspaceProject);
    if (workbench) query.set('workflow', 'true');
    const data = await getJson(`/api/task?${query}`);
    if (request === detailRequest) {
      openedFlow = {
        flow: data.flow,
        segments: data.segments,
        archiveReason: data.archive_reason,
        attention: data.attention,
        reason: data.reason,
        dispatch: data.dispatch,
        firstFailure: data.first_failure,
        blockReview: data.block_review,
        blockResolution: data.block_resolution,
      };
      renderDetail(data, queue);
      renderFlow();
    }
  } catch {
    if (request === detailRequest) {
      openedFlow = { error: '暂时读不到完整流程，点击本任务收起后可重新展开。' };
      renderFlow();
      detailVersion = undefined;
      elements.detail.replaceChildren(node('p', 'empty', '任务详情暂时无法读取，稍后会再刷新。'));
    }
  }
}

function connection(mode, message) {
  elements.connection.className = `connection ${mode}`;
  elements.connection.textContent = message;
}

function showQueues(value, products, workflows = []) {
  queues = value;
  workflowChains = workflows;
  if (selected) {
    const chain = workflowFor(selected.queue, selected.task);
    if (chain && (chain.root[0] !== selected.queue || chain.root[1] !== selected.task)) {
      selected = { queue: chain.root[0], task: chain.root[1], key: JSON.stringify(chain.root) };
      openedFlow = undefined;
      detailVersion = undefined;
    }
  }
  productNames = new Map(products.map((product) => [product.id, product.name]));
  hasSnapshot = true;
  render();
  connection('online', `已更新 ${fmt(Date.now())}`);
  if (pendingTaskLink?.project === workspaceProject) {
    const { queue, task } = pendingTaskLink;
    pendingTaskLink = undefined;
    openTaskLink(queue, task);
  }
}

function openTaskLink(queue, task) {
  if (!queues.find((item) => item.id === queue)?.tasks.some((item) => item.id === task)) {
    elements.detail.replaceChildren(node('p', 'empty', '当前范围内找不到链接指向的任务。'));
    return;
  }
  if (workbench && !recentBatch(queues.find((item) => item.id === queue))) {
    $('scope').textContent = '该任务属于历史批次，测试执行页显示近 3 天的批次。';
    return;
  }
  elements.project.value = '';
  elements.search.value = '';
  elements.queue.value = queue;
  activeFilter = 'all';
  rowLimit = limit;
  showTask(queue, task);
  $('opened-task-flow')?.scrollIntoView({ block: 'nearest' });
}

function showTask(queue, task, locateBlock = false) {
  const chain = workflowFor(queue, task);
  if (chain) [queue, task] = chain.root;
  selected = { queue, task, key: JSON.stringify([queue, task]) };
  openedFlow = undefined;
  showTaskDiagnostics = false;
  detailVersion = undefined;
  const loading = node('div', 'detail-skeleton');
  loading.setAttribute('role', 'status');
  loading.append(node('span', '', '正在读取任务详情…'), node('i'), node('i'), node('i'));
  elements.detail.replaceChildren(loading);
  const drawer = $('detail');
  drawer.classList.toggle('detail-drawer-open', !workbench);
  if (!workbench && !reducedMotion.matches && matchMedia('(min-width: 961px)').matches)
    drawer.animate([{ translate: '18px 0' }, { translate: '0 0' }], 230);
  render();
  const key = selected.key;
  void updateDetail().then(() => {
    if (locateBlock && key === selected?.key) {
      const step = $('opened-task-flow')?.querySelector('[aria-current="step"]');
      if (step) locateItem(step);
      else {
        showTaskDiagnostics = true;
        drawer.classList.add('detail-drawer-open');
        render();
        locateItem(elements.detail.querySelector('.callout'));
      }
    }
  });
}

async function refresh() {
  if (syncing) return;
  syncing = true;
  $('refresh').disabled = true;
  try {
    const project = workspaceProject;
    const url = project
      ? `/api/overview?workspace=${encodeURIComponent(project)}`
      : '/api/overview';
    const data = await getJson(url);
    if (project !== workspaceProject) return;
    showQueues(data.queues, data.products || []);
    await updateDetail();
  } catch {
    connection('offline', hasSnapshot ? '更新中断 · 正显示上次数据' : '暂时无法读取队列');
    if (!hasSnapshot)
      elements.rows.replaceChildren(node('p', 'empty', '读取失败，可以点立即刷新重试。'));
  } finally {
    syncing = false;
    $('refresh').disabled = false;
  }
}

for (const [filter, label] of metricItems) {
  const button = node('button', 'metric');
  button.type = 'button';
  button.dataset.filter = filter;
  button.append(node('span', '', label), node('strong', 'metric-count', '—'));
  button.addEventListener('click', () => {
    activeFilter = filter;
    rowLimit = limit;
    render(true);
  });
  elements.metrics.append(button);
}
for (const key of ['project', 'queue', 'search']) {
  elements[key].addEventListener('input', () => {
    if (workbench && key !== 'search' && selected) closeTaskDetail();
    rowLimit = limit;
    render();
  });
}
function resetTaskDetail() {
  selected = null;
  openedFlow = undefined;
  showTaskDiagnostics = false;
  detailRequest += 1;
  $('detail').classList.remove('detail-drawer-open');
  elements.detail.replaceChildren(node('p', 'empty', '点一条测试任务查看详情。'));
}

function closeTaskDetail() {
  const anchor = selected && taskViews.get(selected.key)?.querySelector('.task-open');
  resetTaskDetail();
  render();
  return anchor;
}

const closeDrawer = node('button', 'button detail-drawer-close', '关闭详情');
closeDrawer.type = 'button';
closeDrawer.addEventListener('click', () => {
  if (workbench) {
    showTaskDiagnostics = false;
    $('detail').classList.remove('detail-drawer-open');
    render();
  } else closeTaskDetail()?.focus({ preventScroll: true });
});
$('detail').querySelector('.section-head').append(closeDrawer);
document.addEventListener('keydown', (event) => {
  if (
    event.key === 'Escape' &&
    $('detail').contains(document.activeElement) &&
    matchMedia('(max-width: 960px)').matches
  ) {
    closeTaskDetail()?.focus({ preventScroll: true });
  }
});
elements.rows.addEventListener('click', (event) => {
  if (event.target.closest('a, .task-result, .task-case-panel')) return;
  const row = event.target.closest('.task[data-key]');
  if (!row) return;
  const [queue, task] = JSON.parse(row.dataset.key);
  if (selected?.key === row.dataset.key) {
    const panel = $('opened-task-flow');
    if (!panel || reducedMotion.matches) {
      closeTaskDetail();
      return;
    }
    if (panel.dataset.closing) return;
    panel.dataset.closing = 'true';
    animateTaskFlow(panel, false)
      .finished.then(() => {
        if (panel.isConnected && selected?.key === row.dataset.key) closeTaskDetail();
      })
      .catch(() => {});
    return;
  }
  showTask(queue, task);
});
elements.more.addEventListener('click', () => {
  rowLimit += limit;
  render();
});
$('refresh').addEventListener('click', () => {
  if (workbench) window.dispatchEvent(new Event('runner-workspace-request'));
  else void refresh();
});
document.addEventListener('visibilitychange', () => {
  if (workbench && !document.hidden) render();
  if (!workbench && !document.hidden) void refresh();
});
function saveTaskView() {
  if (!hasSnapshot || pendingView) return;
  sessionStorage.setItem(
    `${viewKey}:${workspaceProject}`,
    JSON.stringify({
      project: workspaceProject,
      product: elements.project.value,
      queue: elements.queue.value,
      query: elements.search.value,
      filter: activeFilter,
      rowLimit,
      selected,
    }),
  );
}

window.addEventListener('runner-workspace-changed', (event) => {
  saveTaskView();
  workspaceProject = event.detail || '';
  queues = [];
  runningTabs = new Map();
  workflowChains = [];
  selected = null;
  $('detail').classList.remove('detail-drawer-open');
  openedFlow = undefined;
  detailRequest += 1;
  detailVersion = undefined;
  elements.project.value = '';
  elements.queue.value = '';
  elements.search.value = '';
  activeFilter = 'all';
  rowLimit = limit;
  hasSnapshot = false;
  elements.detail.replaceChildren(node('p', 'empty', '从左侧选择一条任务。'));
  pendingView = undefined;
  pendingBatchPick = undefined;
  try {
    const view = JSON.parse(
      sessionStorage.getItem(`${viewKey}:${workspaceProject}`) ??
        sessionStorage.getItem(viewKey) ??
        'null',
    );
    if (view?.project === workspaceProject && pendingTaskLink?.project !== workspaceProject) {
      pendingView = view;
      elements.search.value = view.query;
      activeFilter = view.filter;
      rowLimit = view.rowLimit;
      selected = view.selected;
    }
  } catch {
    // 损坏或不可读取的记录不影响任务列表。
  }
  render();
});
window.addEventListener('runner-workspace-overview', (event) => {
  if (event.detail.project !== workspaceProject) return;
  showQueues(event.detail.queues, event.detail.products || [], event.detail.workflows || []);
  if (!$('monitor')?.hidden) void refreshRunningTabs();
  if (!$('monitor')?.hidden) void updateDetail();
});
window.addEventListener('runner-workspace-detail', () => {
  if (!$('monitor')?.hidden) void updateDetail();
});
window.addEventListener('runner-workspace-disconnected', () => {
  connection('offline', hasSnapshot ? '连接中断 · 正显示上次状态' : '暂时无法读取队列');
});
window.addEventListener('runner-workspace-open-task', (event) => {
  openTaskLink(event.detail.queue, event.detail.task);
});
window.addEventListener('runner-workspace-select-batch', (event) => {
  if (event.detail.project !== workspaceProject) return;
  pendingBatchPick = event.detail.queue;
  activeFilter = 'all';
  elements.search.value = '';
  render();
});
async function refreshRunningTabs() {
  const project = workspaceProject;
  const running = queues.some((queue) => queue.tasks.some((task) => task.status === 'running'));
  if (!project || !running) {
    if (runningTabs.size) {
      runningTabs = new Map();
      render();
    }
    return;
  }
  try {
    const tabs = await getJson('/api/projects/' + encodeURIComponent(project) + '/running-tabs');
    if (project !== workspaceProject) return;
    const next = new Map();
    for (const tab of tabs) {
      if (/^https?:\/\//i.test(tab.url)) next.set(JSON.stringify([tab.queue, tab.task]), tab);
    }
    if (JSON.stringify([...next]) !== JSON.stringify([...runningTabs])) {
      runningTabs = next;
      render();
    }
  } catch {
    if (project === workspaceProject && runningTabs.size) {
      runningTabs = new Map();
      render();
    }
  }
}

if (!workbench) {
  setInterval(() => {
    if (!document.hidden) void refresh();
  }, 4000);
  void refresh();
} else {
  window.addEventListener('pagehide', saveTaskView);
  setInterval(() => {
    if (document.hidden || $('monitor')?.hidden) return;
    void refreshRunningTabs();
    if (!selected) return;
    const ref = workflowFor(selected.queue, selected.task)?.current || [
      selected.queue,
      selected.task,
    ];
    const task = queues.find(({ id }) => id === ref[0])?.tasks.find(({ id }) => id === ref[1]);
    const recent = workbench && Date.now() - Date.parse(task?.finished) < 70000;
    if (task?.status === 'running' || recent) void updateDetail();
  }, 5000);
}

/* 顶层预览不被目录滚动区裁掉，也不挡住点击和滚动。 */
const cardPreview = node('aside', 'card-preview');
cardPreview.setAttribute('popover', 'manual');
cardPreview.setAttribute('aria-hidden', 'true');
cardPreview.append(node('strong'), node('p'));
const backgroundRibbon = node('div', 'background-ribbon');
backgroundRibbon.setAttribute('aria-hidden', 'true');
document.body.prepend(backgroundRibbon);
document.body.append(cardPreview);
let previewAnchor;
let previewTimer;
const previewObserver = new MutationObserver(() => {
  if (!previewAnchor?.isConnected) closeCardPreview();
});

function closeCardPreview() {
  clearTimeout(previewTimer);
  previewObserver.disconnect();
  previewAnchor = undefined;
  if (cardPreview.matches(':popover-open')) cardPreview.hidePopover();
}

function queueCardPreview(anchor) {
  if (anchor === previewAnchor || !cardPreview.showPopover) return;
  closeCardPreview();
  if (!anchor) return;
  previewAnchor = anchor;
  previewTimer = setTimeout(() => {
    if (
      !anchor.isConnected ||
      !anchor.getClientRects().length ||
      document.querySelector('dialog[open]')
    ) {
      closeCardPreview();
      return;
    }
    cardPreview.firstElementChild.textContent = anchor.dataset.cardTitle;
    cardPreview.lastElementChild.textContent = anchor.dataset.cardSummary;
    cardPreview.showPopover();
    // 筛选更新移除卡片时，浏览器不一定会触发 pointerout。
    previewObserver.observe(document.body, { childList: true, subtree: true });
    const bounds = anchor.getBoundingClientRect();
    const width = cardPreview.offsetWidth;
    const height = cardPreview.offsetHeight;
    const left = Math.max(12, Math.min(bounds.right - width, innerWidth - width - 12));
    const top =
      bounds.bottom + height + 20 < innerHeight
        ? bounds.bottom + 8
        : Math.max(12, bounds.top - height - 8);
    cardPreview.style.left = `${left}px`;
    cardPreview.style.top = `${top}px`;
  }, 240);
}

document.addEventListener('pointerover', (event) => {
  if (event.pointerType !== 'mouse') return;
  queueCardPreview(event.target.closest('[data-card-title]'));
});
document.addEventListener('pointerout', (event) => {
  if (
    event.pointerType === 'mouse' &&
    previewAnchor?.contains(event.target) &&
    !previewAnchor.contains(event.relatedTarget)
  )
    closeCardPreview();
});
document.addEventListener('focusin', (event) => {
  if (event.target.matches(':focus-visible'))
    queueCardPreview(event.target.closest('[data-card-title]'));
});
document.addEventListener('focusout', (event) => {
  if (previewAnchor?.contains(event.target)) closeCardPreview();
});
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') closeCardPreview();
});
document.addEventListener('pointerdown', closeCardPreview);
document.addEventListener('scroll', closeCardPreview, { capture: true, passive: true });
window.addEventListener('resize', closeCardPreview);

// 每帧最多更新一次光斑位置，背景层不拦截现有点击和悬浮预览。
const pointerSpotlight = node('div', 'pointer-spotlight');
pointerSpotlight.setAttribute('aria-hidden', 'true');
document.body.append(pointerSpotlight);
let spotlightFrame = 0;
let spotlightPointer;
let motionCard;
const motionHeader = document.querySelector('.masthead');
const headerDots = node('span', 'runner-header-dots');
headerDots.setAttribute('aria-hidden', 'true');
for (let column = 0; column < 14; column += 1) {
  for (const row of [25, 50, 75]) {
    const dot = node('i');
    dot.style.left = `${((column + 0.5) / 14) * 100}%`;
    dot.style.top = `${row}%`;
    headerDots.append(dot);
  }
}
motionHeader?.append(headerDots);

function moveHeaderDots(target, x, y) {
  const active = !reducedMotion.matches && Boolean(motionHeader?.contains(target));
  headerDots.toggleAttribute('data-active', active);
  if (!active) return;
  const bounds = motionHeader.getBoundingClientRect();
  for (const dot of headerDots.children) {
    const dx = bounds.left + (parseFloat(dot.style.left) / 100) * bounds.width - x;
    const dy = bounds.top + (parseFloat(dot.style.top) / 100) * bounds.height - y;
    const distance = Math.hypot(dx, dy);
    const weight = distance > 0 && distance < 100 ? ((1 - distance / 100) * 18) / distance : 0;
    dot.style.translate = `${dx * weight}px ${dy * weight}px`;
  }
}

function queueSpotlight(target, x, y, frame) {
  spotlightPointer = { target, x, y, frame };
  if (spotlightFrame) return;
  spotlightFrame = requestAnimationFrame(() => {
    spotlightFrame = 0;
    if (!spotlightPointer) return;
    const { target, frame } = spotlightPointer;
    let { x, y } = spotlightPointer;
    if (frame) {
      const bounds = frame.getBoundingClientRect();
      x += bounds.left + frame.clientLeft;
      y += bounds.top + frame.clientTop;
    }
    pointerSpotlight.style.setProperty('--pointer-x', `${x}px`);
    pointerSpotlight.style.setProperty('--pointer-y', `${y}px`);
    pointerSpotlight.setAttribute('data-visible', '');
    moveHeaderDots(target, x, y);
    const card = target.closest('[data-card-title], .motion-magnetic, .brand');
    if (motionCard !== card) motionCard?.classList.remove('pointer-motion-active');
    motionCard = card;
    if (reducedMotion.matches || !card) return;
    const bounds = card.getBoundingClientRect();
    const localX = x - bounds.left;
    const localY = y - bounds.top;
    card.style.setProperty('--motion-x', `${localX}px`);
    card.style.setProperty('--motion-y', `${localY}px`);
    card.style.setProperty('--motion-rotate-x', `${(0.5 - localY / bounds.height) * 6}deg`);
    card.style.setProperty('--motion-rotate-y', `${(localX / bounds.width - 0.5) * 8}deg`);
    card.style.setProperty('--motion-nudge-x', `${(localX / bounds.width - 0.5) * 9}px`);
    card.style.setProperty('--motion-nudge-y', `${(localY / bounds.height - 0.5) * 6}px`);
    if (!card.classList.contains('pointer-motion-active')) {
      card.style.setProperty('--motion-sweep-origin', localX < bounds.width / 2 ? 'left' : 'right');
      card.classList.add('pointer-motion-active');
    }
  });
}

document.addEventListener(
  'pointermove',
  (event) => {
    if (event.pointerType === 'mouse') queueSpotlight(event.target, event.clientX, event.clientY);
  },
  { passive: true },
);

// 用例内容在同源 iframe 中。将其鼠标坐标换算到主页面，复用同一个聚光层。
document.addEventListener(
  'load',
  (event) => {
    const frame = event.target;
    if (!(frame instanceof HTMLIFrameElement) || !frame.hasAttribute('data-casebook-spotlight'))
      return;
    const contents = frame.contentDocument;
    if (!contents) return;
    contents.addEventListener(
      'pointermove',
      (pointer) => {
        if (pointer.pointerType === 'mouse')
          queueSpotlight(frame, pointer.clientX, pointer.clientY, frame);
      },
      { passive: true },
    );
    contents.documentElement.addEventListener('pointerleave', () => {
      if (spotlightPointer?.frame === frame) hidePointerSpotlight();
    });
  },
  true,
);

function hidePointerSpotlight() {
  spotlightPointer = undefined;
  pointerSpotlight.removeAttribute('data-visible');
  headerDots.removeAttribute('data-active');
  motionCard?.classList.remove('pointer-motion-active');
  motionCard = undefined;
}
document.documentElement.addEventListener('pointerleave', hidePointerSpotlight);
window.addEventListener('blur', hidePointerSpotlight);

// 所有可点击控件走同一个反馈，Vue 重绘前触发，列表只动内层视觉表面。
const clickControlSelector =
  'button, a[href], summary, select, input[type=checkbox], input[type=radio], ' +
  'input[type=button], input[type=submit], input[type=reset], [role=button], .draft-state-switch label';
const controlFeedback = new WeakMap();

function flashControl(control, event) {
  if (reducedMotion.matches || control.matches(':disabled, [aria-disabled=true]')) return;
  if (control instanceof HTMLLabelElement && control.control?.matches(':disabled')) return;
  const surface =
    control.querySelector(':scope > .bug-toc-card') ?? control.closest('label') ?? control;
  controlFeedback.get(surface)?.cancel();
  const feedback = surface.animate(
    [
      { filter: 'brightness(1.22)' },
      { filter: 'brightness(1.07)', offset: 0.4 },
      { filter: 'brightness(1)' },
    ],
    { duration: 260, easing: 'cubic-bezier(0.2, 0.75, 0.24, 1)' },
  );
  feedback.id = 'runner-control-press';
  controlFeedback.set(surface, feedback);

  if (!control.matches('button') || event.type !== 'click') return;
  const bounds = surface.getBoundingClientRect();
  const ripple = node('span', 'runner-click-ripple');
  ripple.setAttribute('aria-hidden', 'true');
  ripple.style.left = `${event.detail ? event.clientX - bounds.left : bounds.width / 2}px`;
  ripple.style.top = `${event.detail ? event.clientY - bounds.top : bounds.height / 2}px`;
  surface.classList.add('runner-click-surface');
  surface.querySelector(':scope > .runner-click-ripple')?.remove();
  surface.append(ripple);
  ripple.addEventListener('animationend', () => ripple.remove(), { once: true });
  ripple.addEventListener('animationcancel', () => ripple.remove(), { once: true });
}

document.addEventListener(
  'click',
  (event) => {
    const control = event.target instanceof Element && event.target.closest(clickControlSelector);
    if (control) flashControl(control, event);
  },
  true,
);
document.addEventListener('change', (event) => {
  if (event.target instanceof HTMLSelectElement) flashControl(event.target, event);
});
