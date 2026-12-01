<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import BugBody from './BugBody.vue';
import BugDiagnostics from './BugDiagnostics.vue';
import BugDocument from './BugDocument.vue';
import {
  api,
  priorities,
  submissionStates,
  submitSavedBug,
  type Bug,
  type Project,
  type ProjectMember,
  type SubmissionState,
} from './api';

const props = defineProps<{
  project: Project;
  bug: Bug;
  label: string;
  members: ProjectMember[];
  memberStatus: 'idle' | 'loading' | 'ready' | 'error';
}>();
const emit = defineEmits<{
  saved: [bug: Bug, justSubmitted?: boolean];
  dirty: [dirty: boolean];
  source: [];
  'load-members': [];
}>();
const form = ref({ ...props.bug.draft });
// 标题允许视觉折行，复制多行文字时仍保存为一行。
const draftTitle = computed({
  get: () => form.value.title,
  set: (value: string) => (form.value.title = value.replace(/[\r\n]+/g, ' ')),
});
const accepted = ref({ ...props.bug.draft });
const revision = ref(props.bug.revision);
const referenceVersion = ref(props.bug.diagnostics.reference_version ?? '');
const stale = ref(false);
const saving = ref(false);
const error = ref('');
const notice = ref('');
const pendingAction = ref('');
const assignee = ref('');
const priority = ref<number | null>(null);
const submissionState = ref<SubmissionState>('todo');
const assignment = computed(() => ({ assignee: assignee.value, priority: priority.value }));

const dirty = computed(
  () => form.value.title !== accepted.value.title || form.value.body !== accepted.value.body,
);
const hasAssignment = computed(() => Boolean(assignee.value) && priority.value !== null);
const canSubmit = computed(
  () =>
    hasAssignment.value &&
    props.bug.saved &&
    !props.bug.declined &&
    !dirty.value &&
    !stale.value &&
    Boolean(props.project.config.parentUrl),
);
const submitHint = computed(() => {
  if (props.bug.phase) return '';
  if (props.bug.declined) return '恢复为草稿或待核对后可提交';
  if (stale.value) return '草稿已有新版本，请先核对';
  if (!props.bug.saved || dirty.value) return '请先保存草稿';
  if (!props.project.config.parentUrl) return '请先在项目设置绑定 Gitee 父项';
  if (!hasAssignment.value) return '请选择负责人和优先级';
  return '';
});
const route = computed(() => `/api/projects/${props.project.id}/bugs/${props.bug.id}`);

watch(dirty, (value) => emit('dirty', value));
onBeforeUnmount(() => {
  if (dirty.value) emit('dirty', false);
});
watch(
  () => props.bug,
  (bug) => {
    if (
      bug.revision === revision.value &&
      (bug.revision > 0 || (bug.diagnostics.reference_version ?? '') === referenceVersion.value) &&
      bug.draft.title === accepted.value.title &&
      bug.draft.body === accepted.value.body
    )
      return;
    if (dirty.value) {
      stale.value = true;
      return;
    }
    display(bug);
  },
);

function display(bug: Bug) {
  form.value = { ...bug.draft };
  accepted.value = { ...bug.draft };
  revision.value = bug.revision;
  referenceVersion.value = bug.diagnostics.reference_version ?? '';
  stale.value = false;
}

function useLatestBase() {
  accepted.value = { ...props.bug.draft };
  revision.value = props.bug.revision;
  referenceVersion.value = props.bug.diagnostics.reference_version ?? '';
  error.value = '';
  stale.value = false;
}

function cancelEdit() {
  if (dirty.value && !window.confirm('放弃这条 Bug 未保存的修改？')) return;
  display(props.bug);
  error.value = '';
  notice.value = '';
}

async function perform(label: string, operation: () => Promise<void>) {
  error.value = '';
  notice.value = '';
  pendingAction.value = label;
  saving.value = true;
  try {
    await operation();
  } catch (problem) {
    error.value = problem instanceof Error ? problem.message : '操作失败';
  } finally {
    saving.value = false;
    pendingAction.value = '';
  }
}

function save() {
  void perform('正在保存草稿…', async () => {
    const result = await api<Bug>(route.value, 'PUT', {
      ...form.value,
      revision: revision.value,
      reference_version: referenceVersion.value,
    });
    display(result);
    emit('saved', result);
    notice.value = '草稿已保存';
  });
}

async function uploadImages(files: File[]) {
  const images: { src: string; alt: string }[] = [];
  if (props.bug.phase || saving.value) return images;
  await perform('正在加入图片…', async () => {
    for (const file of files) {
      const result = await api<{ sha: string }>(
        `/api/projects/${props.project.id}/assets`,
        'POST',
        file,
      );
      const alt = file.name.replace(/[\[\]\\\r\n]/g, '') || '截图';
      images.push({ src: `runner-asset:${result.sha}`, alt });
    }
  });
  return images;
}

function submitDraft() {
  if (saving.value || props.bug.phase || !canSubmit.value) return;
  const endpoint = route.value;
  void perform('正在提交并回查 Gitee…', async () => {
    const result = await submitSavedBug(
      endpoint,
      revision.value,
      referenceVersion.value,
      assignment.value,
      submissionState.value,
    );
    emit('saved', result, result.phase === 'verified');
    notice.value = result.phase === 'verified' ? '已提交，Gitee 回查通过' : '提交结果待回查';
  });
}

const draftStates = [
  { id: 'draft', label: '草稿' },
  { id: 'review', label: '待核对' },
  { id: 'declined', label: '不采纳' },
] as const;
type DraftState = (typeof draftStates)[number]['id'];
const draftState = computed<DraftState>(() =>
  props.bug.declined ? 'declined' : props.bug.needs_review ? 'review' : 'draft',
);
const draftStateIndex = computed(() =>
  draftStates.findIndex((state) => state.id === draftState.value),
);
let swipeStart: { id: number; x: number; y: number } | undefined;
let swiped = false;

function setDraftState(target: DraftState) {
  if (saving.value || dirty.value || props.bug.phase || target === draftState.value) return;
  const endpoint = route.value;
  const declined = target === 'declined';
  const needsReview = target === 'review';
  void perform('正在更新 Bug 状态…', async () => {
    let result = props.bug;
    const before = result;
    try {
      if (result.declined !== declined)
        result = await api<Bug>(endpoint + '/adoption', 'PUT', { declined });
      if (!declined && Boolean(result.needs_review) !== needsReview)
        result = await api<Bug>(endpoint + '/needs-review', 'PUT', { needs_review: needsReview });
    } finally {
      // 两种标记由现有接口持久化，第二步失败时也显示已落盘的状态。
      if (result !== before) emit('saved', result);
    }
    notice.value = `已切换为${draftStates.find((state) => state.id === target)?.label}`;
  });
}

function startStateSwipe(event: PointerEvent) {
  swiped = false;
  if (event.button !== 0 || saving.value || dirty.value) return;
  swipeStart = { id: event.pointerId, x: event.clientX, y: event.clientY };
}

function endStateSwipe(event: PointerEvent) {
  const start = swipeStart;
  swipeStart = undefined;
  if (!start || start.id !== event.pointerId) return;
  const distance = event.clientX - start.x;
  if (Math.abs(distance) < 18 || Math.abs(distance) <= Math.abs(event.clientY - start.y)) return;
  const bounds = (event.currentTarget as HTMLElement).getBoundingClientRect();
  const index = Math.floor(((event.clientX - bounds.left) / bounds.width) * draftStates.length);
  const target = draftStates[Math.min(draftStates.length - 1, Math.max(0, index))];
  if (!target) return;
  swiped = true;
  setDraftState(target.id);
}

function suppressSwipeClick(event: MouseEvent) {
  if (!swiped || !event.detail) return;
  swiped = false;
  event.preventDefault();
  event.stopPropagation();
}

function reconcile() {
  void perform('正在回查 Gitee…', async () => {
    const result = await api<Bug>(route.value + '/reconcile', 'POST');
    emit('saved', result);
    notice.value = 'API 回查通过，Bug 已关联';
  });
}
</script>

<template>
  <article :id="bug.id" class="bug-entry editor">
    <h2 v-if="bug.phase">{{ bug.draft.title || '未命名草稿' }}</h2>

    <div class="draft-controls">
      <span
        class="tag draft-identity"
        :class="{ 'bug-review-tag': bug.needs_review && !bug.declined && !bug.phase }"
        >{{ label }}</span
      >
      <div v-if="!bug.phase" class="draft-state-field">
        <span :id="`draft-state-${bug.id}`">Bug 状态</span>
        <div
          class="draft-state-switch"
          role="radiogroup"
          :aria-labelledby="`draft-state-${bug.id}`"
          :style="{ '--draft-state-index': draftStateIndex }"
          :data-state="draftState"
          @pointerdown="startStateSwipe"
          @pointerup="endStateSwipe"
          @pointercancel="swipeStart = undefined"
          @click.capture="suppressSwipeClick"
        >
          <label v-for="state in draftStates" :key="state.id">
            <input
              type="radio"
              :name="`draft-state-${bug.id}`"
              :value="state.id"
              :checked="draftState === state.id"
              :disabled="saving || dirty"
              @click.prevent="setDraftState(state.id)"
            />
            <span>{{ state.label }}</span>
          </label>
        </div>
      </div>
      <section class="draft-submit-panel" aria-label="提交操作">
        <div class="draft-submit-main">
          <div class="draft-submission">
            <div class="field">
              <label for="submit-assignee">负责人</label>
              <select
                id="submit-assignee"
                v-model="assignee"
                :disabled="saving || Boolean(bug.phase) || bug.declined"
              >
                <option value="" disabled>请选择负责人</option>
                <option value="none">无负责人</option>
                <option v-for="member in members" :key="member.id" :value="member.id">
                  {{ member.name }}
                </option>
              </select>
            </div>
            <div class="field">
              <label for="submit-priority">优先级</label>
              <select
                id="submit-priority"
                v-model="priority"
                :disabled="saving || Boolean(bug.phase) || bug.declined"
              >
                <option :value="null" disabled>请选择优先级</option>
                <option v-for="(name, value) in priorities" :key="name" :value="value">
                  {{ name }}
                </option>
              </select>
            </div>
            <div class="field">
              <label for="submit-state">提交状态</label>
              <select
                id="submit-state"
                v-model="submissionState"
                :disabled="saving || Boolean(bug.phase) || bug.declined"
              >
                <option v-for="state in submissionStates" :key="state.value" :value="state.value">
                  {{ state.label }}
                </option>
              </select>
            </div>
          </div>
          <div class="draft-action-buttons">
            <button
              v-if="!bug.phase && dirty"
              type="button"
              class="button"
              :disabled="saving"
              @click="cancelEdit"
            >
              取消修改
            </button>
            <button
              type="button"
              class="button"
              :class="{
                primary: !bug.phase && (dirty || !bug.saved),
                'draft-save-pending': form.body !== accepted.body && !bug.phase && !stale,
              }"
              :disabled="saving || Boolean(bug.phase) || stale || (!dirty && bug.saved)"
              @click="save"
            >
              保存草稿
            </button>
            <button
              type="button"
              class="button"
              :class="{ primary: canSubmit }"
              :disabled="saving || !canSubmit"
              @click="submitDraft"
            >
              提交到 Gitee
            </button>
            <button
              v-if="bug.phase === 'unverified' || bug.phase === 'submitting'"
              type="button"
              class="button primary"
              :disabled="saving"
              @click="reconcile"
            >
              回查提交结果
            </button>
          </div>
        </div>
        <div class="draft-status">
          <span v-if="pendingAction" class="motion-feedback" role="status"
            ><i class="motion-spinner" aria-hidden="true"></i>{{ pendingAction }}</span
          >
          <span v-else-if="notice && !dirty" class="motion-feedback" role="status"
            ><i class="motion-check" aria-hidden="true"></i><span>{{ notice }}</span></span
          >
          <span v-else-if="!bug.phase && (dirty || !bug.saved)" role="status">{{
            dirty ? '有修改未保存' : '草稿待保存'
          }}</span>
        </div>
        <p
          v-if="
            !bug.phase && !bug.declined && (memberStatus === 'loading' || memberStatus === 'error')
          "
          class="assignment-message quiet"
        >
          {{ memberStatus === 'loading' ? '正在读取项目成员…' : '暂时无法读取项目成员' }}
          <button
            v-if="memberStatus === 'error'"
            type="button"
            class="bare"
            @click="emit('load-members')"
          >
            重试
          </button>
        </p>
        <p v-if="submitHint && !pendingAction" class="assignment-message quiet" role="status">
          {{ submitHint }}
        </p>
      </section>
    </div>
    <p v-if="error || bug.error" class="bench-error" role="alert">{{ error || bug.error }}</p>

    <section v-if="stale" class="command-box">
      <h2>
        {{ revision === bug.revision ? '参考稿已更新' : `另一处已保存第 ${bug.revision} 版` }}
      </h2>
      <details>
        <summary>查看最新版本</summary>
        <p>{{ bug.draft.title }}</p>
        <BugBody :source="bug.draft.body" :project="project.id" />
      </details>
      <div class="edit-actions">
        <button type="button" class="button" @click="display(bug)">改用该版</button>
        <button type="button" class="button" @click="useLatestBase">保留我的编辑</button>
      </div>
    </section>

    <div class="bug-content-layout">
      <div class="bug-content-main">
        <BugBody v-if="bug.phase" :source="bug.draft.body" :project="project.id" />
        <fieldset v-if="!bug.phase" class="draft-composer" :disabled="saving">
          <BugDocument
            v-model="form.body"
            :project="project.id"
            :disabled="saving"
            :upload="uploadImages"
            :requirements="bug.diagnostics.requirement_evidence"
          >
            <template #title>
              <textarea
                class="document-title"
                v-model="draftTitle"
                rows="2"
                aria-label="标题"
                placeholder="输入 Bug 标题"
                maxlength="250"
              />
            </template>
          </BugDocument>
        </fieldset>
      </div>
      <div class="bug-content-side">
        <slot name="note" />
        <BugDiagnostics :bug="bug" @open-task="emit('source')" />
      </div>
    </div>
  </article>
</template>
