/**
 * 仅供离线测试的源码读取工具。
 * 用 AST 的节点边界提取页面函数，而不是依赖空格、行号或格式化后的换行。
 * @babel/parser 是开发依赖；真实 Runner 执行不加载本模块。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { createRequire } from 'node:module';
const require = createRequire(import.meta.url);
const { parse } = require('@babel/parser');

const parsed = new Map();
function ast(source) {
  if (!parsed.has(source))
    parsed.set(source, parse(source, { sourceType: 'unambiguous', tokens: true }));
  return parsed.get(source);
}
function visit(node, predicate) {
  if (!node || typeof node !== 'object') return null;
  if (predicate(node)) return node;
  for (const [key, value] of Object.entries(node)) {
    if (['tokens', 'comments', 'loc', 'extra'].includes(key)) continue;
    for (const child of Array.isArray(value) ? value : [value]) {
      const found = visit(child, predicate);
      if (found) return found;
    }
  }
  return null;
}
export function readExpressionSource(url) {
  const source = fs.readFileSync(url, 'utf8');
  const statement = ast(source).program.body[0];
  return statement?.type === 'ExpressionStatement'
    ? source.slice(statement.expression.start, statement.expression.end)
    : source;
}
export function variableSource(source, name, { expression = false } = {}) {
  const node = visit(
    ast(source).program,
    (node) => node.type === 'VariableDeclarator' && node.id?.name === name,
  );
  assert.ok(node, `Missing variable ${name}`);
  return expression
    ? source.slice(node.init.start, node.init.end)
    : `const ${source.slice(node.start, node.end)};`;
}
export function propertySource(source, name, { expression = false } = {}) {
  const tree = ast(source).program;
  const tests = visit(
    tree,
    (node) => node.type === 'VariableDeclarator' && node.id?.name === 'tests',
  );
  const named = (node) =>
    node.type === 'ObjectProperty' && (node.key?.name ?? node.key?.value) === name;
  const node = (tests && visit(tests.init, named)) || visit(tree, named);
  assert.ok(node, `Missing object property ${name}`);
  return expression
    ? source.slice(node.value.start, node.value.end)
    : source.slice(node.start, node.end);
}
export function statementsBetween(source, first, next) {
  const nameOf = (node) => node.type === 'VariableDeclaration' && node.declarations[0]?.id?.name;
  let interval;
  visit(ast(source).program, (node) => {
    if (!Array.isArray(node.body)) return false;
    const start = node.body.find((child) => nameOf(child) === first);
    const end = node.body.find((child) => nameOf(child) === next);
    if (!start || !end || end.start <= start.start) return false;
    interval = source.slice(start.start, end.start);
    return true;
  });
  assert.ok(interval, `Missing statement interval ${first} .. ${next}`);
  return interval;
}
export function statementsUntilIf(source, first, text) {
  const body = ast(source).program.body[0].expression.body.body;
  const start = body.find(
    (node) => node.type === 'VariableDeclaration' && node.declarations[0]?.id?.name === first,
  );
  const end = body.find(
    (node) =>
      node.type === 'IfStatement' &&
      node.start > start?.start &&
      visit(node.test, (value) => value.type === 'StringLiteral' && value.value === text),
  );
  assert.ok(start && end, `Missing interval ${first} .. if ${text}`);
  return source.slice(start.start, end.start);
}
export function codeTokens(source) {
  return ast(source)
    .tokens.filter((token) => token.type.label && token.type.label !== 'eof')
    .map((token) => source.slice(token.start, token.end))
    .join('')
    .replace(/,([}\])])/g, '$1')
    .replace(/\(([a-zA-Z_$][\w$]*)\)=>/g, '$1=>');
}
export function assertCodeMatch(source, pattern) {
  assert.match(codeTokens(source), new RegExp(pattern.source.replace(/\s+/g, ''), pattern.flags));
}
export function assertCodeDoesNotMatch(source, pattern) {
  assert.doesNotMatch(
    codeTokens(source),
    new RegExp(pattern.source.replace(/\s+/g, ''), pattern.flags),
  );
}
export function ifSource(source, literal) {
  const node = visit(
    ast(source).program,
    (node) =>
      node.type === 'IfStatement' &&
      visit(node.test, (child) => child.type === 'StringLiteral' && child.value === literal),
  );
  assert.ok(node, `Missing if branch for ${literal}`);
  return source.slice(node.start, node.end);
}
