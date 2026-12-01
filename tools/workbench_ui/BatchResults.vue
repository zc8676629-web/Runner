<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { api, type BatchCaseResults, type Queue } from './api';

const props = defineProps<{
  project: string;
  queues: Queue[];
  initial?: string;
  autoOpen?: boolean;
  showTrigger?: boolean;
  triggerTarget?: HTMLElement;
  mode: 'write' | 'report';
  beforeWrite?: () => boolean;
}>();
const emit = defineEmits<{ saved: [count: number]; adopted: [data: BatchCaseResults] }>();
const labels = {
  PASS: '通过',
  FAIL: '未通过',
};
const panel = ref<HTMLDialogElement>();
const queue = ref('');
const data = ref<BatchCaseResults>();
const updating = ref(false);
const reading = ref(false);
const filter = ref<keyof typeof labels>();
const chosen = ref<string[]>([]);
const error = ref('');
const notice = ref('');
let request = 0;
const endpoint = computed(
  () =>
    `/api/projects/${encodeURIComponent(props.project)}/queues/${encodeURIComponent(queue.value)}/case-results`,
);
const rows = computed(
  () =>
    data.value?.rows.filter((row) =>
      filter.value
        ? row.outcome === filter.value
        : row.outcome === 'PASS' || row.outcome === 'FAIL',
    ) ?? [],
);
const writable = (row: BatchCaseResults['rows'][number]) =>
  (row.outcome === 'PASS' || row.outcome === 'FAIL') && row.current !== row.outcome.toLowerCase();

async function readResults() {
  const serial = ++request;
  data.value = undefined;
  chosen.value = [];
  filter.value = undefined;
  error.value = '';
  reading.value = Boolean(queue.value);
  if (!queue.value) return;
  try {
    const result = await api<BatchCaseResults>(endpoint.value);
    if (serial !== request) return;
    data.value = result;
    chosen.value = result.rows.filter((row) => writable(row) && !row.current).map((row) => row.id);
  } catch (failure) {
    if (serial === request) error.value = (failure as Error).message;
  } finally {
    if (serial === request) reading.value = false;
  }
}

function open() {
  notice.value = '';
  queue.value =
    props.queues.find((item) => item.id === props.initial)?.id ?? props.queues[0]?.id ?? '';
  panel.value?.showModal();
  void readResults();
}

onMounted(() => {
  if (props.autoOpen && props.queues.some((item) => item.id === props.initial)) open();
});

function close() {
  if (!updating.value) panel.value?.close();
}

function caseLink(key: string) {
  const query = new URLSearchParams({ project: props.project, tab: 'cases', case: key });
  return '/?' + query;
}

async function apply() {
  if (!data.value || !chosen.value.length || updating.value) return;
  if (props.beforeWrite?.() === false) {
    error.value = '请先关闭预览并保存用例编辑器中未保存的修改。';
    return;
  }
  updating.value = true;
  error.value = '';
  try {
    const result = await api<{ updated: number }>(endpoint.value, 'POST', {
      snapshot: data.value.snapshot,
      cases: chosen.value,
    });
    emit('saved', result.updated);
    notice.value = `已回填 ${result.updated} 条用例结果`;
    panel.value?.close();
  } catch (failure) {
    error.value = (failure as Error).message;
  } finally {
    updating.value = false;
  }
}

function adopt() {
  if (!data.value) return;
  emit('adopted', data.value);
  close();
}
</script>

<template>
  <div class="batch-results">
    <Teleport v-if="showTrigger ?? true" :to="triggerTarget ?? 'body'" :disabled="!triggerTarget">
      <button type="button" class="button runner-batch-trigger" @click="open">
        {{ mode === 'write' ? '按批次回填结果' : '从执行批次取数' }}
      </button>
      <span v-if="notice" class="quiet runner-batch-notice" role="status">{{ notice }}</span>
    </Teleport>
    <dialog ref="panel" class="report-dialog" aria-label="批次用例结果" @cancel.prevent="close">
      <header class="project-document-bar">
        <h2>批次用例结果</h2>
        <button type="button" class="button" :disabled="updating" @click="close">关闭</button>
      </header>
      <label class="field batch-result-picker">
        执行批次
        <select v-model="queue" :disabled="updating" @change="readResults">
          <option value="" disabled>请选择批次</option>
          <option v-for="item in queues" :key="item.id" :value="item.id">{{ item.title }}</option>
        </select>
      </label>
      <p v-if="!queues.length" class="quiet">当前项目还没有关联执行批次。</p>
      <p v-if="reading" role="status">正在读取逐条用例结果…</p>
      <p v-if="error" role="alert">{{ error }}</p>
      <template v-if="data">
        <div class="batch-result-counts" aria-label="批次用例统计">
          <button
            v-for="(label, key) in labels"
            :key="key"
            type="button"
            class="button"
            :aria-pressed="filter === key"
            :disabled="updating || !data.counts[key]"
            @click="filter = filter === key ? undefined : key"
          >
            {{ label }} {{ data.counts[key] }}
          </button>
        </div>
        <p v-if="mode === 'write' && rows.length" class="quiet">已有结果需手动勾选后覆盖。</p>
        <div v-if="rows.length" class="report-bug-preview batch-verdicts">
          <table>
            <thead>
              <tr>
                <th v-if="mode === 'write'">回填</th>
                <th>用例</th>
                <th>本批结果</th>
                <th>已保存结果</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in rows" :key="row.id">
                <td v-if="mode === 'write'">
                  <input
                    v-if="writable(row)"
                    v-model="chosen"
                    type="checkbox"
                    :value="row.id"
                    :aria-label="`回填 ${row.code}`"
                    :disabled="updating"
                  />
                </td>
                <td>
                  <a
                    class="batch-case-link"
                    :href="caseLink(row.id)"
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    <span class="batch-case-code">{{ row.code }}</span>
                    {{ row.title }}
                  </a>
                </td>
                <td>{{ row.outcome === 'PASS' ? labels.PASS : labels.FAIL }}</td>
                <td>
                  {{
                    row.current === 'pass' ? '通过' : row.current === 'fail' ? '未通过' : '未标记'
                  }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else class="quiet">本批暂无已判定的用例结果。</p>
        <div class="section-actions">
          <button
            v-if="mode === 'write'"
            type="button"
            class="button primary"
            :disabled="!chosen.length || updating"
            @click="apply"
          >
            {{ updating ? '正在保存…' : `回填所选 ${chosen.length} 条` }}
          </button>
          <button v-else type="button" class="button primary" @click="adopt">采用该批次统计</button>
        </div>
      </template>
    </dialog>
  </div>
</template>

<style scoped>
.batch-verdicts th {
  white-space: nowrap;
}
.batch-case-link {
  color: var(--ink);
  text-decoration: none;
  overflow-wrap: anywhere;
}
.batch-case-link:hover {
  color: var(--accent);
}
.batch-case-code {
  color: var(--quiet);
  white-space: nowrap;
}
@media (max-width: 600px) {
  .batch-verdicts :is(td, th) {
    padding: 6px;
    font-size: 12px;
  }
  .batch-verdicts th {
    font-size: 11px;
  }
}
</style>
