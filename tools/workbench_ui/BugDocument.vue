<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { baseKeymap, toggleMark } from 'prosemirror-commands';
import { history, redo, undo } from 'prosemirror-history';
import { keymap } from 'prosemirror-keymap';
import { Fragment, type Node as DocumentNode } from 'prosemirror-model';
import { splitListItem } from 'prosemirror-schema-list';
import { EditorState } from 'prosemirror-state';
import { EditorView } from 'prosemirror-view';
import {
  api,
  readableImage,
  renderMarkdown,
  type ImageRegion,
  type RequirementEvidence,
} from './api';
import { documentParser, documentSchema, documentSerializer } from './documentMarkdown';
import ImagePreview from './ImagePreview.vue';
import 'prosemirror-view/style/prosemirror.css';

type Picture = { src: string; alt: string };
const props = defineProps<{
  modelValue: string;
  project: string;
  disabled: boolean;
  upload?: (files: File[]) => Promise<Picture[]>;
  label?: string;
  requirements?: RequirementEvidence[];
}>();
const emit = defineEmits<{ 'update:modelValue': [value: string] }>();
const mount = ref<HTMLDivElement>();
const preview = ref<InstanceType<typeof ImagePreview>>();
const { nodes, marks } = documentSchema;
let editor: EditorView | undefined;
let lastValue = props.modelValue;
let baseline = documentParser.parse(lastValue);
let baselineValue = lastValue;

function editorState(doc: DocumentNode) {
  return EditorState.create({
    doc,
    plugins: [
      history(),
      keymap({
        'Mod-b': toggleMark(marks.strong!),
        'Mod-z': undo,
        'Mod-Shift-z': redo,
        'Mod-y': redo,
        Enter: splitListItem(nodes.list_item!),
      }),
      keymap(baseKeymap),
    ],
  });
}

const positions = new WeakMap<HTMLImageElement, () => number | undefined>();
const markEditor = {
  editable: (image: HTMLImageElement) => !props.disabled && positions.has(image),
  async apply(changes: { image: HTMLImageElement; regions: ImageRegion[] }[]) {
    const view = editor;
    if (!view || props.disabled) throw new Error('草稿暂时无法编辑');
    const results = await Promise.all(
      changes.map(async ({ image, regions }) => {
        const { sha } = await api<{ sha: string }>(image.src + '/mark', 'POST', { regions });
        return { image, sha };
      }),
    );
    if (editor !== view || props.disabled) throw new Error('草稿已变化，请重新打开截图');
    // 所有副本就绪后一次更新正文。重复引用同一张图也按实际节点分别替换。
    const transaction = view.state.tr;
    for (const { image, sha } of results) {
      const pos = positions.get(image)?.();
      const node = pos === undefined ? null : transaction.doc.nodeAt(pos);
      if (pos === undefined || !image.isConnected || node?.type !== nodes.image)
        throw new Error('正文中的图片已变化，请重新打开截图');
      transaction.setNodeMarkup(pos, undefined, { ...node.attrs, src: `runner-asset:${sha}` });
    }
    view.dispatch(transaction);
  },
};

function imageView(node: DocumentNode, view: EditorView, getPos: () => number | undefined) {
  const dom = document.createElement('span');
  dom.className = 'document-image';
  dom.contentEditable = 'false';
  const label = String(node.attrs.alt || '现场截图');
  const url = readableImage(node.attrs.src, props.project);
  if (url) {
    const image = document.createElement('img');
    image.src = url;
    image.alt = label;
    image.loading = 'lazy';
    image.className = 'previewable-image';
    image.tabIndex = 0;
    image.setAttribute('role', 'button');
    image.setAttribute('aria-label', `查看大图 · ${label}`);
    const open = (event: MouseEvent | KeyboardEvent) => {
      event.preventDefault();
      preview.value?.open(url, label, image, mount.value, markEditor);
    };
    image.addEventListener('click', open);
    image.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' || event.key === ' ') open(event);
    });
    dom.append(image);
    if (props.upload && String(node.attrs.src).startsWith('runner-asset:')) {
      const mark = document.createElement('button');
      mark.type = 'button';
      mark.className = 'button document-image-mark';
      mark.textContent = '标记截图';
      positions.set(image, getPos);
      mark.addEventListener('click', () => {
        if (!props.disabled) preview.value?.open(url, label, image, mount.value, markEditor, true);
      });
      dom.append(mark);
    }
  } else {
    dom.append(`图片待补 · ${label}`);
  }
  const remove = document.createElement('button');
  remove.type = 'button';
  remove.className = 'button document-image-remove';
  remove.textContent = '删除';
  remove.setAttribute('aria-label', `删除图片 · ${label}`);
  remove.addEventListener('click', () => {
    const pos = getPos();
    if (props.disabled || pos === undefined) return;
    view.dispatch(view.state.tr.delete(pos, pos + node.nodeSize));
    view.focus();
  });
  dom.append(remove);
  return { dom, stopEvent: (event: Event) => event.target !== dom };
}

function quoteView(node: DocumentNode) {
  const dom = document.createElement('blockquote');
  dom.className = 'document-quote';
  const contentDOM = document.createElement('div');
  const copy = document.createElement('button');
  copy.type = 'button';
  copy.className = 'button quote-copy';
  copy.contentEditable = 'false';
  copy.setAttribute('aria-live', 'polite');
  let text = '';

  function refresh(current: DocumentNode) {
    text = current.textBetween(0, current.content.size, '\n', '\n');
    copy.hidden = !props.requirements?.some((entry) => entry.text === text);
    copy.textContent = '复制原文';
  }

  copy.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(text);
      copy.textContent = '已复制';
    } catch {
      copy.textContent = '请选中文字复制';
    }
  });
  dom.append(contentDOM, copy);
  refresh(node);
  return {
    dom,
    contentDOM,
    update(current: DocumentNode) {
      if (current.type !== node.type) return false;
      refresh(current);
      return true;
    },
    stopEvent: (event: Event) => event.target === copy,
    ignoreMutation: (mutation: { type: string; target: Node }) =>
      mutation.type !== 'selection' && !contentDOM.contains(mutation.target),
  };
}

onMounted(() => {
  if (!mount.value) return;
  editor = new EditorView(mount.value, {
    state: editorState(baseline),
    editable: () => !props.disabled,
    attributes: {
      role: 'textbox',
      'aria-label': props.label || '草稿正文',
      'aria-multiline': 'true',
    },
    dispatchTransaction(transaction) {
      if (!editor) return;
      editor.updateState(editor.state.apply(transaction));
      if (!transaction.docChanged) return;
      const doc = editor.state.doc;
      lastValue = doc.eq(baseline) ? baselineValue : documentSerializer.serialize(doc);
      emit('update:modelValue', lastValue);
    },
    nodeViews: {
      image: imageView,
      blockquote: quoteView,
      draft_table(node) {
        const dom = document.createElement('div');
        dom.className = 'document-table';
        dom.contentEditable = 'false';
        dom.innerHTML = renderMarkdown(node.attrs.source, props.project);
        return { dom };
      },
    },
    handleClick(_view, _pos, event) {
      const link = event.target instanceof Element ? event.target.closest('a') : null;
      if (!link) return false;
      event.preventDefault();
      if (event.ctrlKey || event.metaKey) window.open(link.href, '_blank', 'noopener,noreferrer');
      return true;
    },
    handlePaste(_view, event) {
      const files = Array.from(event.clipboardData?.files ?? []).filter((file) =>
        file.type.startsWith('image/'),
      );
      if (!files.length || !props.upload) return false;
      void insertImages(files);
      return true;
    },
  });
});

watch(
  () => props.modelValue,
  (value) => {
    if (!editor || value === lastValue) return;
    baselineValue = lastValue = value;
    baseline = documentParser.parse(value);
    editor.updateState(editorState(baseline));
  },
);
watch(
  () => props.disabled,
  () => editor?.setProps({ editable: () => !props.disabled }),
);
onBeforeUnmount(() => {
  editor?.destroy();
  editor = undefined;
});

async function insertImages(files: File[]) {
  if (!editor || props.disabled || !props.upload || !files.length) return;
  const start = editor.state;
  const pictures = await props.upload(files);
  if (!editor || !pictures.length) return;
  const transaction = editor.state.tr;
  if (editor.state.doc === start.doc) transaction.setSelection(start.selection);
  const images = pictures.map((picture) => nodes.image!.create(picture));
  // 保留光标处周围的段落和现有图片。
  transaction.replaceSelectionWith(images.shift()!, false);
  if (images.length) transaction.insert(transaction.selection.to, Fragment.fromArray(images));
  editor.dispatch(transaction.scrollIntoView());
  const active = document.activeElement;
  if (active === document.body || mount.value?.parentElement?.contains(active)) editor.focus();
}
</script>

<template>
  <div class="bug-document">
    <div v-if="$slots.title" class="document-heading">
      <slot name="title" />
    </div>
    <div ref="mount" class="markdown document-content"></div>
    <ImagePreview ref="preview" />
  </div>
</template>
