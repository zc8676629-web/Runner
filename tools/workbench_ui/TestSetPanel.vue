<script setup lang="ts">
import { ref, watch } from 'vue';
import { api } from './api';

type Approval = { start_url: string; plan_hash: string; limits: Record<string, number> };
type Test = {
  id: string;
  title: string;
  execution_count: number;
  pending_binding?: boolean;
  approval?: Approval;
  target_error?: string;
  queue_status?: 'ready' | 'running' | 'blocked';
  queue_task?: string;
  can_cancel?: boolean;
  last_task?: string;
};
type Route = { steps?: string[]; expected?: string[]; evidence?: string; error?: string };
const props = defineProps<{ project: string; queue: string; version?: number; queueVersion?: number }>();
const emit = defineEmits<{ queued: [queue: string]; cancelled: [] }>();
const items = ref<Test[]>();
const routes = ref<Record<string, Route>>({});
const pending = ref('');
const error = ref('');
const notice = ref('');
const confirming = ref<Test>();
const confirmationDialog = ref<HTMLDialogElement>();
const operationLabels: Record<string, string> = {
  create: '新建',
  update: '发送消息或修改',
  delete: '删除',
  upload: '上传',
  ppt: '生成 PPT',
  feedback: '发送反馈',
};
const base = `/api/projects/${encodeURIComponent(props.project)}/test-set`;
let sequence = 0;

async function refresh() {
  const current = ++sequence;
  try {
    const result = await api<Test[]>(base);
    if (current === sequence) items.value = result;
  } catch (problem) {
    if (current === sequence) error.value = (problem as Error).message;
  }
}

async function readRoute(item: Test) {
  routes.value[item.id] = {};
  try {
    routes.value[item.id] = await api<Route>(`${base}/${encodeURIComponent(item.id)}/route`);
  } catch (problem) {
    routes.value[item.id] = { error: (problem as Error).message };
  }
}

function onRouteToggle(item: Test, event: Event) {
  if ((event.currentTarget as HTMLDetailsElement).open && !routes.value[item.id])
    void readRoute(item);
}

async function requestEnqueue(item: Test) {
  pending.value = item.id;
  error.value = '';
  await refresh();
  pending.value = '';
  if (error.value) return;
  const current = items.value?.find(({ id }) => id === item.id);
  if (!current || current.queue_status) return;
  if (current.target_error) {
    error.value = current.target_error;
  } else if (current.approval) {
    confirming.value = current;
    confirmationDialog.value?.showModal();
  } else {
    void enqueue(current);
  }
}

function confirmEnqueue() {
  const item = confirming.value;
  confirmationDialog.value?.close();
  if (item) void enqueue(item, item.approval);
}

async function enqueue(item: Test, approval?: Approval) {
  pending.value = item.id;
  error.value = '';
  notice.value = '';
  try {
    const response = await api<{ queue?: string; approval?: Approval }>(
      `${base}/${encodeURIComponent(item.id)}/enqueue`,
      'POST',
      {
        queue: props.queue || null,
        ...(item.last_task ? { repeat_after: item.last_task } : {}),
        ...(approval ? { confirmation: { confirmed: true, plan_hash: approval.plan_hash } } : {}),
      },
    );
    if (response.approval) {
      confirming.value = { ...item, approval: response.approval };
      confirmationDialog.value?.showModal();
      return;
    }
    if (!response.queue) throw new Error('未能确认入队，请刷新测试集核对。');
    notice.value = '已入队，有空闲标签页时会自动派发。';
    emit('queued', response.queue);
  } catch (problem) {
    error.value = (problem as Error).message;
  } finally {
    pending.value = '';
    await refresh();
  }
}

async function cancel(item: Test) {
  pending.value = item.id;
  error.value = '';
  notice.value = '';
  try {
    await api(`${base}/${encodeURIComponent(item.id)}/cancel`, 'POST', {
      task: item.queue_task || item.id,
    });
    notice.value = '已取消执行，可重新入队。';
    emit('cancelled');
  } catch (problem) {
    error.value = (problem as Error).message;
  } finally {
    await refresh();
    pending.value = '';
  }
}

watch([() => props.version, () => props.queueVersion], refresh, { immediate: true });
</script>

<template>
  <section class="dispatch-section test-set" aria-label="测试集">
    <header class="dispatch-section-head">
      <h2>测试集</h2>
      <span v-if="items?.length" class="quiet">{{ items.length }} 条</span>
    </header>
    <ul v-if="items?.length" class="test-set-list">
      <li v-for="item in items" :key="item.id" class="dispatch-item">
        <details class="test-route" @toggle="onRouteToggle(item, $event)">
          <summary class="dispatch-route-summary">
            <span>{{ item.title }}</span>
          </summary>
          <div class="test-route-steps">
            <template v-if="routes[item.id]?.steps">
              <p class="quiet">共 {{ routes[item.id]?.steps?.length }} 步</p>
              <ol>
                <li v-for="(step, index) in routes[item.id]?.steps" :key="index">{{ step }}</li>
              </ol>
              <template v-if="routes[item.id]?.expected?.length">
                <p class="quiet">预期结果</p>
                <ul>
                  <li v-for="expected in routes[item.id]?.expected" :key="expected">
                    {{ expected }}
                  </li>
                </ul>
              </template>
              <p v-if="routes[item.id]?.evidence">{{ routes[item.id]?.evidence }}</p>
            </template>
            <template v-else-if="routes[item.id]?.error">
              <p class="bench-error" role="alert">{{ routes[item.id]?.error }}</p>
              <button class="button" type="button" @click="readRoute(item)">重试</button>
            </template>
            <p v-else class="quiet" role="status">正在读取路线…</p>
          </div>
        </details>
        <span class="test-execution-count quiet">执行次数 {{ item.execution_count }}</span>
        <div v-if="item.queue_status" class="test-queue-actions">
          <span class="quiet">{{
            { ready: '在队列中', running: '执行中', blocked: '需处理' }[item.queue_status]
          }}</span>
          <button
            v-if="item.can_cancel"
            class="button"
            type="button"
            :disabled="Boolean(pending)"
            @click="cancel(item)"
          >
            {{ pending === item.id ? '处理中…' : '取消' }}
          </button>
        </div>
        <span v-else-if="item.pending_binding" class="quiet">路线草稿</span>
        <button
          v-else
          class="button"
          type="button"
          :disabled="Boolean(pending)"
          @click="requestEnqueue(item)"
        >
          {{ pending === item.id ? '处理中…' : '入队' }}
        </button>
      </li>
    </ul>
    <p v-else-if="items" class="quiet">测试集为空。</p>
    <p v-else-if="!error" class="quiet">正在读取测试集…</p>
    <p v-if="error" class="bench-error" role="alert">{{ error }}</p>
    <p v-if="notice" class="quiet" role="status">{{ notice }}</p>
    <dialog
      ref="confirmationDialog"
      class="browser-picker"
      aria-labelledby="test-confirmation-title"
      @close="confirming = undefined"
    >
      <template v-if="confirming?.approval">
        <h2 id="test-confirmation-title">{{ confirming.last_task ? '确认本次复跑' : '确认线上执行' }}</h2>
        <p>{{ confirming.title }}</p>
        <p>
          <code>{{ confirming.approval.start_url }}</code>
        </p>
        <ul>
          <template v-for="(limit, operation) in confirming.approval.limits" :key="operation">
            <li v-if="limit">{{ operationLabels[operation] }}，最多 {{ limit }} 次</li>
          </template>
        </ul>
        <p>入队后，有空闲的目标标签时会自动执行。</p>
        <div class="section-actions">
          <button class="button" type="button" @click="confirmationDialog?.close()">取消</button>
          <button class="button primary" type="button" @click="confirmEnqueue">确认并入队</button>
        </div>
      </template>
    </dialog>
  </section>
</template>

<style scoped>
.test-set-list {
  max-block-size: 16rem;
  margin: 0;
  padding: 0;
  overflow: auto;
  list-style: none;
}
.test-set-list:has(details[open]) {
  max-block-size: none;
}
.test-set-list > .dispatch-item {
  grid-template-columns: minmax(0, 1fr) max-content max-content;
}
.test-execution-count {
  display: flex;
  align-items: center;
  min-block-size: var(--workspace-control-min);
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}
.test-route {
  min-width: 0;
}
.test-queue-actions {
  display: flex;
  gap: 6px;
  align-items: center;
  white-space: nowrap;
}
.test-route-steps {
  padding: 2px 0 6px 18px;
}
.test-route-steps ol {
  margin: 6px 0 0;
  padding-inline-start: 20px;
  line-height: 1.7;
}
</style>
