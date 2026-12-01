<script setup lang="ts">
// 工作台导航与操作共用的线形图标，文字标签提供可访问名称。
const paths = {
  cases: 'M4 4.5h12v14H4z M7 8l1 1 2-2 M11.5 8H13 M7 13l1 1 2-2 M11.5 13H13',
  tests: 'M5 3.5 17 10 5 16.5Z',
  bugs: 'M6 8h8v5a4 4 0 0 1-8 0z M7.5 8V6a2.5 2.5 0 0 1 5 0v2 M4 8l2 1 M3 12h3 M4 16l2.5-1.5 M16 8l-2 1 M17 12h-3 M16 16l-2.5-1.5 M10 9v4',
  reports: 'M4 2.5h8l4 4v11H4z M12 3v4h4 M7 14v-2 M10 14V9 M13 14v-3',
  settings:
    'M3 6h7m4 0h3 M3 14h3m4 0h7 M14 6a2 2 0 1 1-4 0 2 2 0 0 1 4 0 M10 14a2 2 0 1 1-4 0 2 2 0 0 1 4 0',
  refresh:
    'M16.5 8a6.8 6.8 0 0 0-11.6-3L3 7 M3 3v4h4 M3.5 12a6.8 6.8 0 0 0 11.6 3l1.9-2 M17 17v-4h-4',
  download: 'M10 2.5v10 M6 9l4 4 4-4 M3.5 13v4h13v-4',
  copy: 'M7 7h9v10H7z M4 13H3.5V3.5H13V4',
  inspect: 'M13 8.5a4.5 4.5 0 1 1-9 0 4.5 4.5 0 0 1 9 0 M12 12l4.5 4.5',
  link: 'm8 12 4-4 M6.5 9.5 5 11a3 3 0 0 0 4 4.5l2-2 M13.5 10.5l1.5-1.5a3 3 0 0 0-4-4.5l-2 2',
};
defineProps<{ name: keyof typeof paths }>();
</script>

<template>
  <svg
    class="workbench-icon"
    viewBox="0 0 20 20"
    fill="none"
    stroke="currentColor"
    stroke-width="1.6"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
    focusable="false"
  >
    <path :d="paths[name]" />
  </svg>
</template>
