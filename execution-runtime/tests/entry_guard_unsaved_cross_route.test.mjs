/** 跨路由未保存业务表单保护；纯 DOM 模拟，不连接浏览器。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(
  new URL('../runner_core/entry_guard_page.js', import.meta.url),
  'utf8',
);

function fixture(type) {
  const timers = [];
  const assigned = [];
  const form = { innerText: '编辑业务表单', checkVisibility: () => true };
  const input = {
    tagName: 'INPUT',
    type,
    value: type === 'search' ? '未提交的业务内容' : 'on',
    checked: true,
    defaultChecked: false,
    defaultValue: '',
    isConnected: true,
    checkVisibility: () => true,
    getAttribute: () => null,
    closest: (selector) => (selector === 'form' ? form : null),
  };
  const location = {
    href: 'https://neutral.test/edit',
    origin: 'https://neutral.test',
    assign: (value) => assigned.push(value),
  };
  const document = {
    readyState: 'complete',
    querySelectorAll: (selector) => {
      if (selector === 'main,[role="main"],form') return [form];
      if (selector.startsWith('textarea')) {
        return selector.includes(`:not([type="${type}"])`) ? [] : [input];
      }
      if (selector === 'input[type="password"]') return [];
      if (selector.includes('checkbox') || selector.includes('search') || selector.includes('form'))
        return [input];
      return [];
    },
  };
  const context = vm.createContext({
    document,
    location,
    performance: { timeOrigin: 1 },
    URL,
    URLSearchParams,
    setTimeout: (callback) => timers.push(callback),
  });
  vm.runInContext(source, context);
  return { context, location, timers, assigned };
}

for (const type of ['checkbox', 'search']) {
  test(`跨路由恢复时保留表单内已修改的 ${type} 草稿`, () => {
    const page = fixture(type);
    const result = page.context.inspectEntryPage({
      operation: 'navigate',
      source_url: page.location.href,
      target_url: 'https://neutral.test/home',
    });
    page.timers.forEach((callback) => callback());
    assert.equal(result.dispatched, false);
    assert.equal(page.assigned.length, 0);
  });
}

test('跨路由恢复时保留开放 ShadowRoot 中的草稿', () => {
  const input = {
    tagName: 'TEXTAREA',
    value: '未保存内容',
    checkVisibility: () => true,
    getAttribute: () => null,
    closest: () => null,
  };
  const shadowRoot = {
    querySelectorAll: (selector) => (selector.startsWith('textarea') ? [input] : []),
  };
  const document = {
    readyState: 'complete',
    querySelectorAll: (selector) => (selector === '*' ? [{ shadowRoot }] : []),
  };
  const context = vm.createContext({
    document,
    location: { href: 'https://neutral.test/edit', origin: 'https://neutral.test' },
    performance: { timeOrigin: 1 },
    URL,
    URLSearchParams,
    setTimeout: () => assert.fail('草稿存在时不应安排导航'),
  });
  vm.runInContext(source, context);
  const result = context.inspectEntryPage({
    operation: 'navigate',
    source_url: context.location.href,
    target_url: 'https://neutral.test/home',
  });
  assert.equal(result.dispatched, false);
  assert.equal(result.dirty, true);
});
