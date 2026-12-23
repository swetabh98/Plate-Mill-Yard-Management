// static/performance_aging.js — page scoped, easy wording, auto refresh
(function(){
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
    return String(v) + suffix;
  }

  function setLoading(text, show){
    const loading = $('#paLoading');
    if (!loading) return;
    if (text) loading.textContent = text;
    loading.classList.toggle('hidden', !show);
  }

  function updateRefreshNote(debug){
    const note = $('#paRefreshNote');
    if (!note) return;
    const now = new Date();
    const cache = debug && debug.cache_status === 'served_from_cache' ? 'cached data' : 'fresh data';
    note.textContent = `Last updated: ${now.toLocaleTimeString()} (${cache}). Auto refresh: every 60 seconds.`;
  }

  function kpi(label, value, sub){
    return `<article class="pa-kpi"><span class="pa-kpi-label">${esc(label)}</span><strong class="pa-kpi-value">${esc(value)}</strong><span class="pa-kpi-sub">${esc(sub || '')}</span></article>`;
  }

  function mini(label, value, risk){
    return `<div class="pa-mini" data-risk="${esc(risk || '')}"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`;
  }

  function renderExecutive(summary){
    const root = $('#paExecutive');
    if (!root) return;
    const s = summary || {};
    root.innerHTML = [
      kpi('Dispatch Today', val(s.todays_dispatch, ' T'), 'Material sent out today.'),
      kpi('OTIF (On Time In Full) / Aging Score', val(s.todays_otif, '%'), 'Score based on material not crossing age target.'),
      kpi('WIP (Work In Process)', val(s.todays_wip), 'Material still under process.'),
      kpi('FG (Finished Goods)', val(s.todays_fg), 'Material ready for dispatch.'),
      kpi('Delayed Items', val(s.todays_delays), 'Material older than target days.'),
      kpi('Critical Items', val(s.todays_critical_orders), 'Needs quick action by team.')
    ].join('');
  }

  function renderAging(rootSel, data, type, fullName){
    const root = $(rootSel);
    if (!root) return;
    const d = data || {};
    root.innerHTML = [
      mini(`${type} Count (${fullName})`, val(d.count), d.risk),
      mini(`${type} Weight (Tons)`, val(d.weight, ' T'), d.risk),
      mini('Average Age (Days)', val(d.average_age_days, ' d'), d.risk),
      mini('Oldest Age (Days)', val(d.maximum_age_days, ' d'), d.risk),
      mini(`Older Than ${d.target_days || 0} Days`, val(d.over_target_count), d.over_target_count ? 'red' : 'green'),
      mini('Target Days', val(d.target_days, ' d'), 'green')
    ].join('');
  }

  function renderHeatmap(rows){
    const body = $('#paHeatmapTable tbody');
    if (!body) return;
    body.innerHTML = (rows || []).length ? rows.map(r => `<tr>
      <td>${esc(r.bin || '-')}</td>
      <td>${esc(val(r.items))}</td>
      <td>${esc(val(r.weight, ' T'))}</td>
      <td>${esc(val(r.avg_age_days, ' d'))}</td>
      <td>${esc(val(r.max_age_days, ' d'))}</td>
      <td><span class="pa-risk ${esc(r.risk || '')}">${esc(r.risk || '-')}</span></td>
    </tr>`).join('') : '<tr><td colspan="6">No bin aging data available.</td></tr>';
  }

  function renderVehicle(tat){
    const root = $('#paVehicleTat');
    const note = $('#paVehicleNote');
    if (!root) return;
    const t = tat || {};
    root.innerHTML = [
      mini('Waiting Trucks', val(t.vehicle_waiting)),
      mini('Loading Trucks', val(t.vehicle_loading)),
      mini('Finished Trucks', val(t.vehicle_finished)),
      mini('Average TAT (Minutes)', val(t.average_tat_minutes, ' m')),
      mini('Maximum TAT (Minutes)', val(t.maximum_tat_minutes, ' m')),
      mini('Target TAT', val(t.target_minutes, ' m'), 'green')
    ].join('');
    if (note) {
      note.textContent = t.data_gap ? 'Vehicle gate-in and gate-out time is not available in the Google Sheet yet, so this section is ready but not calculating real truck time.' : 'Vehicle truck turnaround time data loaded.';
    }
  }

  function renderFtr(ftr){
    const root = $('#paFtrKpis');
    if (!root) return;
    const f = ftr || {};
    root.innerHTML = [
      mini('FTR % (First Time Right)', val(f.ftr_percent, '%'), f.ftr_percent >= 95 ? 'green' : 'orange'),
      mini('Rejected Items', val(f.rejected), f.rejected ? 'red' : 'green'),
      mini('Rework Items', val(f.rework), f.rework ? 'orange' : 'green'),
      mini('Repeat Processing', val(f.repeat_processing), f.repeat_processing ? 'orange' : 'green')
    ].join('');

    const lists = $('#paFtrLists');
    if (!lists) return;
    lists.innerHTML = [
      listCard('Reason / Root Cause', f.root_causes || []),
      listCard('Grade-wise Count', f.grade_wise || []),
      listCard('Thickness-wise Count', f.thickness_wise || [])
    ].join('');
  }

  function listCard(title, rows){
    const inner = (rows || []).length ? rows.slice(0,8).map(r => `<div><span>${esc(r.label || '-')}</span><strong>${esc(val(r.value))}</strong></div>`).join('') : '<div><span>No data</span><strong>0</strong></div>';
    return `<article class="pa-list-card"><h3>${esc(title)}</h3>${inner}</article>`;
  }

  function renderEfficiency(eff){
    const root = $('#paEfficiency');
    if (!root) return;
    const e = eff || {};
    root.innerHTML = [
      mini('Added Today (Received)', val(e.added_today, ' T')),
      mini('Dispatch Today (Sent Out)', val(e.dispatch_today, ' T')),
      mini('Dispatch Conversion %', val(e.dispatch_conversion_percent, '%'), e.dispatch_conversion_percent >= 80 ? 'green' : 'orange'),
      mini('Dispatch Capacity Used %', val(e.capacity_utilization_percent, '%'), e.capacity_utilization_percent >= 80 ? 'green' : 'yellow')
    ].join('');
  }

  function renderDebug(debug){
    const root = $('#paDebug');
    if (!root || !debug) return;
    if (debug.data_gap) {
      root.hidden = false;
      root.textContent = `Data gap: ${(debug.missing_fields || []).join(', ') || 'some performance fields are unavailable'}`;
    } else {
      root.hidden = true;
      root.textContent = '';
    }
  }

  async function load(silent){
    if (isLoading) return;
    isLoading = true;
    if (!silent) setLoading('Loading Performance & Aging data…', true);
    try {
      const res = await fetch('/api/performance_aging_data', { cache: 'no-store', headers: { 'X-Requested-With': 'fetch' } });
      const data = await res.json();
      renderExecutive(data.executive_summary || {});
      renderAging('#paWipAging', data.wip_aging || {}, 'WIP', 'Work In Process');
      renderAging('#paFgAging', data.fg_aging || {}, 'FG', 'Finished Goods');
      renderHeatmap(data.aging_heatmap || []);
      renderVehicle(data.vehicle_tat || {});
      renderFtr(data.ftr_dashboard || {});
      renderEfficiency(data.planning_efficiency || {});
      renderDebug(data.debug || {});
      updateRefreshNote(data.debug || {});
      setLoading('', false);
    } catch (err) {
      setLoading('Failed to load Performance & Aging data. It will try again automatically.', true);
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
