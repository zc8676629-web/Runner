/** 基于当前弹窗候选执行语义恢复；策略由产品声明，Jev不能扩大允许的操作。 */
async (request, envelope) => {
  const { mode, step = {}, target, token, inputs = {} } = request;
  const policy = step.modal_choice;
  const visible = (e) => !!e?.isConnected && e.checkVisibility();
  const label = (e) => (e.innerText || e.getAttribute('aria-label') || '').trim();
  const dialogs = [...document.querySelectorAll('[role="dialog"],[role="alertdialog"]')].filter(
    visible,
  );
  const matches = dialogs.filter((d) =>
    policy.contains.every((text) => d.innerText.includes(text)),
  );
  const buttons =
    matches.length === 1 && dialogs.length === 1
      ? [...matches[0].querySelectorAll('button')].filter(
          (b) => visible(b) && !b.disabled && label(b),
        )
      : [];
  const allowed = (b) => policy.allowed_labels.includes(label(b));
  const currentUrl = location.href;
  const saved = window.__runnerAutoTargets?.get(target);
  if (mode === 'guard')
    return {
      guarded:
        !!envelope.identity_ok &&
        !!saved &&
        saved.token === token &&
        saved.url === currentUrl &&
        saved.product_id === envelope.identity.project_id &&
        saved.object_id === envelope.identity.object_id &&
        buttons.includes(saved.element) &&
        saved.label === label(saved.element) &&
        allowed(saved.element),
    };
  if (mode !== 'observe') return { dispatched: false, terminal: true };
  const observationToken = crypto.randomUUID();
  const targets = new Map();
  const candidates = envelope.identity_ok
    ? buttons.map((element, index) => {
        const id = `modal:${index}`;
        targets.set(id, {
          element,
          token: observationToken,
          url: currentUrl,
          label: label(element),
          product_id: envelope.identity.project_id,
          object_id: envelope.identity.object_id,
        });
        return {
          id,
          label: label(element),
          role: 'button',
          kind: 'click',
          context: matches[0].innerText,
        };
      })
    : [];
  window.__runnerAutoTargets = targets;
  return {
    ...envelope,
    url: currentUrl,
    token: observationToken,
    ready: !!envelope.identity_ok && matches.length === 1,
    after:
      !!envelope.identity_ok &&
      dialogs.length === 0 &&
      location.pathname === inputs.recovery_destination,
    candidates,
    page: {
      title: document.title,
      text: matches[0]?.innerText || document.body.innerText.slice(-1200),
      region: 'recovery dialog',
    },
  };
};
