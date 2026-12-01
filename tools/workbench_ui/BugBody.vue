<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { renderMarkdown } from './api';
import ImagePreview from './ImagePreview.vue';

const props = defineProps<{ source: string; project: string }>();
const container = ref<HTMLElement>();
const visible = ref(false);
const preview = ref<InstanceType<typeof ImagePreview>>();
let observer: IntersectionObserver | undefined;
const html = computed(() => (visible.value ? renderMarkdown(props.source, props.project) : ''));

onMounted(() => {
  if (visible.value || !container.value) return;
  observer = new IntersectionObserver(
    ([entry]) => {
      if (!entry?.isIntersecting) return;
      visible.value = true;
      observer?.disconnect();
    },
    { rootMargin: '300px' },
  );
  observer.observe(container.value);
});
onUnmounted(() => observer?.disconnect());

function openImage(event: MouseEvent | KeyboardEvent) {
  if (!(event.target instanceof HTMLImageElement)) return;
  const image = event.target;
  if (!image.classList.contains('previewable-image')) return;
  if (event instanceof KeyboardEvent && event.key !== 'Enter' && event.key !== ' ') return;
  event.preventDefault();
  preview.value?.open(image.src, image.alt || '现场截图', image, container.value);
}
</script>

<template>
  <div ref="container" class="markdown bug-body">
    <div v-if="visible" @click="openImage" @keydown="openImage" v-html="html"></div>
    <ImagePreview ref="preview" />
  </div>
</template>
