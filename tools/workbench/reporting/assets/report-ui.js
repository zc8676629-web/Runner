(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const tabs = [...document.querySelectorAll('#page-tabs [role="tab"]')];
  const pages = tabs.map(tab => tab.dataset.page);
  const data = JSON.parse($('report-data').textContent);
  let page = 'overview';
  let imageTrigger = null;
  const motion = () => !window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  function reveal(el) {
    if (!el || !motion() || !el.animate) return;
    el.getAnimations().forEach(animation => animation.cancel());
    el.animate([{ opacity: .35, transform: 'translateY(5px)' }, { opacity: 1, transform: 'translateY(0)' }], { duration: 180, easing: 'cubic-bezier(0.16, 1, 0.3, 1)' });
  }
  function setPage(next, animate = true) {
    if (!pages.includes(next)) next = 'overview';
    const changed = next !== page;
    page = next;
    tabs.forEach(tab => {
      const active = tab.dataset.page === next;
      tab.setAttribute('aria-selected', String(active));
      tab.tabIndex = active ? 0 : -1;
      $(tab.getAttribute('aria-controls')).hidden = !active;
    });
    $('page-tabs').dataset.page = next;
    if (animate && changed) { reveal($(`panel-${next}`)); window.scrollTo({ top: 0, behavior: 'instant' }); }
    try { history.replaceState(null, '', `#${next}`); } catch (_) { /* Local readers can restrict history. */ }
  }
  // Each record page owns its filters, current record and directory state.
  function setupRecords(panelId, records, ids) {
    const panel = $(panelId);
    if (!panel) return;
    const get = key => panel.querySelector(`#${ids[key]}`);
    const options = [...panel.querySelectorAll('.bug-option')];
    const articles = [...panel.querySelectorAll('.bug-article')];
    const articleById = new Map(articles.map(article => [article.id, article]));
    let selected = records[0]?.id || null;
    let visible = records.map(record => record.id);
    function selectRecord(id, animate = true, moveFocus = false) {
      if (!visible.includes(id)) return;
      const article = articleById.get(id);
      if (!article) return;
      const changed = selected !== id;
      selected = id;
      options.forEach(option => option.setAttribute('aria-current', String(option.dataset.id === id)));
      articles.forEach(item => { item.hidden = item.id !== id; });
      const index = visible.indexOf(id);
      get('previous').disabled = index <= 0;
      get('next').disabled = index >= visible.length - 1;
      get('position').textContent = `${index + 1} / ${visible.length}`;
      if (animate && changed) reveal(article);
      if (moveFocus) {
        article.querySelector('h2')?.focus({ preventScroll: true });
        get('detail').scrollIntoView({ behavior: 'instant', block: 'start' });
      }
    }
    function filterRecords(animate = true) {
      const query = get('search').value.trim().toLocaleLowerCase();
      const priority = get('priority').value;
      const status = get('status').value;
      visible = records.filter(record => (!priority || record.priority === priority) && (!status || record.status === status) && (!query || record.search.toLocaleLowerCase().includes(query))).map(record => record.id);
      options.forEach(option => { option.hidden = !visible.includes(option.dataset.id); });
      get('count').textContent = `${visible.length} / ${records.length} 条`;
      get('empty').hidden = visible.length > 0;
      get('detail').hidden = visible.length === 0;
      get('directoryEmpty').hidden = visible.length > 0;
      if (visible.length) selectRecord(visible.includes(selected) ? selected : visible[0], animate);
    }
    options.forEach(option => option.addEventListener('click', () => selectRecord(option.dataset.id, true, true)));
    get('search').addEventListener('input', () => filterRecords());
    get('priority').addEventListener('change', () => filterRecords());
    get('status').addEventListener('change', () => filterRecords());
    get('clear').addEventListener('click', () => {
      get('search').value = ''; get('priority').value = ''; get('status').value = '';
      filterRecords(); get('search').focus();
    });
    get('previous').addEventListener('click', () => selectRecord(visible[visible.indexOf(selected) - 1], true, true));
    get('next').addEventListener('click', () => selectRecord(visible[visible.indexOf(selected) + 1], true, true));
    filterRecords(false);
  }
  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => setPage(tab.dataset.page));
    tab.addEventListener('keydown', event => {
      let next = null;
      if (event.key === 'ArrowRight') next = (index + 1) % tabs.length;
      if (event.key === 'ArrowLeft') next = (index + tabs.length - 1) % tabs.length;
      if (event.key === 'Home') next = 0;
      if (event.key === 'End') next = tabs.length - 1;
      if (next === null) return;
      event.preventDefault(); tabs[next].focus(); setPage(tabs[next].dataset.page);
    });
  });
  $('open-bugs')?.addEventListener('click', () => { setPage('bugs'); $('tab-bugs').focus({ preventScroll: true }); });
  setupRecords('panel-bugs', data.bugs || [], {
    search: 'bug-search', priority: 'priority-filter', status: 'status-filter', count: 'filter-count',
    directoryEmpty: 'directory-empty', detail: 'bug-detail', empty: 'empty-state', clear: 'clear-filters',
    previous: 'previous-bug', next: 'next-bug', position: 'detail-position'
  });
  setupRecords('panel-optimizations', data.optimizations || [], {
    search: 'optimization-search', priority: 'optimization-priority-filter', status: 'optimization-status-filter', count: 'optimization-filter-count',
    directoryEmpty: 'optimization-directory-empty', detail: 'optimization-detail', empty: 'optimization-empty-state', clear: 'optimization-clear-filters',
    previous: 'previous-optimization', next: 'next-optimization', position: 'optimization-detail-position'
  });
  document.querySelectorAll('.image-button').forEach(button => button.addEventListener('click', () => {
    imageTrigger = button;
    const source = button.querySelector('img');
    $('lightbox-image').src = source.src;
    $('lightbox-image').alt = source.alt;
    $('lightbox-caption').textContent = source.alt;
    $('image-stage').classList.remove('is-original');
    $('image-size').textContent = '原始尺寸';
    $('image-size').setAttribute('aria-pressed', 'false');
    if (!$('lightbox').open) $('lightbox').showModal();
    reveal($('lightbox'));
  }));
  $('close-image').addEventListener('click', () => $('lightbox').close());
  $('image-size').addEventListener('click', () => {
    const original = $('image-stage').classList.toggle('is-original');
    $('image-size').textContent = original ? '适应窗口' : '原始尺寸';
    $('image-size').setAttribute('aria-pressed', String(original));
    reveal($('lightbox-image'));
  });
  $('lightbox').addEventListener('click', event => {
    if (event.target !== $('lightbox')) return;
    const bounds = $('lightbox').getBoundingClientRect();
    if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) $('lightbox').close();
  });
  $('lightbox').addEventListener('close', () => { $('lightbox-image').removeAttribute('src'); imageTrigger?.focus({ preventScroll: true }); });
  const hashPage = () => location.hash.slice(1);
  window.addEventListener('hashchange', () => setPage(hashPage()));
  setPage(hashPage(), false);
})();
