<script setup lang="ts">
import { computed, ref } from 'vue';
import { api, type Bug } from './api';

const props = defineProps<{ bug: Bug }>();
defineEmits<{ 'open-task': [] }>();

const source = computed(() => props.bug.source);
const diagnostics = computed(() => props.bug.diagnostics);
const original = ref<string>();
const originalError = ref('');
const originalLoading = ref(false);
const objectUrl = computed(() => {
  const url = diagnostics.value.object_url;
  return url && /^https?:\/\//i.test(url) ? url : '';
});
const fields = computed(() =>
  [
    ['原记录编号', source.value?.finding],
    ['关联用例', source.value?.case],
    ['测试对象', diagnostics.value.object_name],
    ['观察时间', diagnostics.value.observed_at],
    ['预期依据', diagnostics.value.expected_source],
    ['现场证据', diagnostics.value.evidence_source],
    ['本地原稿', diagnostics.value.record_path],
  ].filter(([, value]) => value),
);

async function loadOriginal(event: Event) {
  const panel = event.currentTarget as HTMLDetailsElement;
  if (!panel.open || originalLoading.value) return;
  originalLoading.value = true;
  originalError.value = '';
  try {
    const { id, project } = props.bug;
    const result = await api<{ body: string }>(`/api/projects/${project}/bugs/${id}/original`);
    original.value = result.body;
  } catch (error) {
    original.value = undefined;
    originalError.value = (error as Error).message;
  } finally {
    originalLoading.value = false;
  }
}
</script>

<template>
  <details v-if="fields.length || source?.task || objectUrl" class="bug-diagnostics">
    <summary>排查依据</summary>
    <dl v-if="fields.length">
      <template v-for="[label, value] in fields" :key="label">
        <dt>{{ label }}</dt>
        <dd>{{ value }}</dd>
      </template>
    </dl>
    <div v-if="objectUrl || (source?.queue && source.task)" class="section-actions">
      <a v-if="objectUrl" class="button" :href="objectUrl" target="_blank" rel="noopener noreferrer">
        打开测试页面
      </a>
      <button
        v-if="source?.queue && source.task"
        type="button"
        class="button"
        @click="$emit('open-task')"
      >
        查看测试任务
      </button>
    </div>
    <details v-if="diagnostics.record_path" @toggle="loadOriginal">
      <summary>查看原始记录</summary>
      <p v-if="originalLoading">正在读取原稿…</p>
      <p v-else-if="originalError" role="alert">{{ originalError }}</p>
      <pre v-else-if="original !== undefined">{{ original }}</pre>
    </details>
  </details>
</template>
