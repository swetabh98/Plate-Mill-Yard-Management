(() => {
  'use strict';

  const state = {
    payload: null,
    selectedPlanId: null,
    selectedFile: null,
    loading: false,
    expanded: new Set(),
    incompleteExpanded: new Set(),
    createdExpanded: new Set(),
    vehicleDoKey: '',
    vehicleTrigger: null,
    restoreDoKey: '',
    restoreMode: 'plan',
    search: '',
    quickOptions: [],
    quickSelected: new Set(),
    quickPayload: null,
    quickCreated: {},
    quickExpanded: new Set(),
    quickLoading: false,
    quickOptimizeSeq: 0,
    quickTruckCapacity: null,
    quickCustomerKeys: new Set(),
    planTruckOptions: [],
    planTruckSelected: new Set(),
    planTruckPayload: null,
    planTruckExpanded: new Set(),
    planTruckLoading: false,
    planTruckOptimizeSeq: 0,
    planTruckCapacity: null,
    planTruckCustomerKeys: new Set(),
    planTruckPlanId: null,
    vehicleMode: 'plan',
    ntlSelected: new Set(),
    releaseSoNo: '',
    releaseRows: [],
    releaseSelected: new Set(),
    releaseTrigger: null,
    quickAutoReleasePromptKey: '',
    quickAutoReleaseCheckingKey: '',
  };

  const $ = (id) => document.getElementById(id);
  const els = {};
  const IST_TZ = 'Asia/Kolkata';

  function esc(value) {
    return String(value ?? '')
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#039;');
  }
  function num(value) { const n = Number(value); return Number.isFinite(n) ? n : 0; }
  function tons(value) { return `${num(value).toFixed(2)} T`; }
  function cityHTML(value) { const city = String(value ?? '').trim() || '—'; return `<span class="dispatch-city-highlight">${esc(city)}</span>`; }
  function intText(value) { return String(Math.max(0, Math.round(num(value)))); }
  function fmtDate(value) {
    if (!value) return '—';
    const d = new Date(`${String(value).slice(0, 10)}T00:00:00`);
    if (Number.isNaN(d.getTime())) return String(value);
    return new Intl.DateTimeFormat('en-IN', { day: '2-digit', month: 'short', year: 'numeric' }).format(d);
  }
  function fmtDateTime(value) {
    if (!value) return '—';
    const d = new Date(value);
    if (Number.isNaN(d.getTime())) return String(value);
    return new Intl.DateTimeFormat('en-IN', { timeZone: IST_TZ, day: '2-digit', month: 'short', year: '2-digit', hour: '2-digit', minute: '2-digit', hour12: true }).format(d);
  }
  function tomorrowIso() {
    const now = new Date();
    const parts = new Intl.DateTimeFormat('en-CA', { timeZone: IST_TZ, year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(now);
    const year = Number(parts.find(x => x.type === 'year')?.value || 0);
    const month = Number(parts.find(x => x.type === 'month')?.value || 1);
    const day = Number(parts.find(x => x.type === 'day')?.value || 1);
    const dt = new Date(Date.UTC(year, month - 1, day + 1));
    return dt.toISOString().slice(0, 10);
  }

  async function apiJSON(url, options = {}) {
    const opts = { cache: 'no-store', ...options };
    if (opts.body && !(opts.body instanceof FormData) && typeof opts.body !== 'string') {
      opts.headers = { ...(opts.headers || {}), 'Content-Type': 'application/json' };
      opts.body = JSON.stringify(opts.body);
    }
    const response = await fetch(url, opts);
    const text = await response.text();
    let payload = {};
    try { payload = text ? JSON.parse(text) : {}; } catch (_) { payload = { error: text || `HTTP ${response.status}` }; }
    if (!response.ok || payload.ok === false) {
      const err = new Error(payload.error || `Request failed (${response.status})`);
      err.payload = payload;
      throw err;
    }
    return payload;
  }

  function showMessage(message, kind = 'error') {
    const target = kind === 'success' ? els.dispatchSuccess : els.dispatchError;
    const other = kind === 'success' ? els.dispatchError : els.dispatchSuccess;
    if (other) { other.hidden = true; other.textContent = ''; }
    if (!target) return;
    target.textContent = message || '';
    target.hidden = !message;
  }
  function clearMessages() {
    [els.dispatchError, els.dispatchSuccess].forEach(el => { if (el) { el.hidden = true; el.textContent = ''; } });
  }

  function setButtonLoading(button, on, loadingText) {
    if (!button) return;
    if (on) {
      button.dataset.oldHtml = button.innerHTML;
      button.disabled = true;
      button.innerHTML = `<span>${esc(loadingText || 'Working…')}</span>`;
    } else {
      button.disabled = false;
      if (button.dataset.oldHtml) button.innerHTML = button.dataset.oldHtml;
      delete button.dataset.oldHtml;
      if (window.lucide) window.lucide.createIcons();
    }
  }

  function statusLabel(status) {
    return ({
      MATCHED: 'Plan FG Matched',
      NOT_FOUND: 'SO / Item Not Found', COMMERCIAL_MISMATCH: 'Party Details Do Not Match',
      NO_DISPATCHABLE_MATERIAL: 'No Physical Batch Available', PLAN_EXHAUSTED: 'Plan Qty Used', PENDING: 'Checking',
    })[String(status || '').toUpperCase()] || String(status || 'Check');
  }
  function statusClass(status) {
    const s = String(status || '').toUpperCase();
    if (s === 'MATCHED' || s === 'PLAN_EXHAUSTED') return 'is-matched';
    return 'is-bad';
  }
  function planStatusClass(status) {
    const s = String(status || '').toLowerCase();
    return `is-${s}`;
  }

  function doKey(lot) { return String(lot?.do_key || ''); }
  function priorityHTML(lot) {
    const oneBin = !!lot.single_bin_ready;
    const moves = num(lot.move_count);
    if (lot?.is_ntl) return `<span class="dispatch-priority">NTL</span><small>Non-Truck Load${oneBin ? ' • One-Bin Ready' : ` • ${moves} Finishing move${moves === 1 ? '' : 's'}`}</small>`;
    const level = truckPriorityNumber(lot);
    const bins = sourceBinCount(lot);
    const label = `P${level}`;
    const why = level === 1 ? 'One-Bin Ready' : level === 2 ? '2 Bins' : (bins >= 3 ? `${bins} Bins` : 'Multiple Bins');
    return `<span class="dispatch-priority ${level === 1 ? 'is-p1' : ''}">${label}</span><small>${esc(why)}</small>`;
  }
  function soItemsHTML(lot) {
    const rows = Array.isArray(lot?.so_item_weights) ? lot.so_item_weights : [];
    if (!rows.length) return '<small>—</small>';
    return `<div class="dispatch-soitem-list">${rows.map(x => `<span><b>SO ${esc(x.so_no || '—')} • Item ${esc(x.so_item || '—')}</b> • ${esc(tons(x.weight))}</span>`).join('')}</div>`;
  }
  function truckClass(lot) {
    if (lot?.is_ntl || String(lot?.load_type || '').toUpperCase() === 'NTL') return 'NTL • Legacy suggestion';
    const requested = num(lot?.requested_truck_capacity_t || lot?.truck_class_tons || lot?.target_tons);
    const low = num(lot?.allowed_min_tons);
    const high = num(lot?.allowed_max_tons);
    const odcTopup = lot?.odc_short_topup_used ? ' • ODC + short top-up' : '';
    if (requested > 0 && low > 0 && high > 0 && (lot?.user_selected_dispatch || String(lot?.lot_kind || '').toUpperCase() === 'USER_SELECTED')) {
      return `${requested.toFixed(2)} T target • Valid ${low.toFixed(2)}–${high.toFixed(2)} T${odcTopup}`;
    }
    if (requested === 32) return '32 T Truck • Valid 31–33 T';
    if (requested === 40) return '40 T Truck • Valid 39–41 T';
    const w = num(lot?.total_weight);
    if (w >= 31 && w <= 33) return '32 T Truck • Valid 31–33 T';
    if (w >= 39 && w <= 41) return '40 T Truck • Valid 39–41 T';
    return 'Planning exception';
  }
  function searchText(lot, extra = '') {
    const items = (lot?.items || []).flatMap(i => [i.plate_id, i.item_id, i.SO_No, i.SO_ITEM, i.bin, i.target_loading_bin, i.status]);
    return [lot?.delivery_order_id, lot?.display_do_id, lot?.SO_No, lot?.customer, lot?.sold_to_party_name, lot?.ship_to_party_name, lot?.ship_to_party_city, lot?.city, lot?.bay, lot?.target_bin, lot?.suggested_loading_point, lot?.vehicle_type, ...items, extra].map(x => String(x || '').toLowerCase()).join(' ');
  }

  function filteredSuggestions() {
    const payload = state.payload || {};
    const list = (payload.suggestions || []).filter(lot => String(lot.server_status || '') !== 'CREATED');
    const q = String(els.dispatchSearch?.value || '').trim().toLowerCase();
    const type = els.dispatchTypeFilter?.value || 'ALL';
    const bay = els.dispatchBayFilter?.value || 'ALL';
    const lp = els.dispatchLpFilter?.value || 'ALL';
    return list.filter(lot => {
      if (type !== 'ALL' && String(lot.vehicle_type || '') !== type) return false;
      if (bay !== 'ALL' && String(lot.bay || '') !== bay) return false;
      if (lp !== 'ALL' && String(lot.suggested_loading_point || '') !== lp) return false;
      return !q || searchText(lot).includes(q);
    });
  }

  function isNtlSuggestion(lot) {
    return !!lot?.is_ntl || String(lot?.load_type || '').toUpperCase() === 'NTL';
  }

  function sourceBinCount(lot) {
    const bins = new Set((Array.isArray(lot?.source_bins) ? lot.source_bins : [])
      .map(b => String(b || '').trim().toUpperCase().replace(/\s+/g, ''))
      .filter(Boolean));
    if (!bins.size) {
      (Array.isArray(lot?.items) ? lot.items : []).forEach(item => {
        const b = String(item?.bin || '').trim().toUpperCase().replace(/\s+/g, '');
        if (b) bins.add(b);
      });
    }
    return bins.size;
  }

  function truckPriorityNumber(lot) {
    // Only three priorities exist:
    // P1 = One Bin Ready, P2 = two bins, P3 = three or more bins
    // (same or different loading points in every case).
    const bins = sourceBinCount(lot);
    if (bins === 1 || lot?.single_bin_ready) return 1;
    if (bins === 2) return 2;
    return 3;
  }

  function displayDoNumber(lot) {
    const raw = String(lot?.delivery_order_id || lot?.display_do_id || lot?.load_id || '');
    const match = raw.match(/(\d+)$/);
    return match ? Number(match[1]) : Number.MAX_SAFE_INTEGER;
  }

  function compareTruckSuggestions(a, b) {
    // P1 (One-Bin Ready) always stays at the top, then P2, then P3. Inside the
    // same priority the heavier load is shown first.
    const pa = truckPriorityNumber(a);
    const pb = truckPriorityNumber(b);
    if (pa !== pb) return pa - pb;
    const weightDiff = num(b?.total_weight) - num(a?.total_weight);
    if (Math.abs(weightDiff) > 1e-9) return weightDiff;
    const moveDiff = num(a?.move_count) - num(b?.move_count);
    if (moveDiff !== 0) return moveDiff;
    const moveWeightDiff = num(a?.move_weight) - num(b?.move_weight);
    if (Math.abs(moveWeightDiff) > 1e-9) return moveWeightDiff;
    return displayDoNumber(a) - displayDoNumber(b);
  }

  function compareNtlSuggestions(a, b) {
    // NTL is deliberately outside the P1/P2/P3 truck priorities. Inside its own
    // collapsible section, show the highest NTL weight first, then easier handling.
    const weightDiff = num(b?.total_weight) - num(a?.total_weight);
    if (Math.abs(weightDiff) > 1e-9) return weightDiff;
    const oneBinDiff = Number(!!b?.single_bin_ready) - Number(!!a?.single_bin_ready);
    if (oneBinDiff !== 0) return oneBinDiff;
    const moveDiff = num(a?.move_count) - num(b?.move_count);
    if (moveDiff !== 0) return moveDiff;
    return displayDoNumber(a) - displayDoNumber(b);
  }

  function filteredSuggestionBuckets() {
    const all = filteredSuggestions();
    return {
      trucks: all.filter(lot => !isNtlSuggestion(lot)).sort(compareTruckSuggestions),
      ntls: all.filter(isNtlSuggestion).sort(compareNtlSuggestions),
    };
  }

  function detailHTML(lot) {
    const batches = Array.isArray(lot.items) ? lot.items : [];
    const warnings = Array.isArray(lot.live_status_warnings) ? lot.live_status_warnings : [];
    const trace = Array.isArray(lot.plan_row_consumption) ? lot.plan_row_consumption : [];
    return `<div class="dispatch-detail-panel">
      <div class="dispatch-detail-grid">
        <div class="dispatch-detail-block"><span>Sold To</span><strong>${esc(lot.sold_to_party_name || lot.customer || '—')}</strong></div>
        <div class="dispatch-detail-block"><span>Ship To / City</span><strong>${esc(lot.ship_to_party_name || '—')}</strong>${cityHTML(lot.ship_to_party_city || lot.city)}</div>
        <div class="dispatch-detail-block"><span>Vehicle / Truck</span><strong>${esc(lot.vehicle_type || '—')} • ${esc(truckClass(lot))}</strong></div>
        <div class="dispatch-detail-block"><span>Target Loading</span><strong>${esc(lot.target_bin || '—')} → ${esc(lot.suggested_loading_point || '—')}</strong></div>
        <div class="dispatch-detail-block"><span>Plan Row Use</span><strong>${trace.length ? trace.map(x => `Row ${esc(x.source_row || x.plan_row_id)}: ${esc(tons(x.weight))}`).join(' • ') : '—'}</strong></div>
      </div>
      ${warnings.length ? `<div class="dispatch-message is-error"><strong>ATTENTION — LIVE MATERIAL CHANGED</strong><br>${warnings.map(esc).join('<br>')}<br><b>Warning only:</b> DO creation is still allowed. Verify the changed batch/location operationally before loading.</div>` : ''}
      ${isNtlSuggestion(lot) && num(lot.same_so_available_weight)>0 ? `<div class="dispatch-message is-success"><strong>LIVE SAME-SO FG AVAILABLE</strong><br>${esc(tons(lot.same_so_available_weight))} across ${esc(intText(lot.same_so_available_batch_count))} batches. This NTL is plan-limited; use “Use in Truck Builder” to add this SO and compatible SOs/customers for a fuller truck.</div>` : ''}
      ${(lot.plan_fallback_mappings || []).length ? `<div class="dispatch-message is-success"><strong>SO / ITEM SUBSTITUTION</strong><br>${lot.plan_fallback_mappings.map(x => `Requested SO ${esc(x.requested_so_no || '—')} / Item ${esc(x.requested_so_item || '—')} was not found. Using SO ${esc(x.used_so_no || '—')} / Item ${esc(x.used_so_item || '—')} for the same customer / destination.`).join('<br>')}</div>` : ''}
      <div class="dispatch-batch-grid">${batches.length ? batches.map(item => {
        const action = String(item.handling_action || 'KEEP').toUpperCase();
        return `<div class="dispatch-batch-line ${action === 'MOVE' ? 'is-move' : 'is-keep'}">
          <strong>${esc(item.plate_id || item.item_id || '—')}</strong>
          <span>SO ${esc(item.SO_No || item.so_no || '—')} / ${esc(item.SO_ITEM || item.so_item || '—')}</span>
          <span>${esc(tons(item.weight))}</span>
          <span>${esc(item.bin || '—')} → ${esc(item.target_loading_bin || lot.target_bin || '—')}</span>
          <span><b>${esc(action)}</b> • Top ${esc(item.from_top ?? '—')} / Bottom ${esc(item.from_bottom ?? '—')}</span>
        </div>`;
      }).join('') : '<div class="dispatch-empty">No batch detail available.</div>'}</div>
    </div>`;
  }

  function suggestionRow(lot) {
    const key = doKey(lot);
    const open = state.expanded.has(key);
    const moves = num(lot.move_count);
    const warnings = Array.isArray(lot.live_status_warnings) ? lot.live_status_warnings : [];
    const planFrozen = String(state.payload?.plan?.status || '') === 'FROZEN';
    const ntl = isNtlSuggestion(lot);
    const ntlChecked = ntl && state.ntlSelected.has(key);
    const availableWeight = num(lot.same_so_available_weight);
    const availableCount = num(lot.same_so_available_batch_count);
    const liveRef = ntl && availableWeight > 0
      ? `<small>Live same-SO FG: ${esc(tons(availableWeight))} • ${esc(intText(availableCount))} batches</small>`
      : '';
    const ntlSelect = ntl ? `<label class="dispatch-ntl-select" title="Select this NTL for Truck Builder"><input type="checkbox" data-ntl-select="${esc(key)}" ${ntlChecked?'checked':''}><span>Select</span></label>` : '';
    const ntlBuilderBtn = ntl ? `<button class="dispatch-btn dispatch-btn-secondary" type="button" data-action="ntl-builder" data-key="${esc(key)}">Use in Truck Builder</button>` : '';
    const createLabel = ntl ? 'Create NTL DO' : 'DO Created';
    return `<tr class="dispatch-do-row ${open ? 'is-open' : ''}" data-key="${esc(key)}">
      <td data-label="Priority / DO">${ntlSelect}${priorityHTML(lot)}<button type="button" class="dispatch-do-link" data-action="toggle" data-key="${esc(key)}">${esc(lot.delivery_order_id || lot.display_do_id || 'DO')}</button></td>
      <td data-label="SO / Items"><strong>${esc(lot.SO_No || lot.so_no || '—')}</strong>${soItemsHTML(lot)}</td>
      <td data-label="Customer / City"><strong>${esc(lot.sold_to_party_name || lot.customer || '—')}</strong><small>${esc(lot.ship_to_party_name || '—')}</small>${cityHTML(lot.ship_to_party_city || lot.city)}</td>
      <td data-label="Load"><strong>${esc(tons(lot.total_weight))}</strong><small>${esc(truckClass(lot))} • ${num(lot.utilization_pct).toFixed(1)}%</small>${liveRef}</td>
      <td data-label="Target Bin / LP"><strong>${esc(lot.target_bin || '—')}</strong><small>${esc(lot.suggested_loading_point || '—')} • ${esc(lot.bay || '—')} bay</small></td>
      <td data-label="Finishing"><strong>${moves ? `${moves} move${moves === 1 ? '' : 's'}` : 'One-Bin Ready'}</strong><small>${moves ? tons(lot.move_weight) : 'No movement required'}</small></td>
      <td data-label="Live Check">${warnings.length ? `<span class="dispatch-chip is-bad">Attention</span><small class="dispatch-live-warning">${warnings.length} live change${warnings.length === 1 ? '' : 's'} • DO creation still allowed</small>` : '<span class="dispatch-chip is-matched">OK</span><small>Frozen batches unchanged</small>'}</td>
      <td data-label="Action"><div class="dispatch-action-stack"><button class="dispatch-btn dispatch-btn-secondary" type="button" data-action="toggle" data-key="${esc(key)}">${open ? 'Hide' : 'Details'}</button>${ntlBuilderBtn}<button class="dispatch-btn dispatch-btn-success" type="button" data-action="created" data-key="${esc(key)}" ${planFrozen ? '' : 'disabled'}>${createLabel}</button></div></td>
    </tr>${open ? `<tr class="dispatch-detail-row"><td colspan="8">${detailHTML(lot)}</td></tr>` : ''}`;
  }

  function renderSuggestions() {
    const { trucks, ntls } = filteredSuggestionBuckets();
    if (els.dispatchLots) els.dispatchLots.innerHTML = trucks.length ? trucks.map(suggestionRow).join('') : '<tr><td colspan="8"><div class="dispatch-empty">No pending Truck Load Suggested DO matches the current filters.</div></td></tr>';
    if (els.dispatchResultCount) els.dispatchResultCount.textContent = `${trucks.length} Truck DO${trucks.length === 1 ? '' : 's'} • ${ntls.length} NTL`;
    bindActionButtons(els.dispatchLots);
  }

  function normCommercialValue(value) {
    return String(value ?? '').trim().toLowerCase().replace(/\s+/g, ' ');
  }

  function optionCustomerKey(opt) {
    const row = opt || {};
    return normCommercialValue(row.customer_key || row.sold_to_party || row.sold_to_party_name || row.customer);
  }

  function optionCustomerLabel(opt) {
    const row = opt || {};
    return String(row.customer_label || row.sold_to_party_name || row.customer || row.sold_to_party || 'Customer').trim();
  }

  function optionDestinationIdentity(opt) {
    const row = opt || {};
    // Operations rule: Ship to party City alone is the truck-clubbing destination.
    // Do not compare Ship-to party/code/name and do not fall back to Sold-to city.
    const city = normCommercialValue(row.ship_to_party_city);
    return { city, complete: !!city };
  }

  function optionCompatibility(candidateSo, selectedSet, lookupFn) {
    const so = String(candidateSo || '').trim();
    if (!so || selectedSet.has(so) || !selectedSet.size) return { allowed: true, reason: '' };
    const firstSo = [...selectedSet][0];
    const base = optionDestinationIdentity(lookupFn(firstSo) || {});
    const candidate = optionDestinationIdentity(lookupFn(so) || {});
    if (!base.complete || !candidate.complete) return { allowed: false, reason: 'Ship to party City is missing' };
    const same = base.city === candidate.city;
    return same ? { allowed: true, reason: '' } : { allowed: false, reason: 'Different Ship to party City' };
  }

  function targetWeightClient(value) {
    const raw = String(value ?? '').trim().replace(/,/g, '');
    const n = Number(raw);
    return Number.isFinite(n) && n > 1 ? Math.round(n * 1000) / 1000 : null;
  }

  function targetBand(target) {
    const t = Number(target);
    return Number.isFinite(t) && t > 1 ? [Math.max(0, t - 1), t + 1] : [0, 0];
  }

  function targetBandText(target) {
    const [low, high] = targetBand(target);
    return low > 0 ? `${low.toFixed(2)}–${high.toFixed(2)} T` : 'target ±1.00 T';
  }

  function customerDirectory(options) {
    const map = new Map();
    (options || []).forEach(opt => {
      const key = optionCustomerKey(opt);
      if (!key) return;
      const label = optionCustomerLabel(opt);
      const rec = map.get(key) || { key, label, soCount: 0, eligibleWeight: 0, fgWeight: 0, reservedWeight: 0, excludedWeight: 0 };
      rec.soCount += 1;
      rec.eligibleWeight += num(opt.eligible_weight_t ?? opt.eligible_weight);
      rec.fgWeight += num(opt.fg_weight_t ?? opt.eligible_weight_t ?? opt.eligible_weight);
      rec.reservedWeight += num(opt.reserved_weight_t);
      rec.excludedWeight += num(opt.excluded_weight_t);
      map.set(key, rec);
    });
    return [...map.values()].sort((a,b) => a.label.localeCompare(b.label, undefined, {numeric:true, sensitivity:'base'}));
  }

  function customerKeyArray(set) {
    return [...(set || new Set())].sort((a,b) => String(a).localeCompare(String(b), undefined, {numeric:true, sensitivity:'base'}));
  }

  function customerLabelForKey(options, key) {
    const match = customerDirectory(options).find(x => x.key === key);
    return match?.label || key || 'Customer';
  }

  function customerButtonText(options, selectedKeys) {
    const keys = customerKeyArray(selectedKeys);
    if (!keys.length) return 'Select Customer(s)';
    if (keys.length === 1) return customerLabelForKey(options, keys[0]);
    return `${keys.length} Customers Selected`;
  }

  function quickCustomerKeysArray() { return customerKeyArray(state.quickCustomerKeys); }
  function planTruckCustomerKeysArray() { return customerKeyArray(state.planTruckCustomerKeys); }

  function renderQuickCustomerPicker() {
    const rows = customerDirectory(state.quickOptions);
    const valid = new Set(rows.map(x => x.key));
    [...state.quickCustomerKeys].forEach(key => { if (!valid.has(key)) state.quickCustomerKeys.delete(key); });
    const q = String(els.quickCustomerSearch?.value || '').trim().toLowerCase();
    if (els.quickCustomerButton) {
      const span = els.quickCustomerButton.querySelector('span');
      if (span) span.textContent = customerButtonText(state.quickOptions, state.quickCustomerKeys);
      els.quickCustomerButton.classList.toggle('has-selection', state.quickCustomerKeys.size > 0);
    }
    if (els.quickCustomerSelected) {
      els.quickCustomerSelected.innerHTML = quickCustomerKeysArray().map(key =>
        `<span class="dispatch-customer-chip"><span>${esc(customerLabelForKey(state.quickOptions,key))}</span><button type="button" data-quick-customer-remove="${esc(key)}" aria-label="Remove customer">×</button></span>`
      ).join('');
      els.quickCustomerSelected.querySelectorAll('[data-quick-customer-remove]').forEach(btn => btn.addEventListener('click', () => toggleQuickCustomer(btn.dataset.quickCustomerRemove)));
    }
    if (els.quickCustomerOptions) {
      const shown = rows.filter(x => !q || [x.label,x.key].join(' ').toLowerCase().includes(q));
      els.quickCustomerOptions.innerHTML = shown.length ? shown.map(x => {
        const selected = state.quickCustomerKeys.has(x.key);
        return `<button type="button" class="dispatch-customer-option ${selected?'is-selected':''}" data-quick-customer="${esc(x.key)}"><span class="dispatch-customer-check">${selected?'✓':''}</span><span><strong>${esc(x.label)}</strong><small>${esc(String(x.soCount))} SO${x.soCount===1?'':'s'} • Available ${esc(tons(x.eligibleWeight))} • Live FG ${esc(tons(x.fgWeight))}${x.reservedWeight>0?` • Reserved ${esc(tons(x.reservedWeight))}`:''}</small></span></button>`;
      }).join('') : '<div class="dispatch-empty">No customer matches this search.</div>';
      els.quickCustomerOptions.querySelectorAll('[data-quick-customer]').forEach(btn => btn.addEventListener('click', () => toggleQuickCustomer(btn.dataset.quickCustomer)));
    }
  }

  function openQuickCustomerMenu() {
    if (!els.quickCustomerMenu || !els.quickCustomerButton) return;
    els.quickCustomerMenu.hidden = false; els.quickCustomerButton.setAttribute('aria-expanded','true');
    renderQuickCustomerPicker();
    window.setTimeout(() => els.quickCustomerSearch?.focus(), 20);
  }
  function closeQuickCustomerMenu() { if (els.quickCustomerMenu) els.quickCustomerMenu.hidden=true; if (els.quickCustomerButton) els.quickCustomerButton.setAttribute('aria-expanded','false'); }
  function toggleQuickCustomer(key) {
    const k = normCommercialValue(key); if (!k) return;
    if (state.quickCustomerKeys.has(k)) state.quickCustomerKeys.delete(k); else state.quickCustomerKeys.add(k);
    [...state.quickSelected].forEach(so => { const opt=quickOptionBySo(so); if (!opt || !state.quickCustomerKeys.has(optionCustomerKey(opt))) state.quickSelected.delete(so); });
    state.quickPayload=null; state.quickExpanded.clear(); state.quickOptimizeSeq++;
    renderQuickCustomerPicker(); renderQuickSelected(); renderQuickDropdown(); updateQuickStats(null);
    if (!state.quickSelected.size) { if(els.quickSoResults) els.quickSoResults.hidden=true; if(els.quickSoLots) els.quickSoLots.innerHTML=''; showQuickMessage(''); }
    else scheduleQuickOptimize();
  }

  function renderPlanTruckCustomerPicker() {
    const rows = customerDirectory(state.planTruckOptions);
    const valid = new Set(rows.map(x => x.key));
    [...state.planTruckCustomerKeys].forEach(key => { if (!valid.has(key)) state.planTruckCustomerKeys.delete(key); });
    const q = String(els.planTruckCustomerSearch?.value || '').trim().toLowerCase();
    if (els.planTruckCustomerButton) {
      const span = els.planTruckCustomerButton.querySelector('span');
      if (span) span.textContent = customerButtonText(state.planTruckOptions, state.planTruckCustomerKeys);
      els.planTruckCustomerButton.classList.toggle('has-selection', state.planTruckCustomerKeys.size > 0);
    }
    if (els.planTruckCustomerSelected) {
      els.planTruckCustomerSelected.innerHTML = planTruckCustomerKeysArray().map(key =>
        `<span class="dispatch-customer-chip"><span>${esc(customerLabelForKey(state.planTruckOptions,key))}</span><button type="button" data-plan-customer-remove="${esc(key)}" aria-label="Remove customer">×</button></span>`
      ).join('');
      els.planTruckCustomerSelected.querySelectorAll('[data-plan-customer-remove]').forEach(btn => btn.addEventListener('click', () => togglePlanTruckCustomer(btn.dataset.planCustomerRemove)));
    }
    if (els.planTruckCustomerOptions) {
      const shown = rows.filter(x => !q || [x.label,x.key].join(' ').toLowerCase().includes(q));
      els.planTruckCustomerOptions.innerHTML = shown.length ? shown.map(x => {
        const selected = state.planTruckCustomerKeys.has(x.key);
        return `<button type="button" class="dispatch-customer-option ${selected?'is-selected':''}" data-plan-customer="${esc(x.key)}"><span class="dispatch-customer-check">${selected?'✓':''}</span><span><strong>${esc(x.label)}</strong><small>${esc(String(x.soCount))} SO${x.soCount===1?'':'s'} • Available ${esc(tons(x.eligibleWeight))} • Live FG ${esc(tons(x.fgWeight))}${x.reservedWeight>0?` • Reserved ${esc(tons(x.reservedWeight))}`:''}</small></span></button>`;
      }).join('') : '<div class="dispatch-empty">No plan customer matches this search.</div>';
      els.planTruckCustomerOptions.querySelectorAll('[data-plan-customer]').forEach(btn => btn.addEventListener('click', () => togglePlanTruckCustomer(btn.dataset.planCustomer)));
    }
  }

  function openPlanTruckCustomerMenu() {
    if (!els.planTruckCustomerMenu || !els.planTruckCustomerButton) return;
    els.planTruckCustomerMenu.hidden = false; els.planTruckCustomerButton.setAttribute('aria-expanded','true');
    renderPlanTruckCustomerPicker();
    window.setTimeout(() => els.planTruckCustomerSearch?.focus(), 20);
  }
  function closePlanTruckCustomerMenu() { if (els.planTruckCustomerMenu) els.planTruckCustomerMenu.hidden=true; if (els.planTruckCustomerButton) els.planTruckCustomerButton.setAttribute('aria-expanded','false'); }
  function togglePlanTruckCustomer(key) {
    const k = normCommercialValue(key); if (!k) return;
    if (state.planTruckCustomerKeys.has(k)) state.planTruckCustomerKeys.delete(k); else state.planTruckCustomerKeys.add(k);
    [...state.planTruckSelected].forEach(so => { const opt=planTruckOptionBySo(so); if (!opt || !state.planTruckCustomerKeys.has(optionCustomerKey(opt))) state.planTruckSelected.delete(so); });
    state.planTruckPayload=null; state.planTruckExpanded.clear(); state.planTruckOptimizeSeq++;
    renderPlanTruckCustomerPicker(); renderPlanTruckSelected(); renderPlanTruckDropdown(); updatePlanTruckStats(null);
    if (!state.planTruckSelected.size) { if(els.planTruckResults) els.planTruckResults.hidden=true; if(els.planTruckLots) els.planTruckLots.innerHTML=''; showPlanTruckMessage(''); }
    else schedulePlanTruckOptimize();
  }

  function quickSelectedArray() {
    return [...state.quickSelected].sort((a,b) => String(a).localeCompare(String(b), undefined, {numeric:true}));
  }

  function quickOptionBySo(so) {
    const key = String(so || '').trim();
    return (state.quickOptions || []).find(x => String(x.so_no || '').trim() === key) || null;
  }

  function quickOptionCompatibility(so) { return optionCompatibility(so, state.quickSelected, quickOptionBySo); }

  function showQuickMessage(message, kind = 'success') {
    if (!els.quickSoMessage) return;
    els.quickSoMessage.textContent = message || '';
    els.quickSoMessage.className = `dispatch-message ${kind === 'error' ? 'is-error' : 'is-success'}`;
    els.quickSoMessage.hidden = !message;
  }

  function quickVehicle() { return validateVehicleClient(els.quickVehicleNumber?.value || ''); }
  function quickAllowShortWithOdc() { return !!els.quickAllowShortWithOdc?.checked; }

  function updateQuickStats(summary = null) {
    const selected = quickSelectedArray();
    const opts = selected.map(quickOptionBySo).filter(Boolean);
    const preWeight = opts.reduce((sum,x) => sum + num(x.eligible_weight_t ?? x.eligible_weight), 0);
    const preBatches = opts.reduce((sum,x) => sum + num(x.eligible_batches ?? x.batch_count), 0);
    const sm = summary || {};
    if (els.quickStatSelected) els.quickStatSelected.textContent = String(selected.length);
    if (els.quickStatWeight) els.quickStatWeight.textContent = tons(summary ? sm.eligible_fg_weight : preWeight);
    if (els.quickStatBatches) els.quickStatBatches.textContent = intText(summary ? sm.eligible_batches : preBatches);
    if (els.quickStatTrucks) els.quickStatTrucks.textContent = tons(summary && sm.valid_load_found ? sm.suggested_do_weight : 0);
    if (els.quickStatStatus) {
      if (!state.quickCustomerKeys.size) els.quickStatStatus.textContent = 'Select Customer';
      else if (!quickVehicle()) els.quickStatStatus.textContent = 'Enter Vehicle';
      else if (!state.quickTruckCapacity) els.quickStatStatus.textContent = 'Enter Weight';
      else if (!selected.length) els.quickStatStatus.textContent = 'Select SO';
      else if (summary && sm.valid_load_found) els.quickStatStatus.textContent = 'READY';
      else if (summary) els.quickStatStatus.textContent = 'ADD SO';
      else els.quickStatStatus.textContent = `${state.quickTruckCapacity.toFixed(2)} T`;
    }
  }

  function renderQuickSelected() {
    if (!els.quickSoSelected) return;
    const selected = quickSelectedArray();
    if (!selected.length) {
      els.quickSoSelected.innerHTML = '<span class="dispatch-quick-placeholder">No SO selected</span>';
      updateQuickStats(null); return;
    }
    els.quickSoSelected.innerHTML = selected.map(so => {
      const opt = quickOptionBySo(so) || {};
      const eligible = opt.eligible !== false && num(opt.eligible_weight_t ?? opt.eligible_weight) > 0;
      const weightText = eligible ? tons(opt.eligible_weight_t ?? opt.eligible_weight) : 'No eligible FG';
      const label = [so, optionCustomerLabel(opt), opt.city, weightText].filter(Boolean).join(' • ');
      return `<span class="dispatch-quick-chip ${eligible ? '' : 'is-ineligible'}"><span>${esc(label)}</span><button type="button" data-quick-remove="${esc(so)}" aria-label="Remove SO ${esc(so)}">×</button></span>`;
    }).join('');
    els.quickSoSelected.querySelectorAll('[data-quick-remove]').forEach(btn => btn.addEventListener('click', () => toggleQuickSo(btn.dataset.quickRemove)));
    updateQuickStats(state.quickPayload?.summary || null);
  }

  function renderQuickDropdown() {
    if (!els.quickSoDropdown || !els.quickSoSearch) return;
    if (!state.quickCustomerKeys.size) {
      els.quickSoDropdown.innerHTML = '<div class="dispatch-empty">Select at least one customer first.</div>';
      els.quickSoDropdown.hidden = false; els.quickSoSearch.setAttribute('aria-expanded','true'); return;
    }
    const q = String(els.quickSoSearch.value || '').trim().toLowerCase();
    let rows = (state.quickOptions || []).filter(opt => {
      const so = String(opt.so_no || '').trim();
      if (!state.quickCustomerKeys.has(optionCustomerKey(opt))) return false;
      if (state.quickSelected.size && !state.quickSelected.has(so) && !quickOptionCompatibility(so).allowed) return false;
      if (!q) return true;
      return [opt.so_no,opt.customer,opt.customer_label,opt.city,opt.ship_to_party_name,opt.so_items_text]
        .map(x => String(x || '').toLowerCase()).join(' ').includes(q);
    });
    rows = rows.sort((a,b) => {
      const as = state.quickSelected.has(String(a.so_no || '')) ? 0 : 1;
      const bs = state.quickSelected.has(String(b.so_no || '')) ? 0 : 1;
      if (as !== bs) return as - bs;
      return String(a.so_no || '').localeCompare(String(b.so_no || ''), undefined, {numeric:true});
    });
    if (!rows.length) els.quickSoDropdown.innerHTML = '<div class="dispatch-empty">No SO No matches the selected customer(s) and destination.</div>';
    else {
      els.quickSoDropdown.innerHTML = rows.map(opt => {
        const so = String(opt.so_no || ''); const selected = state.quickSelected.has(so);
        const eligible = opt.eligible !== false && num(opt.eligible_weight_t ?? opt.eligible_weight) > 0;
        const items = Array.isArray(opt.so_items) ? opt.so_items.join(', ') : String(opt.so_items_text || '—');
        const eligibleWeight = num(opt.eligible_weight_t ?? opt.eligible_weight); const liveWeight = num(opt.live_weight_t);
        const fgWeight = num(opt.fg_weight_t); const reservedWeight = num(opt.reserved_weight_t); const excludedWeight = num(opt.excluded_weight_t);
        const eligibleBatches = intText(opt.eligible_batches ?? opt.batch_count); const liveRows = intText(opt.live_rows);
        const metaStrong = eligible ? `Available ${tons(eligibleWeight)}` : 'No available material';
        const reservedAction = reservedWeight > 0
          ? `<span class="dispatch-quick-reserved-action" data-release-reserved-so="${esc(so)}" title="Review and release only still-live, non-dispatched reserved batches">Reserved ${esc(tons(reservedWeight))} • Release</span>`
          : '';
        const metaSmallHTML = eligible
          ? `${esc(`${eligibleBatches} batches • Live FG ${tons(fgWeight)}`)}${reservedAction ? ` • ${reservedAction}` : (excludedWeight>0 ? ` • ${esc(`Excluded ${tons(excludedWeight)}`)}` : '')}`
          : `${esc(String(opt.reason || '').trim() || `${liveRows} rows • ${tons(liveWeight)}`)}${reservedAction ? `<br>${reservedAction}` : ''}`;
        return `<button type="button" class="dispatch-quick-option ${selected ? 'is-selected' : ''} ${eligible ? '' : 'is-ineligible'}" data-quick-so="${esc(so)}">
          <span class="dispatch-quick-option-check">${selected ? '✓' : ''}</span>
          <span class="dispatch-quick-option-main"><strong>SO ${esc(so)}</strong><small>${esc(optionCustomerLabel(opt))} • ${esc(opt.city || '—')} • Items ${esc(items || '—')}</small></span>
          <span class="dispatch-quick-option-meta"><strong>${esc(metaStrong)}</strong><small>${metaSmallHTML}</small></span>
        </button>`;
      }).join('');
      els.quickSoDropdown.querySelectorAll('[data-release-reserved-so]').forEach(link => link.addEventListener('click', event => {
        event.preventDefault(); event.stopPropagation(); void openReservedRelease(link.dataset.releaseReservedSo, link);
      }));
      els.quickSoDropdown.querySelectorAll('[data-quick-so]').forEach(btn => btn.addEventListener('click', event => { event.preventDefault(); toggleQuickSo(btn.dataset.quickSo); els.quickSoSearch.focus(); }));
    }
    els.quickSoDropdown.hidden=false; els.quickSoSearch.setAttribute('aria-expanded','true');
  }

  function closeQuickDropdown() { if (els.quickSoDropdown) els.quickSoDropdown.hidden=true; if (els.quickSoSearch) els.quickSoSearch.setAttribute('aria-expanded','false'); }

  function quickAutoReleaseKey(selected, target, customerKeys, allowShortWithOdc) {
    return [
      (selected || []).join('|'),
      Number(target || 0).toFixed(3),
      quickVehicle(),
      (customerKeys || []).join('|'),
      allowShortWithOdc ? '1' : '0',
    ].join('::');
  }

  function quickRequestStillCurrent(token, selectedKey, target, customerKey, allowShortWithOdc) {
    return token === state.quickOptimizeSeq
      && quickSelectedArray().join('|') === selectedKey
      && Math.abs(num(state.quickTruckCapacity) - num(target)) <= 0.0005
      && quickCustomerKeysArray().join('|') === customerKey
      && quickAllowShortWithOdc() === allowShortWithOdc;
  }

  async function maybeAutoOpenReservedRelease({token, selected, target, customerKeys, allowShortWithOdc}) {
    if (!Array.isArray(selected) || !selected.length || !els.releaseReservedModal?.hidden) return false;

    const selectedKey = selected.join('|');
    const customerKey = (customerKeys || []).join('|');
    const promptKey = quickAutoReleaseKey(selected, target, customerKeys, allowShortWithOdc);
    if (!promptKey || state.quickAutoReleasePromptKey === promptKey || state.quickAutoReleaseCheckingKey === promptKey) return false;

    state.quickAutoReleaseCheckingKey = promptKey;
    let successfulChecks = 0;
    try {
      // Check SOs that currently report a reservation first, but still check every selected SO.
      // This avoids missing a release opportunity if the dropdown figures were refreshed just
      // before/after the optimizer request.
      const ordered = selected.slice().sort((a,b) => {
        const ar = num(quickOptionBySo(a)?.reserved_weight_t);
        const br = num(quickOptionBySo(b)?.reserved_weight_t);
        if (Math.abs(br - ar) > 1e-9) return br - ar;
        return String(a).localeCompare(String(b), undefined, {numeric:true});
      });

      for (const so of ordered) {
        if (!quickRequestStillCurrent(token, selectedKey, target, customerKey, allowShortWithOdc)) return false;
        let payload;
        try {
          payload = await apiJSON(`/api/dispatch/reserved-batches?so_no=${encodeURIComponent(so)}&refresh=0`);
          successfulChecks += 1;
        } catch (_) {
          continue;
        }
        if (!quickRequestStillCurrent(token, selectedKey, target, customerKey, allowShortWithOdc)) return false;
        const releasableCount = num(payload?.summary?.releasable_batches);
        if (releasableCount <= 0) continue;

        state.quickAutoReleasePromptKey = promptKey;
        const releasableWeight = num(payload?.summary?.releasable_weight_t);
        await openReservedRelease(so, els.quickSoSearch, {
          payload,
          automatic: true,
          automaticMessage: `The requested ${targetBandText(target)} truck load could not be completed from the currently available batches. SO ${so} has ${intText(releasableCount)} reserved FG batch${releasableCount===1?'':'es'} (${tons(releasableWeight)}) that can be released now. Release only the batches you want to return to the optimizer.`,
        });
        return true;
      }

      // A completed scan with no releasable material should not keep reopening/checking
      // for the same unchanged failed optimizer state. Any user input change creates a
      // different key, and a successful release explicitly resets this guard.
      if (successfulChecks > 0) state.quickAutoReleasePromptKey = promptKey;
      return false;
    } finally {
      if (state.quickAutoReleaseCheckingKey === promptKey) state.quickAutoReleaseCheckingKey = '';
    }
  }

  let quickOptimizeTimer = null;
  function scheduleQuickOptimize() {
    // Any input change invalidates older in-flight optimizer responses. This is the
    // protection that prevents an early "4" request from overwriting a final "40".
    const token = ++state.quickOptimizeSeq;
    if (quickOptimizeTimer) window.clearTimeout(quickOptimizeTimer);
    if (!state.quickCustomerKeys.size || !quickVehicle() || !state.quickTruckCapacity || !state.quickSelected.size) return;
    quickOptimizeTimer = window.setTimeout(() => { void optimizeQuickSo(token); }, 350);
  }

  function setQuickTargetWeight(value) {
    state.quickTruckCapacity = targetWeightClient(value);
    state.quickPayload = null; state.quickExpanded.clear();
    if (els.quickTruckRule) {
      els.quickTruckRule.textContent = state.quickTruckCapacity ? `Valid ${targetBandText(state.quickTruckCapacity)}` : 'Target ±1.00 T';
      els.quickTruckRule.classList.toggle('is-ready', !!state.quickTruckCapacity);
    }
    updateQuickStats(null);
    scheduleQuickOptimize();
  }

  function toggleQuickSo(so) {
    const key=String(so||'').trim(); if(!key)return;
    if (!state.quickCustomerKeys.size) { showQuickMessage('Select at least one customer first.', 'error'); return; }
    const opt=quickOptionBySo(key); if (opt && !state.quickCustomerKeys.has(optionCustomerKey(opt))) return;
    if(state.quickSelected.has(key)) state.quickSelected.delete(key);
    else {
      const compatibility=quickOptionCompatibility(key);
      if(!compatibility.allowed){showQuickMessage(`This SO cannot be added. ${compatibility.reason}.`,'error');return;}
      state.quickSelected.add(key);
    }
    state.quickPayload=null; state.quickExpanded.clear(); state.quickOptimizeSeq++; renderQuickSelected(); renderQuickDropdown();
    if(!state.quickSelected.size){if(els.quickSoResults)els.quickSoResults.hidden=true;if(els.quickSoLots)els.quickSoLots.innerHTML='';showQuickMessage('');return;}
    if(!quickVehicle()) showQuickMessage('Enter Vehicle Number.','error');
    else if(!state.quickTruckCapacity) showQuickMessage('Enter Truck Weight.','error');
    else scheduleQuickOptimize();
  }

  function quickSuggestionRow(lot) {
    const key=doKey(lot); const open=state.quickExpanded.has(key); const moves=num(lot.move_count); const count=num(lot.count||(lot.items||[]).length);
    return `<tr class="dispatch-do-row ${open?'is-open':''}">
      <td data-label="Priority / DO">${priorityHTML(lot)}<button type="button" class="dispatch-do-link" data-quick-action="toggle" data-key="${esc(key)}">${esc(lot.delivery_order_id||lot.display_do_id||'QDO')}</button></td>
      <td data-label="SO / Items"><strong>${esc(lot.SO_No||lot.so_no||'—')}</strong>${soItemsHTML(lot)}</td>
      <td data-label="Customer / City"><strong>${esc(lot.sold_to_party_name||lot.customer||'—')}</strong><small>${esc(lot.ship_to_party_name||'—')}</small>${cityHTML(lot.ship_to_party_city||lot.city)}</td>
      <td data-label="Load"><strong>${esc(tons(lot.total_weight))}</strong><small>${esc(truckClass(lot))}</small></td>
      <td data-label="Target Bin / LP"><strong>${esc(lot.target_bin||'—')}</strong><small>${esc(lot.suggested_loading_point||'—')}</small></td>
      <td data-label="Finishing"><strong>${moves?`${moves} move${moves===1?'':'s'}`:'One-Bin Ready'}</strong><small>${moves?tons(lot.move_weight):'No movement'}</small></td>
      <td data-label="Eligible Batches"><strong>${esc(intText(count))} batch${count===1?'':'es'}</strong></td>
      <td data-label="Action"><div class="dispatch-action-stack"><button class="dispatch-btn dispatch-btn-secondary" type="button" data-quick-action="toggle" data-key="${esc(key)}">${open?'Hide':'Details'}</button><button class="dispatch-btn dispatch-btn-success" type="button" data-quick-action="created" data-key="${esc(key)}">Create DO</button></div></td>
    </tr>${open?`<tr class="dispatch-detail-row"><td colspan="8">${detailHTML(lot)}</td></tr>`:''}`;
  }

  function bindQuickButtons() {
    if(!els.quickSoLots)return;
    els.quickSoLots.querySelectorAll('[data-quick-action]').forEach(btn=>btn.addEventListener('click',event=>{
      event.stopPropagation(); const action=btn.dataset.quickAction; const key=btn.dataset.key||'';
      if(action==='toggle'){state.quickExpanded.has(key)?state.quickExpanded.delete(key):state.quickExpanded.add(key);renderQuickResults();}
      else if(action==='created') void createUserSelectedDo(key,btn,'quick');
    }));
  }

  function renderQuickResults() {
    const payload=state.quickPayload||{}; const list=Array.isArray(payload.suggestions)?payload.suggestions:[];
    updateQuickStats(payload.summary||null); if(!els.quickSoResults||!els.quickSoLots)return;
    if(!state.quickSelected.size){els.quickSoResults.hidden=true;return;} els.quickSoResults.hidden=false;
    if(state.quickLoading) els.quickSoLots.innerHTML='<tr><td colspan="8"><div class="dispatch-quick-loading">Optimizing…</div></td></tr>';
    else els.quickSoLots.innerHTML=list.length?list.map(quickSuggestionRow).join(''):`<tr><td colspan="8"><div class="dispatch-empty">No load in ${esc(targetBandText(state.quickTruckCapacity))}. Add SO(s) or change Truck Weight.</div></td></tr>`;
    if(els.quickSoResultCount){const band=state.quickTruckCapacity?targetBandText(state.quickTruckCapacity):'Enter Weight';els.quickSoResultCount.textContent=list.length?`1 Truck • ${band}`:`No valid load • ${band}`;}
    bindQuickButtons(); renderQuickCreated(); if(window.lucide)window.lucide.createIcons();
  }

  async function optimizeQuickSo(requestToken = null) {
    const token = requestToken == null ? ++state.quickOptimizeSeq : requestToken;
    if (token !== state.quickOptimizeSeq) return;
    const selected = quickSelectedArray();
    if (!selected.length) return;
    if (!state.quickCustomerKeys.size) { showQuickMessage('Select at least one customer.','error'); updateQuickStats(null); return; }
    if (!quickVehicle()) { showQuickMessage('Enter Vehicle Number.','error'); updateQuickStats(null); return; }
    if (!state.quickTruckCapacity) { showQuickMessage('Enter Truck Weight.','error'); updateQuickStats(null); return; }

    const requestTarget = state.quickTruckCapacity;
    const requestSelected = selected.join('|');
    const requestCustomers = quickCustomerKeysArray().join('|');
    const requestOdcTopup = quickAllowShortWithOdc();
    state.quickLoading = true; showQuickMessage(''); renderQuickResults();
    try {
      const payload = await apiJSON('/api/dispatch/quick-so/optimize', {
        method:'POST',
        body:{
          so_numbers:selected, target_weight:requestTarget, truck_capacity:requestTarget,
          customer_keys:quickCustomerKeysArray(), allow_short_with_odc:requestOdcTopup
        }
      });
      if (token !== state.quickOptimizeSeq
          || Math.abs(num(state.quickTruckCapacity) - requestTarget) > 0.0005
          || quickSelectedArray().join('|') !== requestSelected
          || quickCustomerKeysArray().join('|') !== requestCustomers
          || quickAllowShortWithOdc() !== requestOdcTopup) return;
      const responseTarget = num(payload?.summary?.requested_truck_capacity_t ?? payload?.requested_truck_capacity_t);
      if (responseTarget && Math.abs(responseTarget - requestTarget) > 0.0005) return;

      state.quickPayload = payload;
      state.quickCreated = payload?.created || state.quickCreated || {};
      state.quickExpanded.clear(); renderQuickResults();
      const sm = payload?.summary || {};
      if (!sm.valid_load_found) {
        const selectedOpts = selected.map(quickOptionBySo).filter(Boolean);
        const reasons = selectedOpts.filter(x=>x.eligible===false||num(x.eligible_weight_t??x.eligible_weight)<=0).map(x=>`SO ${x.so_no}: ${x.reason||'No eligible FG material'}`);
        const odcHint = requestOdcTopup ? ' ODC short-material top-up is enabled.' : '';
        showQuickMessage(reasons.length ? reasons.join(' | ') : `No whole-batch combination in ${targetBandText(requestTarget)}.${odcHint} Add compatible SO(s) or change Truck Weight.`, 'error');
        void maybeAutoOpenReservedRelease({
          token,
          selected,
          target: requestTarget,
          customerKeys: quickCustomerKeysArray(),
          allowShortWithOdc: requestOdcTopup,
        });
      } else {
        const topup = sm.odc_short_topup_used ? ' • ODC + short material' : '';
        showQuickMessage(`READY • ${tons(sm.suggested_do_weight)}${topup}`, 'success');
      }
    } catch (err) {
      if (token !== state.quickOptimizeSeq) return;
      state.quickPayload = null; renderQuickResults(); showQuickMessage(err.message||'Unable to optimize selected SO material.','error');
    } finally {
      if (token === state.quickOptimizeSeq) { state.quickLoading = false; renderQuickResults(); }
    }
  }

  async function loadQuickSoOptions({refresh=false}={}) {
    if(els.quickSoRefreshBtn)setButtonLoading(els.quickSoRefreshBtn,true,'Reloading…');
    try{
      const payload=await apiJSON(`/api/dispatch/quick-so/options?refresh=${refresh?'1':'0'}`);state.quickOptions=Array.isArray(payload.options)?payload.options:[];state.quickCreated=payload.created||{};renderQuickCreated();
      renderQuickCustomerPicker();
      const available=new Set(state.quickOptions.filter(x=>!state.quickCustomerKeys.size||state.quickCustomerKeys.has(optionCustomerKey(x))).map(x=>String(x.so_no||'')));
      [...state.quickSelected].forEach(so=>{if(!available.has(so))state.quickSelected.delete(so);});renderQuickSelected();
      if(document.activeElement===els.quickSoSearch)renderQuickDropdown(); if(state.quickSelected.size&&state.quickTruckCapacity&&quickVehicle()){const token=++state.quickOptimizeSeq;await optimizeQuickSo(token);}
    }catch(err){state.quickOptions=[];state.quickCustomerKeys.clear();renderQuickCustomerPicker();renderQuickSelected();showQuickMessage(err.message||'Unable to load SO numbers.','error');}
    finally{if(els.quickSoRefreshBtn)setButtonLoading(els.quickSoRefreshBtn,false);}
  }

  function quickCreatedEntries(){return Object.entries(state.quickCreated||{}).map(([key,rec])=>({key,rec:rec||{},lot:rec?.lot||{}})).sort((a,b)=>String(b.rec.created_at||'').localeCompare(String(a.rec.created_at||'')));}
  function reprintQuickCreated(key){const rec=state.quickCreated?.[key]||{};const url=String(rec.attachment_url||'');if(!url){showQuickMessage('DO PDF is not available yet. Use Retry WhatsApp to regenerate it.','error');return;}const label=[rec.lot?.delivery_order_id||rec.display_do_id||'Delivery Order',rec.vehicle_number].filter(Boolean).join(' - ');const win=openPrintWindow('Preparing the Delivery Order PDF…');if(!win){showQuickMessage('Print window was blocked. Open the DO PDF and print it.','error');return;}if(!loadPdfIntoPrintWindow(win,url,label))closePrintWindow(win);}
  async function retryQuickCreated(key,btn){setButtonLoading(btn,true,'Retrying…');showQuickMessage('');try{const rec=await apiJSON(`/api/dispatch/created/${encodeURIComponent(key)}/whatsapp-retry`,{method:'POST'});await loadQuickSoOptions({refresh:false});const sent=String(rec.whatsapp_status||'').toUpperCase()==='SENT';showQuickMessage(sent?'WhatsApp sent.':'WhatsApp retry failed. DO remains saved.',sent?'success':'error');}catch(err){showQuickMessage(err.message||'Unable to retry WhatsApp.','error');}finally{setButtonLoading(btn,false);}}
  function renderQuickCreated(){if(!els.quickCreatedSection||!els.quickCreatedBody||!els.quickCreatedCount)return;const list=quickCreatedEntries();els.quickCreatedCount.textContent=String(list.length);els.quickCreatedSection.hidden=!list.length;els.quickCreatedBody.innerHTML=list.length?list.map(({key,rec,lot})=>{const failed=String(rec.whatsapp_status||'').toUpperCase()==='FAILED';return `<tr class="dispatch-do-row"><td data-label="DO / Created"><strong>${esc(lot.delivery_order_id||rec.display_do_id||'QDO')}</strong><small>${esc(fmtDateTime(rec.created_at))}</small></td><td data-label="Vehicle Number"><strong>${esc(rec.vehicle_number||lot.vehicle_number||'Unavailable')}</strong></td><td data-label="SO / Items"><strong>${esc(lot.SO_No||lot.so_no||'—')}</strong>${soItemsHTML(lot)}</td><td data-label="Customer / City"><strong>${esc(lot.sold_to_party_name||lot.customer||'—')}</strong>${cityHTML(lot.ship_to_party_city||lot.city)}</td><td data-label="Load / Loading"><strong>${esc(tons(lot.total_weight))}</strong><small>${esc(lot.target_bin||'—')} → ${esc(lot.suggested_loading_point||'—')}</small></td><td data-label="WhatsApp">${whatsappHTML(rec)}</td><td data-label="Action"><div class="dispatch-action-stack">${failed?`<button class="dispatch-btn dispatch-btn-warning" type="button" data-quick-created-action="retry" data-key="${esc(key)}">Retry WhatsApp</button>`:''}${rec.attachment_url?`<button class="dispatch-btn dispatch-btn-secondary" type="button" data-quick-created-action="print" data-key="${esc(key)}">Print PDF</button>`:''}<button class="dispatch-btn dispatch-btn-secondary" type="button" data-quick-created-action="restore" data-key="${esc(key)}">Restore</button></div></td></tr>`;}).join(''):'';els.quickCreatedBody.querySelectorAll('[data-quick-created-action]').forEach(btn=>btn.addEventListener('click',()=>{const key=btn.dataset.key||'';if(btn.dataset.quickCreatedAction==='retry')void retryQuickCreated(key,btn);else if(btn.dataset.quickCreatedAction==='print')reprintQuickCreated(key);else if(btn.dataset.quickCreatedAction==='restore')openRestore(key,btn,'quick');}));}

  function planTruckSelectedArray(){return [...state.planTruckSelected].sort((a,b)=>String(a).localeCompare(String(b),undefined,{numeric:true}));}
  function planTruckOptionBySo(so){const key=String(so||'').trim();return(state.planTruckOptions||[]).find(x=>String(x.so_no||'').trim()===key)||null;}
  function planTruckOptionCompatibility(so){return optionCompatibility(so,state.planTruckSelected,planTruckOptionBySo);}
  function planTruckVehicle(){return validateVehicleClient(els.planTruckVehicleNumber?.value||'');}
  function planTruckAllowShortWithOdc(){return !!els.planTruckAllowShortWithOdc?.checked;}
  function showPlanTruckMessage(message,kind='success'){if(!els.planTruckMessage)return;els.planTruckMessage.textContent=message||'';els.planTruckMessage.className=`dispatch-message ${kind==='error'?'is-error':'is-success'}`;els.planTruckMessage.hidden=!message;}

  function updatePlanTruckStats(summary=null){const selected=planTruckSelectedArray();const opts=selected.map(planTruckOptionBySo).filter(Boolean);const weight=opts.reduce((sum,x)=>sum+num(x.eligible_weight_t??x.eligible_weight),0);const batches=opts.reduce((sum,x)=>sum+num(x.eligible_batches??x.batch_count),0);const sm=summary||{};if(els.planTruckStatSelected)els.planTruckStatSelected.textContent=String(selected.length);if(els.planTruckStatWeight)els.planTruckStatWeight.textContent=tons(summary?sm.eligible_fg_weight:weight);if(els.planTruckStatBatches)els.planTruckStatBatches.textContent=intText(summary?sm.eligible_batches:batches);if(els.planTruckStatTrucks)els.planTruckStatTrucks.textContent=tons(summary&&sm.valid_load_found?sm.suggested_do_weight:0);if(els.planTruckStatStatus){if(!state.planTruckCustomerKeys.size)els.planTruckStatStatus.textContent='Select Customer';else if(!planTruckVehicle())els.planTruckStatStatus.textContent='Enter Vehicle';else if(!state.planTruckCapacity)els.planTruckStatStatus.textContent='Enter Weight';else if(!selected.length)els.planTruckStatStatus.textContent='Select SO';else if(summary&&sm.valid_load_found)els.planTruckStatStatus.textContent='READY';else if(summary)els.planTruckStatStatus.textContent='ADD SO';else els.planTruckStatStatus.textContent=`${state.planTruckCapacity.toFixed(2)} T`;}}

  function renderPlanTruckSelected(){if(!els.planTruckSelected)return;const selected=planTruckSelectedArray();if(!selected.length){els.planTruckSelected.innerHTML='<span class="dispatch-quick-placeholder">No SO selected</span>';updatePlanTruckStats(null);return;}els.planTruckSelected.innerHTML=selected.map(so=>{const opt=planTruckOptionBySo(so)||{};const eligible=opt.eligible!==false&&num(opt.eligible_weight_t??opt.eligible_weight)>0;const label=[so,optionCustomerLabel(opt),opt.city,eligible?tons(opt.eligible_weight_t??opt.eligible_weight):'No eligible FG'].filter(Boolean).join(' • ');return `<span class="dispatch-quick-chip ${eligible?'':'is-ineligible'}"><span>${esc(label)}</span><button type="button" data-plan-truck-remove="${esc(so)}" aria-label="Remove SO ${esc(so)}">×</button></span>`;}).join('');els.planTruckSelected.querySelectorAll('[data-plan-truck-remove]').forEach(btn=>btn.addEventListener('click',()=>togglePlanTruckSo(btn.dataset.planTruckRemove)));updatePlanTruckStats(state.planTruckPayload?.summary||null);}

  function renderPlanTruckDropdown(){if(!els.planTruckSoDropdown||!els.planTruckSoSearch)return;if(!state.planTruckCustomerKeys.size){els.planTruckSoDropdown.innerHTML='<div class="dispatch-empty">Select at least one customer first.</div>';els.planTruckSoDropdown.hidden=false;els.planTruckSoSearch.setAttribute('aria-expanded','true');return;}const q=String(els.planTruckSoSearch.value||'').trim().toLowerCase();let rows=(state.planTruckOptions||[]).filter(opt=>{const so=String(opt.so_no||'').trim();if(!state.planTruckCustomerKeys.has(optionCustomerKey(opt)))return false;if(state.planTruckSelected.size&&!state.planTruckSelected.has(so)&&!planTruckOptionCompatibility(so).allowed)return false;return !q||[opt.so_no,opt.customer,opt.customer_label,opt.city,opt.ship_to_party_name,opt.so_items_text].map(x=>String(x||'').toLowerCase()).join(' ').includes(q);});rows=rows.sort((a,b)=>{const as=state.planTruckSelected.has(String(a.so_no||''))?0:1;const bs=state.planTruckSelected.has(String(b.so_no||''))?0:1;if(as!==bs)return as-bs;return String(a.so_no||'').localeCompare(String(b.so_no||''),undefined,{numeric:true});});if(!rows.length)els.planTruckSoDropdown.innerHTML='<div class="dispatch-empty">No Plan SO matches the selected customer(s) and destination.</div>';else{els.planTruckSoDropdown.innerHTML=rows.map(opt=>{const so=String(opt.so_no||'');const selected=state.planTruckSelected.has(so);const eligible=opt.eligible!==false&&num(opt.eligible_weight_t??opt.eligible_weight)>0;const items=Array.isArray(opt.so_items)?opt.so_items.join(', '):String(opt.so_items_text||'—');const metaStrong=eligible?`Eligible ${tons(opt.eligible_weight_t??opt.eligible_weight)}`:'No eligible material';const metaSmall=eligible?`${intText(opt.eligible_batches??opt.batch_count)} batches`:(opt.reason||'No live FG material');return `<button type="button" class="dispatch-quick-option ${selected?'is-selected':''} ${eligible?'':'is-ineligible'}" data-plan-truck-so="${esc(so)}"><span class="dispatch-quick-option-check">${selected?'✓':''}</span><span class="dispatch-quick-option-main"><strong>SO ${esc(so)}</strong><small>${esc(optionCustomerLabel(opt))} • ${esc(opt.city||'—')} • Items ${esc(items||'—')}</small></span><span class="dispatch-quick-option-meta"><strong>${esc(metaStrong)}</strong><small>${esc(metaSmall)}</small></span></button>`;}).join('');els.planTruckSoDropdown.querySelectorAll('[data-plan-truck-so]').forEach(btn=>btn.addEventListener('click',event=>{event.preventDefault();togglePlanTruckSo(btn.dataset.planTruckSo);els.planTruckSoSearch.focus();}));}els.planTruckSoDropdown.hidden=false;els.planTruckSoSearch.setAttribute('aria-expanded','true');}
  function closePlanTruckDropdown(){if(els.planTruckSoDropdown)els.planTruckSoDropdown.hidden=true;if(els.planTruckSoSearch)els.planTruckSoSearch.setAttribute('aria-expanded','false');}

  let planTruckOptimizeTimer=null;
  function schedulePlanTruckOptimize(){const token=++state.planTruckOptimizeSeq;if(planTruckOptimizeTimer)window.clearTimeout(planTruckOptimizeTimer);if(!state.planTruckCustomerKeys.size||!planTruckVehicle()||!state.planTruckCapacity||!state.planTruckSelected.size||!state.payload?.plan?.id)return;planTruckOptimizeTimer=window.setTimeout(()=>{void optimizePlanTruck(token);},350);}
  function setPlanTruckTargetWeight(value){state.planTruckCapacity=targetWeightClient(value);state.planTruckPayload=null;state.planTruckExpanded.clear();if(els.planTruckRule){els.planTruckRule.textContent=state.planTruckCapacity?`Valid ${targetBandText(state.planTruckCapacity)}`:'Target ±1.00 T';els.planTruckRule.classList.toggle('is-ready',!!state.planTruckCapacity);}updatePlanTruckStats(null);schedulePlanTruckOptimize();}

  function togglePlanTruckSo(so){const key=String(so||'').trim();if(!key)return;if(!state.planTruckCustomerKeys.size){showPlanTruckMessage('Select at least one customer first.','error');return;}const opt=planTruckOptionBySo(key);if(opt&&!state.planTruckCustomerKeys.has(optionCustomerKey(opt)))return;if(state.planTruckSelected.has(key))state.planTruckSelected.delete(key);else{const compatibility=planTruckOptionCompatibility(key);if(!compatibility.allowed){showPlanTruckMessage(`This SO cannot be added. ${compatibility.reason}.`,'error');return;}state.planTruckSelected.add(key);}state.planTruckPayload=null;state.planTruckExpanded.clear();state.planTruckOptimizeSeq++;renderPlanTruckSelected();renderPlanTruckDropdown();if(!state.planTruckSelected.size){if(els.planTruckResults)els.planTruckResults.hidden=true;if(els.planTruckLots)els.planTruckLots.innerHTML='';showPlanTruckMessage('');return;}if(!planTruckVehicle())showPlanTruckMessage('Enter Vehicle Number.','error');else if(!state.planTruckCapacity)showPlanTruckMessage('Enter Truck Weight.','error');else schedulePlanTruckOptimize();}

  function planTruckSuggestionRow(lot){const key=doKey(lot);const open=state.planTruckExpanded.has(key);const moves=num(lot.move_count);const count=num(lot.count||(lot.items||[]).length);return `<tr class="dispatch-do-row ${open?'is-open':''}"><td data-label="Priority / DO">${priorityHTML(lot)}<button type="button" class="dispatch-do-link" data-plan-truck-action="toggle" data-key="${esc(key)}">${esc(lot.delivery_order_id||'PDO')}</button></td><td data-label="SO / Items"><strong>${esc(lot.SO_No||lot.so_no||'—')}</strong>${soItemsHTML(lot)}</td><td data-label="Customer / City"><strong>${esc(lot.sold_to_party_name||lot.customer||'—')}</strong><small>${esc(lot.ship_to_party_name||'—')}</small>${cityHTML(lot.ship_to_party_city||lot.city)}</td><td data-label="Load"><strong>${esc(tons(lot.total_weight))}</strong><small>${esc(truckClass(lot))}</small></td><td data-label="Target Bin / LP"><strong>${esc(lot.target_bin||'—')}</strong><small>${esc(lot.suggested_loading_point||'—')}</small></td><td data-label="Finishing"><strong>${moves?`${moves} move${moves===1?'':'s'}`:'One-Bin Ready'}</strong><small>${moves?tons(lot.move_weight):'No movement'}</small></td><td data-label="Eligible Batches"><strong>${esc(intText(count))} batch${count===1?'':'es'}</strong></td><td data-label="Action"><div class="dispatch-action-stack"><button class="dispatch-btn dispatch-btn-secondary" type="button" data-plan-truck-action="toggle" data-key="${esc(key)}">${open?'Hide':'Details'}</button><button class="dispatch-btn dispatch-btn-success" type="button" data-plan-truck-action="created" data-key="${esc(key)}">Create DO</button></div></td></tr>${open?`<tr class="dispatch-detail-row"><td colspan="8">${detailHTML(lot)}</td></tr>`:''}`;}
  function bindPlanTruckButtons(){if(!els.planTruckLots)return;els.planTruckLots.querySelectorAll('[data-plan-truck-action]').forEach(btn=>btn.addEventListener('click',event=>{event.stopPropagation();const action=btn.dataset.planTruckAction;const key=btn.dataset.key||'';if(action==='toggle'){state.planTruckExpanded.has(key)?state.planTruckExpanded.delete(key):state.planTruckExpanded.add(key);renderPlanTruckResults();}else if(action==='created')void createUserSelectedDo(key,btn,'planManual');}));}
  function renderPlanTruckResults(){const payload=state.planTruckPayload||{};const list=Array.isArray(payload.suggestions)?payload.suggestions:[];updatePlanTruckStats(payload.summary||null);if(!els.planTruckResults||!els.planTruckLots)return;if(!state.planTruckSelected.size){els.planTruckResults.hidden=true;return;}els.planTruckResults.hidden=false;if(state.planTruckLoading)els.planTruckLots.innerHTML='<tr><td colspan="8"><div class="dispatch-quick-loading">Optimizing…</div></td></tr>';else els.planTruckLots.innerHTML=list.length?list.map(planTruckSuggestionRow).join(''):`<tr><td colspan="8"><div class="dispatch-empty">No load in ${esc(targetBandText(state.planTruckCapacity))}. Add Plan SO(s) or change Truck Weight.</div></td></tr>`;if(els.planTruckResultCount){const band=state.planTruckCapacity?targetBandText(state.planTruckCapacity):'Enter Weight';els.planTruckResultCount.textContent=list.length?`1 Truck • ${band}`:`No valid load • ${band}`;}bindPlanTruckButtons();if(window.lucide)window.lucide.createIcons();}

  async function optimizePlanTruck(requestToken=null){const token=requestToken==null?++state.planTruckOptimizeSeq:requestToken;if(token!==state.planTruckOptimizeSeq)return;const planId=state.payload?.plan?.id;const selected=planTruckSelectedArray();if(!planId||!selected.length)return;if(!state.planTruckCustomerKeys.size){showPlanTruckMessage('Select at least one customer.','error');return;}if(!planTruckVehicle()){showPlanTruckMessage('Enter Vehicle Number.','error');return;}if(!state.planTruckCapacity){showPlanTruckMessage('Enter Truck Weight.','error');return;}const requestTarget=state.planTruckCapacity;const requestSelected=selected.join('|');const requestCustomers=planTruckCustomerKeysArray().join('|');const requestOdcTopup=planTruckAllowShortWithOdc();state.planTruckLoading=true;showPlanTruckMessage('');renderPlanTruckResults();try{const payload=await apiJSON(`/api/dispatch/plans/${planId}/truck-optimize`,{method:'POST',body:{so_numbers:selected,target_weight:requestTarget,truck_capacity:requestTarget,customer_keys:planTruckCustomerKeysArray(),allow_short_with_odc:requestOdcTopup}});if(token!==state.planTruckOptimizeSeq||Math.abs(num(state.planTruckCapacity)-requestTarget)>0.0005||planTruckSelectedArray().join('|')!==requestSelected||planTruckCustomerKeysArray().join('|')!==requestCustomers||planTruckAllowShortWithOdc()!==requestOdcTopup)return;const responseTarget=num(payload?.summary?.requested_truck_capacity_t??payload?.requested_truck_capacity_t);if(responseTarget&&Math.abs(responseTarget-requestTarget)>0.0005)return;state.planTruckPayload=payload;state.planTruckExpanded.clear();renderPlanTruckResults();const sm=payload?.summary||{};if(!sm.valid_load_found)showPlanTruckMessage(`No whole-batch combination in ${targetBandText(requestTarget)}.${requestOdcTopup?' ODC short-material top-up is enabled.':''} Add compatible Plan SO(s) or change Truck Weight.`,'error');else showPlanTruckMessage(`READY • ${tons(sm.suggested_do_weight)}${sm.odc_short_topup_used?' • ODC + short material':''}`,'success');}catch(err){if(token!==state.planTruckOptimizeSeq)return;state.planTruckPayload=null;renderPlanTruckResults();showPlanTruckMessage(err.message||'Unable to optimize selected Plan SO material.','error');}finally{if(token===state.planTruckOptimizeSeq){state.planTruckLoading=false;renderPlanTruckResults();}}}

  async function loadPlanTruckOptions({refresh=false,force=false}={}){const planId=Number(state.payload?.plan?.id||0);if(!planId){state.planTruckOptions=[];state.planTruckSelected.clear();state.planTruckPayload=null;state.planTruckPlanId=null;state.planTruckCustomerKeys.clear();renderPlanTruckCustomerPicker();renderPlanTruckSelected();if(els.planTruckResults)els.planTruckResults.hidden=true;return;}if(!force&&state.planTruckPlanId===planId&&state.planTruckOptions.length)return;if(state.planTruckPlanId!==planId){state.planTruckSelected.clear();state.planTruckPayload=null;state.planTruckExpanded.clear();state.planTruckCapacity=null;state.planTruckCustomerKeys.clear();state.planTruckOptimizeSeq++;if(els.planTruckTargetWeight)els.planTruckTargetWeight.value='';if(els.planTruckVehicleNumber)els.planTruckVehicleNumber.value='';if(els.planTruckAllowShortWithOdc)els.planTruckAllowShortWithOdc.checked=false;if(els.planTruckRule){els.planTruckRule.textContent='Target ±1.00 T';els.planTruckRule.classList.remove('is-ready');}}state.planTruckPlanId=planId;if(els.planTruckRefreshBtn)setButtonLoading(els.planTruckRefreshBtn,true,'Reloading…');try{const payload=await apiJSON(`/api/dispatch/plans/${planId}/truck-options?refresh=${refresh?'1':'0'}`);state.planTruckOptions=Array.isArray(payload.options)?payload.options:[];renderPlanTruckCustomerPicker();const available=new Set(state.planTruckOptions.filter(x=>!state.planTruckCustomerKeys.size||state.planTruckCustomerKeys.has(optionCustomerKey(x))).map(x=>String(x.so_no||'')));[...state.planTruckSelected].forEach(so=>{if(!available.has(so))state.planTruckSelected.delete(so);});renderPlanTruckSelected();if(document.activeElement===els.planTruckSoSearch)renderPlanTruckDropdown();if(state.planTruckSelected.size&&state.planTruckCapacity&&planTruckVehicle()){const token=++state.planTruckOptimizeSeq;await optimizePlanTruck(token);}}catch(err){state.planTruckOptions=[];state.planTruckCustomerKeys.clear();renderPlanTruckCustomerPicker();renderPlanTruckSelected();showPlanTruckMessage(err.message||'Unable to load Plan SO numbers.','error');}finally{if(els.planTruckRefreshBtn)setButtonLoading(els.planTruckRefreshBtn,false);}}

  function ntlLotByKey(key) {
    return (state.payload?.suggestions || []).find(lot => doKey(lot) === key && isNtlSuggestion(lot)) || null;
  }

  function lotSoNumbers(lot) {
    const values = new Set();
    (lot?.items || []).forEach(item => {
      const so = String(item?.SO_No || item?.so_no || '').trim();
      if (so) values.add(so);
    });
    String(lot?.SO_No || lot?.so_no || '').split(',').map(x => x.trim()).filter(Boolean).forEach(x => values.add(x));
    return [...values];
  }

  function addNtlLotsToQuickBuilder(lots) {
    const validLots = (lots || []).filter(Boolean);
    if (!validLots.length) { showMessage('Select at least one NTL first.'); return; }
    const cities = [...new Set(validLots.map(lot => normCommercialValue(lot.ship_to_party_city || lot.city)).filter(Boolean))];
    if (cities.length !== 1) {
      showMessage('Selected NTLs have different Ship to party City values. Only NTLs for the same destination city can be clubbed into one truck.');
      return;
    }
    const sos = [...new Set(validLots.flatMap(lotSoNumbers))];
    const found = sos.map(quickOptionBySo).filter(Boolean);
    if (!found.length) { showMessage('The selected NTL SOs are not available in the current Quick Dispatch catalogue. Reload the SO list and try again.'); return; }
    const incompatible = found.filter(opt => normCommercialValue(opt.ship_to_party_city) !== cities[0]);
    if (incompatible.length) { showMessage('One or more selected NTL SOs no longer match the same live Ship to party City. Reload the live data before clubbing them.'); return; }
    found.forEach(opt => {
      const customerKey = optionCustomerKey(opt);
      if (customerKey) state.quickCustomerKeys.add(customerKey);
      if (opt.eligible !== false && num(opt.eligible_weight_t ?? opt.eligible_weight) > 0) state.quickSelected.add(String(opt.so_no || '').trim());
    });
    const total = validLots.reduce((sum, lot) => sum + num(lot.total_weight), 0);
    if (!state.quickTruckCapacity) {
      const target = total <= 33 ? 32 : 40;
      if (els.quickTargetWeight) els.quickTargetWeight.value = target.toFixed(2);
      setQuickTargetWeight(target);
    }
    renderQuickCustomerPicker(); renderQuickSelected(); renderQuickDropdown();
    showQuickMessage(`Added ${validLots.length} NTL${validLots.length===1?'':'s'} to Quick Truck Builder. You can add extra compatible SOs/customers, change Truck Weight, or keep the original NTL and create it separately.`, 'success');
    document.getElementById('quickSoTitle')?.scrollIntoView({behavior:'smooth', block:'start'});
    if (state.quickSelected.size && quickVehicle() && state.quickTruckCapacity) scheduleQuickOptimize();
  }

  function updateNtlClubControls() {
    if (els.dispatchNtlSelectedCount) els.dispatchNtlSelectedCount.textContent = `${state.ntlSelected.size} selected`;
    if (els.dispatchNtlToBuilderBtn) els.dispatchNtlToBuilderBtn.disabled = state.ntlSelected.size === 0;
  }

  function renderNtlSuggestions() {
    const { ntls } = filteredSuggestionBuckets();
    const validKeys = new Set(ntls.map(doKey));
    [...state.ntlSelected].forEach(key => { if (!validKeys.has(key)) state.ntlSelected.delete(key); });
    if (els.dispatchNtlCount) els.dispatchNtlCount.textContent = String(ntls.length);
    if (els.dispatchNtlSection) els.dispatchNtlSection.hidden = !ntls.length;
    if (els.dispatchNtlBody) {
      els.dispatchNtlBody.innerHTML = ntls.length ? ntls.map(suggestionRow).join('') : '';
      bindActionButtons(els.dispatchNtlBody);
      els.dispatchNtlBody.querySelectorAll('[data-ntl-select]').forEach(box => box.addEventListener('change', () => {
        const key=box.dataset.ntlSelect||''; if(box.checked) state.ntlSelected.add(key); else state.ntlSelected.delete(key); updateNtlClubControls();
      }));
    }
    updateNtlClubControls();
  }

  function incompleteRow(lot) {
    const key = doKey(lot);
    const open = state.incompleteExpanded.has(key);
    return `<tr class="dispatch-do-row"><td data-label="Ref"><button class="dispatch-do-link" data-action="toggle-incomplete" data-key="${esc(key)}" type="button">${esc(lot.delivery_order_id || lot.load_id || 'IL')}</button></td><td data-label="SO / Items"><strong>${esc(lot.SO_No || '—')}</strong>${soItemsHTML(lot)}</td><td data-label="Customer / City"><strong>${esc(lot.sold_to_party_name || lot.customer || '—')}</strong>${cityHTML(lot.ship_to_party_city || lot.city)}</td><td data-label="Weight"><strong>${esc(tons(lot.total_weight))}</strong></td><td data-label="Bins"><strong>${esc((lot.source_bins || []).join(', ') || '—')}</strong></td><td data-label="Reason"><span class="dispatch-chip is-partial">${esc(lot.exception_reason || 'Planning exception')}</span></td><td data-label="Details"><button class="dispatch-btn dispatch-btn-secondary" data-action="toggle-incomplete" data-key="${esc(key)}" type="button">${open ? 'Hide' : 'Details'}</button></td></tr>${open ? `<tr class="dispatch-detail-row"><td colspan="7">${detailHTML(lot)}</td></tr>` : ''}`;
  }
  function renderIncomplete() {
    const q = String(els.dispatchSearch?.value || '').trim().toLowerCase();
    const list = (state.payload?.incomplete || []).filter(lot => !q || searchText(lot).includes(q));
    els.dispatchIncompleteCount.textContent = String(list.length);
    if (els.dispatchIncompleteSection) els.dispatchIncompleteSection.hidden = !list.length;
    els.dispatchIncompleteBody.innerHTML = list.length ? list.map(incompleteRow).join('') : '';
    bindActionButtons(els.dispatchIncompleteBody);
  }

  function whatsappHTML(rec) {
    const s = String(rec?.whatsapp_status || 'NOT_SENT').toUpperCase();
    const cls = s === 'SENT' ? 'is-sent' : s === 'FAILED' ? 'is-failed' : 'is-pending';
    const label = s === 'SENT' ? 'Sent' : s === 'FAILED' ? 'Failed' : 'Pending';
    return `<span class="dispatch-whatsapp-status ${cls}">${label}</span>${rec?.whatsapp_last_error ? `<small>${esc(rec.whatsapp_last_error)}</small>` : ''}${rec?.attachment_url ? `<small><a href="${esc(rec.attachment_url)}" target="_blank" rel="noopener">DO PDF</a></small>` : ''}`;
  }
  function createdEntries() {
    const q = String(els.dispatchSearch?.value || '').trim().toLowerCase();
    return Object.entries(state.payload?.created || {})
      .map(([key, rec]) => ({ key, rec: rec || {}, lot: rec?.lot || {} }))
      .filter(entry => !q || searchText(entry.lot, entry.rec.vehicle_number || '').includes(q))
      .sort((a,b) => String(b.rec.created_at || '').localeCompare(String(a.rec.created_at || '')));
  }
  function createdRow(entry) {
    const { key, rec, lot } = entry; const open = state.createdExpanded.has(key); const failed = String(rec.whatsapp_status || '').toUpperCase() === 'FAILED';
    return `<tr class="dispatch-do-row"><td data-label="DO / Created"><button class="dispatch-do-link" data-action="toggle-created" data-key="${esc(key)}" type="button">${esc(lot.delivery_order_id || rec.display_do_id || 'DO')}</button><small>${esc(fmtDateTime(rec.created_at))}</small></td><td data-label="Vehicle Number"><strong>${esc(rec.vehicle_number || lot.vehicle_number || 'Unavailable')}</strong></td><td data-label="SO / Items"><strong>${esc(lot.SO_No || lot.so_no || '—')}</strong>${soItemsHTML(lot)}</td><td data-label="Customer / City"><strong>${esc(lot.sold_to_party_name || lot.customer || '—')}</strong>${cityHTML(lot.ship_to_party_city || lot.city)}</td><td data-label="Load / Loading"><strong>${esc(tons(lot.total_weight))}</strong><small>${esc(lot.target_bin || '—')} → ${esc(lot.suggested_loading_point || '—')}</small></td><td data-label="WhatsApp">${whatsappHTML(rec)}</td><td data-label="Action"><div class="dispatch-action-stack"><button class="dispatch-btn dispatch-btn-secondary" data-action="toggle-created" data-key="${esc(key)}" type="button">${open ? 'Hide' : 'Details'}</button>${failed ? `<button class="dispatch-btn dispatch-btn-warning" data-action="retry-created" data-key="${esc(key)}" type="button">Retry WhatsApp</button>` : ''}${rec.attachment_url ? `<button class="dispatch-btn dispatch-btn-secondary" data-action="print-created" data-key="${esc(key)}" type="button">Print PDF</button>` : ''}<button class="dispatch-btn dispatch-btn-secondary" data-action="restore" data-key="${esc(key)}" type="button">Restore</button></div></td></tr>${open ? `<tr class="dispatch-detail-row"><td colspan="7">${detailHTML(lot)}</td></tr>` : ''}`;
  }
  function renderCreated() {
    const list = createdEntries(); els.dispatchCreatedCount.textContent = String(list.length);
    els.dispatchCreatedBody.innerHTML = list.length ? list.map(createdRow).join('') : '<tr><td colspan="7"><div class="dispatch-empty">No Delivery Order has been marked Created for this plan yet.</div></td></tr>';
    bindActionButtons(els.dispatchCreatedBody);
  }

  function renderLegacy() {
    const entries = Object.entries(state.payload?.legacy_created || {}).map(([key, rec]) => ({ key, rec: rec || {}, lot: rec?.lot || {} }));
    els.dispatchLegacyCount.textContent = String(entries.length);
    els.dispatchLegacySection.hidden = !entries.length;
    els.dispatchLegacyBody.innerHTML = entries.length ? entries.map(({rec, lot}) => `<tr>
      <td data-label="DO / Created"><strong>${esc(lot.delivery_order_id || rec.display_do_id || 'Legacy DO')}</strong><small>${esc(fmtDateTime(rec.created_at))}</small></td>
      <td data-label="Vehicle Number"><strong>${esc(rec.vehicle_number || lot.vehicle_number || 'Vehicle Number unavailable')}</strong></td>
      <td data-label="SO / Items"><strong>${esc(lot.SO_No || lot.so_no || '—')}</strong>${soItemsHTML(lot)}</td>
      <td data-label="Customer / City"><strong>${esc(lot.sold_to_party_name || lot.customer || '—')}</strong>${cityHTML(lot.ship_to_party_city || lot.city)}</td>
      <td data-label="Load / Loading"><strong>${esc(tons(lot.total_weight))}</strong><small>${esc(lot.target_bin || '—')} → ${esc(lot.suggested_loading_point || '—')}</small></td>
      <td data-label="WhatsApp">${whatsappHTML(rec)}</td>
      <td data-label="Plan"><span class="dispatch-chip is-partial">Legacy / Date unavailable</span></td>
    </tr>`).join('') : '';
  }

  function renderReconciliation() {
    const rows = state.payload?.reconciliation?.rows || [];
    const counts = state.payload?.summary?.status_counts || {};
    const chips = [
      ['MATCHED','Matched'],['NOT_FOUND','Not Found'],['COMMERCIAL_MISMATCH','Mismatch'],['NO_DISPATCHABLE_MATERIAL','No Physical Batch'],
    ];
    els.reconStatusChips.innerHTML = chips.map(([key,label]) => `<span class="dispatch-chip ${statusClass(key)}">${esc(label)} ${intText(counts[key] || 0)}</span>`).join('');
    els.reconBody.innerHTML = rows.length ? rows.map(row => `<tr>
      <td data-label="Plan Row / SO Item"><strong>Row ${esc(row.source_row || '—')}</strong><small>SO ${esc(row.so_no || '—')} • Item ${esc(row.so_item || '—')}</small></td>
      <td data-label="Party / Destination"><strong>${esc(row.sold_to_name || row.sold_to_code || '—')}</strong><small>${esc(row.ship_to_name || row.ship_to_code || '—')} • ${esc(row.city || '—')}</small></td>
      <td data-label="Plan FG"><strong>${esc(tons(row.planned_weight))}</strong></td>
      <td data-label="Suggested DO"><strong>${esc(tons(row.suggested_allocated_weight))}</strong><small>${esc(intText(row.selected_batch_count))} batch${num(row.selected_batch_count) === 1 ? '' : 'es'}</small></td>
      <td data-label="Result"><span class="dispatch-chip ${statusClass(row.allocation_status || row.match_status)}">${esc(row.fallback_used ? 'Alternate SO / Item Used' : statusLabel(row.allocation_status || row.match_status))}</span>${row.fallback_note ? `<small><b>Original SO / Item not found.</b> ${esc(row.fallback_note)}</small>` : ''}${(row.warnings || []).filter(x => !row.fallback_note || x !== row.fallback_note).map(x => `<small>${esc(x)}</small>`).join('')}</td>
    </tr>`).join('') : '<tr><td colspan="5"><div class="dispatch-empty">No reconciliation rows are available.</div></td></tr>';
  }

  function renderComparison() {
    const c = state.payload?.comparison || {};
    const sets = [
      ['Added', c.added || [], x => `SO ${x.so_no || '—'} / ${x.so_item || '—'} • ${tons(x.planned_weight)}`],
      ['Removed', c.removed || [], x => `SO ${x.so_no || '—'} / ${x.so_item || '—'} • ${tons(x.planned_weight)}`],
      ['Quantity Changed', c.quantity_changed || [], x => `SO ${x.so_no || '—'} / ${x.so_item || '—'} • ${tons(x.old_weight)} → ${tons(x.new_weight)}`],
      ['Commercial Detail Changed', c.commercial_changed || [], x => `SO ${x.so_no || x.new?.so_no || '—'} / ${x.so_item || x.new?.so_item || '—'}`],
    ];
    const any = sets.some(([,rows]) => rows.length);
    els.planComparisonCard.hidden = !any;
    if (!any) { els.planComparisonBody.innerHTML = ''; return; }
    els.planComparisonBody.innerHTML = sets.map(([title,rows,fmt]) => `<div class="dispatch-comparison-box"><strong>${esc(title)} (${rows.length})</strong>${rows.length ? `<ul>${rows.slice(0,20).map(x => `<li>${esc(fmt(x))}</li>`).join('')}</ul>` : '<small>No change</small>'}</div>`).join('');
  }

  function renderSummary() {
    const s = state.payload?.summary || {};
    const fs = state.payload?.plan?.file_stats || {};
    els.statRowsRead.textContent = intText(fs.rows_read);
    els.statMaterialAccepted.textContent = intText(fs.material_rows_accepted ?? fs.plate_rows_accepted);
    els.statZeroPlanIgnored.textContent = intText(fs.zero_plan_rows_ignored);
    els.statInvalidRows.textContent = intText(fs.invalid_rows);
    els.statPlanWeight.textContent = tons(s.plan_weight);
    els.statSuggestedWeight.textContent = tons(s.suggested_do_weight);
    els.statSuggestedDos.textContent = intText(s.suggested_do_count);
    els.statCreatedDos.textContent = intText(s.created_do_count);
    els.statPendingDos.textContent = intText(s.pending_do_count);
  }

  function renderPlanHeader() {
    const plan = state.payload?.plan || {}; const note = state.payload?.notification || {};
    els.planDateLabel.textContent = plan.loading_date ? `Loading Date • ${fmtDate(plan.loading_date)}` : 'Loading Date';
    els.planNameLabel.textContent = plan.original_filename || 'Daily Dispatch Plan';
    els.planVersionLabel.textContent = `Version ${plan.version || '—'}`;
    const base = String(plan.status || 'DRAFT').toUpperCase();
    let display = base;
    if (base === 'FROZEN' && String(note.status || '').toUpperCase() === 'SENT') display = 'FROZEN • SENT';
    else if (base === 'FROZEN' && String(note.status || '').toUpperCase() === 'FAILED') display = 'FROZEN • WHATSAPP FAILED';
    els.planStatusBadge.textContent = display;
    els.planStatusBadge.className = `dispatch-status ${planStatusClass(plan.status)}`;
    els.planUploadedLabel.textContent = `Uploaded ${fmtDateTime(plan.uploaded_at)}`;

    const draft = base === 'DRAFT'; const frozen = base === 'FROZEN'; const sent = String(note.status || '').toUpperCase() === 'SENT'; const failed = String(note.status || '').toUpperCase() === 'FAILED';

    // Recheck stays available after the plan is frozen/sent. The server preserves the
    // frozen Suggested DO batch selection and only performs a fresh live-yard warning check.
    els.planReconcileBtn.disabled = !(draft || frozen);

    // The same green action becomes a deliberate resend after the first successful send.
    // This lets the user send the preparation PDF + Excel as many times as required.
    els.planConfirmBtn.hidden = !(draft || frozen);
    els.planConfirmBtnBottom.hidden = !draft;
    els.planRetryBtn.hidden = !(frozen && failed);

    if (draft) {
      els.planConfirmBtn.disabled = false;
      els.planConfirmBtn.innerHTML = '<i data-lucide="send"></i><span>Confirm & Send to Finishing</span>';
    } else if (frozen && sent) {
      els.planConfirmBtn.disabled = false;
      els.planConfirmBtn.innerHTML = '<i data-lucide="send"></i><span>Send Again to Finishing</span>';
    } else if (frozen && failed) {
      // Keep the dedicated retry action for a failed send. Avoid two competing send buttons.
      els.planConfirmBtn.hidden = true;
      els.planConfirmBtn.disabled = false;
      els.planConfirmBtn.innerHTML = '<i data-lucide="send"></i><span>Send Again to Finishing</span>';
    } else if (frozen) {
      els.planConfirmBtn.disabled = false;
      els.planConfirmBtn.innerHTML = '<i data-lucide="send"></i><span>Send to Finishing</span>';
    }
    els.dispatchConfirmStrip.hidden = !draft;
    if (els.planUploadBtn && plan.loading_date && els.planLoadingDate.value === plan.loading_date) {
      els.planUploadBtn.innerHTML = `<i data-lucide="upload"></i><span>Upload Revised Plan</span>`;
    }
    if (window.lucide) window.lucide.createIcons();
  }

  function preparationFailureMessage(fallback) {
    const raw = String(state.payload?.notification?.last_error || '').trim();
    if (!raw) return fallback;
    // The server error contains no password or Authorization value. Keep the useful
    // attachment/HTTP diagnosis visible so plant IT can distinguish configuration,
    // authentication and attachment-fetch failures without opening the server DB.
    const detail = raw.replace(/\s+/g, ' ').slice(0, 700);
    return `${fallback} Details: ${detail}`;
  }

  function renderFilters() {
    const list = state.payload?.suggestions || [];
    const fill = (select, values, label) => {
      const current = select.value || 'ALL';
      select.innerHTML = `<option value="ALL">${esc(label)}</option>${values.map(x => `<option value="${esc(x)}">${esc(x)}</option>`).join('')}`;
      if ([...select.options].some(o => o.value === current)) select.value = current;
    };
    fill(els.dispatchBayFilter, [...new Set(list.map(x => String(x.bay || '')).filter(Boolean))].sort(), 'All bays');
    fill(els.dispatchLpFilter, [...new Set(list.map(x => String(x.suggested_loading_point || '')).filter(Boolean))].sort((a,b) => a.localeCompare(b, undefined, {numeric:true})), 'All loading points');
  }

  function renderHistory() {
    const plans = state.payload?.history || [];
    if (!plans.length) { els.dispatchHistory.innerHTML = '<div class="dispatch-empty">No plan history yet.</div>'; return; }
    const byDate = new Map(); plans.forEach(p => { const d = p.loading_date || 'Date unavailable'; if (!byDate.has(d)) byDate.set(d, []); byDate.get(d).push(p); });
    els.dispatchHistory.innerHTML = [...byDate.entries()].map(([date, versions]) => {
      const open = versions.some(p => Number(p.id) === Number(state.payload?.plan?.id));
      return `<details class="dispatch-history-date" ${open ? 'open' : ''}><summary><div><strong>${esc(fmtDate(date))}</strong><small>${versions.length} version${versions.length === 1 ? '' : 's'}</small></div><span class="dispatch-count">${versions.length}</span></summary><div class="dispatch-history-versions">${versions.map(p => `<div class="dispatch-history-version ${Number(p.id) === Number(state.payload?.plan?.id) ? 'is-selected' : ''}"><strong>Version ${esc(p.version)}</strong><span class="dispatch-status ${planStatusClass(p.status)}">${esc(p.status)}</span><span>${esc(p.original_filename || 'Plan')} • ${esc(tons(p.plan_weight))}</span><button class="dispatch-btn dispatch-btn-secondary" data-history-plan="${esc(p.id)}" type="button">Open</button></div>`).join('')}</div></details>`;
    }).join('');
    els.dispatchHistory.querySelectorAll('[data-history-plan]').forEach(btn => btn.addEventListener('click', () => loadPlanById(btn.dataset.historyPlan)));
  }

  function renderAll() {
    const hasPlan = !!state.payload?.plan;
    els.dispatchNoPlan.hidden = hasPlan; els.dispatchPlanWorkspace.hidden = !hasPlan;
    if (!hasPlan) { renderLegacy(); renderHistory(); return; }
    if (state.payload.plan.loading_date) els.planLoadingDate.value = state.payload.plan.loading_date;
    renderPlanHeader(); renderSummary(); renderReconciliation(); renderComparison(); renderFilters(); renderSuggestions(); renderNtlSuggestions(); renderIncomplete(); renderCreated(); renderLegacy(); renderHistory();
    els.dispatchUpdated.textContent = `Checked ${new Date().toLocaleTimeString([], {hour:'2-digit', minute:'2-digit'})}`;
    if (window.lucide) window.lucide.createIcons();
  }

  async function loadData({ initial = false, byDate = false, refresh = true } = {}) {
    if (state.loading) return;
    state.loading = true; clearMessages(); setButtonLoading(els.dispatchRefresh, true, 'Refreshing…');
    try {
      const params = new URLSearchParams();
      if (state.selectedPlanId) params.set('plan_id', state.selectedPlanId);
      else if (!initial && byDate && els.planLoadingDate.value) params.set('date', els.planLoadingDate.value);
      params.set('refresh', refresh ? '1' : '0');
      const payload = await apiJSON(`/api/dispatch?${params.toString()}`);
      const previousPlanId = Number(state.planTruckPlanId || 0);
      state.payload = payload; state.selectedPlanId = payload.plan?.id || null; state.expanded.clear(); state.incompleteExpanded.clear(); state.createdExpanded.clear();
      renderAll();
      const currentPlanId = Number(payload.plan?.id || 0);
      if (currentPlanId !== previousPlanId) await loadPlanTruckOptions({refresh:false,force:true});
      else if (!currentPlanId) await loadPlanTruckOptions({refresh:false,force:true});
    } catch (err) {
      showMessage(err.message || 'Unable to load Dispatch plan.');
    } finally { state.loading = false; setButtonLoading(els.dispatchRefresh, false); }
  }

  async function loadPlanById(id) { state.selectedPlanId = Number(id) || null; await loadData({refresh:false}); }

  function updateFileInfo(file) {
    state.selectedFile = file || null;
    if (!file) { els.planFileInfo.innerHTML = '<strong>No file selected</strong><small>Select a plan, then press Upload & Analyse.</small>'; return; }
    els.planFileInfo.innerHTML = `<strong>${esc(file.name)}</strong><small>${(file.size/1024).toFixed(1)} KB • Loading Date ${esc(els.planLoadingDate.value || 'not selected')}</small>`;
  }

  async function uploadPlan(event) {
    event.preventDefault(); clearMessages();
    const file = state.selectedFile || els.planFile.files?.[0];
    if (!els.planLoadingDate.value) { showMessage('Choose the Loading / Dispatch Date.'); els.planLoadingDate.focus(); return; }
    if (!file) { showMessage('Choose an Excel or CSV Finishing plan before uploading.'); return; }
    const form = new FormData(); form.append('loading_date', els.planLoadingDate.value); form.append('file', file, file.name);
    setButtonLoading(els.planUploadBtn, true, 'Uploading & Analysing…');
    try {
      const payload = await apiJSON('/api/dispatch/plans', { method:'POST', body:form });
      state.payload = payload; state.selectedPlanId = payload.plan?.id || payload.plan_id || null;
      updateFileInfo(null); els.planFile.value = '';
      renderAll(); await loadPlanTruckOptions({refresh:false,force:true}); showMessage('Plan uploaded and checked against the live yard data.', 'success');
    } catch (err) {
      if (err.payload?.plan_id) state.selectedPlanId = err.payload.plan_id;
      showMessage(err.message || 'Unable to upload the plan.');
    } finally { setButtonLoading(els.planUploadBtn, false); }
  }

  async function reconcilePlan() {
    const id = state.payload?.plan?.id; if (!id) return;
    const wasFrozen = String(state.payload?.plan?.status || '').toUpperCase() === 'FROZEN';
    clearMessages(); setButtonLoading(els.planReconcileBtn, true, 'Checking Live Yard…');
    try {
      state.payload = await apiJSON(`/api/dispatch/plans/${id}/reconcile`, {method:'POST'});
      renderAll(); await loadPlanTruckOptions({refresh:false,force:true});
      const warningCount = intText(state.payload?.live_warning_count || 0);
      showMessage(
        wasFrozen
          ? `Live yard recheck completed. Frozen Suggested DOs were kept unchanged. Live-change warnings: ${warningCount}.`
          : 'Live yard check completed. Draft suggestions were updated.',
        'success'
      );
    }
    catch (err) { showMessage(err.message || 'Unable to reconcile the plan.'); }
    finally { setButtonLoading(els.planReconcileBtn, false); }
  }

  function openModal(modal, focusEl) {
    modal.hidden = false; modal.setAttribute('aria-hidden','false'); document.body.classList.add('dispatch-modal-open');
    setTimeout(() => focusEl?.focus(), 40);
  }
  function closeModal(modal, returnFocus) {
    modal.hidden = true; modal.setAttribute('aria-hidden','true');
    if (![els.vehicleModal, els.confirmPlanModal, els.restoreModal, els.releaseReservedModal].some(x => x && !x.hidden)) document.body.classList.remove('dispatch-modal-open');
    if (returnFocus) setTimeout(() => returnFocus.focus(), 20);
  }

  function showConfirmPlanModal(trigger) {
    const p = state.payload?.plan || {}; const s = state.payload?.summary || {};
    const frozen = String(p.status || '').toUpperCase() === 'FROZEN';
    els.confirmPlanContext.innerHTML = `<div><span>Loading Date</span><strong>${esc(fmtDate(p.loading_date))}</strong></div><div><span>Plan Version</span><strong>Version ${esc(p.version || '—')}</strong></div><div><span>Suggested DOs</span><strong>${esc(intText(s.suggested_do_count))}</strong></div><div><span>Suggested Weight</span><strong>${esc(tons(s.suggested_do_weight))}</strong></div>`;

    const title = document.getElementById('confirmPlanTitle');
    const note = els.confirmPlanModal?.querySelector('.dispatch-modal-note');
    if (title) title.textContent = frozen ? 'Send Preparation Plan Again' : 'Confirm Dispatch Preparation Plan';
    if (note) note.textContent = frozen
      ? 'The frozen Suggested DO batch selection will stay unchanged. This sends a fresh copy of the preparation WhatsApp, PDF and Excel to Finishing again.'
      : 'After confirmation, the selected batch combinations will be frozen. A normal refresh will not replace those batches. One consolidated PDF and Excel working sheet will be sent to Finishing.';
    els.confirmPlanSendBtn.textContent = frozen ? 'Send Again' : 'Confirm & Send';

    els.confirmPlanModal.dataset.returnId = trigger?.id || ''; openModal(els.confirmPlanModal, els.confirmPlanSendBtn);
  }
  async function confirmPlan() {
    const id = state.payload?.plan?.id; if (!id) return;
    const wasFrozen = String(state.payload?.plan?.status || '').toUpperCase() === 'FROZEN';
    setButtonLoading(els.confirmPlanSendBtn, true, wasFrozen ? 'Sending Again…' : 'Freezing & Sending…');
    try {
      state.payload = await apiJSON(`/api/dispatch/plans/${id}/confirm`, {method:'POST'}); closeModal(els.confirmPlanModal, $(els.confirmPlanModal.dataset.returnId)); renderAll();
      const status = String(state.payload?.notification?.status || '').toUpperCase();
      const okText = wasFrozen ? 'Preparation WhatsApp, PDF and Excel sent again to Finishing.' : 'Preparation plan frozen and sent to Finishing.';
      showMessage(status === 'SENT' ? okText : preparationFailureMessage('Preparation plan remains frozen. WhatsApp failed; use Retry Preparation WhatsApp.'), status === 'SENT' ? 'success' : 'error');
    } catch (err) { showMessage(err.message || (wasFrozen ? 'Unable to send the preparation plan again.' : 'Unable to confirm the preparation plan.')); }
    finally { setButtonLoading(els.confirmPlanSendBtn, false); }
  }
  async function retryPreparation() {
    const id=state.payload?.plan?.id; if(!id)return; setButtonLoading(els.planRetryBtn,true,'Retrying…'); clearMessages();
    try { state.payload=await apiJSON(`/api/dispatch/plans/${id}/whatsapp-retry`,{method:'POST'}); renderAll(); const sent=String(state.payload?.notification?.status||'').toUpperCase()==='SENT'; showMessage(sent?'Preparation WhatsApp, PDF and Excel sent to Finishing. You can send it again whenever required.':preparationFailureMessage('WhatsApp is still failing. The frozen plan remains saved.'),sent?'success':'error'); }
    catch(err){showMessage(err.message||'Unable to retry preparation WhatsApp.');} finally{setButtonLoading(els.planRetryBtn,false);}
  }

  function openVehicleModal(key, trigger, mode = 'plan') {
    const quick = mode === 'quick'; const planManual = mode === 'planManual';
    const source = quick ? (state.quickPayload?.suggestions || []) : planManual ? (state.planTruckPayload?.suggestions || []) : (state.payload?.suggestions || []);
    const lot = source.find(x => doKey(x) === key); if(!lot)return;
    state.vehicleMode = quick ? 'quick' : planManual ? 'planManual' : 'plan';
    state.vehicleDoKey=key; state.vehicleTrigger=trigger||null; els.vehicleNumberInput.value=''; els.vehicleNumberError.hidden=true; els.vehicleNumberError.textContent='';
    const loadingDate = quick ? (lot.loading_date || new Date().toISOString().slice(0,10)) : state.payload?.plan?.loading_date;
    const label = quick ? 'Quick SO DO' : planManual ? 'Plan Truck DO' : 'Suggested DO';
    els.vehicleModalContext.innerHTML=`<div><span>${label}</span><strong>${esc(lot.delivery_order_id||'—')}</strong></div><div><span>Loading Date</span><strong>${esc(fmtDate(loadingDate))}</strong></div><div><span>Customer</span><strong>${esc(lot.sold_to_party_name||lot.customer||'—')}</strong></div><div><span>SO</span><strong>${esc(lot.SO_No||lot.so_no||'—')}</strong></div><div><span>Load</span><strong>${esc(tons(lot.total_weight))} • ${esc(truckClass(lot))}</strong></div><div><span>Loading</span><strong>${esc(lot.target_bin||'—')} → ${esc(lot.suggested_loading_point||'—')}</strong></div>`;
    openModal(els.vehicleModal, els.vehicleNumberInput);
  }
  function normaliseVehicleClient(value) { return String(value||'').trim().toUpperCase().replace(/[^A-Z0-9]+/g,''); }
  function validateVehicleClient(value) { const v=normaliseVehicleClient(value); return v.length>=6&&v.length<=20&&/[A-Z]/.test(v)&&/\d/.test(v) ? v : ''; }
  // ---- Created-DO printing --------------------------------------------------------------------
  // Browsers only allow a new window when it is opened straight from a user action, so the print
  // window is opened BEFORE the async request and pointed at the canonical Created-DO PDF
  // (attachment_url) once the server returns.  Printing is read-only: it never calls
  // POST /api/dispatch/created or the WhatsApp retry again.
  function openPrintWindow(message) {
    let win = null;
    try { win = window.open('', '_blank'); } catch (_) { win = null; }
    if (!win || win.closed) return null;
    try {
      const d = win.document;
      d.title = 'Delivery Order';
      d.body.innerHTML = '';
      Object.assign(d.body.style, { margin: '0', padding: '32px', fontFamily: 'Arial, Helvetica, sans-serif', fontSize: '16px', color: '#17365D', background: '#f3f4f6' });
      d.body.textContent = message || 'Preparing Delivery Order…';
    } catch (_) { /* the window itself is still usable */ }
    return win;
  }
  function closePrintWindow(win) { try { if (win && !win.closed) win.close(); } catch (_) { /* nothing to close */ } }
  function loadPdfIntoPrintWindow(win, url, label) {
    if (!win || win.closed || !url) return false;
    try {
      const d = win.document;
      d.title = label;
      d.body.innerHTML = '';
      d.documentElement.style.height = '100%';
      Object.assign(d.body.style, { margin: '0', padding: '0', height: '100%', display: 'flex', flexDirection: 'column', background: '#525659', color: '#ffffff', fontFamily: 'Arial, Helvetica, sans-serif', fontSize: '14px' });
      const bar = d.createElement('div');
      Object.assign(bar.style, { display: 'flex', alignItems: 'center', gap: '12px', padding: '8px 12px', background: '#17365D', flex: '0 0 auto' });
      const msg = d.createElement('span'); msg.style.flex = '1'; msg.textContent = `${label} - opening the print dialog…`;
      const btn = d.createElement('button'); btn.type = 'button'; btn.textContent = 'Print DO PDF';
      Object.assign(btn.style, { padding: '6px 14px', fontWeight: 'bold', cursor: 'pointer' });
      const link = d.createElement('a'); link.href = url; link.target = '_blank'; link.rel = 'noopener'; link.textContent = 'Open PDF'; link.style.color = '#ffffff';
      bar.append(msg, btn, link);
      const frame = d.createElement('iframe'); frame.title = label;
      Object.assign(frame.style, { border: '0', width: '100%', flex: '1 1 auto', background: '#ffffff' });
      const frameReachable = () => { try { return !!frame.contentWindow && !!frame.contentWindow.document; } catch (_) { return false; } };
      const printNow = () => {
        try {
          if (!frameReachable()) throw new Error('frame unavailable');
          frame.contentWindow.focus(); frame.contentWindow.print();
          msg.textContent = `${label} - print dialog requested. Click "Print DO PDF" to print again.`;
          return true;
        } catch (_) {
          msg.textContent = 'Automatic printing was blocked by the browser. Click "Print DO PDF", or open the PDF and press Ctrl+P.';
          return false;
        }
      };
      btn.addEventListener('click', printNow);
      let autoPrinted = false;
      frame.addEventListener('load', () => {
        if (autoPrinted) return; autoPrinted = true;
        // Framing not permitted for this PDF: show the same PDF directly in this window instead.
        if (!frameReachable()) { try { win.location.replace(url); } catch (_) { /* Open PDF link remains */ } return; }
        win.setTimeout(printNow, 500);
      });
      d.body.append(bar, frame);
      frame.src = url;
      return true;
    } catch (_) { return false; }
  }
  function reprintCreated(key) {
    const rec = state.payload?.created?.[key] || {}; const url = String(rec.attachment_url || '');
    if (!url) { showMessage('The Delivery Order PDF is not available yet. Use Retry WhatsApp to regenerate it.'); return; }
    const label = [rec.lot?.delivery_order_id || rec.display_do_id || 'Delivery Order', rec.vehicle_number].filter(Boolean).join(' - ');
    const win = openPrintWindow('Preparing the Delivery Order PDF…');
    if (!win) { showMessage('The print window was blocked by the browser. Click "DO PDF" to open the Delivery Order and print it.'); return; }
    if (!loadPdfIntoPrintWindow(win, url, label)) closePrintWindow(win);
  }

  let createDoBusy = false;
  async function createDo() {
    if (createDoBusy) return;
    const vehicle=validateVehicleClient(els.vehicleNumberInput.value);
    if(!vehicle){els.vehicleNumberError.textContent='Enter a valid Vehicle Number, for example CG13AB1234.';els.vehicleNumberError.hidden=false;els.vehicleNumberInput.focus();return;}
    createDoBusy=true;
    els.vehicleNumberError.hidden=true; setButtonLoading(els.vehicleConfirmBtn,true,'Creating…'); clearMessages(); if (state.vehicleMode === 'quick') showQuickMessage('');
    // Opened synchronously inside the click / Enter handler so the browser treats it as user-initiated.
    const printWin=openPrintWindow(`Creating the Delivery Order for ${vehicle} and preparing the PDF for printing…`);
    try {
      let rec;
      const quickMode = state.vehicleMode === 'quick';
      try {
        const planManualMode = state.vehicleMode === 'planManual';
        if (quickMode) rec=await apiJSON('/api/dispatch/quick-so/created',{method:'POST',body:{do_key:state.vehicleDoKey,vehicle_number:vehicle,so_numbers:quickSelectedArray(),truck_capacity:state.quickTruckCapacity}});
        else if (planManualMode) rec=await apiJSON(`/api/dispatch/plans/${state.payload?.plan?.id}/truck-created`,{method:'POST',body:{do_key:state.vehicleDoKey,vehicle_number:vehicle,so_numbers:planTruckSelectedArray(),truck_capacity:state.planTruckCapacity}});
        else rec=await apiJSON('/api/dispatch/created',{method:'POST',body:{do_key:state.vehicleDoKey,vehicle_number:vehicle}});
      } catch(err){
        closePrintWindow(printWin);
        els.vehicleNumberError.textContent=err.message||'Unable to create this DO.';els.vehicleNumberError.hidden=false;
        return;
      }
      // The DO now exists.  Nothing below may report the creation as failed or undo it.
      const pdfUrl=String(rec.attachment_url||'');
      const doLabel=[rec.lot?.delivery_order_id||rec.display_do_id||'Delivery Order',vehicle].join(' - ');
      const printStarted=loadPdfIntoPrintWindow(printWin,pdfUrl,doLabel);
      if(!printStarted) closePrintWindow(printWin);
      try {
        closeModal(els.vehicleModal,state.vehicleTrigger);
        if (quickMode) await loadQuickSoOptions({refresh:false});
        else if (state.vehicleMode === 'planManual') { await loadData({refresh:false}); await loadPlanTruckOptions({refresh:false,force:true}); }
        else await loadData({refresh:false});
      } catch(_) { /* the DO stays created */ }
      const failed=String(rec.whatsapp_status||'').toUpperCase()==='FAILED';
      const manualPlanMode = state.vehicleMode === 'planManual';
      let text=`${quickMode ? 'Quick SO ' : manualPlanMode ? 'Plan Truck ' : ''}DO Created successfully for ${vehicle}.`;
      if(failed) text+=' WhatsApp delivery failed. Use Retry WhatsApp in Created DOs.';
      if(!pdfUrl) text+=' The DO PDF is not available yet. Use Retry WhatsApp in Created DOs to regenerate it.';
      else if(!printStarted) text+=' The print window was blocked. Click "Print PDF" or "DO PDF" in Created Delivery Orders to print it.';
      if (quickMode) showQuickMessage(text,(failed||!printStarted)?'error':'success');
      else if (manualPlanMode) showPlanTruckMessage(text,(failed||!printStarted)?'error':'success');
      else showMessage(text,(failed||!printStarted)?'error':'success');
    } finally { createDoBusy=false; setButtonLoading(els.vehicleConfirmBtn,false); }
  }

  async function createUserSelectedDo(key, trigger, mode) {
    const quickMode = mode === 'quick';
    const planManualMode = mode === 'planManual';
    const vehicle = quickMode ? quickVehicle() : planManualMode ? planTruckVehicle() : '';
    const target = quickMode ? state.quickTruckCapacity : state.planTruckCapacity;
    const customerKeys = quickMode ? quickCustomerKeysArray() : planTruckCustomerKeysArray();
    const selected = quickMode ? quickSelectedArray() : planTruckSelectedArray();
    const source = quickMode ? (state.quickPayload?.suggestions || []) : (state.planTruckPayload?.suggestions || []);
    const lot = source.find(x => doKey(x) === key);
    const show = quickMode ? showQuickMessage : showPlanTruckMessage;
    if (!lot) { show('The optimized load is no longer available. Re-run the optimizer.', 'error'); return; }
    const lotTarget = num(lot.requested_truck_capacity_t || lot.target_tons || lot.truck_class_tons);
    if (target && lotTarget && Math.abs(lotTarget - target) > 0.0005) {
      show(`Truck Weight changed to ${target.toFixed(2)} T. The old ${lotTarget.toFixed(2)} T optimizer result was discarded; wait for the refreshed load before creating the DO.`, 'error');
      if (quickMode) scheduleQuickOptimize(); else schedulePlanTruckOptimize();
      return;
    }
    const [targetLow,targetHigh] = targetBand(target);
    if (target && (num(lot.total_weight) < targetLow - 1e-9 || num(lot.total_weight) > targetHigh + 1e-9)) {
      show(`The displayed load ${tons(lot.total_weight)} does not belong to the current ${target.toFixed(2)} T truck window. Re-run the optimizer.`, 'error');
      if (quickMode) scheduleQuickOptimize(); else schedulePlanTruckOptimize();
      return;
    }
    if (!customerKeys.length) { show('Select at least one customer first.', 'error'); return; }
    if (!vehicle) { show('Enter a valid Vehicle Number, for example CG13AB1234.', 'error'); (quickMode ? els.quickVehicleNumber : els.planTruckVehicleNumber)?.focus(); return; }
    if (!target) { show('Enter the required Truck Weight before creating the DO.', 'error'); (quickMode ? els.quickTargetWeight : els.planTruckTargetWeight)?.focus(); return; }
    if (createDoBusy) return;
    createDoBusy = true; setButtonLoading(trigger, true, 'Creating…'); show('');
    const printWin = openPrintWindow(`Creating the Delivery Order for ${vehicle} and preparing the PDF for printing…`);
    try {
      let rec;
      try {
        const allowShortWithOdc = quickMode ? quickAllowShortWithOdc() : planTruckAllowShortWithOdc();
        if (quickMode) rec = await apiJSON('/api/dispatch/quick-so/created', {method:'POST', body:{do_key:key, vehicle_number:vehicle, so_numbers:selected, target_weight:target, truck_capacity:target, customer_keys:customerKeys, allow_short_with_odc:allowShortWithOdc}});
        else rec = await apiJSON(`/api/dispatch/plans/${state.payload?.plan?.id}/truck-created`, {method:'POST', body:{do_key:key, vehicle_number:vehicle, so_numbers:selected, target_weight:target, truck_capacity:target, customer_keys:customerKeys, allow_short_with_odc:allowShortWithOdc}});
      } catch (err) {
        closePrintWindow(printWin); show(err.message || 'Unable to create this DO.', 'error'); return;
      }
      const pdfUrl = String(rec.attachment_url || '');
      const doLabel = [rec.lot?.delivery_order_id || rec.display_do_id || 'Delivery Order', vehicle].join(' - ');
      const printStarted = loadPdfIntoPrintWindow(printWin, pdfUrl, doLabel);
      if (!printStarted) closePrintWindow(printWin);
      try {
        if (quickMode) await loadQuickSoOptions({refresh:false});
        else { await loadData({refresh:false}); await loadPlanTruckOptions({refresh:false,force:true}); }
      } catch (_) { /* Created DO remains saved. */ }
      const failed = String(rec.whatsapp_status || '').toUpperCase() === 'FAILED';
      let text = `${quickMode ? 'Quick SO ' : 'Plan Truck '}DO Created successfully for ${vehicle}.`;
      if (failed) text += ' WhatsApp delivery failed. Use Retry WhatsApp in Created DOs.';
      if (!pdfUrl) text += ' The DO PDF is not available yet. Use Retry WhatsApp in Created DOs to regenerate it.';
      else if (!printStarted) text += ' The print window was blocked. Click Print PDF or DO PDF in Created Delivery Orders to print it.';
      show(text, (failed || !printStarted) ? 'error' : 'success');
    } finally {
      createDoBusy = false; setButtonLoading(trigger, false);
    }
  }

  function releaseReservationKey(row) { return `${String(row?.do_key || '')}\u001f${String(row?.material_identity || '')}`; }

  function showReleaseMessage(message, kind='error') {
    if (!els.releaseReservedMessage) return;
    els.releaseReservedMessage.textContent = message || '';
    els.releaseReservedMessage.className = `dispatch-message ${kind === 'success' ? 'is-success' : 'is-error'}`;
    els.releaseReservedMessage.hidden = !message;
  }

  function updateReleaseButtons() {
    const eligible = (state.releaseRows || []).filter(row => !!row.release_eligible);
    const selectedRows = eligible.filter(row => state.releaseSelected.has(releaseReservationKey(row)));
    const selectedWeight = selectedRows.reduce((sum,row) => sum + num(row.live_weight || row.original_weight), 0);
    if (els.releaseReservedConfirmBtn) {
      els.releaseReservedConfirmBtn.disabled = selectedRows.length === 0;
      els.releaseReservedConfirmBtn.textContent = selectedRows.length ? `Release Selected (${selectedRows.length} • ${tons(selectedWeight)})` : 'Release Selected';
    }
    if (els.releaseReservedAllBtn) {
      els.releaseReservedAllBtn.disabled = eligible.length === 0;
      const allWeight = eligible.reduce((sum,row) => sum + num(row.live_weight || row.original_weight), 0);
      els.releaseReservedAllBtn.textContent = eligible.length ? `Release All Available (${eligible.length} • ${tons(allWeight)})` : 'Release All Available';
    }
  }

  function renderReservedReleaseModal(payload={}) {
    state.releaseRows = (Array.isArray(payload.rows) ? payload.rows.slice() : []).sort((a,b) => {
      const eligibilityDiff = Number(!a?.release_eligible) - Number(!b?.release_eligible);
      if (eligibilityDiff !== 0) return eligibilityDiff;
      const itemDiff = String(a?.so_item || '').localeCompare(String(b?.so_item || ''), undefined, {numeric:true});
      if (itemDiff !== 0) return itemDiff;
      const binDiff = String(a?.live_bin || a?.original_bin || '').localeCompare(String(b?.live_bin || b?.original_bin || ''), undefined, {numeric:true});
      if (binDiff !== 0) return binDiff;
      return String(a?.batch_id || '').localeCompare(String(b?.batch_id || ''), undefined, {numeric:true});
    });
    const validKeys = new Set(state.releaseRows.filter(row => row.release_eligible).map(releaseReservationKey));
    [...state.releaseSelected].forEach(key => { if (!validKeys.has(key)) state.releaseSelected.delete(key); });
    const summary = payload.summary || {};
    if (els.releaseReservedContext) {
      els.releaseReservedContext.innerHTML = `
        <div><span>SO No</span><strong>${esc(payload.so_no || state.releaseSoNo || '—')}</strong></div>
        <div><span>Reserved</span><strong>${esc(intText(summary.reserved_batches))} batches • ${esc(tons(summary.reserved_weight_t))}</strong></div>
        <div><span>Can Release Now</span><strong>${esc(intText(summary.releasable_batches))} batches • ${esc(tons(summary.releasable_weight_t))}</strong></div>
        <div><span>Locked</span><strong>${esc(intText(summary.locked_batches))} batches</strong></div>`;
    }
    if (els.releaseReservedBody) {
      if (state.releaseRows.length) {
        const releasableCount = state.releaseRows.filter(row => !!row.release_eligible).length;
        const lockedCount = state.releaseRows.length - releasableCount;
        let lockedHeadingAdded = false;
        let html = releasableCount
          ? `<tr class="dispatch-release-group-row is-releasable"><td colspan="8">RELEASABLE FG • ${esc(intText(releasableCount))} batch${releasableCount===1?'':'es'} — select the batches you want to release</td></tr>`
          : '';
        state.releaseRows.forEach((row,index) => {
          const eligible = !!row.release_eligible;
          if (!eligible && !lockedHeadingAdded) {
            html += `<tr class="dispatch-release-group-row is-locked"><td colspan="8">LOCKED • ${esc(intText(lockedCount))} batch${lockedCount===1?'':'es'} — shown for reference only</td></tr>`;
            lockedHeadingAdded = true;
          }
          const key = releaseReservationKey(row);
          const checked = eligible && state.releaseSelected.has(key);
          const liveStatus = [row.live_status || '—', row.mvt ? `MVT ${row.mvt}` : ''].filter(Boolean).join(' • ');
          const reason = eligible ? 'Still live FG in yard • not dispatched' : (row.live_reason || 'Not releasable from current live data');
          html += `<tr>
            <td data-label="Batch"><strong>${esc(row.batch_id || '—')}</strong><small>${esc(row.original_bin || '—')} original</small></td>
            <td data-label="SO / Item"><strong>${esc(row.so_no || '—')}</strong><small>Item ${esc(row.so_item || '—')}</small></td>
            <td data-label="Weight"><strong>${esc(tons(row.live_weight || row.original_weight))}</strong></td>
            <td data-label="Live Bin"><strong>${esc(row.live_bin || '—')}</strong></td>
            <td data-label="Reserved By"><strong>${esc(row.display_do_id || 'Created DO')}</strong><small>${esc(fmtDateTime(row.created_at))}</small></td>
            <td data-label="Vehicle"><strong>${esc(row.vehicle_number || '—')}</strong></td>
            <td data-label="Live Check"><div class="dispatch-release-live ${eligible ? 'is-ok' : 'is-locked'}"><strong>${eligible ? 'RELEASABLE' : 'LOCKED'} • ${esc(liveStatus)}</strong><small>${esc(reason)}</small></div></td>
            <td data-label="Release"><label class="dispatch-release-check ${eligible ? '' : 'is-locked'}"><input type="checkbox" data-release-index="${index}" ${checked ? 'checked' : ''} ${eligible ? '' : 'disabled'}><span>${eligible ? 'Release' : 'Locked'}</span></label></td>
          </tr>`;
        });
        els.releaseReservedBody.innerHTML = html;
      } else {
        els.releaseReservedBody.innerHTML = '<tr><td colspan="8"><div class="dispatch-empty">No active reserved batches remain for this SO.</div></td></tr>';
      }
      els.releaseReservedBody.querySelectorAll('[data-release-index]').forEach(box => box.addEventListener('change', () => {
        const row = state.releaseRows[Number(box.dataset.releaseIndex)]; if (!row || !row.release_eligible) return;
        const key = releaseReservationKey(row); if (box.checked) state.releaseSelected.add(key); else state.releaseSelected.delete(key); updateReleaseButtons();
      }));
    }
    updateReleaseButtons();
  }

  async function openReservedRelease(soNo, trigger, options={}) {
    const so = String(soNo || '').trim(); if (!so) return false;
    const preloaded = options?.payload || null;
    const automatic = !!options?.automatic;
    const automaticMessage = String(options?.automaticMessage || '').trim();

    // Automatic prompting is deliberately stricter than a manual click: never open the
    // modal unless the preflight check has already proved that at least one batch can be
    // released right now. Manual review may still open a locked-only list for diagnosis.
    if (automatic && (!preloaded || num(preloaded?.summary?.releasable_batches) <= 0)) return false;

    state.releaseSoNo = so; state.releaseRows = []; state.releaseSelected.clear(); state.releaseTrigger = els.quickSoSearch || trigger || null;
    closeQuickDropdown(); showReleaseMessage('');

    if (preloaded) {
      renderReservedReleaseModal(preloaded);
      openModal(els.releaseReservedModal, els.releaseReservedCancelBtn);
      if (automaticMessage) showReleaseMessage(automaticMessage, 'success');
      return true;
    }

    if (els.releaseReservedContext) els.releaseReservedContext.innerHTML = `<div><span>SO No</span><strong>${esc(so)}</strong></div>`;
    if (els.releaseReservedBody) els.releaseReservedBody.innerHTML = '<tr><td colspan="8"><div class="dispatch-quick-loading">Checking live Google Sheet and Created-DO reservations…</div></td></tr>';
    updateReleaseButtons(); openModal(els.releaseReservedModal, els.releaseReservedCancelBtn);
    try {
      const payload = await apiJSON(`/api/dispatch/reserved-batches?so_no=${encodeURIComponent(so)}&refresh=1`);
      renderReservedReleaseModal(payload);
      if (!num(payload?.summary?.releasable_batches) && num(payload?.summary?.reserved_batches)) showReleaseMessage('Reserved material exists, but none of it can be released from the current live yard data. Dispatched/missing/ineligible batches remain locked.', 'error');
      return true;
    } catch (err) {
      state.releaseRows = []; renderReservedReleaseModal({so_no:so,rows:[],summary:{}}); showReleaseMessage(err.message || 'Unable to check reserved batches.', 'error');
      return false;
    }
  }

  async function releaseReservedRows(releaseAll=false) {
    const eligible = (state.releaseRows || []).filter(row => !!row.release_eligible);
    const rows = releaseAll ? eligible : eligible.filter(row => state.releaseSelected.has(releaseReservationKey(row)));
    if (!rows.length) { showReleaseMessage('Select at least one releasable batch.', 'error'); return; }
    const button = releaseAll ? els.releaseReservedAllBtn : els.releaseReservedConfirmBtn;
    setButtonLoading(button, true, 'Releasing…'); showReleaseMessage('');
    try {
      const payload = await apiJSON('/api/dispatch/reserved-batches/release', {
        method:'POST',
        body:{ so_no:state.releaseSoNo, reservations:rows.map(row => ({do_key:row.do_key, material_identity:row.material_identity})), reason:'Manual release from Reserved Batches' }
      });
      const releasedCount = num(payload.released_count); const releasedWeight = num(payload.released_weight_t);
      closeModal(els.releaseReservedModal, state.releaseTrigger); state.releaseSelected.clear();
      state.quickAutoReleasePromptKey = ''; state.quickAutoReleaseCheckingKey = '';
      await loadQuickSoOptions({refresh:false});
      if (state.payload?.plan?.id) await loadPlanTruckOptions({refresh:false,force:true});
      showQuickMessage(`Released ${intText(releasedCount)} reserved batch${releasedCount===1?'':'es'} (${tons(releasedWeight)}). The released material can now return to new truck-load optimization, subject to the live eligibility rules and any other active Created-DO reservation.`, 'success');
    } catch (err) {
      showReleaseMessage(err.message || 'Unable to release the selected batches. Nothing was released.', 'error');
      try { const refreshed = await apiJSON(`/api/dispatch/reserved-batches?so_no=${encodeURIComponent(state.releaseSoNo)}&refresh=0`); renderReservedReleaseModal(refreshed); } catch (_) {}
    } finally { setButtonLoading(button, false); updateReleaseButtons(); }
  }

  async function retryCreated(key, btn) { setButtonLoading(btn,true,'Retrying…'); clearMessages(); try{const rec=await apiJSON(`/api/dispatch/created/${encodeURIComponent(key)}/whatsapp-retry`,{method:'POST'});await loadData({refresh:false});const sent=String(rec.whatsapp_status||'').toUpperCase()==='SENT';showMessage(sent?'Created DO WhatsApp sent.':'WhatsApp retry failed. The Created DO and Vehicle Number remain saved.',sent?'success':'error');}catch(err){showMessage(err.message||'Unable to retry WhatsApp.');}finally{setButtonLoading(btn,false);} }
  function openRestore(key, trigger, mode='plan'){state.restoreDoKey=key;state.restoreMode=mode;els.restoreModal.dataset.returnKey=key;state.vehicleTrigger=trigger||null;const title=document.getElementById('restoreTitle');const note=els.restoreModal?.querySelector('.dispatch-modal-note');if(title)title.textContent=mode==='quick'?'Restore this Quick Created DO?':'Restore this DO?';if(note)note.textContent=mode==='quick'?'The Quick DO will be marked restored and its batches will become available to Quick Dispatch again. Any WhatsApp already sent remains in the audit history.':'The frozen plan will not be changed. The DO will return to Pending for the same plan version. Any WhatsApp already sent remains in the audit history.';openModal(els.restoreModal,els.restoreConfirmBtn);}
  async function restoreDo(){if(!state.restoreDoKey)return;const mode=state.restoreMode;setButtonLoading(els.restoreConfirmBtn,true,'Restoring…');clearMessages();try{await apiJSON(`/api/dispatch/created/${encodeURIComponent(state.restoreDoKey)}`,{method:'DELETE'});closeModal(els.restoreModal,state.vehicleTrigger);if(mode==='quick'){await loadQuickSoOptions({refresh:false});showQuickMessage('Quick Created DO restored. Its batches are available again for Quick Dispatch.','success');}else{await loadData({refresh:false});await loadPlanTruckOptions({refresh:false,force:true});showMessage('DO restored. Its batches are available again for the active plan truck builder.','success');}state.restoreDoKey='';}catch(err){if(mode==='quick')showQuickMessage(err.message||'Unable to restore this Quick DO.','error');else showMessage(err.message||'Unable to restore this DO.');}finally{setButtonLoading(els.restoreConfirmBtn,false);} }

  function bindActionButtons(root) {
    if (!root) return;
    root.querySelectorAll('[data-action]').forEach(btn => btn.addEventListener('click', event => {
      event.stopPropagation(); const action=btn.dataset.action; const key=btn.dataset.key||'';
      if(action==='toggle'){state.expanded.has(key)?state.expanded.delete(key):state.expanded.add(key);renderSuggestions();renderNtlSuggestions();}
      else if(action==='toggle-incomplete'){state.incompleteExpanded.has(key)?state.incompleteExpanded.delete(key):state.incompleteExpanded.add(key);renderIncomplete();}
      else if(action==='toggle-created'){state.createdExpanded.has(key)?state.createdExpanded.delete(key):state.createdExpanded.add(key);renderCreated();}
      else if(action==='created')openVehicleModal(key,btn);
      else if(action==='ntl-builder')addNtlLotsToQuickBuilder([ntlLotByKey(key)]);
      else if(action==='retry-created')void retryCreated(key,btn);
      else if(action==='print-created')reprintCreated(key);
      else if(action==='restore')openRestore(key,btn);
    }));
  }

  function closeByName(name) {
    if(name==='vehicle') closeModal(els.vehicleModal,state.vehicleTrigger);
    else if(name==='plan') closeModal(els.confirmPlanModal,$(els.confirmPlanModal.dataset.returnId));
    else if(name==='restore') closeModal(els.restoreModal,state.vehicleTrigger);
    else if(name==='release') closeModal(els.releaseReservedModal,state.releaseTrigger);
  }

  document.addEventListener('DOMContentLoaded', () => {
    [
      'dispatchRefresh','dispatchUpdated','quickSoRefreshBtn','quickCustomerPicker','quickCustomerButton','quickCustomerMenu','quickCustomerSearch','quickCustomerOptions','quickCustomerSelected','quickVehicleNumber','quickTargetWeight','quickAllowShortWithOdc','quickSoSearch','quickSoDropdown','quickSoSelected','quickSoMessage','quickSoResults','quickSoLots','quickSoResultCount','quickStatSelected','quickStatWeight','quickStatBatches','quickStatTrucks','quickStatStatus','quickTruckRule','quickCreatedSection','quickCreatedBody','quickCreatedCount','planTruckBuilder','planTruckRefreshBtn','planTruckCustomerPicker','planTruckCustomerButton','planTruckCustomerMenu','planTruckCustomerSearch','planTruckCustomerOptions','planTruckCustomerSelected','planTruckVehicleNumber','planTruckTargetWeight','planTruckAllowShortWithOdc','planTruckSoSearch','planTruckSoDropdown','planTruckSelected','planTruckMessage','planTruckResults','planTruckLots','planTruckResultCount','planTruckStatSelected','planTruckStatWeight','planTruckStatBatches','planTruckStatTrucks','planTruckStatStatus','planTruckRule','planLoadingDate','planFile','planDropZone','planFileInfo','dispatchUploadForm','planUploadBtn','dispatchError','dispatchSuccess','dispatchNoPlan','dispatchPlanWorkspace',
      'planDateLabel','planNameLabel','planVersionLabel','planStatusBadge','planUploadedLabel','planReconcileBtn','planConfirmBtn','planConfirmBtnBottom','planRetryBtn','dispatchConfirmStrip',
      'statRowsRead','statMaterialAccepted','statZeroPlanIgnored','statInvalidRows','statPlanWeight','statSuggestedWeight','statSuggestedDos','statCreatedDos','statPendingDos','reconStatusChips','reconBody','planComparisonCard','planComparisonBody',
      'dispatchSearch','dispatchTypeFilter','dispatchBayFilter','dispatchLpFilter','dispatchResultCount','dispatchLots','dispatchNtlSection','dispatchNtlBody','dispatchNtlCount','dispatchNtlSelectedCount','dispatchNtlToBuilderBtn','dispatchIncompleteSection','dispatchIncompleteBody','dispatchIncompleteCount','dispatchCreatedBody','dispatchCreatedCount','dispatchLegacySection','dispatchLegacyBody','dispatchLegacyCount','dispatchHistory',
      'vehicleModal','vehicleModalContext','vehicleNumberInput','vehicleNumberError','vehicleCancelBtn','vehicleConfirmBtn','confirmPlanModal','confirmPlanContext','confirmPlanCancelBtn','confirmPlanSendBtn','restoreModal','restoreCancelBtn','restoreConfirmBtn','releaseReservedModal','releaseReservedContext','releaseReservedMessage','releaseReservedBody','releaseReservedCancelBtn','releaseReservedAllBtn','releaseReservedConfirmBtn'
    ].forEach(id => { els[id]=$(id); });

    els.planLoadingDate.value = tomorrowIso();
    if (els.quickCustomerButton) els.quickCustomerButton.addEventListener('click', () => {
      if (els.quickCustomerMenu?.hidden) openQuickCustomerMenu(); else closeQuickCustomerMenu();
    });
    if (els.quickCustomerSearch) els.quickCustomerSearch.addEventListener('input', renderQuickCustomerPicker);
    if (els.quickVehicleNumber) {
      els.quickVehicleNumber.addEventListener('input', () => { els.quickVehicleNumber.value = els.quickVehicleNumber.value.toUpperCase(); updateQuickStats(null); if (state.quickSelected.size) scheduleQuickOptimize(); });
      els.quickVehicleNumber.addEventListener('blur', () => updateQuickStats(state.quickPayload?.summary || null));
    }
    if (els.quickTargetWeight) els.quickTargetWeight.addEventListener('input', () => setQuickTargetWeight(els.quickTargetWeight.value));
    if (els.quickAllowShortWithOdc) els.quickAllowShortWithOdc.addEventListener('change', () => { state.quickPayload=null; state.quickExpanded.clear(); updateQuickStats(null); scheduleQuickOptimize(); });
    if (els.quickSoSearch) {
      const quickCombo = els.quickSoSearch.closest('.dispatch-quick-combobox');
      els.quickSoSearch.addEventListener('focus', renderQuickDropdown);
      els.quickSoSearch.addEventListener('click', renderQuickDropdown);
      els.quickSoSearch.addEventListener('pointerdown', renderQuickDropdown);
      els.quickSoSearch.addEventListener('input', renderQuickDropdown);
      els.quickSoSearch.addEventListener('keydown', e => { if (e.key === 'Escape') closeQuickDropdown(); });
      if (quickCombo) quickCombo.addEventListener('mouseenter', () => { if (els.quickSoDropdown?.hidden) renderQuickDropdown(); });
    }
    if (els.quickSoRefreshBtn) els.quickSoRefreshBtn.addEventListener('click', () => void loadQuickSoOptions({refresh:true}));
    if (els.planTruckCustomerButton) els.planTruckCustomerButton.addEventListener('click', () => {
      if (els.planTruckCustomerMenu?.hidden) openPlanTruckCustomerMenu(); else closePlanTruckCustomerMenu();
    });
    if (els.planTruckCustomerSearch) els.planTruckCustomerSearch.addEventListener('input', renderPlanTruckCustomerPicker);
    if (els.planTruckVehicleNumber) {
      els.planTruckVehicleNumber.addEventListener('input', () => { els.planTruckVehicleNumber.value = els.planTruckVehicleNumber.value.toUpperCase(); updatePlanTruckStats(null); if (state.planTruckSelected.size) schedulePlanTruckOptimize(); });
      els.planTruckVehicleNumber.addEventListener('blur', () => updatePlanTruckStats(state.planTruckPayload?.summary || null));
    }
    if (els.planTruckTargetWeight) els.planTruckTargetWeight.addEventListener('input', () => setPlanTruckTargetWeight(els.planTruckTargetWeight.value));
    if (els.planTruckAllowShortWithOdc) els.planTruckAllowShortWithOdc.addEventListener('change', () => { state.planTruckPayload=null; state.planTruckExpanded.clear(); updatePlanTruckStats(null); schedulePlanTruckOptimize(); });
    if (els.planTruckSoSearch) {
      const planTruckCombo = els.planTruckSoSearch.closest('.dispatch-quick-combobox');
      els.planTruckSoSearch.addEventListener('focus', renderPlanTruckDropdown);
      els.planTruckSoSearch.addEventListener('click', renderPlanTruckDropdown);
      els.planTruckSoSearch.addEventListener('pointerdown', renderPlanTruckDropdown);
      els.planTruckSoSearch.addEventListener('input', renderPlanTruckDropdown);
      els.planTruckSoSearch.addEventListener('keydown', e => { if (e.key === 'Escape') closePlanTruckDropdown(); });
      if (planTruckCombo) planTruckCombo.addEventListener('mouseenter', () => { if (els.planTruckSoDropdown?.hidden) renderPlanTruckDropdown(); });
    }
    if (els.planTruckRefreshBtn) els.planTruckRefreshBtn.addEventListener('click', () => void loadPlanTruckOptions({refresh:true,force:true}));
    document.addEventListener('click', e => {
      const combo = els.quickSoSearch?.closest('.dispatch-quick-combobox');
      if (els.quickSoDropdown && !els.quickSoDropdown.hidden && combo && !combo.contains(e.target)) closeQuickDropdown();
      const planCombo = els.planTruckSoSearch?.closest('.dispatch-quick-combobox');
      if (els.planTruckSoDropdown && !els.planTruckSoDropdown.hidden && planCombo && !planCombo.contains(e.target)) closePlanTruckDropdown();
      if (els.quickCustomerPicker && els.quickCustomerMenu && !els.quickCustomerMenu.hidden && !els.quickCustomerPicker.contains(e.target)) closeQuickCustomerMenu();
      if (els.planTruckCustomerPicker && els.planTruckCustomerMenu && !els.planTruckCustomerMenu.hidden && !els.planTruckCustomerPicker.contains(e.target)) closePlanTruckCustomerMenu();
    });
    els.dispatchUploadForm.addEventListener('submit', uploadPlan);
    els.planFile.addEventListener('change', () => updateFileInfo(els.planFile.files?.[0] || null));
    els.planLoadingDate.addEventListener('change', () => { updateFileInfo(state.selectedFile); state.selectedPlanId=null; void loadData({byDate:true,refresh:true}); });
    ['dragenter','dragover'].forEach(type=>els.planDropZone.addEventListener(type,e=>{e.preventDefault();els.planDropZone.classList.add('is-dragging');}));
    ['dragleave','drop'].forEach(type=>els.planDropZone.addEventListener(type,e=>{e.preventDefault();els.planDropZone.classList.remove('is-dragging');}));
    els.planDropZone.addEventListener('drop',e=>{const file=e.dataTransfer?.files?.[0];if(file)updateFileInfo(file);});
    els.dispatchRefresh.addEventListener('click',()=>loadData({refresh:true}));
    els.planReconcileBtn.addEventListener('click',reconcilePlan);
    els.planConfirmBtn.addEventListener('click',e=>showConfirmPlanModal(e.currentTarget));
    els.planConfirmBtnBottom.addEventListener('click',e=>showConfirmPlanModal(e.currentTarget));
    els.planRetryBtn.addEventListener('click',retryPreparation);
    [els.dispatchSearch,els.dispatchTypeFilter,els.dispatchBayFilter,els.dispatchLpFilter].forEach(el=>el.addEventListener(el.tagName==='INPUT'?'input':'change',()=>{ renderSuggestions(); renderNtlSuggestions(); renderIncomplete(); renderCreated(); }));
    if (els.dispatchNtlToBuilderBtn) els.dispatchNtlToBuilderBtn.addEventListener('click',()=>addNtlLotsToQuickBuilder([...state.ntlSelected].map(ntlLotByKey)));
    els.vehicleCancelBtn.addEventListener('click',()=>closeByName('vehicle')); els.vehicleConfirmBtn.addEventListener('click',createDo);
    els.confirmPlanCancelBtn.addEventListener('click',()=>closeByName('plan')); els.confirmPlanSendBtn.addEventListener('click',confirmPlan);
    els.restoreCancelBtn.addEventListener('click',()=>closeByName('restore')); els.restoreConfirmBtn.addEventListener('click',restoreDo);
    els.releaseReservedCancelBtn.addEventListener('click',()=>closeByName('release'));
    els.releaseReservedAllBtn.addEventListener('click',()=>void releaseReservedRows(true));
    els.releaseReservedConfirmBtn.addEventListener('click',()=>void releaseReservedRows(false));
    document.querySelectorAll('[data-modal-cancel]').forEach(el=>el.addEventListener('click',()=>closeByName(el.dataset.modalCancel)));
    els.vehicleNumberInput.addEventListener('input',()=>{els.vehicleNumberInput.value=els.vehicleNumberInput.value.toUpperCase();els.vehicleNumberError.hidden=true;});
    els.vehicleNumberInput.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();void createDo();}});
    document.addEventListener('keydown',e=>{if(e.key!=='Escape')return;if(!els.vehicleModal.hidden)closeByName('vehicle');else if(!els.confirmPlanModal.hidden)closeByName('plan');else if(!els.restoreModal.hidden)closeByName('restore');else if(!els.releaseReservedModal.hidden)closeByName('release');});

    if (window.lucide) window.lucide.createIcons();
    void loadQuickSoOptions({refresh:false});
    void loadData({initial:true,refresh:true});
    window.setInterval(() => {
      if (state.loading || !state.payload?.plan) return;
      const draft = String(state.payload.plan.status || '') === 'DRAFT';
      void loadData({ refresh: draft });
    }, 60000);
  });
})();