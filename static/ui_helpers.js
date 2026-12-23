/* ============================================================
   ui_helpers.js — Global UI/UX helpers for Jindal Yard Manager
   Scope: static/templates only. Does not require backend changes.
============================================================ */
(function () {
  'use strict';

  const DOC = document;
  const WIN = window;
  const UI_VERSION = 'uiux-20260527-3d-safe-1';

  function isYard3DPage() {
    try {
      const p = WIN.location && WIN.location.pathname ? WIN.location.pathname : '';
      return /^(\/3d|\/yard_3d)/.test(p) || !!DOC.querySelector('#canvas-container') || DOC.body?.classList?.contains('yard-3d-page');
    } catch (e) { return false; }
  }
  const prefersReducedMotion = WIN.matchMedia && WIN.matchMedia('(prefers-reduced-motion: reduce)').matches;
  let activeFetchCount = 0;
  let loaderTimer = null;
  let currentConfirmResolve = null;
  let currentConfirmReject = null;
  let tableIdCounter = 0;

  const qs = (sel, root = DOC) => root.querySelector(sel);
  const qsa = (sel, root = DOC) => Array.from(root.querySelectorAll(sel));

  function ready(fn) {
    if (DOC.readyState === 'loading') DOC.addEventListener('DOMContentLoaded', fn, { once: true });
    else fn();
  }

  function create(tag, className, text) {
    const el = DOC.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function icon(name) {
    const i = create('i');
    i.setAttribute('data-lucide', name);
    return i;
  }

  function refreshIcons(root) {
    if (WIN.lucide && typeof WIN.lucide.createIcons === 'function') {
      try {
        if (root) {
          const nodes = qsa('[data-lucide]', root);
          if (nodes.length) WIN.lucide.createIcons({ nodes });
        } else {
          WIN.lucide.createIcons();
        }
      } catch (e) {}
    }
  }

  function ensureCoreDom() {
    if (!qs('#uiTopProgress')) {
      const top = create('div', 'ui-top-progress');
      top.id = 'uiTopProgress';
      top.setAttribute('aria-hidden', 'true');
      top.innerHTML = '<div class="ui-top-progress__bar"></div>';
      DOC.body.appendChild(top);
    }

    if (!qs('#uiGlobalLoader')) {
      const loader = create('div', 'ui-global-loader');
      loader.id = 'uiGlobalLoader';
      loader.setAttribute('role', 'status');
      loader.setAttribute('aria-live', 'polite');
      loader.innerHTML = [
        '<div class="ui-loader-card">',
        '  <div class="ui-loader-row">',
        '    <div class="ui-loader-spinner" aria-hidden="true"></div>',
        '    <div>',
        '      <p class="ui-loader-title" id="uiLoaderTitle">Working on it</p>',
        '      <p class="ui-loader-message" id="uiLoaderMessage">Please wait while the latest data is prepared.</p>',
        '    </div>',
        '  </div>',
        '  <div class="ui-loader-progress" aria-hidden="true"><span></span></div>',
        '</div>'
      ].join('');
      DOC.body.appendChild(loader);
    }

    if (!qs('#uiToastStack')) {
      const stack = create('div', 'ui-toast-stack');
      stack.id = 'uiToastStack';
      stack.setAttribute('aria-live', 'polite');
      stack.setAttribute('aria-relevant', 'additions');
      DOC.body.appendChild(stack);
    }

    if (!qs('#uiConfirmModal')) {
      const modal = create('div', 'ui-modal-overlay');
      modal.id = 'uiConfirmModal';
      modal.setAttribute('role', 'dialog');
      modal.setAttribute('aria-modal', 'true');
      modal.setAttribute('aria-labelledby', 'uiConfirmTitle');
      modal.innerHTML = [
        '<div class="ui-modal-card">',
        '  <div class="ui-modal-head">',
        '    <div class="ui-modal-icon"><i data-lucide="triangle-alert"></i></div>',
        '    <h2 class="ui-modal-title" id="uiConfirmTitle">Confirm action</h2>',
        '  </div>',
        '  <p class="ui-modal-body" id="uiConfirmMessage">Are you sure you want to continue?</p>',
        '  <div class="ui-modal-actions">',
        '    <button type="button" class="ui-modal-btn" id="uiConfirmCancel">Cancel</button>',
        '    <button type="button" class="ui-modal-btn ui-modal-btn--danger" id="uiConfirmOk">Continue</button>',
        '  </div>',
        '</div>'
      ].join('');
      DOC.body.appendChild(modal);
      modal.addEventListener('click', (e) => { if (e.target === modal) closeConfirm(false); });
      qs('#uiConfirmCancel', modal).addEventListener('click', () => closeConfirm(false));
      qs('#uiConfirmOk', modal).addEventListener('click', () => closeConfirm(true));
      refreshIcons(modal);
    }

    if (!qs('#uiLiveChip')) {
      const chip = create('div', 'ui-live-chip');
      chip.id = 'uiLiveChip';
      chip.innerHTML = [
        '<span class="ui-live-dot" aria-hidden="true"></span>',
        '<span id="uiLiveLabel">Ready</span>',
        '<button type="button" id="uiManualRefresh" title="Refresh this page data" aria-label="Refresh this page data"><i data-lucide="refresh-cw"></i></button>'
      ].join('');
      DOC.body.appendChild(chip);
      qs('#uiManualRefresh', chip).addEventListener('click', () => {
        refreshLiveRegions(true);
        showToast('Refresh requested', 'info', { title: 'Live refresh' });
      });
      refreshIcons(chip);
    }
  }

  function setTopProgress(active) {
    const el = qs('#uiTopProgress');
    if (!el) return;
    el.classList.toggle('is-active', !!active);
    const chip = qs('#uiLiveChip');
    if (chip) chip.classList.toggle('is-busy', !!active);
  }

  function setGlobalLoading(active, message, title) {
    ensureCoreDom();
    const loader = qs('#uiGlobalLoader');
    const titleEl = qs('#uiLoaderTitle');
    const msgEl = qs('#uiLoaderMessage');
    if (titleEl && title) titleEl.textContent = title;
    if (msgEl && message) msgEl.textContent = message;
    if (loader) loader.classList.toggle('is-active', !!active);
  }

  function setButtonLoading(btn, isLoading, loadingText) {
    if (!btn) return;
    if (isLoading) {
      if (!btn.dataset.uiOriginalHtml) btn.dataset.uiOriginalHtml = btn.innerHTML;
      btn.classList.add('ui-btn-loading');
      btn.setAttribute('aria-busy', 'true');
      if (loadingText) btn.innerHTML = `<span>${loadingText}</span>`;
      if ('disabled' in btn) btn.disabled = true;
    } else {
      btn.classList.remove('ui-btn-loading');
      btn.removeAttribute('aria-busy');
      if (btn.dataset.uiOriginalHtml) {
        btn.innerHTML = btn.dataset.uiOriginalHtml;
        delete btn.dataset.uiOriginalHtml;
      }
      if ('disabled' in btn) btn.disabled = false;
      refreshIcons(btn);
    }
  }

  function showToast(message, type = 'info', options = {}) {
    ensureCoreDom();
    const stack = qs('#uiToastStack');
    if (!stack) return null;
    const toast = create('div', 'ui-toast');
    toast.dataset.type = type || 'info';
    const title = options.title || ({ success: 'Success', error: 'Error', warning: 'Warning', info: 'Notice' }[type] || 'Notice');
    const iconName = options.icon || ({ success: 'check', error: 'circle-alert', warning: 'triangle-alert', info: 'info' }[type] || 'info');
    toast.innerHTML = [
      `<div class="ui-toast__icon"><i data-lucide="${iconName}"></i></div>`,
      '<div>',
      `  <p class="ui-toast__title"></p>`,
      `  <p class="ui-toast__message"></p>`,
      '</div>',
      '<button type="button" class="ui-toast__close" aria-label="Dismiss notification"><i data-lucide="x"></i></button>'
    ].join('');
    qs('.ui-toast__title', toast).textContent = title;
    qs('.ui-toast__message', toast).textContent = String(message || '');
    stack.appendChild(toast);
    refreshIcons(toast);
    const close = () => {
      toast.classList.add('is-hiding');
      window.setTimeout(() => toast.remove(), prefersReducedMotion ? 0 : 220);
    };
    qs('.ui-toast__close', toast).addEventListener('click', close);
    requestAnimationFrame(() => toast.classList.add('is-visible'));
    window.setTimeout(close, Number(options.duration || 4200));
    return toast;
  }

  function openConfirm(options) {
    ensureCoreDom();
    const modal = qs('#uiConfirmModal');
    if (!modal) return Promise.resolve(false);
    qs('#uiConfirmTitle', modal).textContent = options.title || 'Confirm action';
    qs('#uiConfirmMessage', modal).textContent = options.message || 'Are you sure you want to continue?';
    const okBtn = qs('#uiConfirmOk', modal);
    okBtn.textContent = options.confirmText || 'Continue';
    okBtn.classList.toggle('ui-modal-btn--danger', options.tone !== 'primary');
    okBtn.classList.toggle('ui-modal-btn--primary', options.tone === 'primary');
    modal.classList.add('is-open');
    window.setTimeout(() => okBtn.focus(), 30);
    return new Promise((resolve, reject) => {
      currentConfirmResolve = resolve;
      currentConfirmReject = reject;
    });
  }

  function closeConfirm(ok) {
    const modal = qs('#uiConfirmModal');
    if (modal) modal.classList.remove('is-open');
    if (currentConfirmResolve) currentConfirmResolve(!!ok);
    currentConfirmResolve = null;
    currentConfirmReject = null;
  }

  function deriveActionLabel(el) {
    const txt = (el && (el.getAttribute('aria-label') || el.textContent || el.value || el.name || '')).trim();
    return txt.replace(/\s+/g, ' ') || 'this action';
  }

  function needsConfirmationFromText(text) {
    return /\b(log\s*out|logout|delete|remove|unassign|dispatch|archive|trash|clear|reset database|reject)\b/i.test(text || '');
  }

  function initConfirmInterceptors() {
    DOC.addEventListener('submit', async (e) => {
      const form = e.target;
      if (!form || form.dataset.uiConfirmed === '1') return;
      const action = String(form.action || '').toLowerCase();
      const text = `${action} ${deriveActionLabel(form)} ${deriveActionLabel(e.submitter)}`;
      if (!needsConfirmationFromText(text) && form.dataset.confirm !== 'true' && !form.dataset.uiConfirm) return;
      e.preventDefault();
      const ok = await openConfirm({
        title: form.dataset.uiConfirmTitle || 'Please confirm',
        message: form.dataset.uiConfirm || `Do you want to continue with ${deriveActionLabel(e.submitter || form)}?`,
        confirmText: form.dataset.uiConfirmText || (text.includes('logout') ? 'Logout' : 'Continue')
      });
      if (ok) {
        form.dataset.uiConfirmed = '1';
        HTMLFormElement.prototype.submit.call(form);
      }
    }, true);

    DOC.addEventListener('click', async (e) => {
      const target = e.target.closest('a, button');
      if (!target || target.dataset.uiConfirmed === '1') return;
      if (target.closest('form')) return;
      const href = String(target.getAttribute('href') || '').toLowerCase();
      const text = `${href} ${deriveActionLabel(target)}`;
      if (!needsConfirmationFromText(text) && !target.dataset.uiConfirm) return;
      if (target.dataset.noConfirm === 'true') return;
      e.preventDefault();
      const ok = await openConfirm({
        title: target.dataset.uiConfirmTitle || 'Please confirm',
        message: target.dataset.uiConfirm || `Do you want to continue with ${deriveActionLabel(target)}?`,
        confirmText: target.dataset.uiConfirmText || 'Continue'
      });
      if (ok) {
        target.dataset.uiConfirmed = '1';
        if (target.tagName === 'A' && target.href) WIN.location.href = target.href;
        else target.click();
      }
    }, true);
  }

  function shouldIgnoreNavigationLink(a, e) {
    if (!a || !a.href) return true;
    if (a.target && a.target !== '_self') return true;
    if (a.hasAttribute('download')) return true;
    if (a.dataset.noLoader === 'true') return true;
    if (e && (e.defaultPrevented || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0)) return true;
    const url = new URL(a.href, WIN.location.href);
    if (url.origin !== WIN.location.origin) return true;
    if (url.pathname === WIN.location.pathname && url.search === WIN.location.search && url.hash) return true;
    if (url.pathname === WIN.location.pathname && url.search === WIN.location.search && !url.hash) return true;
    return false;
  }

  function initNavigationLoaders() {
    DOC.addEventListener('click', (e) => {
      const a = e.target.closest('a[href]');
      if (shouldIgnoreNavigationLink(a, e)) return;
      setGlobalLoading(true, 'Opening the selected page...', 'Loading page');
    }, true);

    DOC.addEventListener('submit', (e) => {
      const form = e.target;
      if (!form || form.dataset.noLoader === 'true') return;
      const submitter = e.submitter || qs('button[type="submit"], input[type="submit"]', form);
      setButtonLoading(submitter, true, submitter && /generate/i.test(submitter.textContent || '') ? 'Generating...' : 'Working...');
      if (!form.dataset.inlineSubmit) {
        loaderTimer = WIN.setTimeout(() => setGlobalLoading(true, 'Submitting your request...', 'Please wait'), 250);
      }
    }, true);

    WIN.addEventListener('pageshow', () => {
      if (loaderTimer) WIN.clearTimeout(loaderTimer);
      setGlobalLoading(false);
      qsa('.ui-btn-loading').forEach(btn => setButtonLoading(btn, false));
    });
  }

  function initFetchProgress() {
    if (!WIN.fetch || WIN.fetch.__yardUiPatched) return;
    const originalFetch = WIN.fetch.bind(WIN);
    const patchedFetch = function (input, init) {
      const url = typeof input === 'string' ? input : (input && input.url) || '';
      const method = String((init && init.method) || (input && input.method) || 'GET').toUpperCase();
      const noisy = /\/api\/track_time|telemetry\/ping|favicon|\.map$/i.test(url);
      const shouldTrack = !noisy;
      if (shouldTrack) {
        activeFetchCount += 1;
        setTopProgress(true);
        updateLiveChip('Syncing...');
      }
      return originalFetch(input, init).then((res) => {
        if (shouldTrack && !res.ok && res.status >= 400) {
          showToast(`Request failed with status ${res.status}.`, 'error', { title: 'Request failed' });
        }
        return res;
      }).catch((err) => {
        if (shouldTrack) showToast('Network request failed. Please check the connection and try again.', 'error', { title: 'Connection issue' });
        throw err;
      }).finally(() => {
        if (shouldTrack) {
          activeFetchCount = Math.max(0, activeFetchCount - 1);
          if (activeFetchCount === 0) {
            setTopProgress(false);
            updateLiveChip();
          }
        }
      });
    };
    patchedFetch.__yardUiPatched = true;
    WIN.fetch = patchedFetch;
  }

  function updateLiveChip(label) {
    const chip = qs('#uiLiveChip');
    const labelEl = qs('#uiLiveLabel');
    if (!chip || !labelEl) return;
    if (DOC.hidden) {
      chip.classList.add('is-paused');
      labelEl.textContent = 'Paused while tab is inactive';
      return;
    }
    chip.classList.remove('is-paused');
    if (label) {
      labelEl.textContent = label;
      return;
    }
    const now = new Date();
    labelEl.textContent = `Last updated ${now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
  }

  function getCellText(row, index) {
    const cell = row.children[index];
    return cell ? cell.textContent.trim() : '';
  }

  function csvEscape(value) {
    const s = String(value == null ? '' : value).replace(/"/g, '""');
    return /[",\n]/.test(s) ? `"${s}"` : s;
  }

  function downloadCsv(filename, rows) {
    const csv = rows.map(row => row.map(csvEscape).join(',')).join('\n');
    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
    const url = URL.createObjectURL(blob);
    const a = create('a');
    a.href = url;
    a.download = filename;
    DOC.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }

  function shouldEnhanceTable(table) {
    if (!table || table.dataset.uiEnhanced === '1') return false;
    if (table.dataset.uiEnhance === 'false' || table.closest('[data-ui-enhance="false"]')) return false;
    if (table.closest('#binModal, #assign-modal, .sheet-table-wrap, .qr-print-area, .ui-table-shell')) return false;
    const rows = qsa('tbody tr', table);
    const headerCells = qsa('thead th, thead td', table);
    if (headerCells.length < 2) return false;
    if (rows.length < 1) return false;
    return true;
  }

  function enhanceTable(table) {
    if (!shouldEnhanceTable(table)) return;
    table.dataset.uiEnhanced = '1';
    tableIdCounter += 1;
    const id = table.id || `ui-table-${tableIdCounter}`;
    table.id = id;

    const shell = create('section', 'ui-table-shell ui-freeze-first');
    shell.dataset.tableId = id;
    const toolbar = create('div', 'ui-table-toolbar');
    toolbar.innerHTML = [
      '<div class="ui-table-toolbar__left">',
      '  <label class="ui-table-search">',
      '    <i data-lucide="search"></i>',
      '    <input type="search" placeholder="Search table..." aria-label="Search table">',
      '  </label>',
      '  <span class="ui-table-count">0 rows</span>',
      '</div>',
      '<div class="ui-table-toolbar__right">',
      '  <button class="ui-table-btn" type="button" data-ui-export><i data-lucide="download"></i> Export CSV</button>',
      '  <button class="ui-table-btn" type="button" data-ui-clear><i data-lucide="x"></i> Clear</button>',
      '</div>'
    ].join('');
    const wrap = create('div', 'ui-table-wrap');
    const pagination = create('div', 'ui-table-pagination');
    pagination.innerHTML = [
      '<span class="ui-live-label" data-ui-page-label>Page 1</span>',
      '<div class="ui-pagination-buttons">',
      '  <button class="ui-table-btn" type="button" data-ui-prev><i data-lucide="chevron-left"></i> Prev</button>',
      '  <button class="ui-table-btn" type="button" data-ui-next>Next <i data-lucide="chevron-right"></i></button>',
      '</div>'
    ].join('');

    table.parentNode.insertBefore(shell, table);
    shell.appendChild(toolbar);
    shell.appendChild(wrap);
    wrap.appendChild(table);
    shell.appendChild(pagination);

    const tbody = qs('tbody', table);
    const allRows = qsa('tr', tbody);
    const headers = qsa('thead th, thead td', table);
    const countEl = qs('.ui-table-count', shell);
    const search = qs('.ui-table-search input', shell);
    const pageLabel = qs('[data-ui-page-label]', shell);
    const prev = qs('[data-ui-prev]', shell);
    const next = qs('[data-ui-next]', shell);
    const pageSize = Number(table.dataset.uiPageSize || (allRows.length > 120 ? 50 : 999999));
    let currentPage = 1;
    let sortIndex = -1;
    let sortDir = 'asc';
    let filter = '';

    headers.forEach((th, index) => {
      th.dataset.uiSort = '';
      th.addEventListener('click', () => {
        sortDir = sortIndex === index && sortDir === 'asc' ? 'desc' : 'asc';
        sortIndex = index;
        headers.forEach(h => h.dataset.uiSort = '');
        th.dataset.uiSort = sortDir;
        currentPage = 1;
        apply();
      });
    });

    function getFilteredRows() {
      let rows = allRows.slice();
      if (filter) {
        rows = rows.filter(row => row.textContent.toLowerCase().includes(filter));
      }
      if (sortIndex >= 0) {
        rows.sort((a, b) => {
          const av = getCellText(a, sortIndex);
          const bv = getCellText(b, sortIndex);
          const an = Number(av.replace(/,/g, ''));
          const bn = Number(bv.replace(/,/g, ''));
          let cmp = Number.isFinite(an) && Number.isFinite(bn) ? an - bn : av.localeCompare(bv, undefined, { numeric: true, sensitivity: 'base' });
          return sortDir === 'asc' ? cmp : -cmp;
        });
      }
      return rows;
    }

    function apply() {
      const rows = getFilteredRows();
      const totalPages = Math.max(1, Math.ceil(rows.length / pageSize));
      currentPage = Math.max(1, Math.min(currentPage, totalPages));
      const start = (currentPage - 1) * pageSize;
      const end = start + pageSize;
      allRows.forEach(r => r.classList.add('ui-table-hidden'));
      rows.slice(start, end).forEach(r => r.classList.remove('ui-table-hidden'));
      if (sortIndex >= 0) rows.forEach(r => tbody.appendChild(r));
      countEl.textContent = `${rows.length} row${rows.length === 1 ? '' : 's'}`;
      pageLabel.textContent = pageSize >= 999999 ? 'All rows shown' : `Page ${currentPage} of ${totalPages}`;
      prev.disabled = currentPage <= 1 || pageSize >= 999999;
      next.disabled = currentPage >= totalPages || pageSize >= 999999;
      renderTableEmptyState(shell, rows.length === 0);
    }

    search.addEventListener('input', () => {
      filter = search.value.trim().toLowerCase();
      currentPage = 1;
      apply();
    });
    qs('[data-ui-clear]', shell).addEventListener('click', () => {
      search.value = '';
      filter = '';
      currentPage = 1;
      apply();
    });
    prev.addEventListener('click', () => { currentPage -= 1; apply(); });
    next.addEventListener('click', () => { currentPage += 1; apply(); });
    qs('[data-ui-export]', shell).addEventListener('click', () => {
      const rows = [headers.map(h => h.textContent.trim())];
      getFilteredRows().forEach(row => rows.push(qsa('td, th', row).map(c => c.textContent.trim())));
      downloadCsv(`${(DOC.title || 'table').replace(/[^a-z0-9]+/gi, '_').toLowerCase()}_${id}.csv`, rows);
      showToast('CSV export created.', 'success', { title: 'Export ready' });
    });

    apply();
    refreshIcons(shell);
  }

  function renderTableEmptyState(shell, show) {
    let empty = qs('.ui-table-empty', shell);
    if (show && !empty) {
      empty = create('div', 'ui-empty-state ui-table-empty');
      empty.innerHTML = [
        '<div class="ui-empty-state__icon"><i data-lucide="search-x"></i></div>',
        '<h3>No matching rows</h3>',
        '<p>Try clearing the search box or changing the filters for this table.</p>'
      ].join('');
      shell.appendChild(empty);
      refreshIcons(empty);
    }
    if (empty) empty.style.display = show ? 'grid' : 'none';
  }

  function enhanceTables(root = DOC) {
    qsa('table', root).forEach(enhanceTable);
  }

  function normalizeBadgeText(text) {
    const s = String(text || '').trim();
    const lower = s.toLowerCase();
    if (!s || s.length > 28) return null;
    if (/black/.test(lower)) return ['black', s];
    if (/red|rejected|failed|error|dispatched/.test(lower)) return ['danger', s];
    if (/yellow|pending|warning|wip/.test(lower)) return ['warning', s];
    if (/fg|finished|approved|success|ready|completed/.test(lower)) return ['success', s];
    if (/rail|truck|plate|coil|admin|user/.test(lower)) return ['info', s];
    return null;
  }

  function enhanceBadges(root = DOC) {
    qsa('td, span, div', root).forEach(el => {
      if (el.children.length || el.classList.contains('ui-badge') || el.closest('.ui-command-panel, nav')) return;
      const badge = normalizeBadgeText(el.textContent);
      if (!badge) return;
      if ((el.textContent || '').trim().length !== el.textContent.trim().length) return;
      el.classList.add('ui-badge', `ui-badge--${badge[0]}`);
    });
  }

  function addEmptyStates() {
    qsa('tbody').forEach(tbody => {
      if (tbody.children.length || tbody.dataset.uiEmptyHandled === '1') return;
      const table = tbody.closest('table');
      if (!table || table.closest('#binModal, .sheet-table-wrap')) return;
      tbody.dataset.uiEmptyHandled = '1';
      const colCount = Math.max(1, qsa('thead th, thead td', table).length || 1);
      const tr = create('tr');
      const td = create('td');
      td.colSpan = colCount;
      td.innerHTML = '<div class="ui-empty-state"><div class="ui-empty-state__icon"><i data-lucide="inbox"></i></div><h3>No data found</h3><p>There are no rows to show for the current view.</p></div>';
      tr.appendChild(td);
      tbody.appendChild(tr);
      refreshIcons(td);
    });
  }

  function initSidebarPolish() {
    const nav = qs('#mainNav');
    if (!nav) return;
    qsa('a', nav).forEach(a => {
      const label = (qs('.nav-label', a) || a).textContent.trim();
      if (label) {
        a.dataset.uiTooltip = label;
        if (!a.getAttribute('title')) a.setAttribute('title', label);
      }
    });

    let navLinks = qsa('a', nav);
    DOC.addEventListener('keydown', (e) => {
      if (e.altKey && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
        e.preventDefault();
        navLinks = qsa('a', nav);
        const active = DOC.activeElement.closest && DOC.activeElement.closest('nav a');
        let idx = active ? navLinks.indexOf(active) : navLinks.findIndex(a => a.classList.contains('active'));
        if (idx < 0) idx = 0;
        idx = e.key === 'ArrowDown' ? (idx + 1) % navLinks.length : (idx - 1 + navLinks.length) % navLinks.length;
        navLinks.forEach(a => a.classList.remove('ui-key-focus'));
        navLinks[idx].classList.add('ui-key-focus');
        navLinks[idx].focus();
      }
      if (e.altKey && e.key === 'Enter') {
        const active = DOC.activeElement.closest && DOC.activeElement.closest('nav a');
        if (active) active.click();
      }
    });

    updateNavBadges();
  }

  function updateNavBadges() {
    const reports = qs('nav a[href*="/reports"]');
    if (reports && !qs('.ui-nav-badge', reports)) {
      const badge = create('span', 'ui-nav-badge', 'Ctrl K');
      badge.title = 'Open command palette with Ctrl + K';
      reports.appendChild(badge);
    }
  }

  function getCommands() {
    const navCommands = qsa('#mainNav a[href]').map(a => {
      const label = (qs('.nav-label', a) || a).textContent.trim();
      const iconEl = qs('[data-lucide]', a);
      return {
        title: label,
        subtitle: 'Open page',
        tag: 'Navigate',
        icon: iconEl ? iconEl.getAttribute('data-lucide') : 'arrow-right',
        run: () => { WIN.location.href = a.href; }
      };
    }).filter(c => c.title);

    const commands = [
      ...navCommands,
      {
        title: 'Find plate or coil', subtitle: 'Search using the Locate API', tag: 'Search', icon: 'search', run: commandLocateItem
      },
      {
        title: 'Search current page', subtitle: 'Find text in visible page content', tag: 'Search', icon: 'text-search', run: commandSearchCurrentPage
      },
      {
        title: 'Generate Aging Stock report', subtitle: 'Runs the Reports page Aging Stock button', tag: 'Reports', icon: 'timer-reset', run: () => commandReport('aging')
      },
      {
        title: 'Generate Dispatchable Report', subtitle: 'Runs the Reports page Dispatchable button', tag: 'Reports', icon: 'truck', run: () => commandReport('dispatchable')
      },
      {
        title: 'Refresh visible data', subtitle: 'Refresh live widgets and page data where supported', tag: 'Refresh', icon: 'refresh-cw', run: () => refreshLiveRegions(true)
      },
      {
        title: 'Toggle performance mode', subtitle: 'Reduce animations and visual effects on low-end PCs', tag: 'Display', icon: 'gauge', run: togglePerformanceMode
      },
      {
        title: 'Print current page', subtitle: 'Open print-friendly view', tag: 'Utility', icon: 'printer', run: () => WIN.print()
      }
    ];
    return commands;
  }

  function initCommandPalette() {
    if (qs('#uiCommandPalette')) return;
    const overlay = create('div', 'ui-command-overlay');
    overlay.id = 'uiCommandPalette';
    overlay.setAttribute('role', 'dialog');
    overlay.setAttribute('aria-modal', 'true');
    overlay.setAttribute('aria-label', 'Command palette');
    overlay.innerHTML = [
      '<div class="ui-command-panel">',
      '  <label class="ui-command-search">',
      '    <i data-lucide="search"></i>',
      '    <input id="uiCommandInput" type="search" placeholder="Search pages, actions, reports, bins..." autocomplete="off">',
      '    <span class="ui-command-kbd">Esc</span>',
      '  </label>',
      '  <div class="ui-command-list" id="uiCommandList"></div>',
      '</div>'
    ].join('');
    DOC.body.appendChild(overlay);
    refreshIcons(overlay);
    const input = qs('#uiCommandInput', overlay);
    input.addEventListener('input', renderCommandList);
    overlay.addEventListener('click', e => { if (e.target === overlay) closeCommandPalette(); });
    DOC.addEventListener('keydown', (e) => {
      const key = String(e.key || '').toLowerCase();
      if ((e.ctrlKey || e.metaKey) && key === 'k') {
        e.preventDefault();
        openCommandPalette();
      } else if (key === 'escape' && overlay.classList.contains('is-open')) {
        e.preventDefault();
        closeCommandPalette();
      }
    });
  }

  function openCommandPalette() {
    ensureCoreDom();
    const overlay = qs('#uiCommandPalette');
    const input = qs('#uiCommandInput');
    if (!overlay || !input) return;
    overlay.classList.add('is-open');
    input.value = '';
    renderCommandList();
    setTimeout(() => input.focus(), 30);
  }

  function closeCommandPalette() {
    const overlay = qs('#uiCommandPalette');
    if (overlay) overlay.classList.remove('is-open');
  }

  function renderCommandList() {
    const list = qs('#uiCommandList');
    const input = qs('#uiCommandInput');
    if (!list || !input) return;
    const q = input.value.trim().toLowerCase();
    const commands = getCommands().filter(c => !q || `${c.title} ${c.subtitle} ${c.tag}`.toLowerCase().includes(q)).slice(0, 24);
    list.innerHTML = '';
    if (!commands.length) {
      const empty = create('div', 'ui-empty-state');
      empty.innerHTML = '<div class="ui-empty-state__icon"><i data-lucide="search-x"></i></div><h3>No command found</h3><p>Try Dashboard, Reports, QR, Find plate, or Refresh.</p>';
      list.appendChild(empty);
      refreshIcons(empty);
      return;
    }
    commands.forEach((cmd, index) => {
      const btn = create('button', 'ui-command-item');
      btn.type = 'button';
      btn.innerHTML = [
        `<span class="ui-command-icon"><i data-lucide="${cmd.icon || 'zap'}"></i></span>`,
        '<span><span class="ui-command-title"></span><span class="ui-command-sub"></span></span>',
        '<span class="ui-command-tag"></span>'
      ].join('');
      qs('.ui-command-title', btn).textContent = cmd.title;
      qs('.ui-command-sub', btn).textContent = cmd.subtitle || '';
      qs('.ui-command-tag', btn).textContent = cmd.tag || '';
      if (index === 0) btn.classList.add('is-active');
      btn.addEventListener('click', () => {
        closeCommandPalette();
        cmd.run();
      });
      list.appendChild(btn);
    });
    refreshIcons(list);
  }

  async function commandLocateItem() {
    const query = WIN.prompt('Enter Plate / Coil / Batch ID to locate:');
    if (!query) return;
    try {
      setTopProgress(true);
      const res = await WIN.fetch(`/api/locate?q=${encodeURIComponent(query)}`);
      const data = await res.json();
      const found = data && Array.isArray(data.found) ? data.found : [];
      if (!found.length) {
        showToast(`No matching item found for ${query}.`, 'warning', { title: 'Locate result' });
        return;
      }
      const first = found[0];
      showToast(`${first.item_id || query} found in ${first.bin || 'yard'}.`, 'success', { title: 'Located' });
      if (WIN.location.pathname !== '/') {
        setTimeout(() => { WIN.location.href = '/'; }, 650);
      }
    } catch (e) {
      showToast('Could not locate the item right now.', 'error', { title: 'Locate failed' });
    } finally {
      setTopProgress(false);
    }
  }

  function commandSearchCurrentPage() {
    const query = WIN.prompt('Search visible page text:');
    if (!query) return;
    const bodyText = DOC.body.innerText || '';
    const idx = bodyText.toLowerCase().indexOf(query.toLowerCase());
    if (idx < 0) {
      showToast(`No visible text matched "${query}".`, 'warning', { title: 'Search current page' });
      return;
    }
    WIN.find && WIN.find(query);
    showToast(`Searched for "${query}" on this page.`, 'success', { title: 'Search current page' });
  }

  function commandReport(type) {
    const btn = qs(`[data-generate-report="${type}"]`);
    if (btn) {
      btn.click();
      return;
    }
    WIN.location.href = `/reports?generate=${encodeURIComponent(type)}`;
  }

  function togglePerformanceMode() {
    DOC.body.classList.toggle('ui-performance-mode');
    const active = DOC.body.classList.contains('ui-performance-mode');
    try { localStorage.setItem('uiPerformanceMode', active ? '1' : '0'); } catch (e) {}
    showToast(active ? 'Performance mode enabled.' : 'Performance mode disabled.', 'info', { title: 'Display' });
    try {
      if (WIN.__forceMarqueeMotion) WIN.__forceMarqueeMotion();
      else WIN.dispatchEvent(new Event('yard:marquee-fix'));
    } catch (e) {}
  }

  function initPerformanceMode() {
    try {
      if (localStorage.getItem('uiPerformanceMode') === '1') DOC.body.classList.add('ui-performance-mode');
      if (WIN.__forceMarqueeMotion) WIN.__forceMarqueeMotion();
      else WIN.dispatchEvent(new Event('yard:marquee-fix'));
    } catch (e) {}
  }

  function initLiveRefresh() {
    updateLiveChip();
    DOC.addEventListener('visibilitychange', () => updateLiveChip());
    WIN.setInterval(() => refreshLiveRegions(false), 30000);
  }

  async function refreshLiveRegions(manual) {
    const regions = qsa('[data-ui-refresh-url]');
    if (!regions.length) {
      updateLiveChip(manual ? 'Page refreshed' : undefined);
      if (manual) {
        const refreshBtn = qs('#refreshCurrentReport, #navigateSearchBtn, #qr-refresh-history, [data-refresh], .refresh-btn');
        if (refreshBtn && typeof refreshBtn.click === 'function') refreshBtn.click();
      }
      return;
    }
    if (DOC.hidden && !manual) return;
    for (const region of regions) {
      const url = region.dataset.uiRefreshUrl;
      if (!url) continue;
      try {
        const res = await WIN.fetch(url, { headers: { 'X-Requested-With': 'fetch' } });
        const html = await res.text();
        region.innerHTML = html;
        enhanceAll(region);
      } catch (e) {}
    }
    updateLiveChip();
  }

  function init3DHelpers() {
    if (!qs('#canvas-container')) return;
    setGlobalLoading(true, 'Preparing the 3D yard view and inventory overlays...', 'Loading 3D Yard');
    const hide = () => setGlobalLoading(false);
    WIN.addEventListener('load', () => WIN.setTimeout(hide, 650), { once: true });
    WIN.setTimeout(hide, 3200);

    if (!qs('#ui3dAssist')) {
      const panel = create('div', 'ui-3d-assist ui-no-print');
      panel.id = 'ui3dAssist';
      panel.innerHTML = [
        '<div class="ui-3d-assist__row">',
        '  <input id="ui3dQuickSearch" type="search" placeholder="Quick find bin / ID in 3D...">',
        '  <button type="button" id="ui3dFindBtn"><i data-lucide="search"></i> Find</button>',
        '</div>',
        '<div class="ui-3d-assist__row">',
        '  <button type="button" id="ui3dResetBtn"><i data-lucide="rotate-ccw"></i> Reset camera</button>',
        '  <button type="button" id="ui3dPerfBtn"><i data-lucide="gauge"></i> Performance</button>',
        '</div>'
      ].join('');
      DOC.body.appendChild(panel);
      qs('#ui3dFindBtn', panel).addEventListener('click', run3DSearch);
      qs('#ui3dQuickSearch', panel).addEventListener('keydown', e => { if (e.key === 'Enter') run3DSearch(); });
      qs('#ui3dResetBtn', panel).addEventListener('click', () => {
        const reset = qs('#resetBtn');
        if (reset) reset.click();
        else WIN.dispatchEvent(new Event('resize'));
      });
      qs('#ui3dPerfBtn', panel).addEventListener('click', togglePerformanceMode);
      refreshIcons(panel);
    }
  }

  function run3DSearch() {
    const input = qs('#ui3dQuickSearch');
    const val = input ? input.value.trim() : '';
    if (!val) return;
    const targetInput = qs('#searchIds');
    const targetBtn = qs('#searchBtn');
    if (targetInput && targetBtn) {
      targetInput.value = val;
      targetBtn.click();
      showToast(`Searching 3D yard for ${val}.`, 'info', { title: '3D search' });
    } else {
      showToast('3D search controls are not ready yet.', 'warning', { title: '3D search' });
    }
  }

  function initReportEnhancements() {
    if (!qs('.reports-page')) return;
    const headerActions = qs('.report-preview__header-actions');
    if (headerActions && !qs('#uiPrintReport')) {
      const btn = create('button', 'report-btn report-btn--ghost ui-no-print');
      btn.id = 'uiPrintReport';
      btn.type = 'button';
      btn.innerHTML = '<i data-lucide="printer"></i> Print';
      btn.addEventListener('click', () => WIN.print());
      headerActions.appendChild(btn);
      refreshIcons(btn);
    }

    const url = new URL(WIN.location.href);
    const generate = url.searchParams.get('generate');
    if (generate) {
      const btn = qs(`[data-generate-report="${generate}"]`);
      if (btn) setTimeout(() => btn.click(), 400);
    }
  }

  function initMutationEnhancer() {
    const obs = new MutationObserver((mutations) => {
      for (const m of mutations) {
        m.addedNodes.forEach(node => {
          if (node.nodeType === 1) enhanceAll(node);
        });
      }
    });
    obs.observe(DOC.body, { childList: true, subtree: true });
  }

  function enhanceAll(root = DOC) {
    try { enhanceTables(root); } catch (e) {}
    try { addEmptyStates(); } catch (e) {}
    // Badge enhancement is intentionally light-touch; avoid page-wide converting in heavy screens.
  }

  function initPageAnimations() {
    DOC.documentElement.classList.add('ui-page-ready');
    qsa('.bento-card, .report-card, .qr-card, .navigate-search-card, .navigate-summary-card, .chart-card, .kpi-card').forEach((el, idx) => {
      if (!el.style.animationDelay) el.style.animationDelay = `${Math.min(idx * 28, 280)}ms`;
      el.classList.add('ui-animate-in');
    });
  }

  WIN.YardUI = {
    version: UI_VERSION,
    showToast,
    setGlobalLoading,
    setButtonLoading,
    confirmAction: openConfirm,
    enhanceTables,
    refreshLiveRegions,
    openCommandPalette,
    updateLiveChip,
    togglePerformanceMode
  };

  ready(() => {
    if (isYard3DPage()) {
      try { DOC.body.classList.add('yard-3d-page', 'ui-helpers-disabled-for-3d'); } catch (e) {}
      try { const assist = DOC.getElementById('ui3dAssist'); if (assist) assist.remove(); } catch (e) {}
      return;
    }
    ensureCoreDom();
    initPerformanceMode();
    initFetchProgress();
    initNavigationLoaders();
    initConfirmInterceptors();
    initSidebarPolish();
    initCommandPalette();
    initLiveRefresh();
    init3DHelpers();
    initReportEnhancements();
    enhanceAll();
    initPageAnimations();
    initMutationEnhancer();
    updateLiveChip();
    refreshIcons();
  });
})();
