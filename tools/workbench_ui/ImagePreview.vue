<script setup lang="ts">
import { computed, nextTick, ref } from 'vue';
import type { ImageRegion } from './api';

const dialog = ref<HTMLDialogElement>();
const image = ref<HTMLImageElement>();
const viewport = ref<HTMLElement>();
const scale = ref<number>();
const naturalWidth = ref(0);
const naturalHeight = ref(0);
const shape = ref<ImageRegion['shape']>('rectangle');
const stroke = ref<ImageRegion['stroke']>(4);
const picture = ref<{ url: string; label: string }>();
type Changes = { image: HTMLImageElement; regions: ImageRegion[] };
type MarkEditor = {
  editable: (image: HTMLImageElement) => boolean;
  apply: (changes: Changes[]) => Promise<void>;
};
const editor = ref<MarkEditor>();
const editing = ref(false);
const boxes = ref<Record<number, ImageRegion[]>>({});
const regions = computed(() => boxes.value[galleryIndex.value] ?? []);
const pending = computed(() => Object.values(boxes.value).filter((items) => items.length).length);
const canMark = computed(() => {
  const source = gallery.value[galleryIndex.value]?.source;
  return source && editor.value?.editable(source);
});
const mark = computed(() => editing.value && canMark.value);
const drag = ref<ImageRegion>();
const applying = ref(false);
const markError = ref('');
type Point = { x: number; y: number };
let anchor: (Point & { pointer: number }) | undefined;

const gallery = ref<{ url: string; label: string; source?: HTMLImageElement }[]>([]);
const galleryIndex = ref(0);
const showGallery = computed(() => gallery.value.length > 1);
let origin: DOMRect | undefined;
let sourceImage: HTMLImageElement | undefined;
let closing = false;

function open(
  url: string,
  label: string,
  source?: HTMLImageElement,
  scope?: HTMLElement,
  markEditor?: MarkEditor,
  startEditing = false,
) {
  scale.value = undefined;
  naturalWidth.value = 0;
  editor.value = markEditor;
  editing.value = startEditing;
  markError.value = '';
  boxes.value = {};
  pressX = undefined;
  cancelDrag();
  const pictures = Array.from(
    scope?.querySelectorAll<HTMLImageElement>('img.previewable-image') ?? [],
    (item) => ({ url: item.src, label: item.alt || '现场截图', source: item }),
  );
  const index = pictures.findIndex((item) => item.source === source);
  gallery.value = index === -1 ? [{ url, label, source }] : pictures;
  galleryIndex.value = Math.max(index, 0);
  sourceImage = source;
  origin = source?.getBoundingClientRect();
  picture.value = gallery.value[galleryIndex.value];
  void nextTick(() => {
    if (!dialog.value?.open) dialog.value?.showModal();
  });
}

async function closePreview() {
  if (closing || applying.value) return;
  const element = image.value;
  const to =
    sourceImage?.isConnected && sourceImage.src === picture.value?.url
      ? sourceImage.getBoundingClientRect()
      : undefined;
  const from = element?.getBoundingClientRect();
  if (
    element &&
    to?.width &&
    to.height &&
    from?.width &&
    from.height &&
    !matchMedia('(prefers-reduced-motion: reduce)').matches
  ) {
    closing = true;
    const animation = element.animate(
      [
        { transformOrigin: 'top left', transform: 'none' },
        {
          transformOrigin: 'top left',
          transform: `translate(${to.left - from.left}px, ${to.top - from.top}px) scale(${to.width / from.width}, ${to.height / from.height})`,
        },
      ],
      { duration: 180, easing: 'ease-in' },
    );
    await animation.finished.catch(() => {});
  }
  dialog.value?.close();
  sourceImage = undefined;
  closing = false;
}

function changeImage(index: number) {
  if (!showGallery.value || applying.value) return;
  cancelDrag();
  galleryIndex.value = (index + gallery.value.length) % gallery.value.length;
  picture.value = gallery.value[galleryIndex.value];
  naturalWidth.value = 0;
  origin = undefined;
  fit();
}

function imageLoaded() {
  const element = image.value;
  naturalHeight.value = element?.naturalHeight ?? 0;
  const from = origin;
  origin = undefined;
  naturalWidth.value = element?.naturalWidth ?? 0;
  if (!element || mark.value || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const to = element.getBoundingClientRect();
  if (from?.width && from.height && to.width && to.height) {
    element.animate(
      [
        {
          transformOrigin: 'top left',
          transform: `translate(${from.left - to.left}px, ${from.top - to.top}px) scale(${from.width / to.width}, ${from.height / to.height})`,
        },
        { transformOrigin: 'top left', transform: 'none' },
      ],
      { duration: 260, easing: 'ease-out' },
    );
  } else if (showGallery.value) {
    element.animate(
      [
        { translate: '12px 0', opacity: 0.6 },
        { translate: '0 0', opacity: 1 },
      ],
      180,
    );
  }
}

let pressX: number | undefined;
function finishSwipe(event: PointerEvent) {
  if (pressX === undefined) return;
  const delta = event.clientX - pressX;
  pressX = undefined;
  if (Math.abs(delta) > 55 && scale.value === undefined)
    changeImage(galleryIndex.value + (delta < 0 ? 1 : -1));
}

function zoom(factor: number) {
  const source = image.value;
  if (!source?.naturalWidth) return;
  const current = scale.value ?? source.clientWidth / source.naturalWidth;
  scale.value = Math.min(4, Math.max(0.1, current * factor));
}

function fit() {
  scale.value = undefined;
  viewport.value?.scrollTo(0, 0);
}

function imagePoint(event: PointerEvent) {
  const box = image.value!.getBoundingClientRect();
  const fraction = (value: number) => Math.min(1, Math.max(0, value));
  return {
    x: fraction((event.clientX - box.left) / box.width),
    y: fraction((event.clientY - box.top) / box.height),
  };
}

function startMark(event: PointerEvent) {
  if (
    !mark.value ||
    !naturalWidth.value ||
    event.button !== 0 ||
    regions.value.length >= 12 ||
    applying.value
  )
    return;
  event.preventDefault();
  anchor = { ...imagePoint(event), pointer: event.pointerId };
  image.value!.setPointerCapture(event.pointerId);
}

function moveMark(event: PointerEvent) {
  if (!anchor || event.pointerId !== anchor.pointer) return;
  const point = imagePoint(event);
  if (shape.value === 'arrow' || shape.value === 'line') {
    drag.value = {
      shape: shape.value,
      stroke: stroke.value,
      x: anchor.x,
      y: anchor.y,
      width: point.x - anchor.x,
      height: point.y - anchor.y,
    };
    return;
  }
  drag.value = {
    shape: shape.value,
    stroke: stroke.value,
    x: Math.min(anchor.x, point.x),
    y: Math.min(anchor.y, point.y),
    width: Math.abs(point.x - anchor.x),
    height: Math.abs(point.y - anchor.y),
  };
}

function cancelDrag() {
  anchor = undefined;
  drag.value = undefined;
}

function finishMark(event: PointerEvent) {
  if (anchor?.pointer !== event.pointerId) return;
  moveMark(event);
  const box = image.value!.getBoundingClientRect();
  const item = drag.value;
  if (
    item &&
    (item.shape === 'arrow' || item.shape === 'line'
      ? Math.hypot(item.width * box.width, item.height * box.height) >= 3
      : item.width * box.width >= 3 && item.height * box.height >= 3)
  )
    (boxes.value[galleryIndex.value] ??= []).push(item);
  cancelDrag();
}

// 用原图像素建立预览路径，线宽与箭头在缩放时同比例变化。
function markPath(item: ImageRegion, weight: number) {
  const w = naturalWidth.value - 1,
    h = naturalHeight.value - 1;
  const x = Math.round(item.x * w),
    y = Math.round(item.y * h);
  const right = Math.round((item.x + item.width) * w),
    bottom = Math.round((item.y + item.height) * h);
  const dx = right - x,
    dy = bottom - y;
  if (item.shape === 'line' || item.shape === 'arrow') {
    let path = `M ${x} ${y} L ${right} ${bottom}`;
    const length = Math.hypot(dx, dy);
    if (item.shape === 'arrow' && length) {
      const k = Math.min(item.stroke * 4 + 4, length * 0.55) / length;
      for (const side of [-0.5, 0.5])
        path += ` M ${right} ${bottom} L ${right - k * (dx + side * dy)} ${bottom - k * (dy - side * dx)}`;
    }
    return path;
  }
  const inset = Math.min(weight, dx, dy) / 2;
  if (item.shape === 'ellipse') {
    const rx = Math.max(0.01, dx / 2 - inset),
      ry = Math.max(0.01, dy / 2 - inset);
    const cy = y + dy / 2;
    return `M ${x + dx / 2 - rx} ${cy} a ${rx} ${ry} 0 1 0 ${2 * rx} 0 a ${rx} ${ry} 0 1 0 ${-2 * rx} 0`;
  }
  return `M ${x + inset} ${y + inset} H ${right - inset} V ${bottom - inset} H ${x + inset} Z`;
}

async function saveMark() {
  if (!editor.value || !pending.value || applying.value) return;
  applying.value = true;
  markError.value = '';
  try {
    const changes = Object.entries(boxes.value)
      .filter(([, items]) => items.length)
      .map(([index, items]) => ({ image: gallery.value[Number(index)]!.source!, regions: items }));
    await editor.value.apply(changes);
    dialog.value?.close();
    sourceImage = undefined;
  } catch (error) {
    markError.value = error instanceof Error ? error.message : '无法保存标记';
  } finally {
    applying.value = false;
  }
}

defineExpose({ open });
</script>

<template>
  <dialog
    ref="dialog"
    class="image-preview"
    :aria-label="mark ? '标记截图' : '图片预览'"
    @click.self="closePreview"
    @cancel.prevent="closePreview"
    @close="picture = undefined"
    @keydown.left.prevent="changeImage(galleryIndex - 1)"
    @keydown.right.prevent="changeImage(galleryIndex + 1)"
  >
    <figure v-if="picture">
      <figcaption>
        <span>{{ picture.label }}</span>
        <div class="section-actions" aria-label="图片缩放">
          <template v-if="showGallery">
            <button class="button" type="button" @click="changeImage(galleryIndex - 1)">
              上一张
            </button>
            <span role="status">{{ galleryIndex + 1 }} / {{ gallery.length }}</span>
            <button class="button" type="button" @click="changeImage(galleryIndex + 1)">
              下一张
            </button>
          </template>
          <button class="button" type="button" @click="zoom(0.8)">缩小</button>
          <button class="button" type="button" @click="zoom(1.25)">放大</button>
          <button class="button" type="button" @click="scale = 1">原始大小</button>
          <button class="button" type="button" @click="fit">适合窗口</button>
          <button v-if="canMark && !editing" class="button" type="button" @click="editing = true">
            补充圈点
          </button>
          <template v-if="editing">
            <button
              class="button"
              type="button"
              :disabled="!regions.length || applying"
              @click="regions.pop()"
            >
              撤销上一笔
            </button>
            <button
              class="button primary"
              type="button"
              :disabled="!pending || applying"
              @click="saveMark"
            >
              {{
                applying ? '正在处理…' : pending > 1 ? `替换到草稿（${pending} 张）` : '替换到草稿'
              }}
            </button>
          </template>
          <button class="button" type="button" autofocus :disabled="applying" @click="closePreview">
            {{ editing ? '取消' : '关闭预览' }}
          </button>
        </div>
      </figcaption>
      <div v-if="mark" class="mark-tools">
        <label
          >形状
          <select aria-label="形状" v-model="shape" @keydown.stop>
            <option value="rectangle">矩形</option>
            <option value="ellipse">椭圆</option>
            <option value="arrow">箭头</option>
            <option value="line">直线</option>
          </select></label
        >
        <label
          >粗细
          <select aria-label="粗细" v-model="stroke" @keydown.stop>
            <option :value="2">细（2 px）</option>
            <option :value="4">中（4 px）</option>
            <option :value="8">粗（8 px）</option>
          </select></label
        >
        <span>{{
          shape === 'arrow' ? '拖向要指出的位置，松开处是箭头。' : '在图上拖动添加标记。'
        }}</span>
      </div>
      <p v-if="markError" class="bench-error" role="alert">{{ markError }}</p>
      <div
        ref="viewport"
        class="preview-viewport"
        tabindex="0"
        aria-label="图片查看区"
        @pointerdown="pressX = mark ? undefined : $event.clientX"
        @pointerup="finishSwipe"
        @pointercancel="pressX = undefined"
      >
        <div v-if="mark" class="mark-frame" :class="{ 'mark-frame-zoomed': scale !== undefined }">
          <img
            ref="image"
            :key="galleryIndex"
            draggable="false"
            :src="picture.url"
            :alt="picture.label"
            :class="{ 'actual-preview-size': scale !== undefined }"
            :style="
              scale !== undefined && naturalWidth
                ? { width: `${naturalWidth * scale}px` }
                : undefined
            "
            @load="imageLoaded"
            @pointerdown="startMark"
            @pointermove="moveMark"
            @pointerup="finishMark"
            @pointercancel="cancelDrag"
          />
          <svg
            v-if="naturalWidth"
            class="mark-overlay"
            :viewBox="`0 0 ${naturalWidth} ${naturalHeight}`"
            aria-hidden="true"
          >
            <g
              v-for="(item, index) in drag ? [...regions, drag] : regions"
              :key="index"
              class="screenshot-region"
              fill="none"
            >
              <path
                :d="markPath(item, item.stroke + 2)"
                stroke="#fff5ee"
                :stroke-width="item.stroke + 2"
              />
              <path :d="markPath(item, item.stroke)" stroke="#ec2824" :stroke-width="item.stroke" />
            </g>
          </svg>
        </div>
        <img
          v-else
          ref="image"
          :key="picture.url"
          draggable="false"
          :src="picture.url"
          :alt="picture.label"
          :class="{ 'actual-preview-size': scale !== undefined }"
          :style="
            scale !== undefined && naturalWidth ? { width: `${naturalWidth * scale}px` } : undefined
          "
          @load="imageLoaded"
        />
      </div>
    </figure>
  </dialog>
</template>

<style scoped>
.mark-frame {
  position: relative;
  width: max-content;
  max-width: 100%;
  margin-inline: auto;
}
.mark-frame-zoomed {
  max-width: none;
}
.mark-frame img {
  max-height: none;
  cursor: crosshair;
  touch-action: none;
}
.mark-overlay {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  pointer-events: none;
}
.mark-tools {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 14px;
  padding: 0 12px 8px;
}
.mark-tools label {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
</style>
