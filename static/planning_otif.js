// static/planning_otif.js — page scoped, easy wording, auto refresh
(function(){
  const state = { data: null, orders: [] };
  const fmt = new Intl.NumberFormat('en-IN', { maximumFractionDigits: 2 });
  const REFRESH_MS = 60000;
  let isLoading = false;
  const $ = (sel) => document.querySelector(sel);

  function esc(v){
    return String(v ?? '').replace(/[&<>'"]/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[ch]));
  }

  function val(v, suffix=''){
    if (v === null || v === undefined || v === '') return '0' + suffix;
    if (typeof v === 'number') return fmt.format(v) + suffix;
    return String(v);
  }

  function valueOrTbd(v, suffix=''){
    if (v === null || v === undefined || v === '') return 'To be Decided';
    if (typeof v === 'string') return esc(v || 'To be Decided');
    return esc(val(v, suffix));
  }

  function setLoading(text, show){
    const loading = $('#poLoading');
    if (!loading) return;
    if (text) loading.textContent = text;
    loading.classList.toggle('hidden', !show);
  }

  function updateRefreshNote(debug){
    const note = $('#poRefreshNote');
    if (!note) return;
    const now = new Date();
    const cache = debug && debug.cache_status === 'served_from_cache' ? 'cached data' : 'fresh data';
    note.textContent = `Last updated: ${now.toLocaleTimeString()} (${cache}). Auto refresh: every 60 seconds.`;
  }

  function riskClass(text){
    const s = String(text || '').toLowerCase();
    if (s.includes('delayed') || s.includes('high') || s === 'yes') return 'bad';
    if (s.includes('partial') || s.includes('pending') || s.includes('medium')) return 'warn';
    return 'good';
  }

  function kpi(label, value, sub, risk){
    return `<article class="po-kpi" data-risk="${esc(risk || '')}">
      <span class="po-kpi-label">${esc(label)}</span>
      <strong class="po-kpi-value">${esc(value)}</strong>
      <span class="po-kpi-sub">${esc(sub || '')}</span>
    </article>`;
  }

  function renderKpis(data){
    const k = data.kpis || {};
    const root = $('#poKpis');
    if (!root) return;
    root.innerHTML = [
      kpi('OTIF (On Time In Full)', val(k.otif_percent, '%'), 'Higher is better. Target: 100%.', k.otif_status),
      kpi('Orders Due / Ready Today', val(k.orders_due_today), 'Ready, partly ready, or delayed lines.', ''),
      kpi('Delayed Orders', val(k.orders_delayed), 'These need immediate attention.', Number(k.orders_delayed||0) ? 'red' : 'green'),
      kpi('Pending Line Items', val(k.line_items_pending), 'Work still pending for finishing / dispatch.', Number(k.line_items_pending||0) ? 'amber' : 'green'),
      kpi('Full Kits Ready', val(k.full_kits_available), 'Complete material is ready for dispatch.', 'green'),
      kpi('Partial Kits / NTL Focus', val(k.partial_kits), 'Some material ready, some still pending.', Number(k.partial_kits||0) ? 'amber' : 'green'),
      kpi('Planned Dispatch Today', val(k.todays_planned_dispatch, ' T'), 'Finished Goods having dispatch mode.', ''),
      kpi('Actual Dispatch Today', val(k.todays_actual_dispatch, ' T'), 'Dispatched by movement type 601 / 641.', '')
    ].join('');
  }

  function simpleAction(r){
    const status = String(r.status || '').toLowerCase();
    const delay = String(r.delay || '').toLowerCase();
    if (delay === 'yes' || status.includes('delayed')) return 'Expedite / take urgent action';
    if (status.includes('partial')) return 'Complete balance kit';
    if (status.includes('pending')) return 'Finish WIP material';
    if (status.includes('ready')) return 'Dispatch / load vehicle';
    return 'Review';
  }

  function orderRow(r){
    const statusClass = riskClass(r.status || r.delay);
    const search = [r.customer,r.so_no,r.so_item,r.grade,r.status,r.delay].join(' ').toLowerCase();
    return `<tr data-search="${esc(search)}">
      <td>${esc(r.customer || 'Unknown')}</td>
      <td>${esc(r.so_no || '-')}</td>
      <td>${esc(r.so_item || '-')}</td>
      <td>${esc(r.grade || '-')}</td>
      <td>${esc(val(r.qty_ordered, ' T'))}</td>
      <td>${esc(val(r.qty_available, ' T'))}</td>
      <td>${esc(val(r.qty_wip, ' T'))}</td>
      <td>${esc(val(r.qty_pending, ' T'))}</td>
      <td>${esc(r.expected_finish || '-')}</td>
      <td>${esc(r.expected_dispatch || '-')}</td>
      <td><span class="po-status ${riskClass(r.delay)}">${esc(r.delay || 'No')}</span></td>
      <td><span class="po-status ${statusClass}">${esc(r.status || '-')}</span></td>
      <td>${esc(simpleAction(r))}</td>
    </tr>`;
  }

  function renderOrders(rows){
    state.orders = rows || [];
    const body = $('#poOrderTable tbody');
    if (!body) return;
    body.innerHTML = state.orders.length ? state.orders.map(orderRow).join('') : '<tr><td colspan="13">No order planning rows available.</td></tr>';
    applySearch();
  }

  function renderNtl(rows){
    const body = $('#poNtlTable tbody');
    if (!body) return;
    body.innerHTML = (rows || []).length ? rows.map(r => `
      <tr>
        <td>${esc(r.customer || 'Unknown')}</td>
        <td>${esc(r.so_no || '-')}</td>
        <td>${esc(val(r.current_load_qty, ' T'))}</td>
        <td>${esc(val(r.required_qty_for_truck, ' T'))}</td>
        <td>${esc(val(r.available_fg, ' T'))}</td>
        <td>${esc(val(r.available_wip, ' T'))}</td>
        <td>${esc(r.immediate_btr_candidate || '-')}</td>
        <td>${esc(val(r.completion_percent, '%'))}</td>
        <td><span class="po-status ${riskClass(r.dispatch_readiness)}">${esc(r.dispatch_readiness || '-')}</span></td>
      </tr>`).join('') : '<tr><td colspan="9">No Not Truck Load completion opportunity found for 32 tons.</td></tr>';
  }

  function renderRolling(planner){
    const body = $('#poRollingTable tbody');
    if (!body) return;
    const p = planner || {};
    const rows = [
      ['Rolling Capacity', valueOrTbd(p.todays_rolling_capacity, ' T'), 'How many tons should be rolled today.'],
      ['Finishing Capacity', valueOrTbd(p.todays_finishing_capacity, ' T'), 'How many tons can be finished today.'],
      ['Dispatch Capacity', valueOrTbd(p.todays_dispatch_capacity, ' T'), 'How many tons can be dispatched today.'],
      ['Suggested Rolling', valueOrTbd(p.suggested_rolling_qty, ' T'), 'How much rolling should be planned based on pending material.'],
      ['FI-2 Pending Orders', valueOrTbd(p.fi_2_pending_orders), 'Orders where financial clearance is not confirmed.'],
      ['Excess Rolling Warning', valueOrTbd(p.excess_rolling_warning), 'Warning if rolling is more than finishing capacity.'],
      ['FI Pending Weight', valueOrTbd(p.fi_pending_weight, ' T'), 'Total weight where financial clearance is not confirmed.']
    ];
    body.innerHTML = rows.map(r => `<tr><td>${esc(r[0])}</td><td><strong>${r[1]}</strong></td><td>${esc(r[2])}</td></tr>`).join('');
  }

  function renderTimeline(rows){
    const body = $('#poTimelineTable tbody');
    if (!body) return;
    body.innerHTML = (rows || []).length ? rows.map(r => `<tr>
      <td>${esc(r.customer || 'Unknown')}</td>
      <td>${esc(r.so_no || '-')}</td>
      <td>${esc(r.rolling_date || '-')}</td>
      <td>${esc(r.finishing_date || '-')}</td>
      <td>${esc(r.packing_date || '-')}</td>
      <td>${esc(r.committed_dispatch_date || '-')}</td>
      <td><span class="po-status ${riskClass(r.status)}">${esc(r.status || '-')}</span></td>
    </tr>`).join('') : '<tr><td colspan="7">No timeline data available. Order dates are required for reverse planning.</td></tr>';
  }

  function renderActions(rows){
    const body = $('#poActionsTable tbody');
    if (!body) return;
    body.innerHTML = (rows || []).length ? rows.map(a => `<tr>
      <td><span class="po-action-priority ${(a.priority || '').toLowerCase()}">${esc(a.priority || 'Info')}</span></td>
      <td>${esc(a.category || 'Action')}</td>
      <td>${esc(a.customer || '-')}</td>
      <td>${esc(a.so_no || '-')}</td>
      <td>${esc(val(a.qty, ' T'))}</td>
      <td>${esc(a.action || '-')}</td>
      <td>${esc(a.message || '')}</td>
    </tr>`).join('') : '<tr><td colspan="7">No urgent action found from available data.</td></tr>';
  }

  function applySearch(){
    const input = $('#poOrderSearch');
    const q = input ? input.value.trim().toLowerCase() : '';
    document.querySelectorAll('#poOrderTable tbody tr').forEach(tr => {
      const hay = tr.getAttribute('data-search') || tr.textContent.toLowerCase();
      tr.style.display = !q || hay.includes(q) ? '' : 'none';
    });
  }

  function bindSearch(){
    const input = $('#poOrderSearch');
    if (!input || input.dataset.bound) return;
    input.dataset.bound = '1';
    input.addEventListener('input', applySearch);
  }

  function renderDebug(debug){
    const root = $('#poDebug');
    if (!root || !debug) return;
    if (debug.data_gap) {
      root.hidden = false;
      root.textContent = `Data gap: ${(debug.missing_fields || []).join(', ') || 'some planning fields are unavailable'}`;
    } else {
      root.hidden = true;
      root.textContent = '';
    }
  }

  async function load(silent){
    if (isLoading) return;
    isLoading = true;
    if (!silent) setLoading('Loading Planning & OTIF data…', true);
    try {
      const res = await fetch('/api/planning_otif_data', { cache: 'no-store', headers: { 'X-Requested-With': 'fetch' } });
      const data = await res.json();
      state.data = data;
      renderKpis(data);
      renderOrders(data.customer_order_planner || []);
      renderNtl(data.ntl_completion || []);
      renderRolling(data.rolling_planner || {});
      renderTimeline(data.reverse_planning_timeline || []);
      renderActions(data.action_centre || []);
      renderDebug(data.debug || {});
      updateRefreshNote(data.debug || {});
      bindSearch();
      setLoading('', false);
    } catch (err) {
      setLoading('Failed to load Planning & OTIF data. It will try again automatically.', true);
      console.error(err);
    } finally {
      isLoading = false;
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    load(false);
    window.setInterval(() => load(true), REFRESH_MS);
  });
})();
