/**
 * 截图取景策略：保存真实页面像素与上下文完整性信息。
 * 输入：当前 Page 与像素上限；输出：JPEG Buffer，附带 framing 元数据。
 * 小页面使用受限整页，大页面保留完整视口；不滚动、不裁造内容、不改变焦点。
 * screenshot_queue 在取景前后比对 epoch，防止把变化后的画面当成原问题现场。
 */
// Genuine pixels only. Never scroll, resize, activate, or reconstruct the page.
export const CAPTURE_POLICY = 'bounded-document-css-v1';

/** 根据真实文档尺寸选择受限整页/完整视口，并标记被遮挡或缺失的身份上下文。 */
export function chooseFrame(geometry, { maxPixels = 2500000, maxHeight = 2400 } = {}) {
  const { viewport, document: doc, anchors = [] } = geometry;
  if (
    ![viewport.width, viewport.height, doc.width, doc.height].every(
      (n) => Number.isFinite(n) && n > 0,
    )
  )
    throw new Error('evidence_geometry_invalid');
  const fullPage = doc.width * doc.height <= maxPixels && doc.height <= maxHeight;
  const dimensions = fullPage ? doc : viewport;
  if (dimensions.width * dimensions.height > maxPixels)
    throw new Error('evidence_pixel_limit_no_crop');
  const missingContext = anchors
    .filter(
      (a) =>
        a.required &&
        (!a.present || a.clippedByScroller || (fullPage ? !a.inDocument : !a.inViewport)),
    )
    .map((a) => a.key);
  return {
    policy: CAPTURE_POLICY,
    mode: fullPage ? 'bounded_full_page' : 'uncropped_viewport',
    scale: 'css',
    dimensions,
    sourceViewport: viewport,
    sourceDocument: doc,
    scroll: geometry.scroll,
    missingContext,
    contextComplete: missingContext.length === 0,
    limitation: fullPage
      ? 'Nested scroll regions keep their current position'
      : 'Document exceeds bounded capture size; offscreen content is not included',
    anchors,
  };
}

/** 构造 epoch 与 capture，交由截图队列在同一现场前后比对。 */
export function createEvidenceCapture(getPage, options = {}) {
  // URL、方案、字段、弹窗和滚动位置共同代表现场；变化时旧截图不可归入原事件。
  const epoch = async () =>
    getPage().evaluate(() => ({
      url: location.href,
      active: document.querySelector('.ant-conversations-item-active')?.innerText,
      viewport: [innerWidth, innerHeight],
      scroll: [scrollX, scrollY],
      scrollRegions: [
        ...document.querySelectorAll(
          '.ant-modal-wrap,.card-grid-scroll-wrapper,.ant-conversations',
        ),
      ].map((e) => [e.scrollLeft, e.scrollTop]),
      dialogs: [...document.querySelectorAll('.ant-modal')]
        .filter((e) => e.checkVisibility())
        .map((e) => e.innerText.slice(0, 2500)),
      fields: [
        ...document.querySelectorAll('.ant-modal input:not([type=password]),.ant-modal textarea'),
      ]
        .filter((e) => e.checkVisibility())
        .map((e) => ({ id: e.id, value: e.value, checked: e.checked })),
    }));
  // 获取几何事实后拍真实 JPEG，不为“好看”而更改页面布局或滚动。
  const capture = async ({ timeoutMs, deadlineMs, explicitBudget = false } = {}) => {
    if (timeoutMs !== undefined && (!Number.isFinite(timeoutMs) || timeoutMs <= 0))
      throw Error('invalid_screenshot_timeout');
    if (deadlineMs !== undefined && (!Number.isFinite(deadlineMs) || deadlineMs <= 0))
      throw Error('invalid_screenshot_deadline');
    const monotonicNow = options.monotonicNow || (() => performance.now());
    const deadline =
      deadlineMs ?? (timeoutMs === undefined ? undefined : (await monotonicNow()) + timeoutMs);
    const page = getPage();
    const geometry = await page.evaluate((customAnchors) => {
      const viewport = { width: innerWidth, height: innerHeight };
      const doc = {
        width: Math.max(document.documentElement.scrollWidth, innerWidth),
        height: Math.max(document.documentElement.scrollHeight, innerHeight),
      };
      const anchor = (key, e, required = true) => {
        if (!e || !e.checkVisibility()) return { key, required, present: false };
        const r = e.getBoundingClientRect(),
          rect = { x: r.x + scrollX, y: r.y + scrollY, width: r.width, height: r.height };
        let clippedByScroller = false;
        for (
          let p = e.parentElement;
          p && p !== document.body && p !== document.documentElement;
          p = p.parentElement
        ) {
          const style = getComputedStyle(p),
            box = p.getBoundingClientRect();
          if (
            /auto|scroll|hidden|clip/.test(style.overflowY) &&
            (r.top < box.top - 1 || r.bottom > box.bottom + 1)
          )
            clippedByScroller = true;
          if (
            /auto|scroll|hidden|clip/.test(style.overflowX) &&
            (r.left < box.left - 1 || r.right > box.right + 1)
          )
            clippedByScroller = true;
        }
        return {
          key,
          required,
          present: r.width > 0 && r.height > 0,
          text: e.innerText,
          rect,
          clippedByScroller,
          inViewport:
            r.left >= 0 && r.top >= 0 && r.right <= innerWidth + 1 && r.bottom <= innerHeight + 1,
          inDocument:
            rect.x >= 0 &&
            rect.y >= 0 &&
            rect.x + rect.width <= doc.width + 1 &&
            rect.y + rect.height <= doc.height + 1,
        };
      };
      const newPlan = [...document.querySelectorAll('button')]
        .filter((e) => e.checkVisibility())
        .find((e) => e.innerText.replace(/\s/g, '') === '新建方案');
      const selected = [...document.querySelectorAll('.brand-card.selected .brand-name')];
      const brands = selected.length
        ? selected
        : [...document.querySelectorAll('.brand-card .brand-name')];
      const anchors = customAnchors
        ? customAnchors.map((spec) =>
            anchor(spec.key, document.querySelector(spec.selector), spec.required !== false),
          )
        : [
            anchor('new_plan_entry', newPlan),
            anchor('scheme_identity', document.querySelector('.ant-conversations-item-active')),
            ...brands.map((e, i) => anchor('brand_name_' + i, e)),
          ];
      return { viewport, document: doc, scroll: { x: scrollX, y: scrollY }, anchors };
    }, options.anchors ?? null);
    const framing = chooseFrame(geometry, options);
    const remaining = deadline === undefined ? 800 : Math.floor(deadline - (await monotonicNow()));
    if (remaining <= 0) throw Error('screenshot_capture_budget_exhausted');
    const image = await page.screenshot({
      type: 'jpeg',
      quality: 70,
      scale: 'css',
      fullPage: framing.mode === 'bounded_full_page',
      timeout: explicitBudget ? remaining : Math.min(800, remaining),
    });
    // Preserve the Buffer contract for existing bounded queue callers.
    image.framing = framing;
    return image;
  };
  return { epoch, capture };
}
