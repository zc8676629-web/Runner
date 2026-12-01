<script setup lang="ts">
import WorkbenchIcon from './WorkbenchIcon.vue';
import ToolbarActions from './ToolbarActions.vue';
import { computed, ref, watch } from 'vue';
import BatchResults from './BatchResults.vue';
import { api, type BatchCaseResults, type Queue } from './api';

type CountField = 'passed' | 'failed';
type Context = {
  confirmed: boolean;
  features: string[];
  period: { start: string; end: string };
  datePrecision: 'day' | 'minute';
  execution: {
    passed: number | null;
    failed: number | null;
    caseFields?: CountField[];
    batch?: string;
    source?: string;
  };
};
type Options = {
  caseCounts: Record<CountField, number> | null;
  revision: string;
  bugParentUrl: string;
  optimizationParentUrl: string;
  featureOptions: string[];
  context?: Context;
  suggestedStart?: string;
  optimizationCount?: number;
};
type Preview = {
  items: { id: string; title: string; state: string }[];
  source: 'gitee' | 'workbench';
  preview: string;
  revision: string;
  selected?: string[] | null;
  configured: boolean;
};
type Result = { revision: string; context: Context; bugCount: number; optimizationCount: number };

const props = defineProps<{
  project: string;
  name: string;
  revision?: string | null;
  queues: Queue[];
  queue?: string;
}>();
const panel = ref<HTMLDialogElement>();
const previewPanel = ref<HTMLDialogElement>();
const preview = ref<Preview>();
const previewError = ref('');
const previewLoading = ref(false);
const selectedStates = ref<string[]>([]);
const states = computed(() => [...new Set(preview.value?.items.map((item) => item.state) || [])]);
const included = computed(
  () =>
    preview.value?.items.filter((item) => selectedStates.value.includes(item.state)).length || 0,
);
const apiPath = computed(() => '/api/projects/' + encodeURIComponent(props.project) + '/report');
const revision = ref('');
const current = computed(() => revision.value || props.revision);
const loadedRevision = ref<string | null>();

watch(
  () => props.revision,
  () => {
    revision.value = '';
  },
);
const options = ref<Options>();
const optimization = ref('');
const features = ref('');
const start = ref('');
const end = ref('');
const precision = ref<Context['datePrecision']>('minute');
const passed = ref<number | string>('');
const failed = ref<number | string>('');
const executionBatch = ref('');
const caseFields = ref<CountField[]>([]);
const confirmed = ref(false);
const busy = ref(false);
const preparing = ref(false);
const error = ref('');
const formError = ref('');
const notice = ref('');
const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone;

function dateInput(value: string | Date) {
  const date = new Date(value);
  if (!Number.isFinite(+date)) return '';
  return new Date(+date - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

function withOffset(value: string) {
  const offset = -new Date(value).getTimezoneOffset();
  const sign = offset < 0 ? '-' : '+';
  const hours = String(Math.floor(Math.abs(offset) / 60)).padStart(2, '0');
  const minutes = String(Math.abs(offset) % 60).padStart(2, '0');
  return value + ':00' + sign + hours + ':' + minutes;
}

async function prepare() {
  if (preparing.value || busy.value) return;
  preparing.value = true;
  options.value = undefined;
  formError.value = '';
  error.value = '';
  notice.value = '';
  confirmed.value = false;
  end.value = dateInput(new Date());
  passed.value = '';
  failed.value = '';
  executionBatch.value = '';
  precision.value = 'minute';
  previewPanel.value?.close();
  panel.value?.showModal();
  try {
    options.value = await api<Options>(apiPath.value + '/options?prepare=true');
    const data = options.value;
    optimization.value = data.optimizationParentUrl;
    features.value = data.context?.features.join('\n') || data.featureOptions.join('\n');
    start.value = dateInput(data.context?.period.start || data.suggestedStart || '');
    const saved = data.context?.execution;
    executionBatch.value = saved?.batch ?? '';
    caseFields.value =
      saved?.caseFields ?? (data.caseCounts && !executionBatch.value ? ['passed', 'failed'] : []);
    passed.value = caseFields.value.includes('passed')
      ? (data.caseCounts?.passed ?? '')
      : (saved?.passed ?? '');
    failed.value = caseFields.value.includes('failed')
      ? (data.caseCounts?.failed ?? '')
      : (saved?.failed ?? '');
    if (data.context) {
      end.value = dateInput(data.context.period.end);
      precision.value = data.context.datePrecision || 'minute';
    }
  } catch (failure) {
    formError.value = (failure as Error).message;
  } finally {
    preparing.value = false;
  }
}

function useCaseCounts() {
  const counts = options.value?.caseCounts;
  if (!counts) return;
  executionBatch.value = '';
  caseFields.value = ['passed', 'failed'];
  passed.value = counts.passed;
  failed.value = counts.failed;
}

function editCount(field: CountField) {
  executionBatch.value = '';
  caseFields.value = caseFields.value.filter((key) => key !== field);
}

function useBatchResults(data: BatchCaseResults) {
  caseFields.value = [];
  executionBatch.value = data.batch;
  passed.value = data.counts.PASS;
  failed.value = data.counts.FAIL;
}

function close() {
  if (!busy.value) panel.value?.close();
}

async function saveSettings() {
  if (busy.value || preparing.value || !confirmed.value) return;
  busy.value = true;
  formError.value = '';
  try {
    await api(apiPath.value + '/settings', 'PUT', {
      optimizationParentUrl: optimization.value,
      context: {
        confirmed: true,
        features: features.value
          .split('\n')
          .map((value) => value.trim())
          .filter(Boolean),
        period: { start: withOffset(start.value), end: withOffset(end.value) },
        datePrecision: precision.value,
        execution: {
          passed: passed.value === '' ? null : Number(passed.value),
          failed: failed.value === '' ? null : Number(failed.value),
          batch: executionBatch.value || undefined,
          caseFields: caseFields.value,
        },
      },
    });
    panel.value?.close();
    notice.value = '报告配置已保存';
  } catch (failure) {
    formError.value = (failure as Error).message;
  } finally {
    busy.value = false;
  }
}

async function openPreview() {
  if (busy.value || previewLoading.value) return;
  previewLoading.value = true;
  previewError.value = '';
  preview.value = undefined;
  if (!previewPanel.value?.open) previewPanel.value?.showModal();
  try {
    const data = await api<Preview>(apiPath.value + '/preview');
    preview.value = data;
    selectedStates.value = data.selected
      ? states.value.filter((state) => data.selected?.includes(state))
      : states.value;
  } catch (failure) {
    previewError.value = (failure as Error).message;
  } finally {
    previewLoading.value = false;
  }
}

async function generate() {
  if (busy.value || previewLoading.value || !preview.value?.configured) return;
  busy.value = true;
  previewError.value = '';
  error.value = '';
  notice.value = '';
  try {
    const result = await api<Result>(apiPath.value + '/generate', 'POST', {
      base: preview.value.revision,
      mode: 'configured',
      timezone,
      preview: preview.value.preview,
      states: selectedStates.value,
    });
    revision.value = result.revision;
    previewPanel.value?.close();
    notice.value = `报告已保存到当前项目 · ${result.bugCount} 条 Bug · ${result.optimizationCount} 条待优化项`;
  } catch (failure) {
    previewError.value = (failure as Error).message;
  } finally {
    busy.value = false;
  }
}

function closePreview() {
  if (!busy.value) previewPanel.value?.close();
}

async function copySummary() {
  error.value = '';
  try {
    const data = await api<Options>(apiPath.value + '/options');
    const context = data.context;
    if (!context) throw new Error('当前报告还没有已确认的测试信息');
    const date = (value: string) =>
      context.datePrecision === 'day' ? value.slice(0, 10) : value.slice(0, 16).replace('T', ' ');
    const count = (value?: number | null) => (value == null ? '未提供' : value + ' 条');
    const text = [
      `【测试报告】${props.name}测试结果`,
      '',
      `本次对${props.name}进行了测试，主要覆盖${context.features.join('、')}`,
      '',
      `- 测试周期为${date(context.period.start)}至${date(context.period.end)}`,
      `- 用例通过 ${count(context.execution?.passed)}，未通过 ${count(context.execution?.failed)}，待优化项 ${count(data.optimizationCount)}。问题详情见报告的 Bug 记录`,
      `- 测试用例见 Runner 工作台的「${props.name} → 测试用例」`,
      `- 测试报告见 Runner 工作台的「${props.name} → 测试报告」`,
    ].join('\n');
    await navigator.clipboard.writeText(text);
    notice.value = '已复制报告说明';
  } catch (failure) {
    error.value = (failure as Error).message;
  }
}
</script>

<template>
  <section class="report-page workspace-view" aria-label="项目测试报告">
    <div class="bench-sheet compact project-document-bar" :class="{ 'report-start': !current }">
      <h1>测试报告</h1>
      <progress
        v-if="current && current !== loadedRevision"
        class="report-load-progress"
        aria-label="正在读取测试报告"
      ></progress>
      <ToolbarActions label="更多操作">
        <template #primary>
          <button type="button" class="button primary" :disabled="busy" @click="openPreview">
            <WorkbenchIcon :name="current ? 'refresh' : 'reports'" />
            {{ current ? '更新报告' : '生成测试报告' }}
          </button>
        </template>
        <button type="button" class="button" :disabled="busy" @click="prepare">
          <WorkbenchIcon name="settings" />报告配置
        </button>
        <template v-if="current">
          <a
            class="button"
            :href="'/api/projects/' + encodeURIComponent(project) + '/documents/reports/export'"
            download
            ><WorkbenchIcon name="download" />导出 HTML</a
          >
          <button type="button" class="button" @click="copySummary">
            <WorkbenchIcon name="copy" />复制报告说明
          </button>
        </template>
      </ToolbarActions>
      <p v-if="notice && !busy" role="status">{{ notice }}</p>
      <p v-if="error" role="alert">{{ error }}</p>
      <p v-else-if="!current && !busy" class="quiet">本项目还没有测试报告。</p>
    </div>

    <iframe
      v-if="current"
      :key="current"
      class="casebook-frame"
      :title="name + ' · 测试报告'"
      :src="apiPath"
      @load="loadedRevision = current"
    ></iframe>

    <dialog
      ref="previewPanel"
      class="report-dialog report-review"
      aria-labelledby="report-preview-title"
      @cancel.prevent="closePreview"
    >
      <div class="report-review-heading">
        <h2 id="report-preview-title">核对报告缺陷</h2>
        <button
          type="button"
          class="report-review-close"
          aria-label="关闭"
          title="关闭"
          :disabled="busy"
          @click="closePreview"
        >
          <span aria-hidden="true">×</span>
        </button>
      </div>
      <p v-if="previewLoading" role="status">正在读取当前项目缺陷…</p>
      <p v-if="busy" role="status">正在生成并保存报告…</p>
      <p v-if="previewError" role="alert">{{ previewError }}</p>
      <button
        v-if="previewError && !previewLoading && !busy"
        type="button"
        class="button"
        @click="openPreview"
      >
        重新读取
      </button>
      <template v-if="preview && !previewLoading">
        <p class="quiet">{{ preview.source === 'gitee' ? '来源为 Gitee' : '来源为本地工作台' }}</p>
        <div
          v-if="states.length"
          class="report-statuses"
          role="group"
          aria-labelledby="report-state-label"
        >
          <span id="report-state-label">纳入状态</span>
          <label v-for="state in states" :key="state">
            <input v-model="selectedStates" type="checkbox" :value="state" :disabled="busy" />
            {{ state }}
          </label>
        </div>
        <div v-if="preview.items.length" class="report-bug-preview">
          <table>
            <thead>
              <tr>
                <th>Bug 标题</th>
                <th>状态</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="item in preview.items"
                :key="item.id"
                :class="{ excluded: !selectedStates.includes(item.state) }"
              >
                <td>{{ item.title }}</td>
                <td>{{ item.state }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else class="quiet">当前没有可纳入报告的缺陷。</p>
        <div class="report-review-footer">
          <div class="report-included">
            <span aria-live="polite"
              >将纳入 <strong>{{ included }}</strong> 条缺陷</span
            >
            <small v-if="!preview.configured">请先保存本项目的报告配置。</small>
          </div>
          <div class="section-actions">
            <button v-if="!preview.configured" type="button" class="button" @click="prepare">
              报告配置
            </button>
            <button
              type="button"
              class="button primary"
              :disabled="busy || !preview.configured"
              @click="generate"
            >
              确认并生成
            </button>
          </div>
        </div>
      </template>
    </dialog>

    <dialog
      ref="panel"
      class="report-dialog"
      aria-labelledby="report-dialog-title"
      @cancel.prevent="close"
    >
      <div class="project-document-bar">
        <h2 id="report-dialog-title">报告配置</h2>
        <button type="button" class="button" :disabled="busy" @click="close">关闭</button>
      </div>
      <p v-if="preparing" role="status">正在读取项目来源和测试周期…</p>
      <p v-if="formError" role="alert">{{ formError }}</p>
      <form v-if="options" class="report-form" @submit.prevent="saveSettings">
        <div class="field">
          <strong>缺陷来源</strong>
          <a v-if="options.bugParentUrl" :href="options.bugParentUrl" target="_blank" rel="noopener noreferrer">
            {{ options.bugParentUrl }}
          </a>
          <span v-else>本地工作台</span>
        </div>
        <label v-if="options.bugParentUrl" class="field"
          >待优化项 Gitee 父链接（选填）
          <input v-model.trim="optimization" type="url" maxlength="500" />
        </label>
        <label class="field"
          >本轮测试功能（每行一项）
          <textarea v-model="features" rows="5" required></textarea>
        </label>
        <div class="report-form-grid">
          <label class="field"
            >开始时间<input v-model="start" type="datetime-local" required
          /></label>
          <label class="field"
            >结束时间<input v-model="end" type="datetime-local" required
          /></label>
          <label class="field"
            >日期显示
            <select v-model="precision">
              <option value="minute">精确到分钟</option>
              <option value="day">只显示日期</option>
            </select>
          </label>
        </div>
        <div v-if="queues.length" class="batch-results">
          <BatchResults
            :project="project"
            :queues="queues"
            :initial="executionBatch || queue"
            mode="report"
            @adopted="useBatchResults"
          />
          <template v-if="executionBatch">
            <span class="quiet">{{
              queues.find((item) => item.id === executionBatch)?.title || '已关联执行批次'
            }}</span>
            <button type="button" class="button" @click="executionBatch = ''">改为手填</button>
          </template>
        </div>
        <div class="report-form-grid">
          <label class="field"
            >通过用例数<input
              v-model="passed"
              @input="editCount('passed')"
              type="number"
              min="0"
              step="1"
              placeholder="未提供"
          /></label>
          <label class="field"
            >未通过用例数<input
              v-model="failed"
              @input="editCount('failed')"
              type="number"
              min="0"
              step="1"
              placeholder="未提供"
          /></label>
        </div>
        <button
          v-if="options.caseCounts && caseFields.length < 2"
          type="button"
          class="button"
          @click="useCaseCounts"
        >
          恢复用例页统计
        </button>
        <div class="section-actions">
          <label
            ><input v-model="confirmed" type="checkbox" required />
            确认当前项目、本轮测试范围和周期</label
          >
          <button type="submit" class="button primary" :disabled="busy || !confirmed">
            {{ busy ? '正在保存…' : '保存配置' }}
          </button>
        </div>
      </form>
    </dialog>
  </section>
</template>
