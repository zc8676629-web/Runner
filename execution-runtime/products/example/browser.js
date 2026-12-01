/** 在本地表单里为唯一可见控件生成本轮观察结果和原生动作票据。 */
(args) => {
  const { step, inputs, identity } = args;
  const elements = [...document.querySelectorAll('[data-runner-example] #name')];
  const element = elements.length === 1 ? elements[0] : null;
  const ready = !!element?.checkVisibility() && !element.disabled;
  const token = crypto.randomUUID();
  const label = 'Name';
  const observed = {
    id: 'sample-form',
    name: 'Example form',
    url: location.href,
    origin: location.origin,
    platform: 'web',
    project_id: 'example',
  };
  const identityOk = !identity || (identity.url === observed.url && identity.id === observed.id);
  if (args.mode === 'guard') {
    const ticket = window.__runnerAutoTargets?.get(args.target);
    return {
      guarded:
        identityOk && ready && ticket?.token === args.token && ticket.element === element &&
        ticket.url === location.href,
    };
  }
  window.__runnerAutoTargets = new Map();
  if (ready && identityOk && step.op === 'fill') {
    window.__runnerAutoTargets.set('name', {
      element,
      field: label,
      label,
      token,
      url: location.href,
    });
  }
  const candidates = ready && identityOk && step.op === 'fill'
    ? [{ id: 'name', kind: 'fill', label, enabled: true }]
    : [];
  return {
    url: location.href,
    token,
    ready,
    after: identityOk && ready && (step.op === 'wait' || element.value === inputs.name),
    identity: observed,
    identity_ok: identityOk,
    candidates,
    visible_text: document.querySelector('main')?.innerText ?? '',
  };
};
