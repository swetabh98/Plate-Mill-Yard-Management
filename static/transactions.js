/* Transaction History V2. This file only operates inside #transactionRegister. */
(() => {
  'use strict';
  const root = document.getElementById('transactionRegister');
  if (!root) return;
  const $ = id => document.getElementById(id);
  const API = '/api/transactions/v2';
  const tz = 'Asia/Kolkata';
  const state = {period:'today', category:'all', page:1, size:50, total:0, pages:1,
    query:'', type:'plate', start:'', end:'', from_bin:'', to_bin:'', busy:false, controller:null, requestNumber:0, date:''};
  let searchTimeout;
  let insightVersion=0;
  const labels = {added:'Newly Added',moved:'Moved in Yard',edited:'Details Updated',removed:'Removed',review:'Needs Review',status_change:'Status Changed',repeat:'Repeated Sync',other:'Other Event'};
  const dateFmt = new Intl.DateTimeFormat('en-IN', { timeZone:tz,day:'2-digit',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit',hour12:true });
  const numberFmt = new Intl.NumberFormat('en-IN');
  const tonnesFmt = new Intl.NumberFormat('en-IN',{minimumFractionDigits:0,maximumFractionDigits:3});
  const escapeCell = value => String(value ?? '').trim();
  const text = (node, value) => { if (node) node.textContent = String(value ?? '—'); };
  const amount = v => v === null || v === undefined || v === '' ? '—' : `${tonnesFmt.format(Number(v))} T`;
  const displayTimestamp = input => {
    if (!input) return '—';
    const d = new Date(input);
    return Number.isFinite(d.getTime()) ? dateFmt.format(d) : `${input} (unverified format)`;
  };
  const todayIST = () => new Intl.DateTimeFormat('en-CA', {year:'numeric',month:'2-digit',day:'2-digit',timeZone:tz}).format(new Date());
  function setError(message) {
    const el=$('txrError'); if (!el) return;
    el.hidden=!message; el.textContent=message || '';
  }
  function makeEl(tag, attrs={}, content=null) {
    const el=document.createElement(tag);
    for (const [name, value] of Object.entries(attrs)) {
      if (name==='className') el.className=value;
      else if (name==='dataset') Object.assign(el.dataset,value);
      else if (name==='type') el.type=value;
      else el.setAttribute(name,String(value));
    }
    if (content !== null) el.textContent=String(content);
    return el;
  }
  function queryParams(includePage=true) {
    const params = new URLSearchParams({period:state.period,item_type:state.type,category:state.category});
    if (state.period==='custom') {params.set('start',state.start);params.set('end',state.end);}
    if (state.query) params.set('q',state.query);
    if (state.from_bin) params.set('from_bin',state.from_bin);
    if (state.to_bin) params.set('to_bin',state.to_bin);
    if (includePage) {params.set('page',String(state.page));params.set('page_size',String(state.size));}
    return params;
  }
  async function getJSON(path, options={}) {
    const res=await fetch(path,{credentials:'same-origin',cache:'no-store',headers:{Accept:'application/json'},...options});
    let data;
    try { data=await res.json(); } catch { throw new Error(`Server returned an invalid response (HTTP ${res.status}).`); }
    if (!res.ok) throw new Error(data.error || `Request failed (HTTP ${res.status}).`);
    return data;
  }
  function syncFilters() {
    state.query=$('txrSearch').value.trim();
    state.type=$('txrType').value;
    state.from_bin=$('txrFromBin').value.trim().toUpperCase();
    state.to_bin=$('txrToBin').value.trim().toUpperCase();
    state.start=$('txrStart').value;
    state.end=$('txrEnd').value;
  }
  function markActive(selector, attr, selected) {
    root.querySelectorAll(selector).forEach(button=>{
      const active=button.dataset[attr]===selected;
      button.classList.toggle('active',active);
      button.setAttribute('aria-pressed', String(active));
    });
  }
  function updateDateVisibility() {
    root.querySelectorAll('.txr-custom-date').forEach(el => { el.hidden=state.period!=='custom'; el.style.display=state.period==='custom'?'flex':'none'; });
  }
  function addCell(tr, label, value, opts={}) {
    const td=makeEl('td',{'data-label':label});
    if (opts.children) opts.children(td);
    else td.textContent=escapeCell(value || '—');
    tr.append(td);
    return td;
  }
  function renderRows(rows, total) {
    const tbody=$('txrRows');
    tbody.replaceChildren();
    if (!rows.length) {
      const tr=makeEl('tr');
      const td=makeEl('td',{colspan:11}, 'No transaction evidence matches these filters. Try 7 Days or All History; historical categories only appear where recorded observations support them.');
      tr.append(td);tbody.append(tr);
    } else {
      const fragment=document.createDocumentFragment();
      for (const tx of rows) {
        const tr=makeEl('tr');
        addCell(tr,'When · IST',displayTimestamp(tx.timestamp));
        addCell(tr,'Batch / Plate',null,{children:td=>{
          const strong=makeEl('strong',{},tx.item_id || '—');
          td.append(strong,makeEl('div',{className:'txr-muted'},tx.item_type || '—'));
        }});
        addCell(tr,'Action',null,{children:td=>{
          const label=tx.evidence_basis==='observed_bin_change'?'Observed Bin Change':
            tx.evidence_basis==='observed_status_change'?'Observed Status Change':
            tx.evidence_basis==='observed_detail_change'?'Observed Detail Update':
            (labels[tx.category]||tx.action||'Other');
          td.append(makeEl('span',{className:'txr-pill','data-kind':tx.category||'other'},label));
          if(tx.review_reason) td.append(makeEl('div',{className:'txr-muted'},tx.review_reason));
          if(tx.status_changed && tx.category!=='status_change') td.append(makeEl('div',{className:'txr-muted'},'Status also changed'));
          if(tx.details_changed && tx.category!=='edited') td.append(makeEl('div',{className:'txr-muted'},'Details also updated'));
        }});
        addCell(tr,'From Bin',tx.source_bin);
        addCell(tr,'To Bin',tx.dest_bin);
        addCell(tr,'Weight · T',amount(tx.weight));
        addCell(tr,'Customer',tx.customer);
        addCell(tr,'SO / Item', [tx.so_no,tx.so_item].filter(Boolean).join(' / ') || '—');
        addCell(tr,'Material Status',tx.material_status_at_event || tx.status);
        addCell(tr,'Operator',tx.operator);
        addCell(tr,'Details',null,{children:td=>{
          const view=makeEl('button',{type:'button',className:'txr-btn'},'Details');
          view.addEventListener('click',()=>openDetail(tx));
          const history=makeEl('button',{type:'button',className:'txr-btn'},'Journey');
          history.addEventListener('click',()=>openHistory(tx.item_id,tx.item_type));
          const buttons=makeEl('div',{className:'txr-page-buttons'});
          buttons.append(view,history);td.append(buttons);
        }});
        fragment.append(tr);
      }
      tbody.append(fragment);
    }
    text($('txrPageInfo'), total ? `${numberFmt.format((state.page-1)*state.size+1)}–${numberFmt.format(Math.min(total,state.page*state.size))} of ${numberFmt.format(total)} recorded events` : 'No matching events');
    $('txrPrevious').disabled=state.page<=1;
    $('txrNext').disabled=state.page>=state.pages;
  }
  function renderSummary(s) {
    text($('txrAdded'), amount(s.added_weight));
    text($('txrMoved'), amount(s.moved_handling_weight));
    text($('txrUnique'),numberFmt.format(s.distinct_materials || 0));
    text($('txrEvents'),numberFmt.format(s.event_count || 0));
    text($('txrAddedSub'),`${numberFmt.format(s.added_materials || 0)} distinct material(s) · ${numberFmt.format(s.added_events || 0)} first recorded observations`);
    text($('txrMovedSub'),`${numberFmt.format(s.moved_materials || 0)} distinct material(s) · ${numberFmt.format(s.moved_events || 0)} bin changes (including inferred)`);
    text($('txrUniqueSub'),`Unique ${state.type==='plate'?'plates':state.type==='coil'?'coils':'materials'}, not event count`);
    text($('txrMissingSub'),`${numberFmt.format(s.missing_weights || 0)} missing historical weights`);
    const info=[`Distinct moved material: ${amount(s.unique_moved_weight)}`,
      `${s.source_bins||0} sending bins`,`${s.destination_bins||0} receiving bins`,
      `${s.movements_needing_review||0} needs review`,
      `${numberFmt.format(s.observed_bin_changes||0)} observed bin changes`,
      `${numberFmt.format(s.repeat_observations||0)} repeated sync observations`];
    if (s.last_movement) info.push(`Last move: ${s.last_movement.item_id} (${s.last_movement.source_bin || '?'} → ${s.last_movement.dest_bin || '?'})`);
    text($('txrMicroSummary'),info.join(' · '));
    if(s.filters) {
      text($('txrPeriodText'), s.filters.start ? `${s.filters.start} to ${s.filters.end} · IST`:'All recorded dates · IST');
      state.date=s.filters.today || '';
    }
  }
  async function load(options={}) {
    // Do not launch a second automatic refresh while a slow transaction
    // query is still running; the server may continue even after an abort.
    if(options.silent && state.busy) return;
    const seq=++state.requestNumber;
    if (state.controller) state.controller.abort();
    const controller=new AbortController();state.controller=controller;
    state.busy=true;
    setError('');
    $('txrRefresh').disabled=true;
    if (!options.silent) text($('txrFresh'),'Updating recorded transactions…');
    const params=queryParams();
    const summaryParams=queryParams(false);
    try {
      const [rows,summary]=await Promise.all([
        getJSON(`${API}?${params}`,{signal:controller.signal}),
        getJSON(`${API}/summary?${summaryParams}`,{signal:controller.signal})]);
      if (seq!==state.requestNumber) return;
      state.total=rows.total;state.pages=rows.pages;
      renderRows(rows.rows,rows.total);renderSummary(summary);
      text($('txrFresh'),`Updated ${new Intl.DateTimeFormat('en-IN',{timeZone:tz,hour:'2-digit',minute:'2-digit'}).format(new Date())} IST`);
    } catch(err) {
      if(err.name!=='AbortError' && seq===state.requestNumber) {
        setError(`Unable to load Transaction History: ${err.message}`);
        text($('txrFresh'),'Unable to update');
      }
    } finally {
      if (seq===state.requestNumber) { $('txrRefresh').disabled=false;state.controller=null;state.busy=false; }
    }
  }
  function applyFilters() {
    syncFilters();state.page=1; insightVersion++;
    load();
    if ($('txrInsights').open) loadInsights();
  }
  function reset() {
    state.period='today';state.category='all';state.page=1;
    $('txrSearch').value='';$('txrType').value='plate';$('txrFromBin').value='';$('txrToBin').value='';
    $('txrStart').value='';$('txrEnd').value='';
    markActive('.txr-preset','period','today');markActive('.txr-category','category','all');
    updateDateVisibility();applyFilters();
  }
  function openDialog(title) {
    text($('txrDialogTitle'),title);
    $('txrDialogBody').replaceChildren();
    const dialog=$('txrDialog');if(!dialog.open) dialog.showModal();
    const loading=makeEl('p',{},'Loading recorded evidence…');$('txrDialogBody').append(loading);
  }
  function detailPair(label,value) {
    const row=makeEl('div',{className:'txr-detail-pair'});
    row.append(makeEl('span',{},label),makeEl('strong',{},value ?? '—'));
    return row;
  }
  async function openDetail(tx) {
    openDialog('Recorded Transaction');
    try {
      const data=await getJSON(`${API}/detail/${encodeURIComponent(tx.id)}`);
      const body=$('txrDialogBody');if(!$('txrDialog').open)return;body.replaceChildren();
      const fields=makeEl('div',{className:'txr-detail-list'});
      for (const [label,key] of [['Recorded time (IST)','timestamp'],['Material','item_id'],['Original action','action'],['Operator','user'],['Customer','customer'],['Method','method'],['Record ID','id']]) {
        fields.append(detailPair(label,key==='timestamp'?displayTimestamp(data[key]):data[key]));
      }
      fields.append(detailPair('Category',tx.category==='moved' && tx.evidence_basis==='observed_bin_change'?'Observed Bin Change':(labels[tx.category]||tx.category)));
      fields.append(detailPair('From Bin (reported)',tx.source_bin||data.source_bin||'—'));
      fields.append(detailPair('To Bin (reported)',tx.dest_bin||data.dest_bin||'—'));
      if(tx.review_reason) fields.append(detailPair('Review Required',tx.review_reason));
      if(tx.evidence_basis==='observed_bin_change') fields.append(detailPair('Evidence Basis','Inferred from consecutive recorded bin observations; physical movement time is unverified'));
      if(tx.evidence_basis==='first_recorded_observation') fields.append(detailPair('Evidence Basis','First observed in this transaction ledger; not proof of original physical arrival'));
      if(tx.evidence_basis==='repeat_sync_observation') fields.append(detailPair('Evidence Basis','Repeat sync observation; not a new yard arrival'));
      if(tx.evidence_basis==='observed_status_change') fields.append(detailPair('Evidence Basis','Status differs from an earlier recorded observation; source change time may be unknown'));
      if(tx.evidence_basis==='observed_detail_change') fields.append(detailPair('Evidence Basis','Details differ from an earlier recorded observation; not a separately logged edit'));
      if(tx.status_changed) fields.append(detailPair('Status Change Evidence','A recorded before/after or successive status difference exists'));
      if(tx.details_changed) fields.append(detailPair('Detail Change Evidence','Recorded material details differ from an earlier observation'));
      if(data.previous_recorded_observation) {
        const prev=data.previous_recorded_observation;
        fields.append(detailPair('Previous Observation',`${displayTimestamp(prev.timestamp)} · ${prev.dest_bin||'No destination recorded'} · ${prev.action||''}`));
      }
      body.append(fields);
      const before=data.before_snapshot&&typeof data.before_snapshot==='object'?data.before_snapshot:{};
      const after=data.after_snapshot&&typeof data.after_snapshot==='object'?data.after_snapshot:{};
      const changes=[];
      for(const key of new Set([...Object.keys(before),...Object.keys(after)])){
        if(JSON.stringify(before[key]??null)!==JSON.stringify(after[key]??null))changes.push([key,before[key],after[key]]);
      }
      if(changes.length){
        body.append(makeEl('h3',{},'Fields Changed (Before → After)'));
        const changeList=makeEl('div',{className:'txr-detail-list'});
        changes.slice(0,60).forEach(([key,previous,next])=>changeList.append(detailPair(key,`${String(previous??'—')} → ${String(next??'—')}`)));
        body.append(changeList);
        if(changes.length>60)body.append(makeEl('p',{className:'txr-muted'},'Additional differences are available in the full snapshots below.'));
      }
      body.append(makeEl('h3',{},'Before Snapshot'));
      body.append(makeEl('pre',{},JSON.stringify(data.before_snapshot??{},null,2)));
      body.append(makeEl('h3',{},'After Snapshot'));
      body.append(makeEl('pre',{},JSON.stringify(data.after_snapshot??{},null,2)));
      if(data.previous_recorded_observation) {
        body.append(makeEl('h3',{},'Previous Recorded Observation (Read-only)'));
        body.append(makeEl('pre',{},JSON.stringify(data.previous_recorded_observation,null,2)));
      }
      body.append(makeEl('p',{className:'txr-muted'},'Original ledger actions and snapshots are preserved. An inferred bin change reflects when a new bin was recorded, not a verified crane movement timestamp.'));
    } catch (e) {text($('txrDialogBody'),`Could not load transaction details: ${e.message}`);}
  }
  async function openHistory(id,type) {
    openDialog(`Recorded Journey · ${id}`);
    try {
      const params=new URLSearchParams({item_id:id,item_type:String(type||'').toLowerCase()});
      const data=await getJSON(`${API}/history?${params}`);
      const body=$('txrDialogBody');if(!$('txrDialog').open)return;body.replaceChildren();
      if(!data.rows.length){body.append(makeEl('p',{},'No recorded events found for this exact material identity.'));return;}
      body.append(makeEl('p',{className:'txr-muted'},'Evidence-based journey from the original ledger, including observed bin changes. Repeated unchanged sync observations are omitted; inferred changes are not verified physical moves.'));
      const timeline=makeEl('ol',{className:'txr-journey'});
      for(const row of data.rows){
        const li=makeEl('li');
        const eventLabel=row.evidence_basis==='observed_bin_change'?'Observed Bin Change':
          row.evidence_basis==='observed_status_change'?'Observed Status Change':
          row.evidence_basis==='observed_detail_change'?'Observed Detail Update':
          (labels[row.category]||row.action||'Event');
        li.append(makeEl('strong',{},`${displayTimestamp(row.timestamp)} · ${eventLabel}`));
        li.append(makeEl('small',{},`${row.source_bin||'New / unknown'} → ${row.dest_bin||'Unknown'} · ${amount(row.weight)} · ${row.operator||'Operator not recorded'}`));
        timeline.append(li);
      }
      body.append(timeline);
      if(data.truncated)body.append(makeEl('p',{className:'txr-error'},'More than 1,000 meaningful changes were found. The most recent 1,000 are shown in chronological order.'));
    } catch(e){text($('txrDialogBody'),`Could not load recorded journey: ${e.message}`);}
  }
  function insightList(id, rows, formatter) {
    const node=$(id);node.replaceChildren();
    if(!rows.length) {node.append(makeEl('p',{className:'txr-muted'},'No matching movements.'));return;}
    for(const row of rows){
      const [a,b]=formatter(row);const wrap=makeEl('div',{className:'txr-insight-row'});
      wrap.append(makeEl('span',{},a),makeEl('strong',{},b));node.append(wrap);
    }
  }
  async function loadInsights(){
    const version=++insightVersion;
    for (const id of ['txrRoutes','txrRepeated','txrOperators','txrInbound','txrOutbound']) text($(id),'Loading…');
    try {
      const result=await getJSON(`${API}/insights?${queryParams(false)}`);
      if(version!==insightVersion)return;
      insightList('txrRoutes',result.routes,r=>[`${r.from_bin} → ${r.to_bin}`,`${r.events} events · ${amount(r.handling_weight)}`]);
      insightList('txrRepeated',result.rehandled,r=>[`${r.item_id} (${r.item_type})`,`${r.movements} moves`]);
      insightList('txrOperators',result.operators,r=>[r.operator,`${r.movements} moves · ${amount(r.handling_weight)}`]);
      insightList('txrInbound',result.inbound||[],r=>[r.bin,`${r.movements} receipts · ${amount(r.handling_weight)}`]);
      insightList('txrOutbound',result.outbound||[],r=>[r.bin,`${r.movements} movements out · ${amount(r.handling_weight)}`]);
    } catch(e){if(version===insightVersion)for(const id of ['txrRoutes','txrRepeated','txrOperators','txrInbound','txrOutbound']) text($(id),`Unable to load: ${e.message}`);}
  }
  root.querySelectorAll('.txr-preset').forEach(button=>button.addEventListener('click',()=>{
    state.period=button.dataset.period;markActive('.txr-preset','period',state.period);updateDateVisibility();
    if(state.period!=='custom') applyFilters();
  }));
  root.querySelectorAll('.txr-category').forEach(button=>button.addEventListener('click',()=>{
    state.category=button.dataset.category;markActive('.txr-category','category',state.category);applyFilters();
  }));
  $('txrFilterForm').addEventListener('submit',e=>{e.preventDefault();applyFilters();});
  $('txrReset').addEventListener('click',reset);
  $('txrRefresh').addEventListener('click',()=>load());
  $('txrPrevious').addEventListener('click',()=>{if(state.page>1){state.page--;load();}});
  $('txrNext').addEventListener('click',()=>{if(state.page<state.pages){state.page++;load();}});
  $('txrSearch').addEventListener('input',()=>{clearTimeout(searchTimeout);searchTimeout=setTimeout(applyFilters,400);});
  $('txrExport').addEventListener('click',()=>{syncFilters();window.location.href=`${API}/export?${queryParams(false)}`;});
  $('txrInsights').addEventListener('toggle',e=>{if(e.target.open)loadInsights();});
  $('txrDialogClose').addEventListener('click',()=>$('txrDialog').close());
  $('txrDialog').addEventListener('click',e=>{if(e.target===$('txrDialog'))$('txrDialog').close();});
  document.addEventListener('visibilitychange',()=>{if(!document.hidden && state.period==='today' && todayIST()!==state.date)load({silent:true});});
  setInterval(()=>{
    if(document.hidden || $('txrDialog').open || !['today','yesterday','7d','mtd'].includes(state.period))return;
    if(state.page===1) load({silent:true});
  },30000);
  updateDateVisibility();load();
})();
