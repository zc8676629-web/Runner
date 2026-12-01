// 切页时短暂保留正在滑出的页面。再次点击从当前屏幕位置接续，选中框共用页面的时序。
import { nextTick, onUnmounted, ref } from 'vue';

export function useTabSlide() {
  const retained = ref<string[]>([]);
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const paneSelector = '[data-slide-page]';
  let animations: Animation[] = [];
  let generation = 0;

  function stopAnimations() {
    for (const animation of animations) animation.cancel();
    animations = [];
  }

  function release(pane: HTMLElement) {
    delete pane.dataset.slideLeaving;
    pane.inert = false;
    for (const side of ['left', 'top', 'width', 'height', 'crop-left', 'crop-right'])
      pane.style.removeProperty('--slide-' + side);
  }

  function reset() {
    ++generation;
    stopAnimations();
    document.querySelectorAll<HTMLElement>('[data-slide-leaving]').forEach(release);
    retained.value = [];
  }

  async function move(to: string, fromIndex: number, toIndex: number, commit: () => void) {
    const nav = document.querySelector<HTMLElement>('.bench-tabs');
    if (!nav || reduced.matches) {
      reset();
      commit();
      return;
    }

    const current = ++generation;
    const lens = getComputedStyle(nav, '::after');
    const lensStart = lens.translate;
    const lensX = lensStart.split(' ')[0];
    const lensIndex =
      lensX === 'none'
        ? fromIndex
        : parseFloat(lensX) / (lensX.endsWith('%') ? 100 : parseFloat(lens.width));
    // 切到长列表时根元素可能出现滚动条，使用同一视口宽度计算整段行程。
    const width = window.innerWidth;
    const visible = Array.from(document.querySelectorAll<HTMLElement>(paneSelector))
      .filter((pane) => pane.getClientRects().length)
      .map((pane) => {
        const box = pane.getBoundingClientRect();
        const cropLeft = Math.max(
          parseFloat(pane.style.getPropertyValue('--slide-crop-left')) || 0,
          -box.left,
        );
        const cropRight = Math.max(
          parseFloat(pane.style.getPropertyValue('--slide-crop-right')) || 0,
          box.right - width,
        );
        return { pane, box, cropLeft, cropRight };
      })
      .filter(({ box, cropLeft, cropRight }) => cropLeft + cropRight < box.width);
    const returning = visible.find(({ pane }) => pane.dataset.slidePage === to);
    stopAnimations();
    document.querySelectorAll<HTMLElement>('[data-slide-leaving]').forEach((pane) => {
      if (!visible.some((entry) => entry.pane === pane)) release(pane);
    });
    retained.value = visible.map(({ pane }) => pane.dataset.slidePage!);

    // 固定离场页的可见部分，避免长列表撑高目标页或在玻璃层后露出重复文字。
    for (const { pane, box, cropLeft, cropRight } of visible) {
      if (pane === returning?.pane) {
        release(pane);
        continue;
      }
      for (const side of ['left', 'top', 'width', 'height'] as const)
        pane.style.setProperty('--slide-' + side, box[side] + 'px');
      pane.style.setProperty('--slide-crop-left', cropLeft + 'px');
      pane.style.setProperty('--slide-crop-right', cropRight + 'px');
      pane.dataset.slideLeaving = '';
      pane.inert = true;
    }
    commit();
    await nextTick();
    if (current !== generation) return;
    const incoming = document.querySelector<HTMLElement>(`[data-slide-page="${to}"]`);
    if (!incoming) {
      reset();
      return;
    }
    const distance = returning
      ? returning.box.left - incoming.getBoundingClientRect().left
      : (Math.sign(toIndex - lensIndex) || Math.sign(toIndex - fromIndex)) * width;
    const timing: KeyframeAnimationOptions = {
      duration: 360 * Math.min(1, Math.abs(distance) / width),
      easing: 'cubic-bezier(0.32, 0, 0.18, 1)',
      fill: 'both',
    };
    const shift = (pane: HTMLElement, from: number, end: number) =>
      pane.animate([{ translate: from + 'px' }, { translate: end + 'px' }], timing);
    const entering = shift(incoming, distance, 0);
    animations.push(entering);
    for (const { pane } of visible)
      if (pane !== incoming) animations.push(shift(pane, 0, -distance));
    animations.push(
      nav.animate([{ translate: lensStart }, { translate: toIndex * 100 + '%' }], {
        ...timing,
        pseudoElement: '::after',
      }),
    );
    entering.onfinish = () => {
      if (current === generation) reset();
    };
  }

  function motionPreferenceChanged() {
    if (reduced.matches) reset();
  }
  window.addEventListener('resize', reset);
  reduced.addEventListener('change', motionPreferenceChanged);
  onUnmounted(() => {
    window.removeEventListener('resize', reset);
    reduced.removeEventListener('change', motionPreferenceChanged);
    reset();
  });
  return { retained, move, reset };
}
