/** 可信空查询键规则只规范化声明过的空值，不放宽其他参数或既有租约。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { managedOriginAuthorizer } from '../managed-origin-worker.mjs';
import { createManagedOriginTabs } from '../managed-origin-tabs.mjs';

function policy(ignored) {
  return {
    version: 1,
    products: {
      demo: [
        {
          origin: 'https://profile.test',
          path_prefix: '/user/',
          platform: 'demo',
          ...(ignored ? { ignored_empty_query_keys: ignored } : {}),
        },
      ],
    },
  };
}
const request = { product_id: 'demo', platform: 'demo', url: 'https://profile.test/user/abc' };
test('default is strict; only declared empty keys are ignored and other query bytes survive', () => {
  const strict = managedOriginAuthorizer(policy());
  const normalize = managedOriginAuthorizer(policy(['exSource'])).normalizeIdentity;
  assert.equal(
    strict.normalizeIdentity({ ...request, url: request.url + '?exSource=' }),
    request.url + '?exSource=',
  );
  for (const query of ['?exSource=', '?exSource', '?exSource=&exSource='])
    assert.equal(normalize({ ...request, url: request.url + query }), request.url);
  for (const query of [
    '?exSource=real',
    '?other=',
    '?exsource=',
    '?exSource=%20',
    '?exSource=&other=',
  ])
    assert.notEqual(normalize({ ...request, url: request.url + query }), request.url);
  assert.equal(
    normalize({ ...request, url: request.url + '?q=a%20b&exSource=&z=%2f' }),
    request.url + '?q=a%20b&z=%2f',
  );
  assert.equal(
    normalize({ ...request, url: request.url + '?exSource=&exSource=nonempty' }),
    request.url + '?exSource=nonempty',
  );
  assert.equal(
    normalize({ ...request, product_id: 'other', url: request.url + '?exSource=' }),
    request.url + '?exSource=',
  );
});

test('invalid ignored key policy fails before browser access', () => {
  for (const ignored of ['exSource', [null], [''], ['key=value'], Array(17).fill('a')])
    assert.throws(() => managedOriginAuthorizer(policy(ignored)), /POLICY_INVALID/);
});

test('old raw-hash ledger and armed recovery reconcile read-only under trusted new policy', async (t) => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'origin-empty-query-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const pages = new Map([['root', 'https://workspace.test/']]);
  const calls = { create: 0, recover: 0 };
  const strict = managedOriginAuthorizer(policy());
  const options = {
    ledgerPath: path.join(dir, 'ledger.json'),
    rootTargetId: 'root',
    authorize: strict,
    listTargets: async () => [...pages.keys()],
    inspectTarget: async (target_id) =>
      pages.has(target_id) ? { target_id, type: 'page', url: pages.get(target_id) } : null,
    createBackground: async (url) => {
      calls.create++;
      pages.set('owned', url);
      return { target_id: 'owned', created: true, background: true };
    },
    inspectCloseSafety: async () => ({ no_unsaved: true, no_pending: true }),
    closeTarget: async () => ({ closed: true, target_id: 'owned' }),
    dispatchTarget: async () => ({ observed: true }),
    recoverTarget: async (_id, _source, url) => {
      calls.recover++;
      pages.set('owned', url + '?exSource=');
      throw Error('unknown');
    },
  };
  const scope = { task_id: 'task', lease_id: 'lease' };
  const old = await createManagedOriginTabs(options);
  await old.acquire(scope, request);
  pages.set('owned', 'https://profile.test/home');
  await assert.rejects(() => old.recover(scope, request.url), /RECEIPT_UNKNOWN/);
  assert.equal((await old.status(scope)).recovery_state, 'armed');
  await assert.rejects(() => old.dispatch(scope, 'status', {}), /TARGET_CHANGED/);
  const trusted = managedOriginAuthorizer(policy(['exSource']));
  const current = await createManagedOriginTabs({
    ...options,
    authorize: trusted,
    normalizeIdentity: trusted.normalizeIdentity,
  });
  assert.equal((await current.acquire(scope, request)).recovered, true);
  const recovered = await current.recover(scope, request.url);
  assert.equal(recovered.recovered, true);
  assert.equal(recovered.dispatched, false);
  assert.equal((await current.status(scope)).recovery_state, 'confirmed');
  assert.equal((await current.dispatch(scope, 'status', {})).observed, true);
  assert.deepEqual(calls, { create: 1, recover: 1 });
  pages.set('owned', request.url + '?exSource=nonempty');
  await assert.rejects(() => current.dispatch(scope, 'status', {}), /TARGET_CHANGED/);
  pages.set('owned', request.url + '?another=');
  await assert.rejects(() => current.dispatch(scope, 'status', {}), /TARGET_CHANGED/);
});
