import fs from 'node:fs/promises';

/**
 * 同一浏览器连接内的后台页面交接；只认动作创建围栏及原生opener，不搜索旧标签。
 * worker/MCP共用，调用方注入既有Page、target识别和后台能力，不创建浏览器连接。
 */
export function createPageHandoff({
  rootPage,
  rootTargetId,
  identifyPage,
  listTargetIds,
  enableBackground,
  backgroundPopup = null,
  crossOriginRules = async () => [],
  clock = () => Date.now(),
  sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
}) {
  const origin = new URL(rootPage.url()).origin;
  const family = new Map([[rootTargetId, { page: rootPage, parent: null, proof: {} }]]);
  const sessions = new Map();
  const closedChildren = new Map();
  let currentTargetId = rootTargetId;
  let busy = false;
  let lastHandoff = null;
  const currentPage = () => family.get(currentTargetId).page;
  const state = () => ({
    handoff_id: lastHandoff?.handoff_id || null,
    command_id: lastHandoff?.command_id || null,
    last_handoff: lastHandoff,
    root_target_id: rootTargetId,
    target_id: currentTargetId,
    active_target_id: currentTargetId,
    url: currentPage().url(),
    family: [...family].map(([target_id, item]) => ({
      target_id,
      parent_target_id: item.parent,
      url: item.page.url(),
      ...item.proof,
    })),
  });
  const expectedURL = async (contract) => {
    const cross = !!contract && 'source_url' in contract;
    if (
      !contract ||
      Object.keys(contract).sort().join(',') !==
        (cross
          ? 'expected_url,mode,project_id,source_url,timeout_ms,version'
          : 'expected_url,mode,timeout_ms,version') ||
      contract.version !== 1 ||
      contract.mode !== 'new_child' ||
      typeof contract.expected_url !== 'string' ||
      !Number.isInteger(contract.timeout_ms) ||
      contract.timeout_ms < 1 ||
      contract.timeout_ms > 10000
    )
      throw Error('PAGE_HANDOFF_INVALID_CONTRACT');
    const expected = new URL(contract.expected_url);
    const rules = cross ? await crossOriginRules(contract.project_id) : [];
    if (
      (cross
        ? currentTargetId !== rootTargetId ||
          currentPage().url() !== contract.source_url ||
          expected.protocol !== 'https:' ||
          expected.origin === origin ||
          !rules.some(
            (rule) =>
              rule.source_url === contract.source_url &&
              rule.target_origin === expected.origin &&
              rule.target_paths.includes(expected.pathname),
          )
        : expected.origin !== origin) ||
      expected.username ||
      expected.password ||
      expected.pathname === '/' ||
      expected.hash ||
      [...expected.searchParams.keys()].some(
        (key) => expected.searchParams.getAll(key).length !== 1,
      )
    )
      throw Error('PAGE_HANDOFF_EXPECTED_URL_NOT_BOUND');
    return expected;
  };
  const matches = (value, expected, exactQuery = false) => {
    try {
      const actual = new URL(value);
      return (
        !actual.username &&
        !actual.password &&
        actual.origin === expected.origin &&
        actual.pathname === expected.pathname &&
        (!exactQuery ||
          (!actual.hash &&
            [...actual.searchParams].length === [...expected.searchParams].length)) &&
        [...expected.searchParams].every(
          ([key, text]) =>
            actual.searchParams.getAll(key).length === 1 && actual.searchParams.get(key) === text,
        )
      );
    } catch {
      return false;
    }
  };
  const activeUrlAllowed = () => {
    const entry = family.get(currentTargetId);
    if (!entry?.proof.cross_origin) return false;
    return matches(entry.page.url(), new URL(entry.proof.expected_url), true);
  };
  const identify = async (page) => {
    const info = await identifyPage(page);
    return typeof info === 'string' ? { target_id: info } : info;
  };
  const lineage = async (page, source, sourceTargetId) => {
    const info = await identify(page);
    const opener = await page.opener();
    if (info.opener_id && info.opener_id !== sourceTargetId) return null;
    if (opener === source || info.opener_id === sourceTargetId)
      return { ...info, lineage: opener === source ? 'page_opener' : 'cdp_opener_id' };
    return null;
  };
  const runChild = async (contract, dispatch, commandId = null, intentId = null, options = {}) => {
    const expected = await expectedURL(contract);
    const cross = 'source_url' in contract;
    const requireBackground = cross || options.background_required === true;
    if (requireBackground && !backgroundPopup)
      throw Object.assign(Error('BACKGROUND_PAGE_HANDOFF_UNAVAILABLE'), { dispatched: false });
    if (busy) throw Error('PAGE_HANDOFF_BUSY');
    if (currentPage().isClosed()) throw Error('PAGE_HANDOFF_SOURCE_CLOSED');
    busy = true;
    const measurementStart = clock();
    const elapsed = () => Math.max(0, clock() - measurementStart);
    const timings = {
      schema: 1,
      baseline_started_ms: null,
      baseline_settled_ms: null,
      dispatch_started_ms: null,
      dispatch_settled_ms: null,
      first_page_event_ms: null,
      first_eligible_ms: null,
      bound_child_first_eligible_ms: null,
      handoff_scan_started_ms: null,
      background_started_ms: null,
      background_settled_ms: null,
      bound_ms: null,
      completed_ms: null,
      page_event_count: 0,
      eligibility_probe_count: 0,
    };
    const handoffId = crypto.randomUUID();
    const source = currentPage();
    const sourceTargetId = currentTargetId;
    const context = source.context();
    const baseline = new Set(context.pages());
    const born = new Set();
    const navigationListeners = new Map();
    const probing = new WeakSet();
    const eligibleTimes = new WeakMap();
    let measuring = true;
    let baselineTargets = null;
    let backgroundProof = null;
    const childLineage = async (page) => {
      if (backgroundProof) {
        const info = await identify(page);
        if (
          info.target_id === backgroundProof.target_id &&
          backgroundProof.source_target_id === sourceTargetId &&
          backgroundProof.background === true
        )
          return { ...info, lineage: 'guarded_background_create' };
        return null;
      }
      return lineage(page, source, sourceTargetId);
    };
    const probeEligibility = async (page) => {
      if (
        !measuring ||
        !baselineTargets ||
        timings.dispatch_started_ms === null ||
        probing.has(page)
      )
        return;
      probing.add(page);
      timings.eligibility_probe_count++;
      try {
        if (page.isClosed()) return;
        const proof = await childLineage(page);
        if (
          measuring &&
          proof &&
          !baselineTargets.has(proof.target_id) &&
          matches(page.url(), expected, cross)
        ) {
          const observedAt = elapsed();
          timings.first_eligible_ms ??= observedAt;
          if (!eligibleTimes.has(page)) eligibleTimes.set(page, observedAt);
        }
      } catch {
        /* 只读测量失败不改变正式guard、预算或派发结果。 */
      } finally {
        probing.delete(page);
      }
    };
    const onPage = (page) => {
      if (baseline.has(page)) return;
      born.add(page);
      timings.first_page_event_ms ??= elapsed();
      timings.page_event_count++;
      const onNavigation = () => {
        void probeEligibility(page);
      };
      if (typeof page.on === 'function') {
        page.on('framenavigated', onNavigation);
        navigationListeners.set(page, onNavigation);
      }
      void probeEligibility(page);
    };
    context.on('page', onPage);
    let receipt;
    const result = (status, extra = {}) => ({
      ...receipt,
      page_handoff: {
        ...state(),
        status,
        handoff_id: handoffId,
        command_id: commandId,
        intent_id: intentId,
        source_target_id: sourceTargetId,
        ...extra,
        timings: { ...timings, completed_ms: elapsed() },
      },
    });
    try {
      // 唯一业务派发。任何超时/歧义/未知回执都只返回事实，绝不重新调用dispatch。
      timings.baseline_started_ms = elapsed();
      baselineTargets = new Set(
        listTargetIds
          ? await listTargetIds()
          : await Promise.all([...baseline].map(async (page) => (await identify(page)).target_id)),
      );
      timings.baseline_settled_ms = elapsed();
      timings.dispatch_started_ms = elapsed();
      for (const page of born) void probeEligibility(page);
      try {
        if (requireBackground) {
          backgroundProof = await backgroundPopup(source, contract, dispatch);
          receipt = backgroundProof.receipt;
        } else receipt = await dispatch();
      } finally {
        timings.dispatch_settled_ms = elapsed();
      }
      if (receipt.dispatched === false) return result('not_dispatched');
      timings.handoff_scan_started_ms = elapsed();
      const deadline = clock() + contract.timeout_ms;
      let firstMatchAt = null;
      while (clock() < deadline) {
        if (source.isClosed()) return result('source_closed');
        const eligible = [];
        for (const page of born) {
          if (page.isClosed()) continue;
          const proof = await childLineage(page);
          if (
            proof &&
            !baselineTargets.has(proof.target_id) &&
            matches(page.url(), expected, cross)
          ) {
            const observedAt = elapsed();
            timings.first_eligible_ms ??= observedAt;
            if (!eligibleTimes.has(page)) eligibleTimes.set(page, observedAt);
            eligible.push({ page, proof });
          }
        }
        if (eligible.length > 1) return result('ambiguous_child');
        if (eligible.length === 1) {
          firstMatchAt ??= clock();
          if (clock() - firstMatchAt >= Math.min(60, contract.timeout_ms / 2)) {
            const { page, proof } = eligible[0];
            const targetId = proof.target_id;
            if (typeof targetId !== 'string' || !targetId || family.has(targetId))
              return result('invalid_child_target');
            // 身份确认与后台能力建立期间也可能导航，最后再核一次声明目标。
            timings.background_started_ms = elapsed();
            let session;
            try {
              session = await enableBackground(page);
            } finally {
              timings.background_settled_ms = elapsed();
            }
            if (
              page.isClosed() ||
              !matches(page.url(), expected, cross) ||
              !(await childLineage(page))
            ) {
              await session?.detach?.();
              return result('child_changed');
            }
            if (session) sessions.set(targetId, session);
            family.set(targetId, {
              page,
              parent: sourceTargetId,
              proof: {
                opener_target_id: proof.opener_id || sourceTargetId,
                opener_frame_id: proof.opener_frame_id || null,
                lineage: proof.lineage,
                creation_fence_id: handoffId,
                creation_verified: true,
                expected_url: expected.href,
                command_id: commandId,
                intent_id: intentId,
                ...(backgroundProof ? { background_creation_verified: true } : {}),
                ...(cross ? { cross_origin: true } : {}),
              },
            });
            currentTargetId = targetId;
            timings.bound_ms = elapsed();
            timings.bound_child_first_eligible_ms = eligibleTimes.get(page) ?? null;
            lastHandoff = {
              status: 'bound',
              handoff_id: handoffId,
              command_id: commandId,
              intent_id: intentId,
              source_target_id: sourceTargetId,
              target_id: targetId,
              url: page.url(),
              timings: { ...timings, completed_ms: elapsed() },
            };
            return result('bound', { dispatch_unknown: receipt.dispatched !== true });
          }
        } else firstMatchAt = null;
        await sleep(Math.min(20, Math.max(1, deadline - clock())));
      }
      return result(receipt.dispatched === true ? 'child_timeout' : 'delivery_unknown');
    } catch (error) {
      if (!receipt) throw error;
      return result('handoff_failed', { reason: String(error.message).slice(0, 100) });
    } finally {
      measuring = false;
      context.off('page', onPage);
      for (const [page, listener] of navigationListeners) page.off?.('framenavigated', listener);
      busy = false;
    }
  };
  const returnParent = async (expectedTargetId, commandId = null, intentId = null) => {
    if (busy) throw Error('PAGE_HANDOFF_BUSY');
    const sourceTargetId = currentTargetId;
    const parent = family.get(currentTargetId).parent;
    if (
      !parent ||
      parent !== expectedTargetId ||
      !family.has(parent) ||
      family.get(parent).page.isClosed()
    )
      throw Error('PAGE_HANDOFF_PARENT_UNAVAILABLE');
    if (new URL(family.get(parent).page.url()).origin !== origin)
      throw Error('PAGE_HANDOFF_PARENT_NAVIGATED');
    currentTargetId = parent;
    lastHandoff = {
      status: 'returned_parent',
      handoff_id: crypto.randomUUID(),
      command_id: commandId,
      intent_id: intentId,
      source_target_id: sourceTargetId,
      target_id: parent,
      url: currentPage().url(),
    };
    return {
      dispatched: true,
      page_handoff: {
        ...state(),
        status: 'returned_parent',
        intent_id: intentId,
        source_target_id: sourceTargetId,
      },
    };
  };
  const closeOwnedChildren = async (targets) => {
    if (busy || currentTargetId !== rootTargetId) throw Error('OWNED_PAGE_CLEANUP_REQUIRES_ROOT');
    if (!Array.isArray(targets) || !targets.length)
      throw Error('OWNED_PAGE_CLEANUP_PROOF_REQUIRED');
    const closed = [];
    const safety = await fs.readFile(
      new URL('./runner_core/entry_guard_page.js', import.meta.url),
      'utf8',
    );
    for (const proof of targets) {
      const previous = closedChildren.get(proof.target_id);
      if (
        previous &&
        previous.intent_id === proof.intent_id &&
        previous.creation_fence_id === proof.creation_fence_id
      ) {
        closed.push(proof.target_id);
        continue;
      }
      const child = family.get(proof.target_id);
      if (
        !child ||
        !child.parent ||
        proof.target_id === rootTargetId ||
        child.proof.creation_verified !== true ||
        proof.intent_id !== child.proof.intent_id ||
        proof.creation_fence_id !== child.proof.creation_fence_id
      )
        throw Error('OWNED_PAGE_CLEANUP_IDENTITY_MISMATCH');
      if (!child.page.isClosed()) {
        const actual = new URL(child.page.url()),
          expected = new URL(child.proof.expected_url);
        if (
          proof.verified_url !== child.page.url() ||
          actual.origin !== expected.origin ||
          actual.pathname !== expected.pathname
        )
          throw Error('OWNED_PAGE_CLEANUP_URL_CHANGED');
        const inspect = () => child.page.evaluate(`(${safety})({"operation":"inspect"})`);
        let checked = await inspect();
        const settledBy = clock() + 1800;
        while (
          !checked.safe &&
          checked.pending &&
          !checked.dirty &&
          !checked.visible_dialogs &&
          !checked.login &&
          checked.shadow_scan_complete &&
          clock() < settledBy
        ) {
          await sleep(60);
          if (child.page.isClosed() || child.page.url() !== proof.verified_url)
            throw Error('OWNED_PAGE_CLEANUP_URL_CHANGED');
          checked = await inspect();
        }
        if (checked.safe !== true) throw Error('OWNED_PAGE_CLEANUP_UNSAVED_OR_BUSY');
        await child.page.close({ runBeforeUnload: false });
      }
      await sessions
        .get(proof.target_id)
        ?.detach?.()
        .catch(() => {});
      sessions.delete(proof.target_id);
      closedChildren.set(proof.target_id, {
        intent_id: proof.intent_id,
        creation_fence_id: proof.creation_fence_id,
      });
      family.delete(proof.target_id);
      closed.push(proof.target_id);
    }
    return { closed_owned_target_ids: closed, root_target_id: rootTargetId, page_binding: state() };
  };
  return {
    currentPage,
    activeUrlAllowed,
    state,
    describe: state,
    runChild,
    returnParent,
    closeOwnedChildren,
    dispose: async () => {
      for (const session of sessions.values()) await session.detach();
    },
  };
}
