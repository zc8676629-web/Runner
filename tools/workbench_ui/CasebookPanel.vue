<script setup lang="ts">
import { computed, ref, shallowRef } from 'vue';
import BatchResults from './BatchResults.vue';
import type { Queue } from './api';

const props = defineProps<{
  project: string;
  name: string;
  documentId?: string | null;
  caseKeys?: string[];
  queues: Queue[];
  queue?: string;
  openResults?: boolean;
}>();
const source = computed(() => {
  const query = new URLSearchParams();
  for (const key of props.caseKeys || []) query.append('case', key);
  return (
    '/api/projects/' +
    encodeURIComponent(props.project) +
    '/casebook' +
    (query.size ? '?' + query : '')
  );
});
const frame = ref<HTMLIFrameElement>();
const failed = ref(false);
const frameReady = ref(false);
const attempt = ref(0);
const resultsAnchor = shallowRef<HTMLElement>();

function loaded() {
  resultsAnchor.value = undefined;
  try {
    const doc = frame.value?.contentDocument;
    failed.value = !doc?.getElementById('save-label');
    const toolbar = doc?.querySelector(
      '.app-header > .header-actions, .app-header .header-inner .header-actions',
    );
    if (!failed.value && doc && toolbar) {
      // 运行时的入口由工作台管理，编辑器复制和导出时会剔除这个节点。
      let anchor = toolbar.querySelector<HTMLElement>('.runner-batch-anchor');
      if (!anchor) {
        anchor = doc.createElement('span');
        anchor.className = 'runner-batch-anchor';
        anchor.dataset.runtime = 'runner-batch-results';
        toolbar.prepend(anchor);
      }
      resultsAnchor.value = anchor;
    }
    frameReady.value = !failed.value;
  } catch {
    failed.value = true;
  }
}

function reloadCasebook() {
  frameReady.value = false;
  resultsAnchor.value = undefined;
  attempt.value++;
}

function canApplyResults() {
  const doc = frame.value?.contentDocument;
  return (
    doc?.getElementById('save-label')?.dataset.state === 'success' &&
    !doc.querySelector('dialog[open]')
  );
}

function canChangeProject() {
  if (failed.value) return true;
  const doc = frame.value?.contentDocument;
  const save = doc?.getElementById('save-label')?.dataset.state;
  if (save === 'loading') {
    window.alert('用例正在保存，请等保存完成后再切换项目。');
    return false;
  }
  if (doc?.querySelector('dialog[open]')) {
    return window.confirm('用例窗口还开着，切换项目会关闭窗口。确定切换？');
  }
  if (save && save !== 'success') {
    return window.confirm('用例修改还没有保存到当前项目，确定切换项目？');
  }
  return true;
}

defineExpose({ canChangeProject });
</script>

<template>
  <section class="casebook-page workspace-view" aria-label="项目测试用例">
    <BatchResults
      v-if="documentId && !failed && queues.length"
      class="casebook-batch-results"
      :class="{ 'casebook-batch-results--floating': !resultsAnchor }"
      :project="project"
      :queues="queues"
      :initial="queue"
      :auto-open="openResults"
      :show-trigger="frameReady"
      :trigger-target="resultsAnchor"
      mode="write"
      :before-write="canApplyResults"
      @saved="reloadCasebook"
    />
    <div v-if="!documentId" class="bench-sheet">
      <h1>测试用例</h1>
      <p>暂无测试用例。</p>
    </div>
    <div v-else-if="failed" class="bench-sheet" role="alert">
      <p>无法打开用例文件，请检查文件位置。</p>
      <button
        class="button"
        type="button"
        @click="
          failed = false;
          attempt++;
        "
      >
        重新读取
      </button>
    </div>
    <iframe
      v-else
      :key="attempt"
      ref="frame"
      class="casebook-frame"
      data-casebook-spotlight
      :title="name + ' · 测试用例'"
      :src="source"
      allow="clipboard-write"
      @load="loaded"
    ></iframe>
    <p v-if="documentId && !failed && !frameReady" class="document-loading" role="status">
      正在读取测试用例…
    </p>
  </section>
</template>
