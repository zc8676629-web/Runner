<script setup lang="ts">
import { computed, onUnmounted, ref } from 'vue';
import { api } from './api';

const props = defineProps<{
  project: string;
  queue: string;
  active: boolean;
  targetUrl?: string;
  connection?: string;
  hasBoundTab: boolean;
}>();
const emit = defineEmits<{ updated: [] }>();
type Candidate = {
  target: string;
  title: string;
  url: string;
  selection: string;
  occupied: boolean;
};
type Result = {
  connection: string;
  environment?: string;
  candidates?: Candidate[];
  slots: { target: string | null }[];
  execution?: { start_url: string; plan_hash: string; confirmation_required: boolean; limits: Record<string, number> };
};
const picker = ref<HTMLDialogElement>(),
  busy = ref(false),
  status = ref(''),
  environment = ref(''),
  note = ref('');
const rows = ref<Candidate[]>([]),
  chosen = ref<string[]>([]);
const execution = ref<Result['execution']>();
let searchedUrl = '';
const operationNames: Record<string, string> = {
  create: '新建方案',
  update: '发消息或修改',
  delete: '删除',
  upload: '上传',
  ppt: '生成 PPT',
  feedback: '发送反馈',
};
const maximum = 3;
const ready = computed(() =>
  ['RUNNING', 'NEEDS_PIN', 'BLOCKED_TARGET_CLOSED'].includes(status.value),
);
const waiting = computed(() => ['STARTING', 'WAITING_FOR_BROWSER_APPROVAL'].includes(status.value));
const disconnected = computed(() => ['DISCONNECTED', 'WORKER_FAILED'].includes(status.value));
const action = computed(() => {
  switch (props.connection) {
    case 'RUNNING':
    case 'NEEDS_PIN':
    case 'BLOCKED_TARGET_CLOSED':
      return props.hasBoundTab ? '更换标签' : '选择标签';
    case 'NEEDS_START':
      return '连接浏览器';
    case 'DISCONNECTED':
    case 'WORKER_FAILED':
      return '重新连接浏览器';
    case 'SLOTS_UNKNOWN':
      return '查看标签状态';
    default:
      return '';
  }
});
function openPicker() {
  if (props.targetUrl?.trim()) return search();
  const retry = props.connection === 'DISCONNECTED' || props.connection === 'WORKER_FAILED';
  return search(retry || props.connection === 'NEEDS_START', retry);
}
defineExpose({ openPicker });
const reasons: Record<string, string> = {
  NEEDS_START: '浏览器尚未连接。',
  UNCONFIGURED: '这个项目还没有配置本机 Runner 浏览器。请先配置项目的测试环境和 Chrome 连接。',
  SESSION_CONFIG_MISMATCH: '当前连接与本项目的测试环境不一致，请核对项目浏览器配置。',
  STARTING: '正在建立连接，完成后会自动列出匹配标签。',
  WAITING_FOR_BROWSER_APPROVAL: '正在等待 Chrome 授权。允许这次连接后会自动列出标签。',
  PORT_OCCUPIED: '本机连接端口已被占用，请核对项目的浏览器配置。',
  SLOTS_UNKNOWN: '浏览器已连接，暂时无法核对标签占用情况，请重新检索。',
  STALE_OR_FOREIGN_SESSION: '原会话已失效或不属于当前 Runner，请核对本机浏览器服务。',
};
let generation = 0,
  timer: ReturnType<typeof setTimeout> | undefined;
const endpoint = (action = '', choose = false) => {
  const params = new URLSearchParams();
  if (props.queue) params.set('queue', props.queue);
  if (choose) params.set('choose', 'true');
  if (choose && searchedUrl) params.set('target_url', searchedUrl);
  return (
    '/api/projects/' +
    encodeURIComponent(props.project) +
    '/browser' +
    action +
    (params.size ? '?' + params : '')
  );
};
function close() {
  generation++;
  clearTimeout(timer);
  if (picker.value?.open) picker.value.close();
  busy.value = false;
}
onUnmounted(close);
async function scan(id: number) {
  if (id !== generation) return;
  try {
    const data = await api<Result>(endpoint('', true));
    if (id !== generation) return;
    status.value = data.connection;
    environment.value = data.environment || '';
    execution.value = data.execution;
    rows.value = data.candidates || [];
    const current = new Set(data.slots.map((s) => s.target));
    chosen.value = rows.value
      .filter((r) => current.has(r.target) && !r.occupied)
      .map((r) => r.target)
      .slice(0, maximum);
    const selectable = rows.value.filter((r) => !r.occupied);
    if (!chosen.value.length && selectable.length === 1) chosen.value = [selectable[0].target];
    if (waiting.value) timer = setTimeout(() => void scan(id), 1800);
  } catch (e) {
    if (id === generation) note.value = (e as Error).message;
  } finally {
    if (id === generation) busy.value = false;
  }
}
async function search(connect = false, reconnect = false) {
  clearTimeout(timer);
  const id = ++generation;
  if (!picker.value?.open) picker.value?.showModal();
  busy.value = true;
  note.value = '';
  status.value = '';
  environment.value = '';
  execution.value = undefined;
  searchedUrl = props.targetUrl?.trim() || '';
  rows.value = [];
  chosen.value = [];
  try {
    if (!connect) {
      await scan(id);
      return;
    }
    const data = await api<{ connection: string }>(endpoint('/connect'), 'POST', {
      reconnect,
      target_url: searchedUrl,
    });
    if (id !== generation) return;
    status.value = data.connection;
    if (ready.value || waiting.value || disconnected.value) await scan(id);
  } catch (e) {
    if (id === generation) note.value = (e as Error).message;
  } finally {
    if (id === generation) busy.value = false;
  }
}
function select(target: string) {
  if (chosen.value.includes(target)) chosen.value = chosen.value.filter((x) => x !== target);
  else if (chosen.value.length < maximum) chosen.value = [...chosen.value, target];
}
async function bind() {
  busy.value = true;
  note.value = '';
  const id = generation;
  try {
    const tabs = chosen.value.map((target) => ({
      target,
      selection: rows.value.find((r) => r.target === target)!.selection,
    }));
    await api(endpoint('/tabs'), 'POST', {
      tabs,
      target_url: searchedUrl,
      ...(execution.value?.confirmation_required
        ? { confirmation: { confirmed: true, plan_hash: execution.value.plan_hash } }
        : {}),
    });
    if (id === generation) {
      close();
      emit('updated');
    }
  } catch (e) {
    if (id === generation) note.value = (e as Error).message;
  } finally {
    if (id === generation) busy.value = false;
  }
}
</script>

<template>
  <div class="browser-tab-picker">
    <button v-if="action" type="button" class="button" aria-haspopup="dialog" @click="openPicker">
      {{ action }}
    </button>
    <dialog
      ref="picker"
      aria-label="选择浏览器标签"
      class="browser-choices"
      @cancel.prevent="close"
    >
      <header>
        <h3>选择浏览器标签</h3>
        <button type="button" class="button" @click="close">关闭</button>
      </header>
      <p v-if="environment" class="quiet">
        目标环境 <code>{{ environment }}</code>
      </p>
      <p v-if="note" role="alert">{{ note }}</p>
      <p v-if="busy && !rows.length" role="status">正在检索…</p>
      <template v-else-if="ready">
        <p v-if="!rows.length">
          没有找到这个站点的标签。请在 Chrome 打开对应页面，再点「重新检索」。
        </p>
        <p v-else class="quiet">
          {{ rows.length }} 个匹配标签，请核对网址后确认绑定。
          {{ queue ? '本批最多选 3 个' : '本项目最多选 3 个' }}
        </p>
        <label v-for="r in rows" :key="r.target" class="browser-choice">
          <input
            type="checkbox"
            :checked="chosen.includes(r.target)"
            :disabled="
              busy ||
              r.occupied ||
              (chosen.length >= maximum && !chosen.includes(r.target))
            "
            @change="select(r.target)"
          />
          <span
            ><strong>{{ r.title }}</strong
            ><small>标签 {{ r.target.slice(-6) }} · {{ r.occupied ? '已连接' : '空闲' }}</small
            ><code>{{ r.url }}</code></span
          >
        </label>
        <p v-if="active" class="quiet">本批调度器正在运行，结束后可更换标签。</p>
        <div v-if="execution?.confirmation_required && chosen.length" class="dispatch-confirm">
          <p>本批将使用 <code>{{ execution.start_url }}</code>，确认后会自动执行。</p>
          <ul>
            <template v-for="(count, operation) in execution.limits" :key="operation">
              <li v-if="count">{{ operationNames[operation] }}，最多 {{ count }} 次</li>
            </template>
          </ul>
        </div>
      </template>
      <p v-else-if="disconnected">浏览器连接已断开。重新连接可能需要在 Chrome 确认一次授权。</p>
      <p v-else-if="status" role="status">
        {{ reasons[status] || '当前连接不可用（' + status + '）。请核对本机 Runner 浏览器服务。' }}
      </p>
      <footer>
        <button
          v-if="ready && rows.length"
          class="button"
          type="button"
          :disabled="active || busy || !chosen.length"
          @click="bind"
        >
          {{ execution?.confirmation_required ? '确认绑定并执行' : '确认绑定' }}{{ chosen.length ? '（' + chosen.length + '）' : '' }}
        </button>
        <button
          v-if="disconnected || status === 'NEEDS_START'"
          type="button"
          class="button"
          :disabled="busy"
          @click="search(true, disconnected)"
        >
          {{ disconnected ? '重新连接浏览器' : '连接浏览器' }}
        </button>
        <button
          v-else-if="!waiting"
          type="button"
          class="button"
          :disabled="busy"
          @click="search()"
        >
          重新检索
        </button>
      </footer>
    </dialog>
  </div>
</template>
