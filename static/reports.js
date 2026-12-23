(function () {
  const REPORTS = {
    aging: {
      endpoint: '/api/reports/aging',
      downloadSelector: '[data-download-report="aging"]',
      cardSelector: '[data-report-card="aging"]'
    },
    dispatchable: {
      endpoint: '/api/reports/dispatchable',
      downloadSelector: '[data-download-report="dispatchable"]',
      cardSelector: '[data-report-card="dispatchable"]'
    }
  };

  let currentReportType = null;
  let currentReport = null;
  let activeSheetIndex = 0;
  let filterText = '';

  function qs(sel, root) {
    return (root || document).querySelector(sel);
  }

  function qsa(sel, root) {
    return Array.from((root || document).querySelectorAll(sel));
  }

  function createEl(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function refreshIcons() {
    if (window.lucide) {
      window.lucide.createIcons();
    }
  }

  function escapeText(value) {
    return value === null || value === undefined ? '' : String(value);
  }

  function toast(message) {
    let el = qs('#reportToast');
    if (!el) {
      el = createEl('div', 'report-toast');
      el.id = 'reportToast';
      document.body.appendChild(el);
    }
    el.textContent = message;
    el.classList.add('show');
    window.clearTimeout(el.__timer);
    el.__timer = window.setTimeout(() => el.classList.remove('show'), 3600);
  }

  function setLoading(type, isLoading) {
    const card = qs(REPORTS[type].cardSelector);
    const preview = qs('#reportPreview');
    const btn = qs(`[data-generate-report="${type}"]`);

    if (card) card.classList.toggle('is-loading', isLoading);
    if (preview) preview.classList.toggle('is-loading', isLoading);
    if (btn) {
      btn.disabled = isLoading;
      btn.innerHTML = isLoading
        ? '<i data-lucide="loader-2"></i> Generating...'
        : '<i data-lucide="play"></i> Generate';
    }
    refreshIcons();
  }

  function enableDownload(type, url) {
    const link = qs(REPORTS[type].downloadSelector);
    if (!link) return;
    link.href = url || '#';
    link.classList.toggle('is-disabled', !url);
    link.setAttribute('aria-disabled', url ? 'false' : 'true');
  }

  function setPreviewDownload(url) {
    const link = qs('#previewDownloadLink');
    if (!link) return;
    link.href = url || '#';
    link.classList.toggle('is-disabled', !url);
  }

  function renderSummaryCards(cards) {
    const wrap = qs('#reportSummaryCards');
    if (!wrap) return;
    wrap.innerHTML = '';

    (cards || []).forEach(card => {
      const item = createEl('div', 'summary-card');
      item.dataset.tone = card.tone || 'blue';
      item.appendChild(createEl('div', 'summary-card__label', card.label || 'Metric'));
      item.appendChild(createEl('div', 'summary-card__value', card.value ?? 0));
      item.appendChild(createEl('div', 'summary-card__sub', card.sub || ''));
      wrap.appendChild(item);
    });
  }

  function renderTabs() {
    const tabs = qs('#sheetTabs');
    if (!tabs || !currentReport) return;
    tabs.innerHTML = '';

    (currentReport.sheets || []).forEach((sheet, index) => {
      const btn = createEl('button', 'sheet-tab', sheet.name || `Sheet ${index + 1}`);
      btn.type = 'button';
      btn.setAttribute('role', 'tab');
      btn.setAttribute('aria-selected', index === activeSheetIndex ? 'true' : 'false');
      btn.classList.toggle('active', index === activeSheetIndex);
      btn.addEventListener('click', () => {
        activeSheetIndex = index;
        filterText = '';
        const search = qs('#sheetSearchInput');
        if (search) search.value = '';
        renderTabs();
        renderActiveSheet();
      });
      tabs.appendChild(btn);
    });
  }

  function rowMatches(row) {
    if (!filterText) return true;
    const needle = filterText.toLowerCase();
    return (row || []).some(cell => escapeText(cell).toLowerCase().includes(needle));
  }

  function renderActiveSheet() {
    const title = qs('#activeSheetTitle');
    const meta = qs('#activeSheetMeta');
    const wrap = qs('#sheetTableWrap');
    if (!currentReport || !wrap) return;

    const sheets = currentReport.sheets || [];
    const sheet = sheets[activeSheetIndex] || sheets[0] || { columns: [], rows: [] };
    const columns = sheet.columns || [];
    const rows = sheet.rows || [];
    const filteredRows = rows.filter(rowMatches);

    if (title) title.textContent = sheet.title || sheet.name || 'Sheet';
    if (meta) {
      const suffix = filterText ? `, ${filteredRows.length} matching` : '';
      meta.textContent = `${rows.length} rows${suffix}`;
    }

    if (!columns.length) {
      wrap.innerHTML = '<div class="sheet-empty-row">No columns found for this sheet.</div>';
      return;
    }

    if (!filteredRows.length) {
      wrap.innerHTML = '<div class="sheet-empty-row">No rows to display.</div>';
      return;
    }

    const table = createEl('table', 'report-sheet-table');
    const thead = document.createElement('thead');
    const headRow = document.createElement('tr');
    columns.forEach(col => {
      const th = document.createElement('th');
      th.textContent = escapeText(col);
      headRow.appendChild(th);
    });
    thead.appendChild(headRow);
    table.appendChild(thead);

    const tbody = document.createElement('tbody');
    filteredRows.forEach(row => {
      const tr = document.createElement('tr');
      columns.forEach((_, i) => {
        const td = document.createElement('td');
        td.textContent = escapeText((row || [])[i]);
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);

    wrap.innerHTML = '';
    wrap.appendChild(table);
  }

  function renderReport(type, data) {
    currentReportType = type;
    currentReport = data;
    activeSheetIndex = 0;
    filterText = '';

    const empty = qs('#reportEmptyState');
    const content = qs('#reportContent');
    if (empty) empty.hidden = true;
    if (content) content.hidden = false;

    const title = qs('#reportTitle');
    const generated = qs('#reportGeneratedAt');
    const source = qs('#reportSourceLabel');
    const search = qs('#sheetSearchInput');

    if (title) title.textContent = data.title || 'Report';
    if (generated) generated.textContent = `Generated: ${data.generated_at || 'now'}`;
    if (source) source.innerHTML = `<i data-lucide="file-code-2"></i> ${data.source || 'Report source'}`;
    if (search) search.value = '';

    enableDownload(type, data.download_url);
    setPreviewDownload(data.download_url);
    renderSummaryCards(data.cards || []);
    renderTabs();
    renderActiveSheet();
    refreshIcons();
  }

  async function generateReport(type) {
    const cfg = REPORTS[type];
    if (!cfg) return;

    setLoading(type, true);
    try {
      const res = await fetch(cfg.endpoint, {
        method: 'GET',
        headers: { 'Accept': 'application/json' },
        credentials: 'same-origin'
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) {
        throw new Error(data.error || `Report failed with status ${res.status}`);
      }
      renderReport(type, data);
      toast(`${data.title || 'Report'} generated successfully.`);
    } catch (err) {
      console.error(err);
      toast(err.message || 'Report generation failed.');
    } finally {
      setLoading(type, false);
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    qsa('[data-generate-report]').forEach(btn => {
      btn.addEventListener('click', () => generateReport(btn.dataset.generateReport));
    });

    const refreshBtn = qs('#refreshCurrentReport');
    if (refreshBtn) {
      refreshBtn.addEventListener('click', () => {
        if (currentReportType) generateReport(currentReportType);
      });
    }

    const search = qs('#sheetSearchInput');
    if (search) {
      search.addEventListener('input', () => {
        filterText = search.value.trim();
        renderActiveSheet();
      });
    }

    refreshIcons();
  });
})();
