<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { api } from './api';
import BrowserTabs from './BrowserTabs.vue';

const props = defineProps<{
  project: string;
  queue: string;
  hasCasebook: boolean;
}>();
const emit = defineEmits<{ followProject: [] }>();
type Slot = {
  state: string;
  task: string | null;
  target: string | null;
  can_switch: boolean;
  url?: string;
  title?: string;
};
type BrowserBoard = {
  connection: string;
  capacity: number;
  matching_tabs?: number;
  project_scope?: boolean;
  idle: number | null;
  slots: Slot[];
  unbound_tabs?: Slot[];
  pool: boolean;
  environment?: string;
  target_url?: string;
  tab_switch_supported?: boolean;
};
type Route = {
  id: string;
  title: string;
  status: string;
  reconciled?: boolean;
  pausing?: boolean;
  steps: string[];
  reason: string | null;
  block_detail?: string;
  requested: boolean;
};
type Dispatch = {
  version: string;
  outcome?: string | null;
  automatic: boolean;
  active: boolean;
  supported: boolean;
  routes: Route[];
  stopped: boolean;
  launch_failed: boolean;
  pending_target?: string | null;
};
const board = ref<BrowserBoard>();
const dispatch = ref<Dispatch>();
const probeError = ref(false);
const readError = ref(false);
const message = ref('');
const tabMessage = ref('');
const targetUrl = ref('');
const defaultTargetUrl = computed(() => board.value?.target_url || board.value?.environment || '');
const effectiveTargetUrl = computed(() => targetUrl.value.trim() || defaultTargetUrl.value);
const openingTab = ref(false);
const browserPicker = ref<InstanceType<typeof BrowserTabs>>();
const pendingEnvironment = ref('');
const browserReady = new Set(['RUNNING', 'NEEDS_PIN', 'BLOCKED_TARGET_CLOSED']);
const browserStarting = new Set(['STARTING', 'WAITING_FOR_BROWSER_APPROVAL']);
const hasExecutionTab = computed(() => {
  const current = board.value;
  return Boolean(
    current &&
      browserReady.has(current.connection) &&
      current.slots.some((slot) => tabStatus(slot) !== '未连接'),
  );
});
const displayedTabs = computed(() => {
  const bound = board.value?.slots ?? [];
  const unbound = board.value?.unbound_tabs ?? [];
  return unbound.length ? [...bound.filter((slot) => slot.target), ...unbound] : bound;
});
const switching = ref<string>();
const working = ref(false);
const all = ref(false);
const base = '/api/projects/' + encodeURIComponent(props.project);
const batch = base + '/queues/' + encodeURIComponent(props.queue);
const caseResultsLink =
  '/?' +
  new URLSearchParams({
    project: props.project,
    tab: 'cases',
    batch: props.queue,
  });
function browserStatus(connection: string) {
  return browserReady.has(connection) || connection === 'SLOTS_UNKNOWN' ? '已连接' : '未连接';
}

function tabStatus(slot: Slot) {
  if (!slot.target || !slot.url || slot.state === '未绑定' || slot.state.startsWith('页面不可用')) {
    return '未连接';
  }
  return slot.state === '空闲' ? '空闲' : '已连接';
}

const states: Record<string, string> = {
  ready: '待执行',
  running: '执行中',
  completed: '已完成',
  archived: '历史路线已归档',
  blocked: '受阻',
  paused: '已暂停',
  draft: '草稿',
};
const reasons: Record<string, string> = {
  pending_dependency: '等待前序路线',
  blocked_dependency: '前序路线受阻',
  global_block: '批次已暂停',
  platform_hold: '平台暂停',
  action_hold: '动作暂停',
  running_task: '等待空位',
  BROWSER_TARGET_MISMATCH: '已阻塞 · 标签地址与路线环境不符',
  invalid_payload: '计划需核对',
  missing_dependency: '缺少前序路线',
};
const routes = computed(() => {
  const list = dispatch.value?.routes || [];
  return all.value
    ? list
    : list.filter((r) => r.status === 'ready' || r.status === 'running' || r.block_detail);
});
const ready = computed(
  () => dispatch.value?.routes.filter((r) => r.status === 'ready').length || 0,
);
let disposed = false,
  revision = 0,
  browserRevision = 0,
  targetInitialized = false,
  timer: ReturnType<typeof setInterval>;
async function readDispatch() {
  if (!props.queue) return;
  const serial = ++revision;
  try {
    const data = await api<Dispatch | { unchanged: true; pending_target?: string | null }>(
      batch + '/dispatch?known=' + encodeURIComponent(dispatch.value?.version ?? ''),
    );
    if (serial === revision && !disposed) {
      if (!('unchanged' in data)) dispatch.value = data;
      else if (dispatch.value) dispatch.value.pending_target = data.pending_target;
      readError.value = false;
    }
  } catch {
    if (serial === revision && !disposed) readError.value = true;
  }
}
async function readBrowser() {
  const serial = ++browserRevision;
  try {
    const query = new URLSearchParams();
    if (pendingEnvironment.value) query.set('environment', pendingEnvironment.value);
    else if (props.queue) query.set('queue', props.queue);
    const value = await api<BrowserBoard>(base + '/browser' + (query.size ? '?' + query : ''));
    if (!disposed && serial === browserRevision) {
      board.value = value;
      probeError.value = false;
      if (props.queue && !targetInitialized && value.target_url) {
        targetInitialized = true;
        if (!targetUrl.value) targetUrl.value = value.target_url;
      }
    }
  } catch {
    if (!disposed && serial === browserRevision) {
      board.value = undefined;
      probeError.value = true;
    }
  }
}

async function connectTarget() {
  const url = effectiveTargetUrl.value;
  if (openingTab.value || !url) return;
  const endpoint =
    base + '/browser/open-tab' + (props.queue ? '?queue=' + encodeURIComponent(props.queue) : '');
  const open = () =>
    api<{
      connection: string;
      environment?: string;
      bound?: string[];
      message?: string;
      follow_project?: boolean;
    }>(endpoint, 'POST', { url });
  openingTab.value = true;
  tabMessage.value = '';
  try {
    if (!dispatch.value?.active) {
      const query = new URLSearchParams({ choose: 'true', target_url: url });
      if (props.queue) query.set('queue', props.queue);
      const current = await api<{ candidates?: { occupied: boolean }[] }>(
        base + '/browser?' + query,
      );
      if (current.candidates?.some((candidate) => !candidate.occupied)) {
        await browserPicker.value?.openPicker();
        return;
      }
    }
    let result = await open();
    if (!result.bound && browserStarting.has(result.connection)) {
      if (!props.queue || board.value?.project_scope || result.follow_project)
        pendingEnvironment.value = result.environment ?? '';
      for (let attempt = 0; attempt < 30 && !disposed; attempt++) {
        await new Promise((resolve) => setTimeout(resolve, 1500));
        if (disposed) return;
        await readBrowser();
        if (board.value && !browserStarting.has(board.value.connection)) break;
      }
      if (disposed) return;
      result = { connection: board.value?.connection ?? result.connection };
    }
    if (!result.bound && browserReady.has(result.connection)) result = await open();
    if (result.bound) {
      if (result.follow_project) emit('followProject');
      tabMessage.value = result.message ?? '';
      if (!result.follow_project) {
        await readDispatch();
        if (dispatch.value?.pending_target) await browserPicker.value?.openPicker();
      }
    } else {
      tabMessage.value = browserStarting.has(result.connection)
        ? '等待 Chrome 授权。授权后再连接标签页。'
        : browserStatus(result.connection);
    }
  } catch (error) {
    tabMessage.value = (error as Error).message;
  } finally {
    openingTab.value = false;
    pendingEnvironment.value = '';
    if (!disposed) await readBrowser();
  }
}
let pollingBrowser = false;
let pollingRoutes = false;
function refresh() {
  if (disposed || document.hidden) return;
  if (!pollingBrowser) {
    pollingBrowser = true;
    void readBrowser().finally(() => { pollingBrowser = false; });
  }
  if (!pollingRoutes) {
    pollingRoutes = true;
    void readDispatch().finally(() => { pollingRoutes = false; });
  }
}
function refreshAfterBinding() {
  return Promise.all([readBrowser(), readDispatch()]);
}
onMounted(() => {
  refresh();
  timer = setInterval(refresh, 1000);
  window.addEventListener('runner-workspace-request', refresh);
  window.addEventListener('runner-workspace-overview', refresh);
  window.addEventListener('focus', refresh);
  document.addEventListener('visibilitychange', refresh);
});
onUnmounted(() => {
  disposed = true;
  clearInterval(timer);
  window.removeEventListener('runner-workspace-request', refresh);
  window.removeEventListener('runner-workspace-overview', refresh);
  window.removeEventListener('focus', refresh);
  document.removeEventListener('visibilitychange', refresh);
});
async function switchTab(event: MouseEvent, slot: Slot) {
  if (!event.isTrusted || !slot.target || !slot.can_switch || switching.value) return;
  const target = slot.target;
  switching.value = target;
  tabMessage.value = '';
  const query = props.queue ? '?queue=' + encodeURIComponent(props.queue) : '';
  try {
    await api(base + '/browser/switch-tab' + query, 'POST', { target });
  } catch (error) {
    tabMessage.value = (error as Error).message;
    await readBrowser();
  } finally {
    switching.value = undefined;
  }
}
async function changeMode() {
  if (!dispatch.value || working.value) return;
  working.value = true;
  message.value = '';
  revision++;
  try {
    const value = await api<{ automatic: boolean }>(batch + '/dispatch', 'PUT', {
      automatic: !dispatch.value.automatic,
    });
    dispatch.value.automatic = value.automatic;
    await readDispatch();
  } catch (e) {
    message.value = (e as Error).message;
  } finally {
    working.value = false;
  }
}
async function execute(route: Route) {
  if (!dispatch.value || working.value) return;
  working.value = true;
  message.value = '';
  revision++;
  try {
    const result = await api<{ blocked?: boolean; message?: string }>(batch + '/run', 'POST', {
      confirmed: true,
      route: route.id,
    });
    if (!result.blocked) message.value = '已交给 Runner，正在等候领取。';
    await readDispatch();
  } catch (e) {
    message.value = (e as Error).message;
  } finally {
    working.value = false;
  }
}
</script>
<template>
  <section class="dispatch-board" aria-label="运行调度">
    <section class="dispatch-section dispatch-browser" aria-label="浏览器连接">
      <header class="dispatch-section-head">
        <h2>浏览器连接</h2>
        <BrowserTabs
          ref="browserPicker"
          :project="project"
          :queue="queue"
          :active="!!dispatch?.active"
          :target-url="effectiveTargetUrl"
          :connection="board?.connection"
          :has-bound-tab="hasExecutionTab"
          @updated="refreshAfterBinding"
        />
      </header>
      <div class="dispatch-browser-status">
        <strong v-if="board">{{ browserStatus(board.connection) }}</strong>
        <span v-else-if="probeError" role="alert">暂时无法读取浏览器信息，正在重试。</span>
        <span class="quiet">
          <template v-if="board?.matching_tabs != null">当前站点打开 {{ board.matching_tabs }} 个标签 · </template>
          {{ queue && !board?.project_scope ? '本批空闲标签' : '项目空闲标签' }}
          {{ board?.idle ?? '—' }} / {{ board?.capacity ?? '—' }}
        </span>
      </div>
      <ul v-if="displayedTabs.length" class="bound-tab-addresses" aria-label="浏览器标签">
        <li v-for="(slot, i) in displayedTabs" :key="slot.target || i" class="dispatch-item">
          <div class="bound-tab-info">
            <div class="bound-tab-title">
              <span
                >标签 {{ i + 1 }}<template v-if="slot.title"> · {{ slot.title }}</template></span
              >
              <small class="quiet" :title="slot.task || slot.target || undefined">{{
                tabStatus(slot)
              }}</small>
            </div>
            <code v-if="slot.url" :title="slot.url">{{ slot.url }}</code>
          </div>
          <button
            v-if="slot.url && slot.state !== '未绑定'"
            type="button"
            class="button"
            :aria-label="'切换到标签页 ' + (i + 1)"
            :disabled="!slot.can_switch || !!switching"
            @click="switchTab($event, slot)"
          >
            {{ switching === slot.target ? '切换中…' : '切换标签页' }}
          </button>
        </li>
      </ul>
      <form class="dispatch-target-url" @submit.prevent="connectTarget">
        <label class="field">
          目标 URL
          <input
            v-model="targetUrl"
            type="url"
            :placeholder="defaultTargetUrl || 'https://…'"
            :disabled="openingTab"
          />
        </label>
        <button type="submit" class="button" :disabled="openingTab || !effectiveTargetUrl">
          {{ openingTab ? '连接中…' : '连接标签页' }}
        </button>
      </form>
      <p v-if="tabMessage" class="quiet" role="alert">{{ tabMessage }}</p>
      <p
        v-else-if="board?.tab_switch_supported === false && board.slots.some((s) => s.url)"
        class="quiet"
      >
        更新 Runner 浏览器连接后可切换标签。
      </p>
      <p v-if="board?.slots.some((s) => s.state.startsWith('页面不可用'))" class="quiet">
        原标签已关闭或已离开对应站点，请重新选择标签。
      </p>
      <p v-if="dispatch?.pending_target" class="quiet">请选择标签，确认本批在该站点执行。</p>
    </section>
    <section v-if="queue" class="dispatch-section dispatch-routes" aria-label="计划执行路线">
      <header class="dispatch-section-head">
        <h2>计划执行路线</h2>
        <button
          v-if="dispatch"
          class="button dispatch-switch"
          type="button"
          role="switch"
          :aria-checked="dispatch.automatic"
          aria-label="自动接续"
          :disabled="working || !dispatch.supported || readError"
          @click="changeMode"
        >
          <i aria-hidden="true"></i>自动接续{{ dispatch.automatic ? '已开启' : '已关闭' }}
        </button>
      </header>
      <p v-if="dispatch && !dispatch.supported" class="quiet">旧调度进程结束后可切换自动接续。</p>
      <div class="dispatch-route-toolbar">
        <span class="quiet">{{ ready }} 条待执行</span>
        <div class="dispatch-route-actions">
          <a v-if="hasCasebook" class="button" :href="caseResultsLink">查看用例结果</a>
          <button
            v-if="dispatch?.routes.length"
            type="button"
            class="button"
            :aria-pressed="all"
            @click="all = !all"
          >
            {{ all ? '只看待执行和执行中' : '查看全部 ' + dispatch.routes.length + ' 条' }}
          </button>
        </div>
      </div>
      <p v-if="readError" role="alert">暂时无法读取调度状态，正在重试。</p>
      <p v-if="dispatch?.outcome === 'stopped:PARALLEL_IDLE_NO_READY_TAB'">
        上次派发时没有就绪的标签。可用标签恢复后，点击剩余路线的「执行」继续。
      </p>
      <p v-if="dispatch?.launch_failed" role="alert">
        调度进程启动或运行失败，请核对当前批次的执行记录和启动日志。
      </p>
      <p v-if="dispatch?.stopped">本批已暂停，处理原卡点后可继续。</p>
      <p v-if="message" role="status">{{ message }}</p>
      <div v-for="r in routes" :key="r.id" class="dispatch-item dispatch-route">
        <details>
          <summary class="dispatch-route-summary">
            <span>
              <strong>{{ r.title }}</strong
              ><small
                >{{ r.steps.length }} 步 ·
                {{
                  r.requested && r.status === 'ready' && dispatch?.active
                    ? '已点选，等待领取'
                    : r.reason
                      ? reasons[r.reason] || '等待条件满足'
                      : r.status === 'ready' && board && !hasExecutionTab
                        ? '等待连接标签页'
                        : r.reconciled
                          ? '接续已核清'
                          : r.pausing ? '正在暂停' : states[r.status] || r.status
                }}</small
              >
            </span>
          </summary>
          <ol v-if="r.steps.length">
            <li v-for="(step, i) in r.steps" :key="i">{{ step }}</li>
          </ol>
          <p v-else>这条记录没有保存路线步骤。</p>
        </details>
        <button
          v-if="r.status === 'ready' || (r.block_detail && hasExecutionTab)"
          type="button"
          class="button"
          :disabled="
            working ||
            readError ||
            !!dispatch?.pending_target ||
            !dispatch?.supported ||
            dispatch.stopped ||
            (r.requested && dispatch.active) ||
            (!!r.reason && r.reason !== 'running_task')
          "
          @click="execute(r)"
        >
          {{ r.block_detail ? '继续执行' : '执行' }}
        </button>
        <p v-if="r.block_detail" class="dispatch-route-blocker">{{ r.block_detail }}</p>
      </div>
      <p v-if="!routes.length && !readError" class="quiet">
        {{
          dispatch
            ? dispatch.routes.length
              ? '本批当前没有待执行或执行中的路线。'
              : '本批还没有规划好的路线。'
            : '正在读取路线…'
        }}
      </p>
    </section>
    <slot name="test-set" />
  </section>
</template>
