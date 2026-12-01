/** 原生select的浏览器默认值不能误报为未保存修改。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
const source = fs.readFileSync(
  new URL('../runner_core/entry_guard_page.js', import.meta.url),
  'utf8',
);
function inspect(options, extra = {}) {
  const field = {
    tagName: 'SELECT',
    type: 'select-one',
    options,
    checkVisibility: () => true,
    getAttribute: () => null,
    closest: () => null,
    ...extra,
  };
  const document = {
    readyState: 'complete',
    querySelectorAll: (selector) => (selector.startsWith('textarea') ? [field] : []),
  };
  const context = vm.createContext({
    document,
    location: { href: 'https://neutral.test/list' },
    performance: { timeOrigin: 1 },
  });
  vm.runInContext(source, context);
  return context.inspectEntryPage({ operation: 'inspect' });
}
const option = (selected, defaultSelected = false, disabled = false) => ({
  selected,
  defaultSelected,
  disabled,
});
test('未编辑的隐式首项默认选择是安全的', () =>
  assert.equal(inspect([option(true), option(false)]).dirty, false));
test('切换到其他项仍受保护', () =>
  assert.equal(inspect([option(false), option(true)]).dirty, true));
test('显式默认选择是安全的', () =>
  assert.equal(inspect([option(false), option(true, true)]).dirty, false));
test('首项禁用时下一个默认项是安全的', () =>
  assert.equal(inspect([option(false, false, true), option(true)]).dirty, false));
test('多选没有默认选中时不会误选首项', () =>
  assert.equal(inspect([option(false), option(false)], { multiple: true }).dirty, false));
