/** 使用隔离headless Chrome及本地站点验证；不连接用户Chrome、不操作业务站点。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { chromium } from 'playwright-core';
import { createBackgroundPopup } from '../background-popup.mjs';
import { createPageHandoff } from '../page_handoff.mjs';

test(
  'real headless popup uses one background target in the same context and closes only its owned child',
  { timeout: 30000 },
  async () => {
    const server = http.createServer((_req, res) => {
      res.end(
        '<button id="open" onclick="window.open(\'/child?platform=one\',\'_blank\')">Open review</button>',
      );
    });
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    const base = `http://127.0.0.1:${server.address().port}`;
    let browser;
    try {
      browser = await chromium.launch({ channel: 'chrome', headless: true });
      const context = await browser.newContext();
      const root = await context.newPage();
      await root.goto(base + '/root');
      const old = await context.newPage();
      await old.goto(base + '/child?platform=one');
      const identifyPage = async (page) => {
        const session = await context.newCDPSession(page);
        try {
          const { targetInfo } = await session.send('Target.getTargetInfo');
          return {
            target_id: targetInfo.targetId,
            opener_id: targetInfo.openerId,
            browser_context_id: targetInfo.browserContextId,
          };
        } finally {
          await session.detach();
        }
      };
      const rootId = (await identifyPage(root)).target_id;
      const manager = createPageHandoff({
        rootPage: root,
        rootTargetId: rootId,
        identifyPage,
        backgroundPopup: createBackgroundPopup({ browser, identifyPage }),
        enableBackground: async () => null,
      });
      const contract = {
        version: 1,
        mode: 'new_child',
        expected_url: base + '/child?platform=one',
        timeout_ms: 5000,
      };
      const receipt = await manager.runChild(
        contract,
        async () => {
          await root.locator('#open').click();
          return { dispatched: true };
        },
        'command',
        'intent',
        { background_required: true },
      );
      assert.equal(receipt.page_handoff.status, 'bound');
      const child = manager.currentPage();
      assert.notEqual(child, old);
      assert.equal(child.context(), context);
      const proof = receipt.page_handoff.family.find(
        (item) => item.target_id === receipt.page_handoff.target_id,
      );
      assert.equal(proof.lineage, 'guarded_background_create');
      assert.equal(await root.evaluate(() => window.__runnerPopupCapture === undefined), true);
      assert.equal(root.listenerCount('filechooser'), 0);
      await manager.returnParent(rootId, 'return-command', 'return-intent');
      await manager.closeOwnedChildren([{ ...proof, verified_url: child.url() }]);
      assert.equal(child.isClosed(), true);
      assert.equal(root.isClosed(), false);
      assert.equal(old.isClosed(), false);
      assert.equal(context.pages().length, 2);
      await root.evaluate(() => {
        document.querySelector('#open').onclick = () => window.open('/unexpected', '_blank');
      });
      await assert.rejects(
        manager.runChild(
          contract,
          async () => {
            await root.locator('#open').click();
            return { dispatched: true };
          },
          'wrong-command',
          'wrong-intent',
          { background_required: true },
        ),
        /REQUEST_NOT_UNIQUE_OR_EXPECTED/,
      );
      assert.equal(context.pages().length, 2, '未知URL不能退回前台弹页');
      assert.equal(await root.evaluate(() => window.__runnerPopupCapture === undefined), true);
      await root.evaluate(() => {
        document.querySelector('#open').onclick = () => {
          setTimeout(() => window.open('/child?platform=one', '_blank'), 75);
        };
      });
      let clicks = 0;
      const unknown = await manager.runChild(
        contract,
        async () => {
          clicks++;
          await root.locator('#open').click();
          return { dispatched: null };
        },
        'unknown-command',
        'unknown-intent',
        { background_required: true },
      );
      assert.equal(unknown.page_handoff.status, 'bound');
      assert.equal(unknown.page_handoff.dispatch_unknown, true);
      assert.equal(clicks, 1, '未知原生回执不得重放点击');
      const unknownChild = manager.currentPage();
      const unknownProof = unknown.page_handoff.family.find(
        (row) => row.target_id === unknown.page_handoff.target_id,
      );
      await manager.returnParent(rootId, 'return-unknown', 'return-unknown-intent');
      await manager.closeOwnedChildren([{ ...unknownProof, verified_url: unknownChild.url() }]);
      assert.equal(context.pages().length, 2);
      await manager.dispose();
    } finally {
      if (browser) await browser.close();
      await new Promise((resolve) => server.close(resolve));
    }
  },
);
