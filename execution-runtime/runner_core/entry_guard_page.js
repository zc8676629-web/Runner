/** 公共入口导航检查：只操作已绑定页面，不创建页面、聚焦或安装常驻监听。 */
function inspectEntryPage(args) {
  const visible = (node) => node.checkVisibility();
  const viewStateCheckbox = (node) => {
    const rules = args.view_state_checkbox_rules;
    if (
      !Array.isArray(rules) ||
      !rules.length ||
      node.tagName !== 'INPUT' ||
      node.type !== 'checkbox' ||
      node.getRootNode?.() !== document ||
      node.closest('form') ||
      node.closest('[role="form"]') ||
      node.closest('table,[role="table"],[role="grid"]')
    )
      return false;
    const normalize = (value) =>
      String(value || '')
        .replace(/\s+/g, ' ')
        .trim();
    return rules.some((rule) => {
      if (
        !rule ||
        typeof rule.label_selector !== 'string' ||
        !/^label(?:\.[A-Za-z][A-Za-z0-9_-]*)+$/.test(rule.label_selector) ||
        typeof rule.exact_label !== 'string' ||
        !rule.exact_label.trim()
      )
        return false;
      const label = node.closest(rule.label_selector);
      if (
        !label ||
        label.getRootNode?.() !== document ||
        normalize(label.innerText || label.textContent) !== rule.exact_label
      )
        return false;
      const inputs = [...label.querySelectorAll('input[type="checkbox"]')];
      return inputs.length === 1 && inputs[0] === node;
    });
  };
  const searchControl = (node) => {
    if (node.tagName !== 'INPUT') return false;
    if (node.closest('form')) return false;
    if (node.type === 'search' || node.getAttribute('role') === 'searchbox') return true;
    const label = node.getAttribute('aria-label') || node.getAttribute('placeholder') || '';
    return (
      !!node.closest('[role="search"]') || /^(搜索|查找|筛选|search\b|find\b|filter\b)/i.test(label)
    );
  };
  // 某些组件把纯展示图片浮层标作dialog。只排除确切无交互、无文本、
  // pointer-events:none的单图提示；真模态/警告框、可聚焦控件仍按弹窗保护。
  const passiveImagePreview = (node) => {
    try {
      if (node.tagName === 'DIALOG' || node.getAttribute('role') !== 'dialog' ||
          node.getAttribute('aria-modal') === 'true' || node.matches('.ant-modal') ||
          String(node.innerText || node.textContent || '').trim() ||
          getComputedStyle(node).pointerEvents !== 'none' ||
          (node.hasAttribute('tabindex') && Number(node.getAttribute('tabindex')) >= 0))
        return false;
      const children = [...node.querySelectorAll('*')];
      return children.filter((child) => child.tagName === 'IMG').length === 1 &&
        children.every((child) => ['DIV', 'SPAN', 'IMG'].includes(child.tagName) &&
          getComputedStyle(child).pointerEvents === 'none' &&
          !child.hasAttribute('tabindex') && !child.hasAttribute('contenteditable') &&
          !child.getAttribute('role') && !child.hasAttribute('onclick'));
    } catch {
      return false; // 样式/结构不明时继续保护，不把不可观察当成纯展示。
    }
  };
  const facts = () => {
    // 插件和 Web 组件可能把草稿放在开放 ShadowRoot 中；跨根统一检查，过多时保守阻断。
    const roots = [document];
    let shadowScanComplete = true;
    for (let index = 0; index < roots.length; index += 1) {
      for (const node of roots[index].querySelectorAll('*')) {
        if (!node.shadowRoot) continue;
        if (roots.length >= 65) {
          shadowScanComplete = false;
          break;
        }
        roots.push(node.shadowRoot);
      }
      if (!shadowScanComplete) break;
    }
    const queryAll = (selector) => roots.flatMap((root) => [...root.querySelectorAll(selector)]);
    const dialogNodes = queryAll('[role="dialog"],[role="alertdialog"],.ant-modal').filter(visible);
    const passivePreviews = dialogNodes.filter(passiveImagePreview);
    const dialogs = dialogNodes.filter((node) => !passivePreviews.includes(node));
    // 音量、进度等滑块是播放器状态而非草稿，带值也不应阻断入口恢复。
    const fields = queryAll(
      'textarea,input:not([type="hidden"]):not([type="button"]):not([type="submit"]):not([type="range"]),select,[contenteditable="true"]',
    ).filter((node) => visible(node) && !node.disabled && !node.readOnly);
    const viewStateCheckboxes = new Set(fields.filter(viewStateCheckbox));
    // 搜索条件属于页面视图状态；保持有值的业务表单与编辑区保护，避免把搜索误判成草稿。
    const dirtyFields = fields.filter((node) => {
      if (searchControl(node) || viewStateCheckboxes.has(node)) return false;
      if (node.type === 'checkbox' || node.type === 'radio')
        return node.checked !== node.defaultChecked;
      if (node.tagName === 'SELECT') {
        const options = [...node.options];
        const defaults = options.filter((option) => option.defaultSelected);
        // 原生单选没有 selected 属性时，会默认选首个可用项；这不代表用户改了表单。
        const implicit =
          !node.multiple && !(node.size > 1)
            ? options.find((option) => !option.disabled && !option.closest?.('optgroup[disabled]'))
            : undefined;
        const baseline = new Set(node.multiple ? defaults : [defaults.at(-1) || implicit]);
        return options.some((option) => option.selected !== baseline.has(option));
      }
      return !!String(node.value ?? node.textContent ?? '').trim();
    });
    const dirty = dirtyFields.length > 0;
    const pending = queryAll('[aria-busy="true"],[data-submitting="true"],.ant-btn-loading').some(
      visible,
    );
    const login = queryAll('input[type="password"]').some(visible);
    // 同页刷新会丢失复选框、浮层等无法从文本输入判断的草稿；有业务内容时保守停下。
    const applicationContent = queryAll('main,[role="main"],form').some(
      (node) => visible(node) && !!String(node.innerText || node.textContent || '').trim(),
    );
    return {
      url: location.href,
      epoch: performance.timeOrigin,
      document_ready: document.readyState !== 'loading',
      visible_dialogs: dialogs.length,
      passive_image_previews: passivePreviews.length,
      dirty,
      view_state_checkbox_count: viewStateCheckboxes.size,
      dirty_fields: dirtyFields.map((node) => ({
        tag: node.tagName,
        type: node.type || null,
        role: node.getAttribute('role'),
        label: node.getAttribute('aria-label'),
        placeholder: node.getAttribute('placeholder'),
        class_name: node.className,
        in_form: !!node.closest('form'),
      })),
      pending,
      login,
      application_content: applicationContent,
      shadow_scan_complete: shadowScanComplete,
      safe: shadowScanComplete && !dialogs.length && !dirty && !pending && !login,
    };
  };
  const before = facts();
  if (args.operation === 'inspect') return before;
  if (args.operation !== 'navigate' || location.href !== args.source_url || !before.safe) {
    return { dispatched: false, reason: 'entry_navigation_unsafe_or_source_changed', ...before };
  }
  const destination = new URL(args.target_url);
  if (destination.origin !== location.origin || destination.username || destination.password) {
    return { dispatched: false, reason: 'entry_navigation_origin_mismatch' };
  }
  // 同路径的查询参数可能代表草稿来源或对象身份，不能当成可丢弃的页面状态。
  const current = new URL(location.href);
  const currentQuery = new URLSearchParams(current.search);
  const destinationQuery = new URLSearchParams(destination.search);
  currentQuery.sort();
  destinationQuery.sort();
  if (
    current.pathname === destination.pathname &&
    (currentQuery.toString() !== destinationQuery.toString() || current.hash !== destination.hash)
  ) {
    return { dispatched: false, reason: 'entry_navigation_context_would_be_lost' };
  }
  if (current.pathname === destination.pathname && before.application_content) {
    return { dispatched: false, reason: 'entry_navigation_same_page_may_contain_draft' };
  }
  // 等RPC返回后再离开文档；实际导航前重新检查，未知回执由Python账本只读核查。
  setTimeout(() => {
    const latest = facts();
    if (
      location.href === args.source_url &&
      latest.safe &&
      !(current.pathname === destination.pathname && latest.application_content)
    )
      location.assign(destination.href);
  }, 50);
  return { dispatched: true, scheduled: true, ...before };
}
