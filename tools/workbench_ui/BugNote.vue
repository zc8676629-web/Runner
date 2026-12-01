<script setup lang="ts">
// 本机备注独立保存，供草稿和同步后的 Gitee 条目共用。
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { api } from './api';

const props = defineProps<{ project: string; number: number; note: string }>();
const emit = defineEmits<{
  saved: [project: string, number: number, note: string];
  dirty: [dirty: boolean];
}>();
const saved = ref(props.note);
const body = ref(props.note);
const saving = ref(false);
const error = ref('');
const dirty = computed(() => body.value.trim() !== saved.value);
const incoming = computed(() => props.note !== saved.value);

watch(dirty, (value) => emit('dirty', value));
onBeforeUnmount(() => emit('dirty', false));

watch(
  () => props.note,
  (value) => {
    if (!dirty.value) {
      saved.value = value;
      body.value = value;
    }
  },
);

async function save() {
  if (saving.value || !dirty.value || incoming.value) return;
  const { project, number } = props;
  saving.value = true;
  error.value = '';
  try {
    const result = await api<{ note: string }>(
      `/api/projects/${encodeURIComponent(project)}/bug-notes/${number}`,
      'PUT',
      { note: body.value, previous: saved.value },
    );
    saved.value = result.note;
    body.value = result.note;
    emit('saved', project, number, result.note);
  } catch (problem) {
    error.value = (problem as Error).message;
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <details class="bug-note" :open="Boolean(note)">
    <summary>备注</summary>
    <form @submit.prevent="save">
      <textarea
        v-model="body"
        rows="2"
        maxlength="4000"
        aria-label="Bug 备注"
        placeholder="添加备注"
        :disabled="saving"
      ></textarea>
      <div v-if="incoming" class="quiet">
        <p>其他页面已更新备注</p>
        <p class="bug-note-latest">{{ note || '备注已清空' }}</p>
        <button type="button" class="button" @click="saved = note">继续编辑我的备注</button>
      </div>
      <p v-else-if="error" class="quiet" role="alert">{{ error }}</p>
      <button type="submit" class="button" :disabled="!dirty || saving || incoming">
        {{ saving ? '保存中…' : '保存备注' }}
      </button>
    </form>
  </details>
</template>
