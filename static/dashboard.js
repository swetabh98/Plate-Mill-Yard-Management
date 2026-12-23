(() => {
  'use strict';

  const state = {
    period: 'today',
    date: '',
    data: null,
    heatLens: 'stock',
    heatCustomer: '',
    charts: {},
    requestSeq: 0,
    vehicleRequestSeq: 0,
    vehicleData: null,
    autoDate: true,
  };

  const $ = (id) => document.getElementById(id);
  const qsa = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const esc = (value) => String(value ?? '').replace(/[&<>'"]/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;'
  }[ch]));
  const num = (value) => Number.isFinite(Number(value)) ? Number(value) : 0;
  const fmtT = (value, digits = 2) => num(value).toLocaleString(undefined, {minimumFractionDigits: digits, maximumFractionDigits: digits});
  const fmtN = (value) => Math.round(num(value)).toLocaleString();
  const fmtAge = (value) => value == null || value === '' ? '—' : `${num(value).toFixed(1)} d`;

  function localDateInputValue(d = new Date()) {
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, '0');
    const day = String(d.getDate()).padStart(2, '0');
    return `${y}-${m}-${day}`;
  }

  function formatDateTime(value) {
    if (!value) return '—';
    try {
      return new Intl.DateTimeFormat(undefined, {
        day: '2-digit', month: 'short', year: 'numeric',
        hour: '2-digit', minute: '2-digit', second: '2-digit'
      }).format(new Date(value));
    } catch (_) {
      return String(value);
    }
  }

  function formatAgeSeconds(seconds) {
    if (seconds == null) return 'freshness unknown';
    const s = Math.max(0, Number(seconds) || 0);
    if (s < 60) return `${Math.round(s)} sec ago`;
    if (s < 3600) return `${Math.round(s / 60)} min ago`;
    return `${(s / 3600).toFixed(1)} hr ago`;
  }

  function cssVar(name, fallback) {
    const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fallback;
  }

  function chartColors() {
    return {
      blue: cssVar('--brand-blue', '#0047AB'),
      accent: cssVar('--brand-accent', '#3B82F6'),
      fg: cssVar('--marq-h-fg', '#10b981'),
      wip: cssVar('--marq-h-wip', '#3b82f6'),
      warn: cssVar('--marq-h-pl', '#f59e0b'),
      danger: cssVar('--marq-h-co', '#ef4444'),
      fi: cssVar('--marq-h-fi', '#8b5cf6'),
      text: cssVar('--text-secondary', '#3d5577'),
      border: cssVar('--surface-border', 'rgba(0,47,139,.10)'),
    };
  }

  function updateText(id, value) {
    const el = $(id);
    if (el) el.textContent = value;
  }

  function setTone(el, tone) {
    if (!el) return;
    el.classList.remove('ok', 'warn', 'danger', 'neutral', 'success', 'warning', 'info');
    if (tone) el.classList.add(tone);
  }

  function destroyChart(name) {
    if (state.charts[name]) {
      state.charts[name].destroy();
      delete state.charts[name];
    }
  }

  function renderFreshness(data) {
    const meta = data.meta || {};
    const fresh = meta.freshness || {};
    const pill = $('freshnessPill');
    if (pill) {
      pill.className = `freshness-pill ${fresh.state || 'neutral'}`;
      pill.innerHTML = `<span class="status-dot"></span>${esc(fresh.label || 'DATA STATUS UNKNOWN')} · ${esc(formatAgeSeconds(fresh.age_seconds))}`;
    }
    const lag = fresh.cache_lag ? ' · dashboard snapshot updating' : '';
    const err = meta.runtime_source_error ? ` · source error: ${meta.runtime_source_error}` : '';
    updateText('snapshotMeta', `Source #${fresh.source_version ?? '—'} · Dashboard #${fresh.dashboard_version ?? '—'} · ${fmtN(meta.runtime_source_rows || meta.source_rows || 0)} source rows · checked ${formatDateTime(meta.runtime_fetched_at || meta.runtime_imported_at || meta.source_imported_at)}${lag}${err}`);
  }

  function renderPulse(data) {
    const pulse = data.pulse || {};
    const status = $('pulseStatus');
    if (status) {
      status.className = `pulse-status ${pulse.tone || 'neutral'}`;
      status.textContent = pulse.label || 'STATUS';
    }
    updateText('pulseText', pulse.text || 'No Yard Pulse is available.');
  }

  function setMetric(weightId, countId, obj) {
    updateText(weightId, fmtT(obj?.weight || 0));
    if (countId) updateText(countId, `${fmtN(obj?.count || 0)} items`);
  }

  function renderStock(data) {
    const s = data.stock || {};
    setMetric('stockNormalWeight', 'stockNormalCount', s.normal);
    setMetric('stockFgWeight', 'stockFgCount', s.fg);
    setMetric('stockWipWeight', 'stockWipCount', s.wip);
    setMetric('stockBlankWeight', 'stockBlankCount', s.blank);
    setMetric('stockSpecialWeight', 'stockSpecialCount', s.special);
    setMetric('stockAyrdWeight', 'stockAyrdCount', s.ayrd);

    updateText('plateSplit', `Plates: ${fmtN(s.plates?.count)} / ${fmtT(s.plates?.weight)} T`);
    updateText('coilSplit', `Coils: ${fmtN(s.coils?.count)} / ${fmtT(s.coils?.weight)} T`);
    const qr = s.qr || {};
    updateText('qrCoverage', qr.available
      ? `QR Coverage: ${fmtT(qr.coverage_pct, 1)}% (${fmtN(qr.qr_batches)}/${fmtN(qr.current_batches)} current batches)`
      : 'QR Coverage: data unavailable');
    updateText('outScopeStock', `Out-of-scope: ${fmtN(s.out_of_scope?.count)} / ${fmtT(s.out_of_scope?.weight)} T`);
  }

  function renderFlow(data) {
    const flow = data.flow || {};
    const t = flow.totals || {};
    const billSource = flow.dispatch_source || {};
    const missingDates = Array.isArray(billSource.missing_dates) ? billSource.missing_dates : [];
    const dispatchAvailable = billSource.available !== false && billSource.period_complete !== false;

    setMetric('flowAddedWeight', null, {weight: t.added_weight});
    updateText('flowAddedCount', `${fmtN(t.added_count)} material events · MVT 101`);
    setMetric('flowConversionWeight', null, {weight: t.fg_conversion_weight});
    updateText('flowConversionCount', `${fmtN(t.fg_conversion_count)} source-status conversions`);

    if (!dispatchAvailable) {
      updateText('flowDispatchWeight', '—');
      if (missingDates.length === 1 && missingDates[0] === flow.end) {
        updateText('flowDispatchCount', `${flow.period === 'today' ? "Today's" : 'Selected'} BILL sheet not available · Column S`);
      } else if (missingDates.length) {
        updateText('flowDispatchCount', `${fmtN(missingDates.length)} date sheet(s) not available · BILL (Column S)`);
      } else {
        updateText('flowDispatchCount', 'BILL source unavailable · Column S');
      }
      updateText('flowNetWeight', '—');
    } else {
      setMetric('flowDispatchWeight', null, {weight: t.dispatched_weight});
      updateText('flowDispatchCount', `${fmtN(t.dispatched_count)} billed vehicles · BILL (Column S)`);
      setMetric('flowNetWeight', null, {weight: t.net_change});
    }

    const netCard = $('netChangeCard');
    if (netCard) {
      netCard.classList.remove('success', 'warning', 'danger');
      if (dispatchAvailable) {
        if (num(t.net_change) > 0) netCard.classList.add('warning');
        else if (num(t.net_change) < 0) netCard.classList.add('success');
      }
    }

    const labelMap = {today: 'Today', yesterday: 'Yesterday', '7d': 'Last 7 Days', mtd: 'Month to Date'};
    updateText('flowHeading', `${labelMap[flow.period] || 'Selected Period'} — actual material movement`);
    updateText('flowRangeText', `${flow.start || '—'} to ${flow.end || '—'} · Added / WIP→FG: TimeOfEntry · Dispatched: BILL (Column S)`);
    const sourceState = String(billSource.state || '').replaceAll('_', ' ');
    const refreshSeconds = num(billSource.refresh_seconds || 0);
    const refreshText = refreshSeconds ? ` · today checked every ~${fmtN(refreshSeconds)} sec` : '';
    updateText('dispatchModeSummary', billSource.workbook_available === false
      ? `Dispatch source unavailable${billSource.last_error ? ` · ${billSource.last_error}` : ''}`
      : `Dispatch source: BILL (Column S)${sourceState ? ` · ${sourceState}` : ''}${missingDates.length ? ` · ${missingDates.length} date sheet(s) missing` : ''}${refreshText}`);

    const ctx = $('flowChart');
    if (!ctx || typeof Chart === 'undefined') return;
    destroyChart('flow');
    const c = chartColors();
    const rows = flow.trend || [];
    const singleDay = flow.period === 'today' || flow.period === 'yesterday';

    if (singleDay) {
      const row = rows[0] || {};
      state.charts.flow = new Chart(ctx, {
        type: 'bar',
        data: {
          labels: ['Added', 'WIP → FG', 'Dispatched'],
          datasets: [{
            label: 'Tons',
            data: [
              num(row.added_weight),
              num(row.fg_conversion_weight),
              row.dispatch_available === false ? null : num(row.dispatched_weight),
            ],
            backgroundColor: [c.accent, c.fg, c.warn],
            borderColor: [c.accent, c.fg, c.warn],
            borderWidth: 1,
            borderRadius: 6,
            maxBarThickness: 100,
          }]
        },
        options: {
          responsive: true, maintainAspectRatio: false,
          interaction: {mode: 'index', intersect: false},
          plugins: {
            legend: {display: false},
            tooltip: {callbacks: {label: (item) => item.raw == null ? 'Data unavailable' : `${fmtT(item.raw)} T`}},
          },
          scales: {
            x: {ticks: {color: c.text, maxRotation: 0}, grid: {display: false}},
            y: {beginAtZero: true, ticks: {color: c.text}, grid: {color: c.border}, title: {display: true, text: 'Tons', color: c.text}}
          }
        }
      });
    } else {
      state.charts.flow = new Chart(ctx, {
        type: 'line',
        data: {
          labels: rows.map(r => r.day),
          datasets: [
            {label: 'Added', data: rows.map(r => num(r.added_weight)), borderColor: c.accent, backgroundColor: c.accent, pointRadius: 2, tension: .25, borderWidth: 2.3},
            {label: 'WIP → FG', data: rows.map(r => num(r.fg_conversion_weight)), borderColor: c.fg, backgroundColor: c.fg, pointRadius: 2, tension: .25, borderWidth: 2.3},
            {label: 'Dispatched', data: rows.map(r => r.dispatch_available === false ? null : num(r.dispatched_weight)), borderColor: c.warn, backgroundColor: c.warn, pointRadius: 2, tension: .25, borderWidth: 2.3, spanGaps: false},
          ]
        },
        options: {
          responsive: true, maintainAspectRatio: false,
          interaction: {mode: 'index', intersect: false},
          plugins: {legend: {position: 'bottom', labels: {color: c.text, boxWidth: 10, boxHeight: 10}}},
          scales: {
            x: {ticks: {color: c.text, maxRotation: 0, autoSkip: true}, grid: {color: c.border}},
            y: {beginAtZero: true, ticks: {color: c.text}, grid: {color: c.border}, title: {display: true, text: 'Tons', color: c.text}}
          }
        }
      });
    }
  }

  function renderBays(data) {
    const bays = data.bays || [];
    const c = chartColors();
    const ctx = $('bayChart');
    if (ctx && typeof Chart !== 'undefined') {
      destroyChart('bay');
      state.charts.bay = new Chart(ctx, {
        type: 'bar',
        data: {
          labels: bays.map(b => b.bay),
          datasets: [
            {label: 'FG', data: bays.map(b => num(b.fg_weight)), backgroundColor: c.fg, borderRadius: 4},
            {label: 'WIP', data: bays.map(b => num(b.wip_weight)), backgroundColor: c.wip, borderRadius: 4},
            {label: 'Blank', data: bays.map(b => num(b.blank_weight)), backgroundColor: c.warn, borderRadius: 4},
          ]
        },
        options: {
          responsive: true, maintainAspectRatio: false,
          plugins: {legend: {position: 'bottom', labels: {color: c.text, boxWidth: 10, boxHeight: 10}}},
          scales: {
            x: {stacked: true, ticks: {color: c.text}, grid: {display: false}},
            y: {stacked: true, beginAtZero: true, ticks: {color: c.text}, grid: {color: c.border}, title: {display: true, text: 'Tons', color: c.text}}
          }
        }
      });
    }

    const grid = $('baySummaryGrid');
    if (grid) {
      grid.innerHTML = bays.map(b => `
        <button type="button" class="bay-tile" data-drill="bay" data-value="${esc(b.bay)}">
          <div class="bay-name">${esc(b.bay)}</div>
          <div class="bay-weight">${fmtT(b.weight)} T</div>
          <div class="bay-detail">${fmtN(b.count)} items · FG ${fmtT(b.fg_weight)} T</div>
        </button>`).join('');
    }

    const mixed = data.mixed_lots || {};
    const bins = data.bins || [];
    const loaded = bins.length;
    const mixedCount = num(mixed.bins);
    const single = Math.max(0, loaded - mixedCount);
    const seg = $('segregationSummary');
    if (seg) seg.innerHTML = `
      <div class="seg-stat"><strong>${fmtN(loaded)}</strong><span>Loaded bins</span></div>
      <div class="seg-stat"><strong>${fmtN(single)}</strong><span>Single-customer bins</span></div>
      <div class="seg-stat"><strong>${fmtN(mixedCount)}</strong><span>Mixed-customer bins</span></div>`;
    const top = $('mixedTopList');
    if (top) {
      const rows = mixed.top || [];
      top.innerHTML = rows.length ? rows.map(b => `
        <div class="mini-row" data-drill="bin" data-value="${esc(b.bin)}">
          <div><strong>${esc(b.bin)}</strong><span> · ${fmtN(b.customer_count)} customers</span></div>
          <span>${fmtN(b.count)} items · ${fmtT(b.weight)} T</span>
        </div>`).join('') : '<div class="empty-cell">No mixed-customer bins in the current normal-stock snapshot.</div>';
    }
  }

  function populateHeatmapCustomers(data) {
    const select = $('heatmapCustomer');
    if (!select) return;
    const names = data.customer_names || [];
    const current = state.heatCustomer;
    select.innerHTML = '<option value="">Select customer…</option>';
    names.forEach(name => {
      const opt = document.createElement('option');
      opt.value = name; opt.textContent = name;
      select.appendChild(opt);
    });
    if (current && names.includes(current)) select.value = current;
  }

  function renderHeatmap(data) {
    const root = $('yardHeatmap');
    if (!root) return;
    const bins = data.bins || [];
    const maxWeight = Math.max(1, ...bins.map(b => num(b.weight)));
    const byBay = new Map();
    (data.meta?.allowed_bays || ['EF','AC','DE','CD','CTL','BWP']).forEach(b => byBay.set(b, []));
    bins.forEach(b => {
      if (!byBay.has(b.bay)) byBay.set(b.bay, []);
      byBay.get(b.bay).push(b);
    });

    const lens = state.heatLens;
    const selectedCustomer = state.heatCustomer;
    const fgCritical = num(data.aging?.thresholds?.fg?.critical || 21);
    const fgAging = num(data.aging?.thresholds?.fg?.aging || 16);
    const fgWatch = num(data.aging?.thresholds?.fg?.watch || 8);

    function binClass(b) {
      const classes = ['heat-bin'];
      if (lens === 'stock') {
        const ratio = num(b.weight) / maxWeight;
        classes.push(`heat-stock-${ratio >= .75 ? 4 : ratio >= .5 ? 3 : ratio >= .25 ? 2 : 1}`);
      } else if (lens === 'status') {
        const total = Math.max(.0001, num(b.weight));
        const fg = num(b.fg_weight) / total;
        const wip = num(b.wip_weight) / total;
        const blank = num(b.blank_weight) / total;
        if (blank > .75) classes.push('heat-blank');
        else if (fg > .75) classes.push('heat-fg');
        else if (wip > .75) classes.push('heat-wip');
        else classes.push('heat-status-mixed');
      } else if (lens === 'aging') {
        const age = num(b.max_age_days);
        if (age >= fgCritical) classes.push('heat-age-critical');
        else if (age >= fgAging) classes.push('heat-age-aging');
        else if (age >= fgWatch) classes.push('heat-age-watch');
        else classes.push('heat-fg');
      } else if (lens === 'mixed') {
        classes.push(b.mixed ? 'heat-mixed' : 'heat-dim');
      } else if (lens === 'customer') {
        const match = selectedCustomer && (b.customers || []).includes(selectedCustomer);
        classes.push(match ? 'heat-customer' : 'heat-dim');
      }
      return classes.join(' ');
    }

    function detailText(b) {
      if (lens === 'status') return `FG ${fmtT(b.fg_weight,1)} · WIP ${fmtT(b.wip_weight,1)}`;
      if (lens === 'aging') return b.max_age_days == null ? 'Age unknown' : `Oldest ${fmtAge(b.max_age_days)}`;
      if (lens === 'mixed') return b.mixed ? `${fmtN(b.customer_count)} customers` : 'Single customer';
      if (lens === 'customer') return selectedCustomer && (b.customers || []).includes(selectedCustomer) ? `${selectedCustomer}` : 'No match';
      return `${fmtT(b.weight,1)} T · ${fmtN(b.count)} items`;
    }

    root.innerHTML = Array.from(byBay.entries()).map(([bay, items]) => `
      <div class="heat-bay">
        <div class="heat-bay-label">${esc(bay)}</div>
        <div class="heat-bin-grid">
          ${items.map(b => `<button type="button" class="${binClass(b)}" data-drill="bin" data-value="${esc(b.bin)}" title="${esc((b.customers || []).join(', '))}"><strong>${esc(b.bin)}</strong><span>${esc(detailText(b))}</span></button>`).join('')}
        </div>
      </div>`).join('');

    const legend = $('heatmapLegend');
    if (legend) {
      const legends = {
        stock: [['heat-stock-1','Low'],['heat-stock-2','Medium'],['heat-stock-3','High'],['heat-stock-4','Very high']],
        status: [['heat-fg','FG dominated'],['heat-wip','WIP dominated'],['heat-status-mixed','Mixed status'],['heat-blank','Blank status']],
        aging: [['heat-fg','Normal'],['heat-age-watch','Watch'],['heat-age-aging','Aging'],['heat-age-critical','Critical']],
        mixed: [['heat-mixed','Mixed customer bin'],['heat-dim','Single customer']],
        customer: [['heat-customer','Selected customer present'],['heat-dim','No selected-customer material']],
      };
      legend.innerHTML = (legends[lens] || []).map(([cls,label]) => `<span class="legend-item"><span class="legend-swatch ${cls}"></span>${esc(label)}</span>`).join('');
    }
  }

  function renderAging(data) {
    const aging = data.aging || {};
    const fg = aging.fg || [];
    const wip = aging.wip || [];
    const fgRoot = $('fgAgingBuckets');
    const wipRoot = $('wipAgingBuckets');
    if (fgRoot) fgRoot.innerHTML = fg.map(b => `<div class="age-bucket"><strong>${fmtT(b.weight,1)} T</strong><span>${esc(b.label)} · ${fmtN(b.count)} items</span></div>`).join('');
    if (wipRoot) wipRoot.innerHTML = wip.map(b => `<div class="age-bucket"><strong>${fmtT(b.weight,1)} T</strong><span>${esc(b.label)} · ${fmtN(b.count)} items</span></div>`).join('');

    const c = chartColors();
    const chartDefs = [
      ['fgAgeChart', 'fgAge', fg, c.fg],
      ['wipAgeChart', 'wipAge', wip, c.wip],
    ];
    chartDefs.forEach(([id, name, rows, color]) => {
      const ctx = $(id);
      if (!ctx || typeof Chart === 'undefined') return;
      destroyChart(name);
      state.charts[name] = new Chart(ctx, {
        type: 'bar',
        data: {labels: rows.map(r => r.label), datasets: [{data: rows.map(r => num(r.weight)), backgroundColor: color, borderRadius: 5}]},
        options: {
          responsive: true, maintainAspectRatio: false,
          plugins: {legend: {display: false}},
          scales: {
            x: {ticks: {color: c.text}, grid: {display: false}},
            y: {beginAtZero: true, ticks: {color: c.text}, grid: {color: c.border}, title: {display: true, text: 'Tons', color: c.text}}
          }
        }
      });
    });
  }

  function renderDispatch(data) {
    const d = data.dispatch || {};
    setMetric('dispatchFgWeight', 'dispatchFgCount', d.fg);
    setMetric('dispatchReservedWeight', 'dispatchReservedCount', d.reserved_fg);
    setMetric('dispatchFreeWeight', 'dispatchFreeCount', d.free_fg);
    updateText('activeDoCount', d.available ? fmtN(d.active_do_count) : '—');
    updateText('reviewDoCount', d.available ? fmtN(d.review_do_count) : '—');
    updateText('reviewDoNote', d.available
      ? `${fmtN(d.review_item_count)} active reservation items not matched to current yard material`
      : 'Dispatch reservation database unavailable');
    const reviewCard = $('reviewDoCard');
    if (reviewCard) {
      reviewCard.classList.remove('danger', 'warning');
      if (num(d.review_do_count) > 0) reviewCard.classList.add('danger');
    }
    updateText('clearanceDays', d.projected_clearance_days == null ? '—' : num(d.projected_clearance_days).toFixed(1));
    updateText('clearanceNote', d.projected_clearance_days == null
      ? (Array.isArray(d.dispatch_rate_missing_dates) && d.dispatch_rate_missing_dates.length
          ? `BILL history incomplete for previous 7 days (${fmtN(d.dispatch_rate_missing_dates.length)} date sheet(s) missing)`
          : 'Not enough BILL dispatch history for a rate')
      : `Previous 7-day BILL average dispatch: ${fmtT(d.avg_dispatch_7d)} T/day`);
  }

  function renderCustomers(data) {
    const tbody = $('customerTable')?.querySelector('tbody');
    if (!tbody) return;
    const rows = data.customers || [];
    tbody.innerHTML = rows.length ? rows.map(r => `
      <tr data-drill="customer" data-value="${esc(r.customer)}">
        <td><strong>${esc(r.customer)}</strong></td>
        <td>${fmtT(r.fg_weight)} T</td>
        <td>${fmtT(r.free_fg_weight)} T</td>
        <td>${fmtT(r.reserved_weight)} T</td>
        <td>${fmtT(r.wip_weight)} T</td>
        <td>${fmtT(r.total_weight)} T</td>
        <td>${fmtAge(r.oldest_fg_age_days)}</td>
      </tr>`).join('') : '<tr><td colspan="7" class="empty-cell">No customer inventory available.</td></tr>';
  }

  function vehicleRouteText(v) {
    const selected = Array.isArray(v?.selected_loading_points) ? v.selected_loading_points.filter(Boolean) : [];
    if (selected.length) return selected.join(' → ');
    return v?.recommended_loading_point || 'Loading point not confirmed';
  }

  function vehicleActionLabel(v) {
    const stateName = String(v?.derived_action_state || '');
    if (stateName === 'SEND_TO_LOADING_POINT') return 'LOAD NOW';
    if (stateName === 'PLAN_LOADING_POINT') return 'KEEP READY';
    if (['HOLD_FOR_FINISHING','URGENT_HOLD_FOR_FINISHING','HOLD_FOR_SHARED_MATERIAL'].includes(stateName)) return 'WAIT';
    if (stateName === 'REVIEW_REQUIRED') return 'CHECK DATA';
    if (stateName === 'PGI_REQUIRED') return 'DO PGI';
    if (stateName === 'SECURITY_RELEASE') return 'SEND TO GATE';
    return 'CHECK';
  }

  function renderVehicleSequencing(data) {
    state.vehicleData = data;
    const c = data?.counters || {};
    updateText('dashVehicleInside', fmtN(c.vehicles_inside_plant || 0));
    updateText('dashVehicleReady', fmtN(c.send_now || 0));
    updateText('dashVehicleWait', fmtN(c.wait_total || 0));
    updateText('dashVehicleCheck', fmtN(c.review_required || 0));
    updateText('dashVehiclePgi', fmtN(c.pgi_pending || 0));
    updateText('dashVehicleUpdated', data?.generated_at ? `Updated ${formatDateTime(data.generated_at)}` : 'Update time unavailable');

    const gateState = String(data?.source_health?.gate?.state || 'ERROR');
    const materialState = String(data?.source_health?.material?.state || 'ERROR');
    const live = gateState === 'LIVE' && materialState === 'LIVE' && data?.ok !== false;
    const cached = [gateState, materialState].some(x => ['STALE_DATA','USING_LAST_VALID_SNAPSHOT'].includes(x));
    const health = $('dashVehicleHealth');
    if (health) {
      health.className = `vehicle-live-badge ${live ? 'ok' : cached ? 'warn' : 'danger'}`;
      health.innerHTML = `<span class="status-dot"></span>${live ? 'LIVE' : cached ? 'LAST GOOD DATA' : 'CHECK SOURCE'}`;
    }

    const vehicles = Array.isArray(data?.vehicles) ? data.vehicles : [];
    const ready = vehicles.filter(v => v?.derived_action_state === 'SEND_TO_LOADING_POINT');
    const nextRoot = $('dashNextTruck');
    if (nextRoot) {
      if (!ready.length) {
        const wait = num(c.wait_total || 0);
        const check = num(c.review_required || 0);
        nextRoot.innerHTML = `<div class="vehicle-empty"><strong>No truck is ready to load now.</strong><span>${wait ? `${fmtN(wait)} waiting` : 'No waiting truck'}${check ? ` · ${fmtN(check)} needs data check` : ''}</span></div>`;
      } else {
        const v = ready[0];
        nextRoot.innerHTML = `
          <a class="vehicle-next-main" href="/vehicle_sequencing">
            <div><span>NEXT TRUCK</span><strong>${esc(v.vehicle_no || '—')}</strong><small>${esc(v.customer || '')}${v.ship_city ? ` · ${esc(v.ship_city)}` : ''}</small></div>
            <div class="vehicle-next-route"><span>WHERE TO GO</span><strong>${esc(vehicleRouteText(v))}</strong><small>${fmtN(v.plate_plan_count || 0)} Batch IDs · ${fmtT(v.plate_plan_total_qty || 0)} T</small></div>
            <b>LOAD NOW</b>
          </a>`;
      }
    }

    const lpRoot = $('dashLpQueues');
    if (lpRoot) {
      const workload = Array.isArray(data?.loading_point_workload) ? data.loading_point_workload : [];
      const active = workload.filter(lp => Array.isArray(lp?.vehicles) && lp.vehicles.length).slice(0, 8);
      lpRoot.innerHTML = active.length ? active.map(lp => {
        const first = lp.vehicles[0] || {};
        const full = vehicles.find(v => String(v.vehicle_key || '') === String(first.vehicle_key || ''));
        return `<a class="vehicle-lp-tile" href="/vehicle_sequencing"><div><strong>${esc(lp.loading_point || '—')}</strong><span>${esc(lp.operating_bay || '')} bay</span></div><b>${esc(first.vehicle_no || '—')}</b><small>${esc(full ? vehicleActionLabel(full) : 'NEXT')} · ${fmtN(lp.active_vehicles || lp.vehicles.length)} truck${num(lp.active_vehicles || lp.vehicles.length) === 1 ? '' : 's'}</small></a>`;
      }).join('') : '<div class="vehicle-empty"><strong>No loading-point queue right now.</strong></div>';
    }
  }

  async function loadVehicleSequencing({force = false} = {}) {
    const seq = ++state.vehicleRequestSeq;
    try {
      const url = new URL('/api/vehicle_sequencing', window.location.origin);
      if (force) url.searchParams.set('force', '1');
      const res = await fetch(url.toString(), {headers: {'X-Requested-With': 'fetch'}, cache: 'no-store'});
      const data = await res.json();
      if (seq !== state.vehicleRequestSeq) return;
      if (!res.ok || !data?.ok) throw new Error(data?.error || `HTTP ${res.status}`);
      renderVehicleSequencing(data);
    } catch (err) {
      if (seq !== state.vehicleRequestSeq) return;
      console.error('Dashboard Vehicle Sequencing load failed', err);
      const health = $('dashVehicleHealth');
      if (health) {
        health.className = 'vehicle-live-badge danger';
        health.innerHTML = '<span class="status-dot"></span>UNAVAILABLE';
      }
      const nextRoot = $('dashNextTruck');
      if (nextRoot) nextRoot.innerHTML = `<div class="vehicle-empty"><strong>Vehicle Sequencing unavailable.</strong><span>${esc(err.message || String(err))}</span></div>`;
      const lpRoot = $('dashLpQueues');
      if (lpRoot) lpRoot.innerHTML = '<div class="vehicle-empty">Loading-point queue unavailable.</div>';
    }
  }

  function renderAttention(data) {
    const root = $('attentionList');
    const rows = data.attention || [];
    updateText('attentionCount', rows.length ? `${rows.length} current issues` : 'No current exceptions');
    if (!root) return;
    if (!rows.length) {
      root.innerHTML = '<div class="attention-row ok"><span class="attention-bar"></span><div><div class="attention-issue">No current operational exceptions</div><div class="attention-impact">The prepared dashboard rules did not identify an item requiring action.</div></div></div>';
      return;
    }
    root.innerHTML = rows.map((r, idx) => `
      <div class="attention-row ${esc(r.tone || '')}">
        <span class="attention-bar"></span>
        <div><div class="attention-issue">${esc(r.issue)}</div><div class="attention-impact">${esc(r.impact)}</div></div>
        <button type="button" class="attention-action" data-attention-index="${idx}">${esc(r.action || 'View')}</button>
      </div>`).join('');
  }

  function renderQuality(data) {
    const q = data.quality || {};
    const badge = $('qualityBadge');
    if (badge) {
      badge.className = `quality-badge ${q.validation_pass ? 'ok' : 'danger'}`;
      badge.textContent = q.validation_pass ? 'RECONCILIATION PASS' : 'DATA VALIDATION FAILED';
    }
    const items = [
      ['Source rows', q.source_rows, 'ok'],
      ['Current items', q.current_items, 'ok'],
      ['Missing time', q.missing_time_current, num(q.missing_time_current) ? 'warn' : 'ok'],
      ['Invalid weight', q.invalid_weight_current, num(q.invalid_weight_current) ? 'danger' : 'ok'],
      ['Blank status', q.blank_status, num(q.blank_status) ? 'warn' : 'ok'],
      ['Unknown customer', q.unknown_customer, num(q.unknown_customer) ? 'warn' : 'ok'],
      ['Out-of-scope bin', q.out_of_scope, num(q.out_of_scope) ? 'warn' : 'ok'],
      ['Repeated Batch IDs', q.repeated_batch_ids_across_identities, num(q.repeated_batch_ids_across_identities) ? 'warn' : 'ok'],
      ['Ambiguous timeline', q.ambiguous_timeline_identities, num(q.ambiguous_timeline_identities) ? 'warn' : 'ok'],
      ['Duplicate events ignored', q.duplicate_source_events_ignored, num(q.duplicate_source_events_ignored) ? 'warn' : 'ok'],
      ['Impossible dispatch time', q.impossible_dispatch_before_entry, num(q.impossible_dispatch_before_entry) ? 'danger' : 'ok'],
      ['Reservation conflicts', q.reservation_conflicts, num(q.reservation_conflicts) ? 'danger' : 'ok'],
    ];
    const root = $('qualityGrid');
    if (root) root.innerHTML = items.map(([label,value,tone]) => `<div class="quality-item ${tone}"><div class="q-label">${esc(label)}</div><div class="q-value">${fmtN(value)}</div></div>`).join('');
    const recon = $('reconciliationRow');
    if (recon) recon.innerHTML = `
      <span class="recon-chip ${q.normal_reconciliation ? 'ok' : 'danger'}">FG + WIP + Blank = Normal Stock ${q.normal_reconciliation ? '✓' : '✕'}</span>
      <span class="recon-chip ${q.total_reconciliation ? 'ok' : 'danger'}">Normal + Special + AYRD + Out-of-scope = Current ${q.total_reconciliation ? '✓' : '✕'}</span>
      <span class="recon-chip ${num(q.parse_errors) === 0 ? 'ok' : 'danger'}">Snapshot parse errors: ${fmtN(q.parse_errors)}</span>`;
  }

  function renderAll(data) {
    state.data = data;
    renderFreshness(data);
    renderPulse(data);
    renderStock(data);
    renderFlow(data);
    renderBays(data);
    populateHeatmapCustomers(data);
    renderHeatmap(data);
    renderAging(data);
    renderDispatch(data);
    renderCustomers(data);
    renderAttention(data);
    renderQuality(data);
  }

  async function loadDashboard({silent = false, forceBill = false} = {}) {
    const seq = ++state.requestSeq;
    const btn = $('refreshDashboard');
    if (btn && !silent) { btn.disabled = true; btn.textContent = 'Refreshing…'; }
    try {
      const qs = new URLSearchParams({period: state.period});
      if (state.date) qs.set('date', state.date);
      if (forceBill) qs.set('force_bill', '1');
      const res = await fetch(`/api/dashboard/v2?${qs.toString()}`, {
        headers: {'X-Requested-With': 'fetch'}, cache: 'no-store'
      });
      const data = await res.json();
      if (seq !== state.requestSeq) return;
      if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
      renderAll(data);
    } catch (err) {
      console.error('Dashboard V2 load failed', err);
      const pill = $('freshnessPill');
      if (pill) {
        pill.className = 'freshness-pill danger';
        pill.innerHTML = `<span class="status-dot"></span>Dashboard unavailable`;
      }
      updateText('pulseText', `Dashboard database snapshot could not be loaded: ${err.message || err}`);
    } finally {
      if (btn && !silent) { btn.disabled = false; btn.textContent = 'Refresh'; }
    }
  }

  async function openDrill(kind, value = '') {
    if (!kind) return;
    const modal = $('drillModal');
    const tbody = $('drillTable')?.querySelector('tbody');
    if (!modal || !tbody) return;
    modal.classList.add('open');
    modal.setAttribute('aria-hidden', 'false');
    document.body.style.overflow = 'hidden';
    updateText('drillTitle', 'Loading…');
    updateText('drillMeta', 'Reading prepared PostgreSQL inventory…');
    tbody.innerHTML = '<tr><td colspan="12" class="empty-cell">Loading…</td></tr>';
    try {
      const qs = new URLSearchParams({kind, limit: '1000', period: state.period});
      if (state.date) qs.set('date', state.date);
      if (value) qs.set('value', value);
      const res = await fetch(`/api/dashboard/v2/drilldown?${qs.toString()}`, {headers: {'X-Requested-With': 'fetch'}, cache: 'no-store'});
      const data = await res.json();
      if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
      updateText('drillTitle', data.title || 'Inventory');
      if (data.vehicle_bill_mode) {
        const brows = data.bill_rows || [];
        const table = $('drillTable');
        if (table) table.querySelector('thead').innerHTML = '<tr><th>Date Sheet</th><th>Vehicle</th><th>Gate Entry</th><th>Party</th><th>City</th><th>PT/CT</th><th>OBD Qty</th><th>Load Qty</th><th>BILL</th></tr>';
        updateText('drillMeta', data.period_complete === false
          ? `BILL data unavailable for ${fmtN((data.missing_dates || []).length)} selected date sheet(s)`
          : `${fmtN(data.total)} billed vehicle rows · BILL total ${fmtT(data.dispatch_weight)} T${data.total > brows.length ? ` · showing first ${fmtN(brows.length)}` : ''}`);
        tbody.innerHTML = brows.length ? brows.map(r => `
          <tr>
            <td>${esc(r.sheet || r.date || r.day || '—')}</td>
            <td><strong>${esc(r.vehicle_no || '—')}</strong></td>
            <td>${esc(r.gate_entry_no || '—')}</td>
            <td>${esc(r.party || '—')}</td>
            <td>${esc(r.city || '—')}</td>
            <td>${esc(r.pt_ct || '—')}</td>
            <td>${fmtT(r.obd_qty, 3)} T</td>
            <td>${fmtT(r.load_qty, 3)} T</td>
            <td>${esc(r.bill_status || 'BILL')}</td>
          </tr>`).join('') : '<tr><td colspan="9" class="empty-cell">No billed vehicle rows found for this period.</td></tr>';
      } else if (data.event_mode) {
        const erows = data.event_rows || [];
        const table = $('drillTable');
        if (table) table.querySelector('thead').innerHTML = '<tr><th>Time</th><th>Batch</th><th>SO / Item</th><th>Weight</th><th>Bin</th><th>Customer</th><th>Material Status</th><th>Transition</th><th>MVT</th><th>Mode</th></tr>';
        updateText('drillMeta', `${fmtN(data.total)} matching movement events${data.total > erows.length ? ` · showing first ${fmtN(erows.length)}` : ''}`);
        tbody.innerHTML = erows.length ? erows.map(r => `
          <tr>
            <td>${esc(formatDateTime(r.event_at))}</td>
            <td><strong>${esc(r.batch || '')}</strong></td>
            <td>${esc(r.so_no || '—')} / ${esc(r.so_item || '—')}</td>
            <td>${fmtT(r.qty, 3)} T</td>
            <td>${esc(r.bin_code || '—')}</td>
            <td>${esc(r.customer || '—')}</td>
            <td>${esc(r.material_status || '—')}</td>
            <td>${esc((r.from_category || '—') + ' → ' + (r.to_category || '—'))}</td>
            <td>${esc(r.mvt || '—')}</td>
            <td>${esc(r.dispatch_mode || '—')}</td>
          </tr>`).join('') : '<tr><td colspan="10" class="empty-cell">No matching movement events.</td></tr>';
      } else {
        const rows = data.rows || [];
        const table = $('drillTable');
        if (table) table.querySelector('thead').innerHTML = '<tr><th>Batch</th><th>SO / Item</th><th>Type</th><th>Weight</th><th>Bin</th><th>Status</th><th>Special</th><th>Customer</th><th>City</th><th>FI</th><th>Age</th><th>Reserved</th></tr>';
        updateText('drillMeta', `${fmtN(data.total)} matching current material rows${data.total > rows.length ? ` · showing first ${fmtN(rows.length)}` : ''}`);
        tbody.innerHTML = rows.length ? rows.map(r => `
          <tr>
            <td><strong>${esc(r.batch || r.pk_mat_batch || '')}</strong></td>
            <td>${esc(r.so_no || '—')} / ${esc(r.so_item || '—')}</td>
            <td>${esc(r.item_type || '')}</td>
            <td>${fmtT(r.qty, 3)} T</td>
            <td>${esc(r.bin_code || '—')}</td>
            <td>${esc(r.category || '')}<br><span class="section-note">${esc(r.material_status || 'Blank')}</span></td>
            <td>${esc(r.special_category || '—')}</td>
            <td>${esc(r.customer || '—')}</td>
            <td>${esc(r.customer_city || '—')}</td>
            <td>${esc(r.fi_status || '—')}</td>
            <td>${fmtAge(r.age_days)}</td>
            <td>${Number(r.reserved) ? 'Yes' : 'No'}</td>
          </tr>`).join('') : '<tr><td colspan="12" class="empty-cell">No matching material.</td></tr>';
      }
    } catch (err) {
      updateText('drillTitle', 'Unable to load drill-down');
      updateText('drillMeta', err.message || String(err));
      tbody.innerHTML = '<tr><td colspan="12" class="empty-cell">Drill-down failed.</td></tr>';
    }
  }

  function closeDrill() {
    const modal = $('drillModal');
    if (!modal) return;
    modal.classList.remove('open');
    modal.setAttribute('aria-hidden', 'true');
    document.body.style.overflow = '';
  }

  document.addEventListener('click', (event) => {
    const period = event.target.closest('[data-period]');
    if (period) {
      state.period = period.dataset.period || 'today';
      qsa('[data-period]').forEach(b => b.classList.toggle('active', b === period));
      loadDashboard();
      return;
    }

    const lens = event.target.closest('[data-lens]');
    if (lens) {
      state.heatLens = lens.dataset.lens || 'stock';
      qsa('[data-lens]').forEach(b => b.classList.toggle('active', b === lens));
      const select = $('heatmapCustomer');
      if (select) select.disabled = state.heatLens !== 'customer';
      if (state.data) renderHeatmap(state.data);
      return;
    }

    const drill = event.target.closest('[data-drill]');
    if (drill) {
      openDrill(drill.dataset.drill || '', drill.dataset.value || '');
      return;
    }

    const att = event.target.closest('[data-attention-index]');
    if (att && state.data) {
      const row = (state.data.attention || [])[Number(att.dataset.attentionIndex)];
      if (!row) return;
      if (row.kind) openDrill(row.kind, row.value || '');
      else if (/created do|reservation/i.test(row.issue || '')) window.location.href = '/dispatch';
      return;
    }
  });

  $('refreshDashboard')?.addEventListener('click', () => { loadDashboard({forceBill: true}); loadVehicleSequencing({force: true}); });
  $('dashboardDate')?.addEventListener('change', (e) => {
    state.date = e.target.value || localDateInputValue();
    state.autoDate = state.date === localDateInputValue();
    loadDashboard();
  });
  $('heatmapCustomer')?.addEventListener('change', (e) => {
    state.heatCustomer = e.target.value || '';
    if (state.data) renderHeatmap(state.data);
  });
  $('closeDrill')?.addEventListener('click', closeDrill);
  $('drillModal')?.addEventListener('click', (e) => { if (e.target === $('drillModal')) closeDrill(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeDrill(); });

  // Repaint Chart.js canvases when the global theme changes. All CSS colors
  // come from style.css variables so the dashboard follows every existing theme.
  const themeObserver = new MutationObserver(() => {
    if (!state.data) return;
    renderFlow(state.data);
    renderBays(state.data);
    renderAging(state.data);
  });
  themeObserver.observe(document.documentElement, {attributes: true, attributeFilter: ['data-theme']});

  const dateInput = $('dashboardDate');
  state.date = localDateInputValue();
  state.autoDate = true;
  if (dateInput) dateInput.value = state.date;

  function syncAutomaticDate() {
    if (!state.autoDate) return false;
    const today = localDateInputValue();
    if (state.date === today) return false;
    state.date = today;
    if (dateInput) dateInput.value = today;
    return true;
  }

  loadDashboard();
  loadVehicleSequencing();
  setInterval(() => {
    syncAutomaticDate();
    loadDashboard({silent: true});
  }, 15000);
  setInterval(() => loadVehicleSequencing(), 15000);
})();
