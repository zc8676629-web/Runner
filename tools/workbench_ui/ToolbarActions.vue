<script setup lang="ts">
// 窄屏把辅助操作收起，主操作和桌面工具栏保持直接可用。
import { ref, useId } from 'vue';

defineProps<{ label: string }>();
const expanded = ref(false);
const groupId = useId();
</script>

<template>
  <div class="section-actions toolbar-actions">
    <slot name="primary" />
    <button
      type="button"
      class="button toolbar-disclosure"
      :aria-controls="groupId"
      :aria-expanded="expanded"
      @click="expanded = !expanded"
    >
      {{ label }} <span aria-hidden="true">{{ expanded ? '▴' : '▾' }}</span>
    </button>
    <div :id="groupId" class="toolbar-options" :class="{ expanded }">
      <slot />
    </div>
  </div>
</template>
