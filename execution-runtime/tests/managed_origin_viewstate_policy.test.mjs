/** 普通视图复选框只能按可信规则窄匹配；表单、表格和ShadowRoot草稿仍保护。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import { managedOriginAuthorizer } from '../managed-origin-worker.mjs';
const source = fs.readFileSync(
  new URL('../runner_core/entry_guard_page.js', import.meta.url),
  'utf8',
);
const rules = [{ label_selector: 'label.el-checkbox', exact_label: '只看指派' }];

function inspect({
  text = '只看指派',
  form = false,
  roleForm = false,
  table = false,
  shadow = false,
  multipleInputs = false,
  type = 'checkbox',
  configured = true,
} = {}) {
  const context = {
    location: { href: 'https://profile.test/user/abc' },
    performance: { timeOrigin: 1 },
  };
  let root;
  const label = {
    innerText: text,
    getRootNode: () => root,
    querySelectorAll: () => (multipleInputs ? [input, {}] : [input]),
  };
  const input = {
    tagName: 'INPUT',
    type,
    checked: true,
    defaultChecked: false,
    value: 'business-value',
    checkVisibility: () => true,
    getRootNode: () => root,
    getAttribute: () => null,
    closest: (selector) =>
      selector === 'form'
        ? form
          ? {}
          : null
        : selector === '[role="form"]'
          ? roleForm
            ? {}
            : null
          : selector === 'table,[role="table"],[role="grid"]'
            ? table
              ? {}
              : null
            : selector === 'label.el-checkbox'
              ? label
              : null,
  };
  const shadowRoot = {
    querySelectorAll: (selector) => (selector.startsWith('textarea') ? [input] : []),
  };
  const document = {
    readyState: 'complete',
    querySelectorAll: (selector) => {
      if (selector === '*') return shadow ? [{ shadowRoot }] : [];
      if (selector.startsWith('textarea')) return shadow ? [] : [input];
      return [];
    },
  };
  root = shadow ? shadowRoot : document;
  vm.createContext(Object.assign(context, { document }));
  vm.runInContext(source, context);
  return context.inspectEntryPage({
    operation: 'inspect',
    ...(configured ? { view_state_checkbox_rules: rules } : {}),
  });
}

test('trusted exact label is view state, default still protects changed checkbox', () => {
  const result = inspect();
  assert.equal(result.safe, true);
  assert.equal(result.dirty, false);
  assert.equal(result.view_state_checkbox_count, 1);
  assert.equal(inspect({ configured: false }).dirty, true);
});
for (const patch of [
  { text: '只看指派更多' },
  { text: '选中项目' },
  { form: true },
  { roleForm: true },
  { table: true },
  { shadow: true },
  { multipleInputs: true },
  { type: 'radio' },
]) {
  test('business selection stays protected: ' + JSON.stringify(patch), () => {
    assert.equal(inspect(patch).dirty, true);
    assert.equal(inspect(patch).view_state_checkbox_count, 0);
  });
}

test('view-state rules are restricted to matching trusted product/origin/path/platform', () => {
  const policy = {
    version: 1,
    products: {
      demo: [
        {
          origin: 'https://profile.test',
          path_prefix: '/user/',
          platform: 'demo',
          view_state_checkbox_rules: rules,
        },
      ],
    },
  };
  const authorize = managedOriginAuthorizer(policy);
  const request = { product_id: 'demo', url: 'https://profile.test/user/abc', platform: 'demo' };
  assert.equal(authorize.viewStateCheckboxRules(request).length, 1);
  for (const patch of [
    { product_id: 'other' },
    { platform: 'other' },
    { url: 'https://profile.test/home' },
    { url: 'https://other.test/user/abc' },
  ])
    assert.equal(authorize.viewStateCheckboxRules({ ...request, ...patch }).length, 0);
  for (const bad of [
    { label_selector: 'body', exact_label: '只看指派' },
    { label_selector: 'label', exact_label: '只看指派' },
    { label_selector: 'label.el-checkbox', exact_label: '只看指派', all: true },
  ]) {
    policy.products.demo[0].view_state_checkbox_rules = [bad];
    assert.throws(() => managedOriginAuthorizer(policy), /POLICY_INVALID/);
  }
});
