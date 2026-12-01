// 工作台外壳与编辑页使用 Vue，运行详情继续复用 Runner 的既有看板。
import { createApp } from 'vue';
import App from './App.vue';
import '../dashboard_ui/dashboard.css';
import '../dashboard_ui/dashboard.js';
import './workbench.css';
import './surfaces.css';

// 顶栏换行时同步滚动留位，避免跳转和键盘焦点落到顶栏下面。
const masthead = document.querySelector('.runner-workspace > .masthead');
if (masthead) {
  new ResizeObserver(([entry]) => {
    const height = entry.borderBoxSize[0].blockSize;
    document.documentElement.style.setProperty('--workbench-masthead-height', `${height}px`);
  }).observe(masthead, { box: 'border-box' });
}

createApp(App).mount('#workbench');
