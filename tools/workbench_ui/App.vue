<script setup lang="ts">
import WorkbenchIcon from './WorkbenchIcon.vue';
import { useTabSlide } from './tabSlide';
import ToolbarActions from './ToolbarActions.vue';
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue';
import CasebookPanel from './CasebookPanel.vue';
import ReportPanel from './ReportPanel.vue';
import DispatchBoard from './DispatchBoard.vue';
import TestSetPanel from './TestSetPanel.vue';
import DraftEditor from './DraftEditor.vue';
import BugBody from './BugBody.vue';
import BugDocument from './BugDocument.vue';
import BugDiagnostics from './BugDiagnostics.vue';
import BugNote from './BugNote.vue';
import giteeMark from './gitee-mark.png?no-inline';
import {
  api,
  readableImage,
  submitSavedBug,
  priorities,
  submissionStates,
  type Bug,
  type GiteeConfig,
  type Issue,
  type Project,
  type ProjectDetail,
  type ProjectMember,
  type Queue,
  type SubmissionState,
  type TaskRef,
} from './api';

type Tab = 'cases' | 'tests' | 'bugs' | 'reports' | 'settings';
type WorkspaceView = {
  project: string;
  tab: Tab;
  queue: string;
  bug: string;
  query: string;
  bugStates?: string[];
  retainedIssue?: string;
  pageTop: number;
  directoryTop: number;
  mobileDetail?: boolean;
};
const viewKey = 'runner-workspace-view';
const projects = ref<Project[]>([]);
type ProductChoice = { id: string; name: string };
const productChoices = ref<ProductChoice[]>([]);
const project = ref<ProjectDetail>();
const projectId = ref('');
const tab = ref<Tab>('tests');
const slide = useTabSlide();
const present = (page: Tab) => tab.value === page || slide.retained.value.includes(page);
watch(
  () => present('tests'),
  (visible) => {
    const board = document.getElementById('monitor');
    if (board) board.hidden = !visible;
  },
  { immediate: true, flush: 'sync' },
);
const casePanel = ref<InstanceType<typeof CasebookPanel>>();
const openedCases = ref(false);
const openedReports = ref(false);
const linkedCases = ref<string[]>([]);
const newProject = ref(false);
const createdProject = ref('');
const queueExpanded = ref(false);
const bindingAdvanced = ref(false);
const templatePreview = ref(false);
const mobileDetail = ref(false);
const bugDetail = ref<HTMLElement>();
const bugBackButton = ref<HTMLButtonElement>();
const name = ref('');
const projectName = ref('');
const product = ref('');
const environment = ref('');
const queuePath = ref('');
const queueSource = ref('');
const availableQueues = ref<Pick<Queue, 'id' | 'name'>[]>([]);
const queueLoad = ref<'loading' | 'ready' | 'error'>('loading');
const linkedQueueNotice = ref('');
const bindingNotice = ref('');
const templateNotice = ref('');
const queueToLink = ref('');
const queueChoices = ref<Queue[]>([]);
const selectedQueue = ref('');
const initialLink = new URLSearchParams(location.search);
const linkedResultBatch = initialLink.get('tab') === 'cases' ? initialLink.get('batch') : null;
const template = ref('');
const templateVersion = ref(0);
const config = ref<Partial<GiteeConfig>>({});
const selection = ref('');
const bugDirectory = ref<HTMLElement>();
const editorDirty = ref(false);
const draftEditorGeneration = ref(0);
const bugLeaveDialog = ref<HTMLDialogElement>();
let leaveBugAction: (() => void) | undefined;
const issueEdit = ref<{
  id: number;
  base: string;
  body: string;
  savedBody: string;
  savedBase: string;
  revision: string | null;
}>();
const bodyKey = (body: string) => body.replace(/\r\n/g, '\n').replace(/\n+$/, '');
const issueEditDirty = computed(() =>
  Boolean(
    issueEdit.value &&
      (bodyKey(issueEdit.value.body) !== bodyKey(issueEdit.value.savedBody) ||
        bodyKey(issueEdit.value.base) !== bodyKey(issueEdit.value.savedBase)),
  ),
);
type IssueState = { id: number; label: string };
const savingIssueStates = ref(new Set<string>());
const bugSelectionMode = ref(false);
const selectedBugKeys = ref(new Set<string>());
const recycleDialog = ref<HTMLDialogElement>();
const bugNoteDirty = ref(false);
const workflowStates = ref(new Map<string, IssueState[]>());
const workflowErrors = ref(new Set<string>());
const workflowLoading = new Set<string>();
const hasUnsavedChanges = computed(() => editorDirty.value || issueEditDirty.value);
const issueFilter = ref('');
const issueQuery = computed(() => {
  const input = issueFilter.value.trim();
  if (URL.canParse(input)) {
    const url = new URL(input);
    if (url.hostname === 'e.gitee.com' || url.hostname === 'gitee.com') {
      const number =
        url.searchParams.get('issue') || url.pathname.match(/\/issues\/([A-Z0-9]+)\/?$/i)?.[1];
      if (number) return number.toLowerCase();
    }
  }
  return input.toLowerCase();
});
// null 表示清空筛选，空集合表示反选后没有任何状态。
const selectedBugStates = ref<Set<string> | null>(null);
const retainedIssueKey = ref('');
watch(
  [issueFilter, selectedBugStates],
  () => {
    retainedIssueKey.value = '';
  },
  { flush: 'sync' },
);
const busy = ref(false);
const syncingGitee = ref(false);
const checkingDetails = ref('');
const error = ref('');
const notice = ref('');
const toastDuration = 4500;
watch(notice, (message, _, onCleanup) => {
  if (!message) return;
  const timer = window.setTimeout(() => {
    notice.value = '';
  }, toastDuration);
  onCleanup(() => window.clearTimeout(timer));
});
const connectionUser = ref('');
const giteeTypes = ref<{ id: number; name: string }[]>([]);
const giteeParent = ref('');
const cancellation = ref<{ project: string; issue: number }>();
const issueReadAt = ref<Record<number, string>>({});
let feed: EventSource | undefined;
let refreshTimer: number;
let requestGeneration = 0;
let projectVersion: number | undefined;
const queueVersion = ref<number>();
let queueRequest: { project: string; promise: Promise<void> } | undefined;
let canSaveView = false;
let stopScrollRestore: (() => void) | undefined;

const path = computed(() => `/api/projects/${projectId.value}`);
const tabs = [
  { key: 'cases', label: '测试用例' },
  { key: 'tests', label: '测试执行' },
  { key: 'bugs', label: 'Bug 清单' },
  { key: 'reports', label: '测试报告' },
  { key: 'settings', label: '项目设置' },
] as const;
const time = (value: string) => new Date(value).toLocaleString('zh-CN');
const phase = (item: Bug) =>
  item.declined
    ? '不采纳'
    : { verified: '已提交', submitting: '提交中', unverified: '待回查' }[item.phase || ''] ||
      (item.needs_review ? '待核对' : item.saved ? '草稿' : '待保存');
const draftsByIssue = computed(
  () =>
    new Map(
      project.value?.bugs.filter((item) => item.issue_id).map((item) => [item.issue_id, item]),
    ),
);
const formatBugNumber = (number: number) => String(number).padStart(3, '0');
const issueNumber = (issue: Issue) =>
  draftsByIssue.value.get(issue.id)?.number ?? issue.list_number;
const bugStateTones = new Map([
  ['待办的', 'todo'],
  ['已确认', 'confirmed'],
  ['进行中', 'in-progress'],
  ['处理中', 'processing'],
  ['修复中', 'repairing'],
  ['待核对', 'review'],
  ['待复测', 'retest'],
  ['已修复', 'fixed'],
  ['已验收', 'accepted'],
  ['已完成', 'completed'],
  ['已上线', 'released'],
  ['已拒绝', 'rejected'],
  ['不采纳', 'declined'],
  ['已取消', 'cancelled'],
]);
const issueStateLabel = (issue: Issue) => issue.state?.trim() || '状态待查';
const isDeclinedIssue = (issue: Issue) => issueStateLabel(issue) === '不采纳';
const isCancelledIssue = (issue: Issue) => issueStateLabel(issue) === '已取消';
const isIssueReview = (issue: Issue) => issueStateLabel(issue) === '待核对';
const isDraftReview = (item: Bug) => Boolean(item.needs_review && !item.declined && !item.phase);
const allStandaloneBugs = computed(() => {
  const linked = new Set(project.value?.issues.map((issue) => issue.id));
  return (
    project.value?.bugs.filter(
      (item) => item.draft.title.trim() && !linked.has(item.issue_id ?? -1),
    ) ?? []
  );
});
const recycledAt = (number: number) => project.value?.bug_recycle[number];
const standaloneBugs = computed(() =>
  allStandaloneBugs.value.filter((bug) => !recycledAt(bug.number)),
);
const listedIssues = computed(() =>
  (project.value?.issues ?? []).filter((issue) => !recycledAt(issueNumber(issue))),
);
// 清单序号按项目当前全部条目排列，筛选、备注和链接继续各自使用稳定标识。
const bugListNumbers = computed(() => {
  const numbers = [
    ...standaloneBugs.value.map((bug) => bug.number),
    ...listedIssues.value.map(issueNumber),
  ];
  numbers.sort((a, b) => a - b);
  return new Map(numbers.map((number, index) => [number, index + 1]));
});
const displayNumber = (number: number) =>
  formatBugNumber(bugListNumbers.value.get(number) ?? number);
const recycledBugs = computed(() =>
  [
    ...allStandaloneBugs.value.map((bug) => ({
      number: bug.number,
      title: bug.draft.title,
      state: phase(bug),
    })),
    ...(project.value?.issues ?? []).map((issue) => ({
      number: issueNumber(issue),
      title: issue.title,
      state: issueStateLabel(issue),
    })),
  ]
    .flatMap((bug) => {
      const movedAt = recycledAt(bug.number);
      return movedAt ? [{ ...bug, movedAt }] : [];
    })
    .sort((a, b) => b.movedAt.localeCompare(a.movedAt) || a.number - b.number),
);
const bugStateSummary = computed(() => {
  const counts = new Map<string, number>();
  for (const state of [...listedIssues.value.map(issueStateLabel), ...standaloneBugs.value.map(phase)]) {
    counts.set(state, (counts.get(state) ?? 0) + 1);
  }
  const known = [...bugStateTones.keys()].filter((state) => counts.has(state));
  const extra = [...counts.keys()]
    .filter((state) => !bugStateTones.has(state))
    .sort((a, b) => a.localeCompare(b, 'zh-CN'));
  return {
    rows: [...known, ...extra].map((state) => ({ state, count: counts.get(state) })),
    extraHues: new Map(extra.map((state, index) => [state, (28 + index * 137.5) % 360])),
  };
});
function bugStateAppearance(state: string) {
  const hue = bugStateSummary.value.extraHues.get(state);
  return {
    'data-tone': bugStateTones.get(state) ?? 'custom',
    style: hue === undefined ? undefined : { '--gitee-state-hue': hue },
  };
}
function matchesBugState(state: string) {
  return selectedBugStates.value?.has(state) ?? true;
}
function selectBugStates(states: Set<string> | null) {
  selectedBugStates.value = states;
  mobileDetail.value = false;
}
function toggleBugState(state: string) {
  const states = new Set(selectedBugStates.value);
  if (states.has(state)) states.delete(state);
  else states.add(state);
  selectBugStates(states.size ? states : null);
}
function invertBugStates() {
  const states = bugStateSummary.value.rows.map(({ state }) => state);
  selectBugStates(new Set(states.filter((state) => !selectedBugStates.value?.has(state))));
}
const matchingIssues = computed(
  () =>
    listedIssues.value.filter(
      (item) =>
        matchesBugState(issueStateLabel(item)) &&
        [
          item.title,
          '已提交',
          displayNumber(issueNumber(item)),
          item.number,
          item.url,
          item.state,
          item.assignee,
        ].some((part) => part?.toLowerCase().includes(issueQuery.value)),
    ),
);
const matchingBugs = computed(() => {
  const query = issueFilter.value.trim().toLowerCase();
  return standaloneBugs.value.filter(
    (item) =>
      matchesBugState(phase(item)) &&
      [
        displayNumber(item.number),
        item.draft.title,
        item.source?.finding,
        item.source?.task,
        item.source?.case,
        phase(item),
      ].some((part) => part?.toLowerCase().includes(query)),
  );
});
const directory = computed(() =>
  [
    ...matchingBugs.value.map((item) => ({
      key: item.id,
      number: item.number,
      title: item.draft.title || '未命名草稿',
      status: item.declined
        ? 'declined'
        : item.phase === 'verified'
          ? 'submitted'
          : item.phase
            ? 'check'
            : 'draft',
      label: item.phase === 'verified' ? '' : phase(item),
      gitee: item.phase === 'verified' ? { number: '', state: '已提交', commentCount: 0 } : null,
      needsReview: isDraftReview(item),
      unpushed: false,
      pendingState: undefined,
      noted: Boolean(project.value?.bug_notes[item.number]),
    })),
    ...matchingIssues.value.map((item) => ({
      key: item.number,
      number: issueNumber(item),
      label: '',
      gitee: {
        number: item.number,
        state: issueStateLabel(item),
        commentCount: item.comments?.length ?? 0,
      },
      needsReview: isIssueReview(item),
      unpushed: hasUnpushedIssue(item),
      pendingState: pendingIssueState(item)?.state.label,
      noted: Boolean(project.value?.bug_notes[issueNumber(item)]),
      title: item.title,
      status: isCancelledIssue(item)
        ? 'cancelled'
        : isDeclinedIssue(item)
          ? 'declined'
          : 'submitted',
    })),
  ].sort((a, b) => a.number - b.number),
);
const selectedIssues = computed(() =>
  listedIssues.value.filter((issue) => selectedBugKeys.value.has(issue.number)),
);
const selectedLocalBugs = computed(() =>
  standaloneBugs.value.filter((bug) => selectedBugKeys.value.has(bug.id)),
);
const selectedBugCount = computed(
  () => selectedIssues.value.length + selectedLocalBugs.value.length,
);
const canMoveToRecycle = computed(
  () => !busy.value && !hasUnsavedChanges.value && !bugNoteDirty.value,
);
const batchPushEntries = computed(() =>
  selectedIssues.value.filter(
    (issue) =>
      Boolean(project.value?.config.parentUrl) &&
      issue.in_parent !== false &&
      hasUnpushedIssue(issue) &&
      !isSavingIssueState(issue) &&
      (!issueEditDirty.value || issueEdit.value?.id !== issue.id),
  ),
);
const batchDrafts = computed(() =>
  selectedLocalBugs.value
    .filter(
      (bug) =>
        project.value?.config.parentUrl &&
        bug.saved &&
        !bug.phase &&
        !bug.declined &&
        !(editorDirty.value && activeBugKey.value === bug.id),
    )
    .map((bug) => ({
      id: bug.id,
      number: bug.number,
      revision: bug.revision,
      reference: bug.diagnostics.reference_version ?? '',
    })),
);
const batchPushCount = computed(() => batchPushEntries.value.length + batchDrafts.value.length);
const retainedIssue = computed(() => {
  const key = retainedIssueKey.value;
  if (key && !directory.value.some((item) => item.key === key))
    return listedIssues.value.find((issue) => issue.number === key);
});
const activeBugKey = computed(() => {
  if (retainedIssue.value) return retainedIssue.value.number;
  if (directory.value.some((item) => item.key === selection.value)) return selection.value;
  return directory.value[0]?.key || '';
});
const activeDrafts = computed(() =>
  matchingBugs.value.filter((item) => item.id === activeBugKey.value),
);
const activeIssues = computed(() =>
  retainedIssue.value
    ? [retainedIssue.value]
    : matchingIssues.value.filter((item) => item.number === activeBugKey.value),
);
const activeBugNumber = computed(() =>
  activeIssues.value[0] ? issueNumber(activeIssues.value[0]) : activeDrafts.value[0]?.number,
);
const activeWorkflow = computed(() => {
  const issue = activeIssues.value[0];
  return tab.value === 'bugs' && issue && issue.in_parent !== false ? workflowKey(issue) : '';
});
watch(activeWorkflow, (workflow) => {
  const issue = activeIssues.value[0];
  if (workflow && issue) void prepareIssueStates(issue);
});
const batchDialog = ref<HTMLDialogElement>();
const batchSnapshot = ref<{
  project: string;
  entries: ReturnType<typeof pushEntry>[];
  drafts: typeof batchDrafts.value;
}>();
const batchAssignee = ref('');
const batchPriority = ref<number | null>(null);
const batchSubmissionState = ref<SubmissionState>('todo');
const memberBinding = computed(() => {
  const config = project.value?.config;
  return tab.value === 'bugs' &&
    (batchSnapshot.value || activeDrafts.value.some((item) => !item.phase)) &&
    config?.parentUrl
    ? JSON.stringify([projectId.value, config.programId, config.parentUrl])
    : '';
});
const members = ref<ProjectMember[]>([]);
const memberStatus = ref<'idle' | 'loading' | 'ready' | 'error'>('idle');
const memberCache = new Map<string, ProjectMember[]>();

async function loadMembers() {
  const binding = memberBinding.value;
  if (!binding || memberStatus.value === 'loading') return;
  const cached = memberCache.get(binding);
  if (cached) {
    members.value = cached;
    memberStatus.value = 'ready';
    return;
  }
  memberStatus.value = 'loading';
  try {
    const result = await api<ProjectMember[]>(path.value + '/gitee/members');
    memberCache.set(binding, result);
    if (binding !== memberBinding.value) return;
    members.value = result;
    memberStatus.value = 'ready';
  } catch {
    if (binding === memberBinding.value) memberStatus.value = 'error';
  }
}

watch(memberBinding, () => {
  members.value = [];
  memberStatus.value = 'idle';
  void loadMembers();
});

function confirmBugLeave(action: () => void) {
  if (!hasUnsavedChanges.value) {
    action();
    return;
  }
  if (!bugLeaveDialog.value?.open) {
    leaveBugAction = action;
    bugLeaveDialog.value?.showModal();
  }
}

function finishBugLeave(discard = false) {
  const action = leaveBugAction;
  leaveBugAction = undefined;
  bugLeaveDialog.value?.close();
  if (!discard) return;
  if (editorDirty.value) draftEditorGeneration.value++;
  editorDirty.value = false;
  issueEdit.value = undefined;
  action?.();
}

function applyTab(value: Tab) {
  stopScrollRestore?.();
  if (value === 'cases') openedCases.value = true;
  if (value === 'reports') openedReports.value = true;
  if (tab.value === value) return;
  const order = tabs.map((item) => item.key);
  const previous = order.indexOf(tab.value);
  const commit = () => {
    cancellation.value = undefined;
    issueEdit.value = undefined;
    endBugSelection();
    tab.value = value;
  };
  if (project.value) void slide.move(value, previous, order.indexOf(value), commit);
  else commit();
}

async function run(action: () => Promise<unknown>) {
  busy.value = true;
  error.value = '';
  notice.value = '';
  try {
    await action();
  } catch (problem) {
    error.value = problem instanceof Error ? problem.message : '请求失败';
  } finally {
    busy.value = false;
  }
}

async function refresh() {
  const key = projectId.value;
  const generation = ++requestGeneration;
  if (!key) return;
  const full = tab.value === 'bugs';
  const value = await api<Project & Partial<ProjectDetail>>(
    `/api/projects/${key}?include_bugs=${full}`,
  );
  if (key !== projectId.value) return;
  if (generation !== requestGeneration) return value;
  projectVersion = value.event_version;
  project.value = {
    ...value,
    bugs: value.bugs ?? project.value?.bugs ?? [],
    issues: value.issues ?? project.value?.issues ?? [],
    bug_notes: value.bug_notes ?? project.value?.bug_notes ?? {},
    bug_recycle: value.bug_recycle ?? project.value?.bug_recycle ?? {},
  };
  return value;
}

function getQueues(onlyChanges = false): Promise<void> {
  const key = projectId.value;
  if (queueRequest?.project === key) return queueRequest.promise;
  const query = new URLSearchParams();
  if (key) query.set('workspace', key);
  if (onlyChanges && queueVersion.value != null) query.set('known', String(queueVersion.value));
  const url = '/api/overview?' + query;
  const promise = api<
    | {
        queues: Queue[];
        version: number;
        products: ProductChoice[];
        workflows?: unknown[];
      }
    | { unchanged: true }
  >(url)
    .then((result) => {
      if (key !== projectId.value || 'unchanged' in result) return;
      queueVersion.value = result.version;
      queueChoices.value = result.queues;
      if (!result.queues.some((item) => item.id === selectedQueue.value)) selectedQueue.value = '';
      window.dispatchEvent(
        new CustomEvent('runner-workspace-overview', {
          detail: {
            project: key,
            queues: result.queues,
            products: result.products,
            workflows: result.workflows,
          },
        }),
      );
    })
    .finally(() => {
      if (queueRequest?.promise === promise) queueRequest = undefined;
    });
  queueRequest = { project: key, promise };
  return promise;
}

function connectFeed() {
  const key = projectId.value;
  feed = new EventSource(key ? `/api/events?project=${key}` : '/api/events');
  let reconnecting = false;
  feed.addEventListener('error', () => {
    if (key !== projectId.value) return;
    reconnecting = true;
    window.dispatchEvent(new Event('runner-workspace-disconnected'));
  });
  feed.addEventListener('open', () => {
    if (key === projectId.value && reconnecting) resumeVisible();
    reconnecting = false;
  });
  feed.addEventListener('workspace', (event: MessageEvent<string>) => {
    if (key !== projectId.value || document.hidden) return;
    const versions = JSON.parse(event.data) as { tasks: number; project: number };
    if (queueVersion.value !== versions.tasks) {
      void getQueues()
        .then(() => {
          if (key === projectId.value && (queueVersion.value ?? 0) < versions.tasks) return getQueues();
        })
        .catch(() => {});
    }
    if (key && projectVersion !== versions.project) {
      void refresh().catch(() => {});
      window.dispatchEvent(new Event('runner-workspace-detail'));
    }
  });
}

async function openProject(key: string, view?: WorkspaceView, targetTab?: Tab) {
  slide.reset();
  openedCases.value = false;
  openedReports.value = false;
  linkedCases.value = [];
  feed?.close();
  feed = undefined;
  requestGeneration += 1;
  cancellation.value = undefined;
  issueEdit.value = undefined;
  endBugSelection();
  projectId.value = key;
  localStorage.setItem('runner-workspace', key);
  project.value = undefined;
  editorDirty.value = false;
  mobileDetail.value = view?.mobileDetail ?? Boolean(view?.bug);
  createdProject.value = '';
  issueFilter.value = view?.query ?? '';
  selectedBugStates.value = view?.bugStates ? new Set(view.bugStates) : null;
  retainedIssueKey.value = view?.retainedIssue ?? '';
  queueChoices.value = [];
  selectedQueue.value = view?.queue ?? '';
  projectVersion = undefined;
  queueVersion.value = undefined;
  selection.value = view?.bug ?? '';
  applyTab(key ? (targetTab ?? view?.tab ?? 'tests') : 'tests');
  canSaveView = true;
  window.dispatchEvent(new CustomEvent('runner-workspace-changed', { detail: key }));
  try {
    await Promise.all([refresh(), getQueues()]);
    if (tab.value === 'settings') loadSettings();
  } finally {
    if (key === projectId.value) connectFeed();
  }
}

function changeProject(event: Event) {
  const select = event.target as HTMLSelectElement;
  if (select.value === '__new-project__') {
    select.value = projectId.value;
    newProject.value = true;
    void nextTick(() =>
      document.getElementById('new-project-name')?.focus({ preventScroll: true }),
    );
    return;
  }
  const destination = select.value;
  select.value = projectId.value;
  confirmBugLeave(() => {
    if (casePanel.value?.canChangeProject() === false) return;
    newProject.value = false;
    saveView();
    const remembered = readView(destination);
    void run(async () => {
      const targetTab = tab.value === 'cases' || tab.value === 'reports' ? tab.value : undefined;
      await openProject(destination, remembered, targetTab);
      await nextTick();
      if (remembered && remembered.tab === tab.value) restoreScroll(remembered);
    });
  });
}

function createProject() {
  confirmBugLeave(() => {
    if (casePanel.value?.canChangeProject() === false) return;
    void run(async () => {
      const result = await api<Project>('/api/projects', 'POST', {
        name: name.value,
        product: product.value,
        environment: environment.value,
      });
      projects.value = [...projects.value, result];
      newProject.value = false;
      name.value = '';
      product.value = '';
      environment.value = '';
      await openProject(result.id);
      createdProject.value = result.id;
    });
  });
}

function loadSettings() {
  if (!project.value) return;
  projectName.value = project.value.name;
  template.value = project.value.template;
  templateVersion.value = project.value.template_version;
  config.value = { ...project.value.config };
  if (project.value.pending_parent_url) {
    config.value.parentUrl = project.value.pending_parent_url;
    config.value.programId = undefined;
    config.value.issueTypeId = undefined;
  }
  connectionUser.value = project.value.config.credential?.env ?? '';
  giteeTypes.value = [];
  giteeParent.value = '';
  queueToLink.value = '';
  queuePath.value = '';
  availableQueues.value = [];
  queueLoad.value = 'loading';
  queueExpanded.value = false;
  bindingAdvanced.value = false;
  templatePreview.value = false;
  linkedQueueNotice.value = '';
  bindingNotice.value = '';
  templateNotice.value = '';
  const current = path.value;
  void api<Pick<Queue, 'id' | 'name'>[]>(current + '/available-queues')
    .then((entries) => {
      if (current !== path.value) return;
      availableQueues.value = entries;
      queueLoad.value = 'ready';
    })
    .catch(() => {
      if (current === path.value) queueLoad.value = 'error';
    });
}

function renameProject() {
  const selected = project.value;
  const nextName = projectName.value.trim();
  if (!selected || busy.value || !nextName || nextName === selected.name) return;
  void run(async () => {
    const renamed = await api<Project>(path.value + '/name', 'PUT', { name: nextName });
    projects.value = projects.value.map((item) =>
      item.id === renamed.id ? { ...item, name: renamed.name } : item,
    );
    if (project.value?.id === renamed.id) {
      project.value.name = renamed.name;
      projectName.value = renamed.name;
      notice.value = '项目名称已保存';
    }
  });
}

function go(next: Tab) {
  if (next === tab.value) return;
  confirmBugLeave(() => {
    error.value = '';
    notice.value = '';
    if (next === 'settings') loadSettings();
    applyTab(next);
    if (next === 'bugs') void run(refresh);
  });
}

function linkQueue() {
  void run(async () => {
    await api(path.value + '/queues', 'POST', {
      path: queuePath.value.trim(),
      queue: queueToLink.value,
      source: queueSource.value,
    });
    availableQueues.value = availableQueues.value.filter((item) => item.id !== queueToLink.value);
    queuePath.value = '';
    queueToLink.value = '';
    queueExpanded.value = false;
    await getQueues();
    linkedQueueNotice.value = '已关联当前项目';
  });
}

function saveTemplate() {
  void run(async () => {
    const result = await api<Project>(path.value + '/template', 'PUT', {
      version: templateVersion.value,
      template: template.value,
    });
    templateVersion.value = result.template_version;
    templateNotice.value = `已保存草稿规范第 ${result.template_version} 版`;
    await refresh();
  });
}

// 链接的企业路径决定可复用的企业 ID；凭据来源也必须唯一才自动复用。
const enterpriseProfiles = computed(() => {
  const scope = (url?: string) =>
    url?.trim().match(/^https:\/\/e\.gitee\.com\/([\w-]+)\/issues\/table\/?\?/)?.[1];
  const enterprise = scope(config.value.parentUrl);
  return enterprise
    ? projects.value
        .map((item) => item.config)
        .filter((profile) => profile.enterpriseId && scope(profile.parentUrl) === enterprise)
    : [];
});
const inferredEnterprise = computed(() => {
  const ids = new Set(enterpriseProfiles.value.map((profile) => profile.enterpriseId));
  return ids.size === 1 ? enterpriseProfiles.value[0]?.enterpriseId : undefined;
});
const matchingCredential = computed(() => {
  const profiles = enterpriseProfiles.value.filter(
    (profile) => profile.enterpriseId === (config.value.enterpriseId || inferredEnterprise.value),
  );
  const first = profiles[0]?.credential;
  if (
    first &&
    profiles.every(
      (profile) =>
        profile.credential?.env === first.env &&
        profile.credential?.keychainService === first.keychainService &&
        profile.credential?.keychainAccount === first.keychainAccount,
    )
  )
    return first;
});

function saveParentLink() {
  const current = project.value;
  if (!current) return;
  const url = config.value.parentUrl?.trim();
  void run(async () => {
    const result = await api<{ pending_parent_url: string | null }>(
      path.value + '/gitee/parent-link',
      'PUT',
      { parentUrl: url },
    );
    if (project.value?.id !== current.id) return;
    project.value.pending_parent_url = result.pending_parent_url;
    bindingNotice.value = result.pending_parent_url
      ? '链接已保存到本项目，待核对绑定。'
      : '该链接已绑定。';
  });
}

function giteeConnection() {
  return {
    schemaVersion: 1,
    parentUrl: config.value.parentUrl?.trim(),
    enterpriseId: config.value.enterpriseId || inferredEnterprise.value,
    credential: connectionUser.value.trim()
      ? { env: connectionUser.value.trim() }
      : (config.value.credential ?? matchingCredential.value),
  };
}

function resolveGitee() {
  void run(async () => {
    const result = await api<{
      programId: number;
      parentTitle: string;
      types: { id: number; name: string }[];
    }>(path.value + '/gitee/resolve', 'POST', giteeConnection());
    config.value.programId = result.programId;
    const existing = config.value.issueTypeId;
    config.value.issueTypeId =
      result.types.length === 1
        ? result.types[0]?.id
        : result.types.some((item) => item.id === existing)
          ? existing
          : undefined;
    giteeParent.value = result.parentTitle;
    giteeTypes.value = result.types;
    bindingNotice.value = '已识别父项和项目。选择 Bug 类型后保存绑定。';
  });
}

function bindGitee() {
  void run(async () => {
    await api(path.value + '/gitee', 'PUT', {
      ...giteeConnection(),
      programId: config.value.programId,
      issueTypeId: config.value.issueTypeId,
    });
    await refresh();
    if (project.value) {
      const updated = project.value;
      projects.value = projects.value.map((p) => (p.id === updated.id ? updated : p));
    }
    bindingNotice.value = 'Gitee 绑定已保存';
  });
}

async function goToLinkedBug(id: string) {
  issueFilter.value = '';
  selectedBugStates.value = null;
  applyTab('bugs');
  const current = await refresh();
  if (!current || tab.value !== 'bugs') return;
  const draft = current.bugs?.find((item) => item.id === id);
  const issue = current.issues?.find((item) => item.id === draft?.issue_id || item.number === id);
  const linkedDraft = issue && current.bugs?.find((item) => item.issue_id === issue.id);
  const number = issue ? (linkedDraft?.number ?? issue.list_number) : draft?.number;
  if (number && current.bug_recycle?.[number]) openBugRecycle();
  else if (issue || draft?.draft.title.trim()) jump(issue?.number ?? id);
  else error.value = '当前项目中找不到链接指向的 Bug';
}

function openRelatedBug(event: Event) {
  const id = (event as CustomEvent<string>).detail;
  confirmBugLeave(() => {
    void run(() => goToLinkedBug(id));
  });
}

function openSource(source?: Partial<TaskRef>) {
  if (!source?.queue || !source.task) return;
  confirmBugLeave(() => {
    applyTab('tests');
    void nextTick().then(() => {
      window.dispatchEvent(new CustomEvent('runner-workspace-open-task', { detail: source }));
    });
  });
}

function syncVisibleBatch(event: Event) {
  const detail = (event as CustomEvent<{ project: string; queue: string }>).detail;
  if (detail.project === projectId.value) {
    selectedQueue.value = detail.queue;
  }
}

function refreshQueues() {
  void getQueues().catch((problem: Error) => {
    error.value = problem.message;
  });
}

function openQueuedBatch(queue: string) {
  window.dispatchEvent(
    new CustomEvent('runner-workspace-select-batch', {
      detail: { project: projectId.value, queue },
    }),
  );
  refreshQueues();
}

function resumeVisible() {
  if (document.hidden || !feed) return;
  refreshQueues();
  if (projectId.value && tab.value === 'bugs') void refresh().catch(() => {});
}

function receivedDraft(item: Bug, justSubmitted = false) {
  const current = project.value;
  if (!current || item.project !== current.id || tab.value !== 'bugs') return;
  const selected = activeBugKey.value === item.id;
  const previousSelection = selection.value;
  current.bugs = current.bugs.map((existing) => (existing.id === item.id ? item : existing));
  if (!item.phase) return;
  void run(async () => {
    await refresh();
    if (projectId.value !== item.project || tab.value !== 'bugs') return;
    const linked = project.value?.issues.find((issue) => issue.id === item.issue_id);
    if (item.phase === 'verified') notice.value = '已提交，Gitee 回查通过';
    if (selected && linked && previousSelection === selection.value) {
      selection.value = linked.number;
      if (!justSubmitted || item.phase !== 'verified') return;
      await nextTick();
      if (
        activeBugKey.value !== linked.number ||
        matchMedia('(prefers-reduced-motion: reduce)').matches
      )
        return;
      const link = bugDetail.value?.querySelector<HTMLAnchorElement>('.submitted-issue-link');
      if (link?.getAttribute('href') === linked.url) {
        link.animate([{ clipPath: 'inset(0 100% 0 0)' }, { clipPath: 'inset(0)' }], {
          duration: 650,
          easing: `steps(${Math.min(80, linked.url.length)}, end)`,
        });
      }
    }
  });
}

function updateBugNote(key: string, number: number, note: string) {
  const current = project.value;
  if (!current || current.id !== key) return;
  if (note) current.bug_notes[number] = note;
  else delete current.bug_notes[number];
}

async function syncGitee() {
  if (busy.value || checkingDetails.value === projectId.value) return;
  syncingGitee.value = true;
  try {
    await run(async () => {
      const result = await api<{
        count: number;
        new_comments: number;
        comment_failures: number[];
        skipped: number[];
      }>(path.value + '/gitee/sync', 'POST');
      await refresh();
      const issue = activeIssues.value[0];
      if (activeWorkflow.value && issue) void prepareIssueStates(issue, true);
      const message = `已同步 ${result.count} 个 Bug 的状态，拉取 ${result.new_comments} 条新评论`;
      const remaining = [
        result.comment_failures.length
          ? `${result.comment_failures.length} 个 Bug 的评论读取失败`
          : '',
        result.skipped.length ? `${result.skipped.length} 个 Bug 在同步期间已有更新` : '',
      ].filter(Boolean);
      if (remaining.length) error.value = `${message}。${remaining.join('，')}，可再次同步。`;
      else notice.value = message;
    });
  } finally {
    syncingGitee.value = false;
  }
}

function updateCachedIssue(result: Issue) {
  const current = project.value;
  if (!current) return;
  current.issues = current.issues.map((issue) =>
    issue.id === result.id ? { ...issue, ...result } : issue,
  );
  issueReadAt.value = { ...issueReadAt.value, [result.id]: new Date().toISOString() };
}

function updateIssueAfterPush(result: Issue, previousSelection: string, viewedBug: string) {
  updateCachedIssue(result);
  if (
    tab.value === 'bugs' &&
    selection.value === previousSelection &&
    viewedBug === result.number &&
    !matchingIssues.value.some((issue) => issue.id === result.id)
  ) {
    selection.value = result.number;
    retainedIssueKey.value = result.number;
  }
}

async function checkGiteeDetails() {
  const key = projectId.value;
  if (busy.value || checkingDetails.value) return;
  checkingDetails.value = key;
  error.value = '';
  notice.value = '';
  try {
    const result = await api<{ checked: number[]; failed: number[]; new_comments: number }>(
      path.value + '/gitee/details',
      'POST',
    );
    if (key !== projectId.value) return;
    await refresh();
    if (key !== projectId.value) return;
    const checkedAt = new Date().toISOString();
    issueReadAt.value = {
      ...issueReadAt.value,
      ...Object.fromEntries(result.checked.map((id) => [id, checkedAt])),
    };
    if (result.failed.length) {
      error.value = `已回查 ${result.checked.length} 个 Bug，拉取 ${result.new_comments} 条新评论。另有 ${result.failed.length} 个 Bug 回查失败，请重试。`;
    } else {
      notice.value = `已回查 ${result.checked.length} 个 Bug，新增评论 ${result.new_comments} 条`;
    }
  } catch (problem) {
    if (key === projectId.value) {
      error.value = problem instanceof Error ? problem.message : '回查失败';
    }
  } finally {
    checkingDetails.value = '';
  }
}

function setIssueDescription(issue: Issue, body: string, base?: string) {
  if (issueEdit.value?.id === issue.id) {
    issueEdit.value.body = body;
    if (base !== undefined) issueEdit.value.base = base;
    if (!issueEditDirty.value) issueEdit.value = undefined;
    return;
  }
  const draft = issue.description_draft;
  const savedBody = draft?.body ?? issue.body;
  const savedBase = draft?.base_body ?? issue.body;
  if (bodyKey(body) === bodyKey(savedBody) && bodyKey(base ?? savedBase) === bodyKey(savedBase)) {
    return;
  }
  issueEdit.value = {
    id: issue.id,
    base: base ?? savedBase,
    body,
    savedBody,
    savedBase,
    revision: draft?.revision ?? null,
  };
}

function pendingIssueState(issue: Issue) {
  return issue.state_draft;
}

function hasUnpushedIssue(issue: Issue) {
  return Boolean(pendingIssueState(issue) || issue.description_draft);
}

function workflowKey(issue: Issue) {
  const config = project.value?.config;
  if (!config?.parentUrl) return '';
  return JSON.stringify([
    projectId.value,
    config.enterpriseId,
    config.programId,
    issue.issue_type_id ?? config.issueTypeId,
  ]);
}

function currentIssueStateId(issue: Issue) {
  if (issue.state_id) return issue.state_id;
  const options = workflowStates.value.get(workflowKey(issue));
  const matches = options?.filter((state) => state.label === issue.state);
  return matches?.length === 1 ? matches[0]?.id : undefined;
}

function issueStateOptions(issue: Issue) {
  const options = workflowStates.value.get(workflowKey(issue));
  if (!options) return undefined;
  if (issue.state_id && !options.some((state) => state.id === issue.state_id)) {
    return [{ id: issue.state_id, label: issue.state }, ...options];
  }
  return options;
}

async function prepareIssueStates(issue: Issue, refreshOptions = false) {
  const workflow = workflowKey(issue);
  if (!workflow || workflowLoading.has(workflow)) return;
  const cacheKey = 'runner-gitee-states:' + workflow;
  if (!refreshOptions) {
    if (workflowStates.value.has(workflow)) return;
    try {
      const cached = JSON.parse(sessionStorage.getItem(cacheKey) || 'null');
      if (Array.isArray(cached)) {
        workflowStates.value.set(workflow, cached);
        return;
      }
    } catch {
      // 浏览器缓存不可用时仍可从工作台读取状态。
    }
  }

  workflowLoading.add(workflow);
  workflowErrors.value.delete(workflow);
  try {
    const result = await api<{ states: IssueState[] }>(
      path.value + `/gitee/issues/${issue.id}/states`,
    );
    workflowStates.value.set(workflow, result.states);
    try {
      sessionStorage.setItem(cacheKey, JSON.stringify(result.states));
    } catch {
      // 当前页面仍可使用已读到的状态。
    }
  } catch {
    workflowErrors.value.add(workflow);
  } finally {
    workflowLoading.delete(workflow);
  }
}

function isSavingIssueState(issue: Issue) {
  return savingIssueStates.value.has(`${projectId.value}/${issue.id}`);
}

async function selectIssueState(issue: Issue, state: IssueState, event: Event) {
  const currentId = currentIssueStateId(issue);
  if (busy.value || isSavingIssueState(issue) || !currentId) return;
  const details = (event.currentTarget as HTMLElement).closest('details');
  if (details) {
    details.open = false;
    details.querySelector('summary')?.focus({ preventScroll: true });
  }
  const draft = pendingIssueState(issue);
  if ((draft?.state.id ?? currentId) === state.id && (!draft || draft.base === currentId)) return;
  const projectAtSave = projectId.value;
  const savingKey = `${projectAtSave}/${issue.id}`;
  savingIssueStates.value.add(savingKey);
  try {
    const result = await api<Issue>(path.value + `/gitee/issues/${issue.id}/state-draft`, 'PUT', {
      base_state_id: currentId,
      state_id: state.id,
      label: state.label,
      revision: draft?.revision ?? null,
    });
    if (projectAtSave === projectId.value && project.value) {
      project.value.issues = project.value.issues.map((item) =>
        item.id === result.id ? { ...item, state_draft: result.state_draft } : item,
      );
    }
  } catch (problem) {
    if (projectAtSave === projectId.value) {
      error.value = problem instanceof Error ? problem.message : '保存 Bug 状态失败';
      await refresh().catch(() => {});
    }
  } finally {
    savingIssueStates.value.delete(savingKey);
  }
}

function closeIssueMenuOutside(event: PointerEvent) {
  const menu = document.querySelector<HTMLDetailsElement>('.issue-state-picker[open]');
  if (menu && event.target instanceof Node && !menu.contains(event.target)) menu.open = false;
}

function closeIssueMenu(event: KeyboardEvent) {
  const menu = event.currentTarget as HTMLDetailsElement;
  if (!menu.open) return;
  event.preventDefault();
  event.stopPropagation();
  menu.open = false;
  menu.querySelector('summary')?.focus({ preventScroll: true });
}

function saveIssueDraft(issue: Issue) {
  const edited = issueEdit.value;
  if (busy.value || edited?.id !== issue.id || !edited.body.trim() || !issueEditDirty.value) return;
  void run(async () => {
    const result = await api<Issue>(
      path.value + `/gitee/issues/${issue.id}/description-draft`,
      'PUT',
      {
        base_body: edited.base,
        body: edited.body,
        revision: edited.revision,
      },
    );
    if (project.value) {
      project.value.issues = project.value.issues.map((item) =>
        item.id === result.id ? { ...item, description_draft: result.description_draft } : item,
      );
    }
    if (issueEdit.value === edited) issueEdit.value = undefined;
  });
}

function pushIssue(issue: Issue) {
  if (busy.value || !hasUnpushedIssue(issue) || issueEditDirty.value || isSavingIssueState(issue))
    return;
  const key = projectId.value;
  const previousSelection = selection.value;
  const viewedBug = activeBugKey.value;
  void run(async () => {
    let result: Issue;
    try {
      result = await api<Issue>(path.value + `/gitee/issues/${issue.id}/push`, 'POST', {
        ...pushEntry(issue),
        confirmed: true,
      });
    } catch (problem) {
      if (projectId.value === key) await refresh().catch(() => {});
      throw problem;
    }
    if (projectId.value !== key) return;
    updateIssueAfterPush(result, previousSelection, viewedBug);
    if (issueEdit.value?.id === issue.id) issueEdit.value = undefined;
    notice.value = `${issue.number} · 已推送并回读`;
  });
}

function pushEntry(issue: Issue) {
  return {
    id: issue.id,
    revision: issue.description_draft?.revision ?? null,
    state_revision: pendingIssueState(issue)?.revision ?? null,
  };
}

function endBugSelection() {
  bugSelectionMode.value = false;
  selectedBugKeys.value.clear();
}

function setBugSelection(key: string, checked: boolean) {
  if (checked) selectedBugKeys.value.add(key);
  else selectedBugKeys.value.delete(key);
}

function activateBugCard(key: string) {
  if (!bugSelectionMode.value) {
    jump(key);
  } else {
    setBugSelection(key, !selectedBugKeys.value.has(key));
  }
}

function openBugRecycle() {
  error.value = '';
  recycleDialog.value?.showModal();
}

function moveSelectedToRecycle() {
  if (!canMoveToRecycle.value) return;
  if (bugSelectionMode.value) {
    setBugRecycled(
      [...selectedLocalBugs.value.map((bug) => bug.number), ...selectedIssues.value.map(issueNumber)],
      true,
    );
  } else if (activeBugNumber.value) {
    setBugRecycled([activeBugNumber.value], true);
  }
}

function setBugRecycled(numbers: number[], recycled: boolean) {
  if (busy.value || !numbers.length) return;
  const key = projectId.value;
  void run(async () => {
    const result = await api<Pick<ProjectDetail, 'bug_recycle'>>(path.value + '/bug-recycle', 'PUT', {
      numbers,
      recycled,
    });
    if (project.value?.id !== key) return;
    if (!recycled && activeBugKey.value) selection.value = activeBugKey.value;
    project.value.bug_recycle = result.bug_recycle;
    if (recycled) {
      endBugSelection();
      mobileDetail.value = false;
      cancellation.value = undefined;
    }
    notice.value = recycled ? `已将 ${numbers.length} 条 Bug 移入回收站` : '已恢复到 Bug 清单';
  });
}

function exportSelectedBugs() {
  const current = project.value;
  if (!current || !selectedBugCount.value) return;
  const entries = [
    ...selectedLocalBugs.value.map(({ number, draft }) => ({
      number,
      title: draft.title,
      body: draft.body,
      url: '',
    })),
    ...selectedIssues.value.map((issue) => ({
      number: issueNumber(issue),
      title: issue.title,
      body: issue.description_draft?.body ?? issue.body,
      url: issue.url,
    })),
  ]
    .sort((first, second) => first.number - second.number)
    .map((entry) => {
      const title = entry.title.replace(/\s*[\r\n]+\s*/g, ' ').trim() || '未命名 Bug';
      const body = entry.body
        .trimEnd()
        .replace(
          /(\]\(\s*<?)(runner-asset:[a-f0-9]{64})(?=[>\s)])/g,
          (_match, prefix: string, asset: string) =>
            prefix + new URL(readableImage(asset, current.id), location.origin).href,
        );
      return [`## ${displayNumber(entry.number)} ${title}`, entry.url, body]
        .filter(Boolean)
        .join('\n\n');
    });
  const file = new Blob([entries.join('\n\n\n\n---\n\n\n\n') + '\n'], {
    type: 'text/markdown;charset=utf-8',
  });
  const link = document.createElement('a');
  const objectUrl = URL.createObjectURL(file);
  link.href = objectUrl;
  link.download = `${current.name.replace(/[\\/:*?"<>|\r\n]/g, '_').slice(0, 100)}-Bug清单.md`;
  document.body.append(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
}

function openBatchPush() {
  if (busy.value || !batchPushCount.value) return;
  batchSnapshot.value = {
    project: projectId.value,
    entries: batchPushEntries.value.map(pushEntry),
    drafts: batchDrafts.value,
  };
  batchAssignee.value = '';
  batchPriority.value = null;
  batchSubmissionState.value = 'todo';
  batchDialog.value?.showModal();
  void nextTick(loadMembers);
}

watch(projectId, () => {
  batchDialog.value?.close();
  recycleDialog.value?.close();
});

function pushSelectedIssues() {
  const entries = batchPushEntries.value;
  const snapshot = batchSnapshot.value;
  if (busy.value || !snapshot || !batchAssignee.value || batchPriority.value === null) return;
  if (
    snapshot.project !== projectId.value ||
    JSON.stringify(snapshot.drafts) !== JSON.stringify(batchDrafts.value) ||
    JSON.stringify(snapshot.entries) !== JSON.stringify(entries.map(pushEntry))
  ) {
    batchDialog.value?.close();
    error.value = '所选 Bug 或待推送版本已变化，请重新核对后推送。';
    return;
  }
  const assignment = { assignee: batchAssignee.value, priority: batchPriority.value };
  const submissionState = batchSubmissionState.value;
  batchDialog.value?.close();
  const key = projectId.value;
  const previousSelection = selection.value;
  const viewedBug = activeBugKey.value;
  const base = path.value;
  void run(async () => {
    let verified = 0;
    const failures: string[] = [];
    for (const draft of snapshot.drafts) {
      try {
        const bug = await submitSavedBug(
          base + '/bugs/' + draft.id,
          draft.revision,
          draft.reference,
          assignment,
          submissionState,
        );
        if (project.value?.id === key) {
          project.value.bugs = project.value.bugs.map((item) => (item.id === bug.id ? bug : item));
          if (bug.phase === 'verified') selectedBugKeys.value.delete(bug.id);
        }
        if (bug.phase === 'verified') verified++;
        else failures.push(`Bug ${displayNumber(draft.number)}：提交结果待回查`);
      } catch (e) {
        failures.push(
          `Bug ${displayNumber(draft.number)}：${e instanceof Error ? e.message : '提交失败'}`,
        );
      }
    }
    if (snapshot.entries.length) {
      try {
        const result = await api<{ updated: Issue[]; failed: { id: number; error: string }[] }>(
          base + '/gitee/push-selected',
          'POST',
          { issues: snapshot.entries, assignment, confirmed: true },
        );
        verified += result.updated.length;
        if (projectId.value === key)
          for (const issue of result.updated) {
            updateIssueAfterPush(issue, previousSelection, viewedBug);
            if (!hasUnpushedIssue(issue)) selectedBugKeys.value.delete(issue.number);
          }
        for (const item of result.failed)
          failures.push(`${entries.find((issue) => issue.id === item.id)?.number}：${item.error}`);
      } catch (e) {
        failures.push(`更新已有 Bug：${e instanceof Error ? e.message : '推送失败'}`);
      }
    }
    if (projectId.value !== key) return;
    if (snapshot.drafts.length || failures.length) await refresh();
    if (projectId.value !== key) return;
    if (!selectedBugCount.value) endBugSelection();
    if (failures.length)
      error.value = `已推送并回读 ${verified} 条。其余结果：${failures.join('；')}`;
    else notice.value = `已推送并回读 ${verified} 条 Bug`;
  });
}

function cancelIssue(issue: Issue) {
  const armed = cancellation.value;
  if (busy.value || armed?.project !== projectId.value || armed.issue !== issue.id) return;
  const key = projectId.value;
  const previousSelection = selection.value;
  const viewedBug = activeBugKey.value;
  cancellation.value = undefined;
  void run(async () => {
    const result = await api<Issue>(path.value + `/gitee/issues/${issue.id}/cancel`, 'POST', {
      confirmed: true,
    });
    if (projectId.value !== key) return;
    updateIssueAfterPush(result, previousSelection, viewedBug);
    notice.value = `${issue.number} · 已取消，Gitee 回查通过`;
  });
}

function jump(id: string) {
  if (id !== activeBugKey.value) confirmBugLeave(() => openBug(id));
  else openBug(id);
}

function openBug(id: string) {
  const changed = id !== activeBugKey.value;
  if (!changed && mobileDetail.value) return;
  if (changed) {
    retainedIssueKey.value = '';
    stopScrollRestore?.();
    cancellation.value = undefined;
    issueEdit.value = undefined;
    editorDirty.value = false;
  }
  selection.value = id;
  mobileDetail.value = true;
  if (matchMedia('(min-width: 741px)').matches) {
    if (changed) bugDetail.value?.scrollTo(0, 0);
  } else {
    void nextTick(() => {
      bugBackButton.value?.focus({ preventScroll: true });
      bugBackButton.value?.scrollIntoView({ block: 'start' });
    });
  }
}

async function copyBugLink() {
  if (!projectId.value || !activeBugKey.value) return;
  const link = new URL(location.pathname, location.origin);
  link.search = new URLSearchParams({
    project: projectId.value,
    bug: activeBugKey.value,
  }).toString();
  await run(async () => {
    await navigator.clipboard.writeText(link.href);
    notice.value = '已复制本机 Bug 链接';
  });
}

function backToDirectory() {
  confirmBugLeave(() => {
    if (retainedIssue.value) {
      retainedIssueKey.value = '';
      bugDetail.value?.scrollTo(0, 0);
    }
    mobileDetail.value = false;
    void nextTick(() => {
      const selected = bugDirectory.value?.querySelector<HTMLElement>('[aria-current="true"]');
      selected?.focus();
      selected?.scrollIntoView({ block: 'nearest' });
    });
  });
}

function warnOnClose(event: BeforeUnloadEvent) {
  if (hasUnsavedChanges.value) event.preventDefault();
}

function readView(project?: string): WorkspaceView | undefined {
  try {
    const view = JSON.parse(
      sessionStorage.getItem(project === undefined ? viewKey : `${viewKey}:${project}`) ?? 'null',
    ) as WorkspaceView | null;
    if (view && tabs.some((item) => item.key === view.tab)) return view;
  } catch {
    // 浏览器关闭存储或记录失效时，按默认页面打开。
  }
}

function saveView() {
  if (!canSaveView) return;
  const view: WorkspaceView = {
    project: projectId.value,
    tab: tab.value,
    queue: selectedQueue.value,
    bug: activeBugKey.value || selection.value,
    query: issueFilter.value,
    bugStates: selectedBugStates.value ? [...selectedBugStates.value] : undefined,
    retainedIssue: retainedIssue.value?.number,
    pageTop: window.scrollY,
    directoryTop: bugDirectory.value?.scrollTop ?? 0,
    mobileDetail: mobileDetail.value,
  };
  const encoded = JSON.stringify(view);
  sessionStorage.setItem(viewKey, encoded);
  sessionStorage.setItem(`${viewKey}:${view.project}`, encoded);
}

function restoreScroll(view: WorkspaceView) {
  if (bugDirectory.value) bugDirectory.value.scrollTop = view.directoryTop;
  if (!view.pageTop) return;
  // 正文、图片和展开的步骤会在列表出现后补齐页面高度。
  const input = new AbortController();
  const observer = new ResizeObserver(restore);
  const timer = window.setTimeout(stop, 4000);
  function stop() {
    observer.disconnect();
    input.abort();
    window.clearTimeout(timer);
    stopScrollRestore = undefined;
  }
  function restore() {
    window.scrollTo(0, view.pageTop);
    if (Math.abs(window.scrollY - view.pageTop) <= 1) stop();
  }
  stopScrollRestore = stop;
  for (const event of ['pointerdown', 'keydown', 'wheel', 'touchstart'])
    window.addEventListener(event, stop, { signal: input.signal, passive: true });
  observer.observe(document.body);
  restore();
}

onMounted(() => {
  window.addEventListener('runner-workspace-open-bug', openRelatedBug);
  window.addEventListener('runner-visible-batch', syncVisibleBatch);
  window.addEventListener('runner-workspace-request', refreshQueues);
  window.addEventListener('beforeunload', warnOnClose);
  window.addEventListener('pagehide', saveView);
  document.addEventListener('visibilitychange', resumeVisible);
  document.addEventListener('pointerdown', closeIssueMenuOutside);
  history.scrollRestoration = 'manual';
  const view = readView();
  void run(async () => {
    [projects.value, productChoices.value] = await Promise.all([
      api<Project[]>('/api/projects'),
      api<ProductChoice[]>('/api/products'),
    ]);
    const validProject = (key: string | null | undefined): key is string =>
      key === '' || projects.value.some((item) => item.id === key);
    const last = localStorage.getItem('runner-workspace');
    const link = new URLSearchParams(location.search);
    const linkedProject = link.get('project');
    const linkedBug = link.get('bug');
    const linkedTab = link.get('tab');
    if (linkedProject && validProject(linkedProject) && linkedBug) {
      await openProject(linkedProject);
      await goToLinkedBug(linkedBug);
    } else if (link.has('batch') && link.has('task') && validProject(linkedProject ?? '')) {
      await openProject(linkedProject ?? '');
    } else if (
      validProject(linkedProject) &&
      (linkedTab === 'cases' || linkedTab === 'reports' || linkedTab === 'tests')
    ) {
      await openProject(linkedProject, undefined, linkedTab);
      if (linkedTab === 'cases') linkedCases.value = link.getAll('case');
    } else if (view && validProject(view.project)) {
      await openProject(view.project, view);
      await nextTick();
      if (view.project === projectId.value && view.tab === tab.value) restoreScroll(view);
    } else {
      await openProject(validProject(last) ? last : (projects.value[0]?.id ?? ''));
    }
  });
  refreshTimer = window.setInterval(() => {
    if (document.hidden) return;
    if (tab.value === 'tests') void getQueues(true).catch(() => {});
    else if (!busy.value && feed?.readyState !== EventSource.OPEN) resumeVisible();
  }, 2500);
});

onUnmounted(() => {
  feed?.close();
  stopScrollRestore?.();
  window.clearInterval(refreshTimer);
  window.removeEventListener('runner-workspace-open-bug', openRelatedBug);
  window.removeEventListener('runner-visible-batch', syncVisibleBatch);
  window.removeEventListener('runner-workspace-request', refreshQueues);
  window.removeEventListener('beforeunload', warnOnClose);
  window.removeEventListener('pagehide', saveView);
  document.removeEventListener('visibilitychange', resumeVisible);
  document.removeEventListener('pointerdown', closeIssueMenuOutside);
});
</script>

<template>
  <div class="shell bench" :data-page="tab">
    <dialog
      ref="batchDialog"
      class="report-dialog bug-leave-dialog"
      aria-labelledby="batch-push-title"
      @close="batchSnapshot = undefined"
    >
      <form class="batch-push-form" @submit.prevent="pushSelectedIssues">
        <h2 id="batch-push-title">
          推送所选 Bug（{{
            batchSnapshot ? batchSnapshot.entries.length + batchSnapshot.drafts.length : 0
          }}
          条）
        </h2>
        <p>
          本次将新建 {{ batchSnapshot?.drafts.length }} 条、更新
          {{ batchSnapshot?.entries.length }} 条 Gitee Bug，统一使用以下负责人和优先级。
        </p>
        <label class="field"
          >负责人
          <select aria-label="批量推送负责人" v-model="batchAssignee" required>
            <option disabled value="">请选择负责人</option>
            <option value="none">无负责人</option>
            <option v-for="member in members" :key="member.id" :value="member.id">
              {{ member.name }}
            </option>
          </select>
        </label>
        <p v-if="memberStatus === 'loading'" role="status">正在读取项目成员…</p>
        <p v-if="memberStatus === 'error'" role="alert">
          暂时无法读取项目成员。<button class="bare" type="button" @click="loadMembers">
            重试
          </button>
        </p>
        <label class="field"
          >优先级
          <select aria-label="批量推送优先级" v-model="batchPriority" required>
            <option :value="null" disabled>请选择优先级</option>
            <option v-for="(name, value) in priorities" :key="name" :value="value">
              {{ name }}
            </option>
          </select>
        </label>
        <label v-if="batchSnapshot?.drafts.length" class="field"
          >新建 Bug 的提交状态
          <select v-model="batchSubmissionState" aria-label="新建 Bug 的提交状态">
            <option v-for="state in submissionStates" :key="state.value" :value="state.value">
              {{ state.label }}
            </option>
          </select>
        </label>
        <div class="section-actions">
          <button type="button" class="button" @click="batchDialog?.close()">取消</button>
          <button
            type="submit"
            class="button primary"
            :disabled="busy || !batchAssignee || batchPriority === null"
          >
            确认推送
          </button>
        </div>
      </form>
    </dialog>
    <dialog
      ref="recycleDialog"
      class="report-dialog bug-recycle-dialog"
      aria-labelledby="recycle-title"
    >
      <header class="bug-recycle-header">
        <h2 id="recycle-title">Bug 回收站</h2>
        <button type="button" class="button" autofocus @click="recycleDialog?.close()">关闭</button>
      </header>
      <p class="quiet">移入和恢复只影响本机 Bug 清单。</p>
      <p v-if="error" class="bench-error" role="alert">{{ error }}</p>
      <p v-if="!recycledBugs.length" class="empty">回收站为空。</p>
      <ul v-else class="bug-recycle-list">
        <li v-for="item in recycledBugs" :key="item.number">
          <div>
            <span class="quiet">原记录号 {{ formatBugNumber(item.number) }} · {{ item.state }}</span>
            <strong>{{ item.title }}</strong>
            <time class="quiet" :datetime="item.movedAt">{{ time(item.movedAt) }}</time>
          </div>
          <button
            type="button"
            class="button"
            :aria-label="`恢复 Bug ${formatBugNumber(item.number)} ${item.title}`"
            :disabled="busy"
            @click="setBugRecycled([item.number], false)"
          >
            恢复
          </button>
        </li>
      </ul>
    </dialog>
    <dialog
      ref="bugLeaveDialog"
      class="report-dialog bug-leave-dialog"
      aria-labelledby="bug-leave-title"
      aria-describedby="bug-leave-message"
      @cancel.prevent="finishBugLeave()"
    >
      <h2 id="bug-leave-title">这条 Bug 还有未保存的正文</h2>
      <p id="bug-leave-message">切换后会放弃这次未保存的正文修改。</p>
      <div class="section-actions">
        <button type="button" class="button primary" autofocus @click="finishBugLeave()">
          继续编辑
        </button>
        <button type="button" class="button" @click="finishBugLeave(true)">放弃并切换</button>
      </div>
    </dialog>
    <Teleport to="#workspace-navbar">
      <nav
        v-if="projectId"
        class="bench-tabs"
        aria-label="项目页面"
        :style="{
          '--tab-index': tabs.findIndex((item) => item.key === tab),
          '--tab-count': tabs.length,
        }"
      >
        <button
          v-for="item in tabs"
          :key="item.key"
          type="button"
          :aria-current="tab === item.key ? 'page' : undefined"
          @click="go(item.key)"
        >
          <span><WorkbenchIcon :name="item.key" />{{ item.label }}</span>
        </button>
      </nav>
    </Teleport>
    <Teleport to="#workspace-project-picker">
      <div class="project-pick masthead-controls">
        <label for="workspace-project">测试项目</label>
        <select id="workspace-project" :value="projectId" :disabled="busy" @change="changeProject">
          <option value="">所有测试记录</option>
          <option v-for="item in projects" :key="item.id" :value="item.id">
            {{ item.name }}
          </option>
          <option value="__new-project__">＋ 新建项目</option>
        </select>
      </div>
    </Teleport>

    <aside
      v-if="createdProject && project?.id === createdProject"
      class="bench-sheet compact created-project"
    >
      <span>项目已创建</span>
      <button
        type="button"
        class="button"
        @click="
          createdProject = '';
          go('settings');
        "
      >
        关联测试批次
      </button>
      <button
        type="button"
        class="button"
        @click="
          createdProject = '';
          go('bugs');
        "
      >
        查看 Bug 清单
      </button>
    </aside>
    <form
      v-if="newProject"
      class="bench-sheet compact project-form"
      @submit.prevent="createProject"
    >
      <label class="field"
        >项目名称 <input id="new-project-name" v-model="name" required placeholder="例如 本地示例"
      /></label>
      <div class="field">
        <label for="new-project-product">所属产品</label>
        <select id="new-project-product" v-model="product" required>
          <option value="">选择产品</option>
          <option v-for="item in productChoices" :key="item.id" :value="item.id">
            {{ item.name }}
          </option>
          <option value="manual">手工测试</option>
        </select>
      </div>
      <label class="field">环境 <input v-model="environment" placeholder="例如 测试环境" /></label>
      <div class="section-actions align-end">
        <button type="button" class="button" :disabled="busy" @click="newProject = false">
          取消
        </button>
        <button class="button primary" type="submit" :disabled="busy">创建项目</button>
      </div>
    </form>
    <p v-if="error" :key="error" class="bench-error" role="alert">{{ error }}</p>
    <Teleport to="body">
      <Transition name="workspace-toast">
        <div
          v-if="notice"
          :key="notice"
          class="bench-success workspace-toast"
          role="status"
          :style="{ '--toast-duration': `${toastDuration}ms` }"
        >
          <i class="motion-check" aria-hidden="true"></i>
          <span>{{ notice }}</span>
          <button
            class="workspace-toast-close"
            type="button"
            aria-label="关闭提示"
            @click="notice = ''"
          >
            ×
          </button>
          <span class="workspace-toast-countdown" aria-hidden="true"></span>
        </div>
      </Transition>
    </Teleport>

    <CasebookPanel
      v-if="openedCases && project"
      v-show="present('cases')"
      data-slide-page="cases"
      :key="project.id + (project.casebook || '')"
      ref="casePanel"
      :project="project.id"
      :name="project.name"
      :document-id="project.casebook"
      :case-keys="linkedCases"
      :queues="queueChoices"
      :queue="linkedResultBatch || selectedQueue"
      :open-results="Boolean(linkedResultBatch)"
    />

    <ReportPanel
      v-if="openedReports && project"
      v-show="present('reports')"
      data-slide-page="reports"
      :key="project.id"
      :project="project.id"
      :name="project.name"
      :revision="project.report"
      :queues="queueChoices"
      :queue="selectedQueue"
    />

    <Teleport to="#dispatch-board">
      <DispatchBoard
        v-if="present('tests') && project"
        :key="project.id + '/' + selectedQueue"
        :project="project.id"
        :queue="selectedQueue"
        :has-casebook="Boolean(project.casebook)"
        @follow-project="selectedQueue = ''"
      >
        <template #test-set>
          <TestSetPanel
            :project="project.id"
            :queue="selectedQueue"
            :version="project.event_version"
            :queue-version="queueVersion"
            @queued="openQueuedBatch"
            @cancelled="refreshQueues"
          />
        </template>
      </DispatchBoard>
    </Teleport>
    <Teleport to="#execution-launch">
      <button
        v-if="present('tests') && project && !queueChoices.length"
        class="button"
        type="button"
        @click="go('settings')"
      >
        关联测试批次
      </button>
    </Teleport>

    <section
      v-if="present('bugs') && project"
      data-slide-page="bugs"
      class="bench-sheet workspace-view bug-sheet"
    >
      <header class="bug-page-toolbar">
        <div class="bug-page-title">
          <h1>Bug 清单</h1>
          <p v-if="project.synced_at" class="quiet">Gitee 更新于 {{ time(project.synced_at) }}</p>
        </div>
        <div class="bug-filters">
          <label class="field"
            >查找 Bug
            <input
              v-model="issueFilter"
              type="search"
              placeholder="编号、Gitee 链接、标题或负责人"
              :disabled="hasUnsavedChanges"
          /></label>
        </div>
        <ToolbarActions :label="bugSelectionMode ? '多选操作' : '清单操作'">
          <template #primary>
            <button type="button" class="button" :disabled="busy" @click="openBugRecycle">
              回收站<span v-if="recycledBugs.length">（{{ recycledBugs.length }}）</span>
            </button>
          </template>
          <button
            v-if="!bugSelectionMode"
            type="button"
            class="button"
            :disabled="busy"
            @click="
              bugSelectionMode = true;
              mobileDetail = false;
            "
          >
            多选
          </button>
          <template v-else>
            <button type="button" class="button" :disabled="busy" @click="endBugSelection">
              退出多选
            </button>
            <button
              type="button"
              class="button"
              :disabled="!selectedBugCount"
              @click="exportSelectedBugs"
            >
              <WorkbenchIcon name="download" />
              导出 Markdown
            </button>
            <button
              v-if="project.config.parentUrl"
              type="button"
              class="button primary"
              :disabled="busy || !batchPushCount"
              @click="openBatchPush"
            >
              推送所选（{{ batchPushCount }}）
            </button>
          </template>
          <button
            type="button"
            class="button"
            :disabled="!canMoveToRecycle || (bugSelectionMode ? !selectedBugCount : !activeBugNumber)"
            @click="moveSelectedToRecycle"
          >
            移入回收站<span v-if="bugSelectionMode && selectedBugCount"
              >（{{ selectedBugCount }}）</span
            >
          </button>
          <button
            type="button"
            class="button"
            :disabled="busy || checkingDetails === projectId || !project.config.parentUrl"
            @click="syncGitee"
          >
            <WorkbenchIcon name="refresh" />
            {{ syncingGitee ? '同步中…' : '同步 Gitee' }}
          </button>
          <button
            type="button"
            class="button"
            :disabled="
              busy ||
              !!checkingDetails ||
              !project.config.parentUrl ||
              !project.issues.some((issue) => issue.in_parent !== false)
            "
            @click="checkGiteeDetails"
          >
            <WorkbenchIcon name="inspect" />
            {{ checkingDetails === projectId ? '回查中…' : '回查详情' }}
          </button>
          <button v-if="activeBugKey" class="button" type="button" @click="copyBugLink">
            <WorkbenchIcon name="link" />
            复制 Bug 链接
          </button>
        </ToolbarActions>
      </header>
      <div class="bug-layout" :class="{ 'show-bug-detail': mobileDetail }">
        <nav ref="bugDirectory" class="bug-toc" aria-label="Bug 目录">
          <h2>目录</h2>
          <div v-if="bugStateSummary.rows.length || selectedBugStates" class="bug-status-toolbar">
            <ul
              v-if="bugStateSummary.rows.length"
              class="bug-status-summary"
              aria-label="项目 Bug 状态统计"
            >
              <li v-for="{ state, count } in bugStateSummary.rows" :key="state">
                <button
                  type="button"
                  class="bug-gitee-state"
                  v-bind="bugStateAppearance(state)"
                  :aria-pressed="selectedBugStates?.has(state) ?? false"
                  :disabled="hasUnsavedChanges"
                  @click="toggleBugState(state)"
                >
                  <span>{{ state }}</span>
                  <strong>{{ count }}</strong>
                </button>
              </li>
            </ul>
            <div class="bug-status-actions">
              <button
                type="button"
                class="button"
                aria-label="清空状态选择"
                :disabled="!selectedBugStates || hasUnsavedChanges"
                @click="selectBugStates(null)"
              >
                清空
              </button>
              <button
                type="button"
                class="button"
                aria-label="反选状态"
                :disabled="!bugStateSummary.rows.length || hasUnsavedChanges"
                @click="invertBugStates"
              >
                反选
              </button>
            </div>
          </div>
          <div v-if="bugSelectionMode" class="quiet">
            <p role="status">
              已选 {{ selectedBugCount }} 条{{
                project.config.parentUrl ? `，可推送 ${batchPushCount} 条` : ''
              }}
            </p>
          </div>
          <p v-if="!directory.length" class="empty">
            {{ selectedBugStates?.size === 0 ? '未选中任何状态。' : '当前没有符合条件的 Bug。' }}
          </p>
          <TransitionGroup name="directory-item" tag="div" @leave="(_, done) => done()">
            <div
              v-for="item in directory"
              :key="item.key"
              :class="{ 'bug-batch-row': bugSelectionMode }"
            >
              <input
                v-if="bugSelectionMode"
                type="checkbox"
                :aria-label="`选择 Bug ${displayNumber(item.number)} ${item.title}`"
                :checked="selectedBugKeys.has(item.key)"
                :disabled="busy"
                @change="setBugSelection(item.key, ($event.target as HTMLInputElement).checked)"
              />
              <button
                type="button"
                :class="{
                  picked: activeBugKey === item.key,
                  'bug-submitted': item.status === 'submitted' && !item.needsReview,
                  'bug-needs-review': item.needsReview,
                  'bug-declined': item.status === 'declined' || item.status === 'cancelled',
                }"
                :aria-current="activeBugKey === item.key ? 'true' : undefined"
                :aria-pressed="bugSelectionMode ? selectedBugKeys.has(item.key) : undefined"
                :disabled="bugSelectionMode && busy"
                :data-card-title="item.title"
                :data-card-summary="
                  [
                    `Bug ${displayNumber(item.number)}`,
                    item.gitee ? `Gitee ${item.gitee.state}` : '',
                    item.label,
                    item.noted ? '有备注' : '',
                  ]
                    .filter(Boolean)
                    .join(' · ')
                "
                @click="activateBugCard(item.key)"
              >
                <span
                  class="bug-toc-card"
                  :class="{ 'has-gitee': item.gitee, 'has-note': item.noted }"
                >
                  <span v-if="item.gitee" class="bug-gitee-corner">
                    <img :src="giteeMark" alt="Gitee" width="17" height="17" />
                  </span>
                  <span v-if="item.noted" class="bug-note-corner" role="img" aria-label="有备注">
                    注
                  </span>
                  <span class="bug-toc-meta">
                    <small>{{ displayNumber(item.number) }}</small>
                    <template v-if="item.gitee">
                      <span v-if="item.gitee.number" class="bug-gitee-number">
                        {{ item.gitee.number }}
                      </span>
                      <span class="bug-gitee-state" v-bind="bugStateAppearance(item.gitee.state)">
                        {{ item.gitee.state }}
                      </span>
                    </template>
                    <span
                      v-if="item.label"
                      class="bug-gitee-state"
                      v-bind="bugStateAppearance(item.label)"
                    >
                      {{ item.label }}
                    </span>
                    <span v-if="item.unpushed" class="bug-unpushed">
                      {{ item.pendingState ? `待推送：${item.pendingState}` : '未推送到 Gitee' }}
                    </span>
                    <span
                      v-if="item.gitee?.commentCount"
                      class="bug-comment-count"
                      :aria-label="`${item.gitee.commentCount} 条 Gitee 评论`"
                    >
                      {{ item.gitee.commentCount }}
                    </span>
                  </span>
                  <span class="bug-toc-title">{{ item.title }}</span>
                </span>
              </button>
            </div>
          </TransitionGroup>
        </nav>
        <button
          ref="bugBackButton"
          type="button"
          class="button back-directory"
          @click="backToDirectory"
        >
          返回 Bug 目录
        </button>
        <div ref="bugDetail" class="bug-records" tabindex="-1">
          <p v-if="!activeBugKey" class="empty">
            {{ selectedBugStates?.size === 0 ? '未选中任何状态。' : '当前没有符合条件的 Bug。' }}
          </p>
          <DraftEditor
            v-for="item in activeDrafts"
            :key="`${item.id}/${draftEditorGeneration}`"
            :project="project"
            :bug="item"
            :label="`Bug ${displayNumber(item.number)}${item.phase ? ` · ${phase(item)}` : ''}`"
            :members="members"
            :member-status="memberStatus"
            @load-members="loadMembers"
            @saved="receivedDraft"
            @dirty="editorDirty = $event"
            @source="openSource(item.source)"
          >
            <template #note>
              <BugNote
                :project="project.id"
                :number="item.number"
                :note="project.bug_notes[item.number] ?? ''"
                @dirty="bugNoteDirty = $event"
                @saved="updateBugNote"
              />
            </template>
          </DraftEditor>
          <article
            v-for="issue in activeIssues"
            :id="issue.number"
            :key="issue.id"
            class="bug-entry"
          >
            <Transition name="bug-filter-context">
              <div v-if="retainedIssue?.id === issue.id" class="bug-filter-context">
                <span>这条 Bug 已变为「{{ issueStateLabel(issue) }}」，已移出当前筛选。</span>
                <button type="button" class="button" @click="backToDirectory">返回筛选结果</button>
              </div>
            </Transition>
            <div class="entry-head">
              <div>
                <div class="issue-identity">
                  <details
                    v-if="project.config.parentUrl && issue.in_parent !== false"
                    class="issue-state-picker"
                    @keydown.esc="closeIssueMenu"
                  >
                    <summary
                      class="bug-gitee-state"
                      aria-label="Gitee 状态"
                      v-bind="
                        bugStateAppearance(
                          pendingIssueState(issue)?.state.label ?? issueStateLabel(issue),
                        )
                      "
                    >
                      {{ pendingIssueState(issue)?.state.label ?? issueStateLabel(issue) }}
                    </summary>
                    <div class="issue-state-options">
                      <template v-if="issueStateOptions(issue)">
                        <span v-if="!currentIssueStateId(issue)" class="quiet">
                          请先同步 Gitee 状态
                        </span>
                        <button
                          v-for="state in issueStateOptions(issue)"
                          :key="state.id"
                          type="button"
                          class="button"
                          :disabled="
                            busy || isSavingIssueState(issue) || !currentIssueStateId(issue)
                          "
                          :aria-pressed="
                            state.id ===
                            (pendingIssueState(issue)?.state.id ?? currentIssueStateId(issue))
                          "
                          @click="selectIssueState(issue, state, $event)"
                        >
                          {{ state.label }}
                        </button>
                      </template>
                      <button
                        v-else-if="workflowErrors.has(workflowKey(issue))"
                        type="button"
                        class="button"
                        @click="prepareIssueStates(issue)"
                      >
                        重试读取状态
                      </button>
                      <span v-else class="quiet">正在准备状态选项…</span>
                    </div>
                  </details>
                  <span
                    v-else
                    class="bug-gitee-state"
                    v-bind="bugStateAppearance(issueStateLabel(issue))"
                  >
                    {{ issueStateLabel(issue) }}
                  </span>
                  <span class="tag">{{ displayNumber(issueNumber(issue)) }}</span>
                  <span class="tag">{{ issue.number }}</span>
                  <span v-if="isSavingIssueState(issue)" class="tag">正在保存状态…</span>
                  <span v-else-if="hasUnpushedIssue(issue)" class="tag bug-review-tag">
                    未推送到 Gitee
                  </span>
                </div>
                <h2>{{ issue.title }}</h2>
                <a
                  v-if="issue.url"
                  :key="issue.url"
                  class="submitted-issue-link"
                  :href="issue.url"
                  target="_blank"
                  rel="noopener noreferrer"
                  >{{ issue.url }}
                </a>
              </div>
              <div class="section-actions">
                <button
                  v-if="
                    project.config.parentUrl &&
                    issue.in_parent !== false &&
                    !isCancelledIssue(issue)
                  "
                  type="button"
                  class="button cancel-issue"
                  :disabled="busy"
                  @click="cancellation = { project: projectId, issue: issue.id }"
                >
                  取消 Gitee Bug
                </button>
                <template v-if="project.config.parentUrl && issue.in_parent !== false">
                  <button
                    type="button"
                    class="button"
                    :class="{ 'draft-save-pending': issueEditDirty }"
                    :disabled="busy || !issueEditDirty || !issueEdit?.body.trim()"
                    @click="saveIssueDraft(issue)"
                  >
                    保存草稿
                  </button>
                  <button
                    v-if="!bugSelectionMode"
                    type="button"
                    class="button"
                    :class="{ primary: hasUnpushedIssue(issue) && !issueEditDirty }"
                    :disabled="
                      busy ||
                      isSavingIssueState(issue) ||
                      !hasUnpushedIssue(issue) ||
                      issueEditDirty
                    "
                    @click="pushIssue(issue)"
                  >
                    推送
                  </button>
                </template>
              </div>
            </div>
            <section
              v-if="
                cancellation?.issue === issue.id &&
                !isCancelledIssue(issue) &&
                issue.in_parent !== false
              "
              class="cancel-confirmation"
              aria-label="确认取消 Gitee Bug"
              @keydown.esc="cancellation = undefined"
            >
              <p>
                <strong>确认取消 {{ issue.number }}？</strong> 此操作会更新 Gitee 上的状态。
              </p>
              <div class="section-actions">
                <button
                  type="button"
                  class="button"
                  :disabled="busy"
                  @click="cancellation = undefined"
                >
                  返回
                </button>
                <button
                  type="button"
                  class="button cancel-issue"
                  :disabled="busy"
                  @click="cancelIssue(issue)"
                >
                  确认取消 Bug
                </button>
              </div>
            </section>
            <div class="issue-meta">
              <span>Gitee 负责人 {{ issue.assignee || '未分配' }}</span>
              <span v-if="issue.in_parent === false" class="quiet">历史记录 · 已离开当前父项</span>
            </div>
            <p v-if="issueReadAt[issue.id]" class="quiet">
              最近回读于 {{ time(issueReadAt[issue.id]!) }}
            </p>
            <div class="bug-content-layout">
              <div class="bug-content-main">
                <div
                  v-if="project.config.parentUrl && issue.in_parent !== false"
                  class="issue-description-editor"
                >
                  <BugDocument
                    :model-value="
                      issueEdit?.id === issue.id
                        ? issueEdit.body
                        : (issue.description_draft?.body ?? issue.body)
                    "
                    :project="project.id"
                    :disabled="busy"
                    label="Gitee 描述"
                    @update:model-value="setIssueDescription(issue, $event)"
                  />
                  <details
                    v-if="
                      bodyKey(issue.body) !==
                      bodyKey(issueEdit?.base ?? issue.description_draft?.base_body ?? issue.body)
                    "
                  >
                    <summary>查看回查到的最新 Gitee 正文</summary>
                    <BugBody :source="issue.body" :project="project.id" />
                    <button
                      type="button"
                      class="button"
                      :disabled="busy"
                      @click="
                        setIssueDescription(
                          issue,
                          issueEdit?.body ?? issue.description_draft?.body ?? issue.body,
                          issue.body,
                        )
                      "
                    >
                      用最新正文作为推送基准
                    </button>
                  </details>
                </div>
                <BugBody v-else-if="issue.body" :source="issue.body" :project="project.id" />
                <p v-else class="quiet">当前没有缓存正文。</p>
                <details v-if="issue.comments?.length" class="issue-comments" open>
                  <summary>Gitee 评论（{{ issue.comments.length }}）</summary>
                  <ul class="issue-comment-list">
                    <li v-for="comment in issue.comments" :key="comment.id">
                      <div class="issue-meta">
                        <strong>{{ comment.author || 'Gitee 成员' }}</strong>
                        <time
                          v-if="comment.created_at"
                          :datetime="comment.created_at"
                          class="quiet"
                        >
                          {{ time(comment.created_at) }}
                        </time>
                      </div>
                      <BugBody :source="comment.body" :project="project.id" />
                    </li>
                  </ul>
                </details>
              </div>
              <div class="bug-content-side">
                <BugNote
                  :project="project.id"
                  :number="issueNumber(issue)"
                  :note="project.bug_notes[issueNumber(issue)] ?? ''"
                  @dirty="bugNoteDirty = $event"
                  @saved="updateBugNote"
                />
                <details v-if="draftsByIssue.has(issue.id)" class="bug-diagnostics">
                  <summary>查看提交前草稿</summary>
                  <BugBody
                    :source="draftsByIssue.get(issue.id)!.draft.body"
                    :project="project.id"
                  />
                </details>
                <BugDiagnostics
                  v-if="draftsByIssue.has(issue.id)"
                  :bug="draftsByIssue.get(issue.id)!"
                  @open-task="openSource(draftsByIssue.get(issue.id)?.source)"
                />
              </div>
            </div>
          </article>
        </div>
      </div>
    </section>

    <section
      v-if="present('settings') && project"
      data-slide-page="settings"
      class="bench-sheet settings workspace-view"
    >
      <header class="settings-page-head">
        <h1>项目设置</h1>
      </header>
      <div class="settings-layout">
        <div class="settings-bindings">
          <form v-if="!newProject" class="settings-section" @submit.prevent="renameProject">
            <h2>项目信息</h2>
            <div class="project-rename">
              <div class="field">
                <label for="project-display-name">项目名称</label>
                <input id="project-display-name" v-model="projectName" required maxlength="100" />
              </div>
              <button
                type="submit"
                class="button"
                :disabled="busy || !projectName.trim() || projectName.trim() === project.name"
              >
                保存名称
              </button>
            </div>
          </form>
          <form class="settings-section" @submit.prevent="linkQueue">
            <h2>关联测试批次</h2>
            <details v-if="queueChoices.length" :key="project.id" class="settings-linked">
              <summary>已关联 {{ queueChoices.length }} 个批次</summary>
              <ul class="linked-batches">
                <li v-for="item in queueChoices" :key="item.id">{{ item.title }}</li>
              </ul>
            </details>
            <p
              v-if="queueLoad === 'ready' && !availableQueues.length && !queueChoices.length"
              class="quiet"
            >
              当前产品暂无可选批次。
            </p>
            <p v-if="queueLoad === 'loading'" class="quiet">正在读取已有批次…</p>
            <p v-else-if="queueLoad === 'error'" class="quiet">
              暂时无法读取已有批次，可以手动输入目录。
            </p>
            <div class="settings-queue-fields" :class="{ 'has-choices': availableQueues.length }">
              <div v-if="availableQueues.length" class="field">
                <label for="existing-queue">已有测试批次</label>
                <select id="existing-queue" v-model="queueToLink">
                  <option value="">选择批次</option>
                  <option v-for="item in availableQueues" :key="item.id" :value="item.id">
                    {{ item.name }}
                  </option>
                </select>
              </div>
              <label class="field">
                来源 <input v-model="queueSource" placeholder="智能体、脚本、流水线或人工来源" />
              </label>
            </div>
            <div class="settings-queue-tools">
              <div class="settings-queue-path">
                <button
                  type="button"
                  class="bare"
                  :aria-expanded="queueExpanded"
                  @click="
                    queueExpanded = !queueExpanded;
                    if (!queueExpanded) queuePath = '';
                  "
                >
                  {{ queueExpanded ? '收起批次目录' : '找不到批次？填写目录' }}
                </button>
                <label v-if="queueExpanded" class="field">
                  自定义批次目录 <input v-model="queuePath" />
                </label>
              </div>
              <button
                type="submit"
                class="button"
                :disabled="busy || (!queuePath.trim() && !queueToLink)"
              >
                关联到本项目
              </button>
            </div>
            <p v-if="linkedQueueNotice" class="inline-result" role="status">
              {{ linkedQueueNotice }}
            </p>
          </form>
          <form class="settings-section" @submit.prevent="bindGitee">
            <h2>Gitee 父项</h2>
            <label class="field"
              >Gitee 父项链接
              <input
                v-model="config.parentUrl"
                type="url"
                required
                @input="
                  giteeTypes = [];
                  giteeParent = '';
                  config.programId = undefined;
                  config.issueTypeId = undefined;
                  bindingNotice = '';
                "
            /></label>
            <p v-if="project.pending_parent_url" class="quiet">
              已保存待绑定链接：{{ project.pending_parent_url }}
            </p>
            <label
              v-if="(!config.enterpriseId && !inferredEnterprise) || bindingAdvanced"
              class="field"
            >
              企业 ID
              <input
                v-model.number="config.enterpriseId"
                :placeholder="String(inferredEnterprise ?? '')"
                type="number"
                min="1"
                :required="!inferredEnterprise"
              />
            </label>
            <button
              type="button"
              class="bare"
              :aria-expanded="bindingAdvanced"
              @click="bindingAdvanced = !bindingAdvanced"
            >
              {{ bindingAdvanced ? '收起高级设置' : '高级设置' }}
            </button>
            <div v-if="bindingAdvanced" class="field-grid">
              <label class="field"
                >凭据环境变量名
                <input v-model="connectionUser" placeholder="GITEE_ENTERPRISE_TOKEN"
              /></label>
              <label class="field"
                >项目 ID <input v-model.number="config.programId" type="number" min="1"
              /></label>
              <label v-if="!giteeTypes.length" class="field"
                >Bug 类型 ID <input v-model.number="config.issueTypeId" type="number" min="1"
              /></label>
            </div>
            <div v-if="giteeTypes.length" class="field">
              <label for="gitee-type">Bug 类型</label>
              <select id="gitee-type" v-model="config.issueTypeId" required>
                <option :value="undefined">请选择 Bug 类型</option>
                <option v-for="type in giteeTypes" :key="type.id" :value="type.id">
                  {{ type.name }}
                </option>
              </select>
            </div>
            <p v-if="giteeParent" class="quiet">已识别父项 {{ giteeParent }}</p>
            <div class="section-actions">
              <button
                type="button"
                class="button"
                :disabled="busy || !config.parentUrl?.trim()"
                @click="saveParentLink"
              >
                保存链接
              </button>
              <button
                type="button"
                class="button"
                :disabled="busy || !config.parentUrl || !giteeConnection().enterpriseId"
                @click="resolveGitee"
              >
                识别项目和 Bug 类型
              </button>
              <button
                type="submit"
                class="button"
                :disabled="busy || !config.programId || !config.issueTypeId"
              >
                核对并保存绑定
              </button>
            </div>
            <p v-if="bindingNotice" class="inline-result" role="status">{{ bindingNotice }}</p>
          </form>
        </div>
        <form class="settings-section settings-template" @submit.prevent="saveTemplate">
          <h2>草稿规范</h2>
          <p class="quiet">
            第 {{ templateVersion }} 版 · 可用双花括号标记前置条件、复现步骤、预期结果和实际结果。
          </p>
          <label class="field"
            >Markdown 模板 <textarea v-model="template" rows="12" required></textarea>
          </label>
          <div class="section-actions">
            <span v-if="template !== project.template" class="quiet">有修改未保存</span>
            <button
              type="button"
              class="button"
              :aria-expanded="templatePreview"
              @click="templatePreview = !templatePreview"
            >
              {{ templatePreview ? '收起预览' : '预览草稿规范' }}
            </button>
            <button
              type="submit"
              class="button"
              :class="{ primary: template !== project.template }"
              :disabled="busy"
            >
              保存规范
            </button>
          </div>
          <p v-if="templateNotice" class="inline-result" role="status">{{ templateNotice }}</p>
          <div v-if="templatePreview" class="template-preview">
            <BugBody :source="template" :project="project.id" />
          </div>
        </form>
      </div>
    </section>
  </div>
</template>
