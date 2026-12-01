// 离线回归：使用模拟页面/固定样本核验本文件描述的契约，不连接浏览器或调用付费模型。
import test from 'node:test';
import assert from 'node:assert/strict';
import { chooseFrame, createEvidenceCapture } from '../evidence_capture.mjs';

const geometry = {
  viewport: { width: 1470, height: 780 },
  document: { width: 1470, height: 940 },
  scroll: { x: 0, y: 160 },
  anchors: [
    {
      key: 'new_plan_entry',
      required: true,
      present: true,
      inViewport: false,
      inDocument: true,
      clippedByScroller: false,
    },
  ],
};
test('includes document top even when entry is above the scrolled viewport', () => {
  const frame = chooseFrame(geometry);
  assert.equal(frame.mode, 'bounded_full_page');
  assert.equal(frame.contextComplete, true);
  assert.equal(frame.dimensions.width, 1470);
  assert.equal(frame.scale, 'css');
});
test('large documents retain entire viewport rather than a center crop', () => {
  const frame = chooseFrame({
    ...geometry,
    document: { width: 1900, height: 30000 },
    viewport: { width: 1900, height: 900 },
  });
  assert.equal(frame.mode, 'uncropped_viewport');
  assert.equal(frame.dimensions.width, 1900);
  assert.deepEqual(frame.missingContext, ['new_plan_entry']);
});
test('nested clipped brand header is not falsely labelled complete', () => {
  const frame = chooseFrame({
    ...geometry,
    anchors: [
      {
        key: 'brand_name',
        required: true,
        present: true,
        inDocument: true,
        inViewport: true,
        clippedByScroller: true,
      },
    ],
  });
  assert.equal(frame.contextComplete, false);
  assert.deepEqual(frame.missingContext, ['brand_name']);
});
test('oversized viewport is skipped, never cropped silently', () => {
  assert.throws(
    () =>
      chooseFrame({
        ...geometry,
        viewport: { width: 4000, height: 2000 },
        document: { width: 4000, height: 30000 },
      }),
    /pixel_limit_no_crop/,
  );
});
test('capture uses css pixels without clip, scrolling, resizing, or activation', async () => {
  const calls = [];
  const page = {
    evaluate: async () => geometry,
    screenshot: async (options) => {
      calls.push(options);
      return Buffer.from('image');
    },
  };
  const result = await createEvidenceCapture(() => page).capture();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].fullPage, true);
  assert.equal(calls[0].scale, 'css');
  assert.equal(calls[0].timeout, 800);
  assert.equal('clip' in calls[0], false);
  assert.equal(result.framing.contextComplete, true);
});

test('explicit budget deducts geometry time and never passes zero to native screenshot', async () => {
  let screenshotCalls = 0;
  const page = {
    evaluate: async () => {
      await new Promise((r) => setTimeout(r, 25));
      return geometry;
    },
    screenshot: async () => {
      screenshotCalls++;
      return Buffer.from('image');
    },
  };
  await assert.rejects(
    createEvidenceCapture(() => page).capture({ timeoutMs: 10, explicitBudget: true }),
    /budget_exhausted/,
  );
  assert.equal(screenshotCalls, 0);
  await assert.rejects(
    createEvidenceCapture(() => page).capture({ timeoutMs: 0, explicitBudget: true }),
    /invalid_screenshot_timeout/,
  );
});
