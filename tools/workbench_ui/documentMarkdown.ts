// 在可视化文档与工作台保存的 Markdown 之间转换。
import MarkdownIt from 'markdown-it';
import table from 'markdown-it/lib/rules_block/table.mjs';
import {
  defaultMarkdownParser,
  defaultMarkdownSerializer,
  MarkdownParser,
  MarkdownSerializer,
  schema as commonmark,
} from 'prosemirror-markdown';
import { Schema } from 'prosemirror-model';

const tokenizer = new MarkdownIt('commonmark', { html: false }).enable(['strikethrough', 'table']);

// 表格目前按原样保留，编辑周围文字时也能完整写回。
tokenizer.block.ruler.at(
  'table',
  (state, start, end, silent) => {
    const firstToken = state.tokens.length;
    const matched = table(state, start, end, silent);
    if (matched && !silent) {
      const lines: string[] = [];
      for (let line = start; line < state.line; line++) {
        const offset = state.bMarks[line]! + state.tShift[line]!;
        lines.push(state.src.slice(offset, state.eMarks[line]));
      }
      state.tokens.length = firstToken;
      state.push('draft_table', 'table', 0).content = lines.join('\n');
    }
    return matched;
  },
  { alt: ['paragraph', 'reference'] },
);

export const documentSchema = new Schema({
  nodes: commonmark.spec.nodes.addBefore('text', 'draft_table', {
    group: 'block',
    atom: true,
    attrs: { source: {} },
    toDOM: (node) => ['pre', node.attrs.source as string],
  }),
  marks: commonmark.spec.marks
    .update('link', {
      ...commonmark.spec.marks.get('link')!,
      parseDOM: [
        {
          tag: 'a[href]',
          getAttrs: (dom) => {
            const href = (dom as HTMLElement).getAttribute('href') ?? '';
            return tokenizer.validateLink(href) ? { href } : false;
          },
        },
      ],
      toDOM: (mark) => [
        'a',
        {
          ...mark.attrs,
          target: '_blank',
          rel: 'noopener noreferrer',
          title: mark.attrs.title || '按住 Ctrl 或 ⌘ 点击打开链接',
        },
        0,
      ],
    })
    .addToEnd('strike', { parseDOM: [{ tag: 's' }, { tag: 'del' }], toDOM: () => ['s', 0] }),
});

export const documentParser = new MarkdownParser(documentSchema, tokenizer, {
  ...defaultMarkdownParser.tokens,
  softbreak: { node: 'hard_break' },
  s: { mark: 'strike' },
  draft_table: { node: 'draft_table', getAttrs: (token) => ({ source: token.content }) },
});

export const documentSerializer = new MarkdownSerializer(
  {
    ...defaultMarkdownSerializer.nodes,
    draft_table(state, node) {
      const lines = (node.attrs.source as string).split('\n');
      lines.forEach((line, index) => {
        if (index) state.ensureNewLine();
        state.write(line);
      });
      state.closeBlock(node);
    },
  },
  { ...defaultMarkdownSerializer.marks, strike: { open: '~~', close: '~~', mixable: true } },
);
