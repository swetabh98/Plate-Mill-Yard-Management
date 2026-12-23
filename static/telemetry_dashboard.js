/* Compliance Dashboard v2. Reports only new, bounded PostgreSQL telemetry.
   All figures are estimated foreground website activity, not staff performance. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const chartInstances = new Map();
  const colors = ['#2563eb','#16a34a','#d97706','#9333ea','#0891b2','#dc2626','#10b981','#ec4899','#64748b','#f59e0b'];
  let users = [];
  let latest = null;
  let loading = false;
  let sortBy = 'active';
  let sortAsc = false;
  function setText(id, value) { const el = $(id); if (el) el.textContent = value == null ? '—' : String(value); }
  function colorCSS(name, fallback) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback; }
  function decimalHours(seconds) { return +(Number(seconds || 0) / 3600).toFixed(4); }
  function asHours(seconds) {
    const mins = Math.round(Number(seconds || 0) / 60);
    return `${Math.floor(mins/60)}h ${mins%60}m`;
  }
  function localDate(iso) {
    if (!iso) return 'Never';
    const parsed = new Date(iso);
    return Number.isFinite(parsed.getTime()) ? new Intl.DateTimeFormat('en-IN', {
      timeZone:'Asia/Kolkata',day:'2-digit',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit',hour12:true
    }).format(parsed) + ' IST' : 'Unknown';
  }
  function chart(canvasId, config) {
    const canvas = $(canvasId);
    if (!canvas || typeof Chart === 'undefined') return;
    if (chartInstances.has(canvasId)) chartInstances.get(canvasId).destroy();
    chartInstances.set(canvasId, new Chart(canvas, config));
  }
  function chartDefaults() {
    if (typeof Chart === 'undefined') throw new Error('Chart.js library could not be loaded');
    Chart.defaults.font.family = "'Plus Jakarta Sans',sans-serif";
    Chart.defaults.color = colorCSS('--text-muted', '#64748b');
  }
  function chartOptions(extra={}) {return {
    responsive:true, maintainAspectRatio:false, animation:{duration:180},
    plugins:{legend:{labels:{boxWidth:10,usePointStyle:true}}, ...extra.plugins},
    ...extra
  };}

  function renderKPIs(data) {
    const k = data.kpi || {};
    setText('kpi-active', k.total_active_hours);
    setText('kpi-idle', k.total_idle_hours);
    setText('kpi-avg-session', k.avg_daily_session);
    setText('kpi-module', k.most_used_module);
    setText('kpi-ratio', k.idle_active_ratio);
    setText('kpi-total-users', k.total_users);
    setText('kpi-active-today', k.users_active_today);
    setText('kpi-sessions-today', k.sessions_today);
    setText('kpi-logins-today', k.login_events_today);
    setText('telemetryPeriodLabel', data.period_label);
    setText('aiSummaryContent', data.ai_summary || 'No observed telemetry data.');
    const source = data.source || {};
    setText('telemetrySourceHealth', `${source.status || 'UNKNOWN'} · new telemetry source`);
    setText('telemetrySourceNote', source.notice || 'No data-quality statement available.');
    setText('telemetryLastPing', `Last received: ${localDate(source.last_received_ist)}`);
    setText('telemetryDataVersion', `V2 pings in period: ${k.active_pings_period ?? 0} · Legacy rows preserved: ${source.legacy_rows_preserved ?? '—'}`);
    setText('telemetryStatus', `${source.status || 'UNKNOWN'} · ${source.age_seconds == null ? 'no pings yet' : Math.round(source.age_seconds/60) + 'm ago'}`);
    const status = $('telemetryStatus');
    if (status) status.classList.toggle('telemetry-source-stale', source.status !== 'FRESH');
  }

  function renderCharts(data) {
    if (typeof Chart === 'undefined') {
      const warning = $('telemetryError');
      if (warning) { warning.hidden = false; warning.textContent = 'Telemetry totals loaded, but Chart.js could not be loaded. The chart visuals are temporarily unavailable.'; }
      return;
    }
    chartDefaults();
    const c = data.charts || {};
    const labelColor = colorCSS('--text-muted','#64748b');
    const grid = colorCSS('--border-color','#e2e8f0');
    const primary = colorCSS('--primary-color','#2563eb');
    const trend = Object.entries(c.trend || {}).sort(([a],[b])=>a.localeCompare(b));
    chart('trendChart', {
      type:'line', data:{labels:trend.map(([s])=>new Date(s+'T12:00:00').toLocaleDateString('en-IN',{day:'2-digit',month:'short'})),datasets:[{
        label:'Estimated active hours',data:trend.map(([,v])=>decimalHours(v)),borderColor:primary,
        backgroundColor:'rgba(37,99,235,0.09)',fill:true,tension:.25,pointRadius:3,borderWidth:2
      }]}, options:chartOptions({plugins:{legend:{display:false},tooltip:{callbacks:{label:ctx=>asHours(ctx.parsed.y*3600)}}},scales:{
        y:{beginAtZero:true,ticks:{callback:x=>x+'h'},grid:{color:grid}},x:{ticks:{color:labelColor},grid:{display:false}}
      }})
    });
    const modules = Object.entries(c.modules || {}).filter(([,s])=>Number(s)>0).sort((a,b)=>b[1]-a[1]);
    chart('moduleChart', {
      type:'doughnut',data:{labels:modules.length?modules.map(([m])=>m):['No measured usage'],datasets:[{
        data:modules.length?modules.map(([,n])=>decimalHours(n)):[1],backgroundColor:modules.length?modules.map((_,i)=>colors[i%colors.length]):['#cbd5e1'],borderWidth:0
      }]},options:chartOptions({cutout:'65%',plugins:{legend:{position:'bottom',labels:{boxWidth:9,font:{size:10}}},tooltip:{callbacks:{label:ctx=>modules.length ? `${ctx.label}: ${asHours(ctx.parsed*3600)}`:'No data'}}}})
    });
    const order=['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'];
    const hours=Array.from({length:24},(_,i)=>String(i).padStart(2,'0')+':00');
    const dataMap=new Map((c.heatmap||[]).map(r=>[`${r.y}|${r.x}`,Number(r.v||0)]));
    const heatData=order.flatMap(day=>hours.map(hour=>({x:hour,y:day,v:dataMap.get(`${day}|${hour}`)||0})));
    const maxValue=Math.max(.001,...heatData.map(e=>e.v));
    if (Chart.registry?.getController) {
      try {
        chart('heatmapChart',{type:'matrix',data:{datasets:[{label:'Estimated active hours',data:heatData,
          backgroundColor:ctx=>{
            const v=Number(ctx.dataset.data[ctx.dataIndex]?.v||0);
            return v===0?'rgba(100,116,139,0.08)':`rgba(37,99,235,${.2+.78*v/maxValue})`;
          }, borderWidth:1,borderColor:'rgba(255,255,255,0.6)',
          width:ctx=>(ctx.chart.chartArea?.width||720)/24-2,
          height:ctx=>(ctx.chart.chartArea?.height||320)/7-2
        }]},options:chartOptions({plugins:{legend:{display:false},tooltip:{callbacks:{label:ctx=>`${ctx.raw.y} ${ctx.raw.x} IST: ${asHours(ctx.raw.v*3600)}`}}},scales:{
          x:{type:'category',labels:hours,grid:{display:false},ticks:{font:{size:9}}},
          y:{type:'category',labels:order,offset:true,grid:{display:false},ticks:{font:{size:10}}}
        }})});
      } catch (error) { console.warn('Heatmap unavailable:',error); }
    }
    const ranked=users.filter(u=>u.seven_day_active>0).sort((a,b)=>b.seven_day_active-a.seven_day_active).slice(0,15);
    const moduleNames=[...new Set(ranked.flatMap(u=>Object.keys(u.page_breakdown||{})))];
    chart('userChart',{type:'bar',data:{labels:ranked.map(u=>u.name),datasets:moduleNames.map((m,i)=>({
      label:m,data:ranked.map(u=>decimalHours(u.page_breakdown?.[m]||0)),backgroundColor:colors[i%colors.length],borderWidth:0
    }))},options:chartOptions({indexAxis:'y',plugins:{legend:{position:'bottom',labels:{font:{size:10},boxWidth:8}}},scales:{
      x:{stacked:true,beginAtZero:true,grid:{color:grid},ticks:{callback:x=>x+'h'}},y:{stacked:true,grid:{display:false},ticks:{autoSkip:false,font:{size:10}}}
    }})});
  }

  function el(tag, cls, content) {
    const node=document.createElement(tag);
    if(cls) node.className=cls;
    if(content!==undefined) node.textContent=String(content);
    return node;
  }
  function sparkline(values) {
    const list=(values||[]).map(v=>Math.max(0,Number(v)||0));
    const width=86,height=29,max=Math.max(0.1,...list);
    const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
    svg.setAttribute('viewBox',`0 0 ${width} ${height}`);
    svg.setAttribute('width',String(width));svg.setAttribute('height',String(height));
    const poly=document.createElementNS('http://www.w3.org/2000/svg','polyline');
    poly.setAttribute('points',list.map((v,i)=>`${(i/(Math.max(1,list.length-1)))*(width-4)+2},${height-3-v/max*(height-6)}`).join(' '));
    poly.setAttribute('fill','none');poly.setAttribute('stroke',colorCSS('--primary-color','#2563eb'));poly.setAttribute('stroke-width','2');
    svg.append(poly);return svg;
  }
  function filteredUsers() {
    const text=($('tableSearch')?.value||'').toLowerCase();
    const filtered=users.filter(u=>(`${u.name} ${u.top_page}`).toLowerCase().includes(text));
    const value=u=>({name:u.name.toLowerCase(),module:u.top_page.toLowerCase(),ratio:u.engagement_score||0,
      active:u.seven_day_active||0,total:u.verified_all_time_seconds||0,
      legacy:u.legacy_all_time_seconds||0,last:u.last_seen||''})[sortBy];
    filtered.sort((a,b)=>{const x=value(a),y=value(b);const c=typeof x==='number'?x-y:String(x).localeCompare(String(y));return sortAsc?c:-c;});
    return filtered;
  }
  function renderUsers() {
    const tbody=$('user-insights-body');if(!tbody)return;
    tbody.replaceChildren();
    const listing=filteredUsers();
    if(!listing.length){const tr=el('tr');const td=el('td','','No matching user activity.');td.colSpan=8;tr.append(td);tbody.append(tr);return;}
    const fragment=document.createDocumentFragment();
    for(const u of listing){
      const row=el('tr');
      const identity=el('td');const wrapper=el('div','user-cell');
      const avatar=el('span','user-avatar',String(u.name||'?').split(/\s+/).slice(0,2).map(a=>a[0]||'').join('').toUpperCase());
      wrapper.append(avatar,el('span','user-name',u.name));identity.append(wrapper);
      const moduleTd=el('td');moduleTd.append(el('span','route-badge',u.top_page));
      const percent=el('td','',''+(u.engagement_score==null?'—':u.engagement_score+'%'));
      const act=el('td','hrs-cell',u.seven_day_active_formatted);
      const cumulative=el('td','hrs-cell',u.verified_all_time_formatted);
      const legacy=el('td','',u.legacy_all_time_formatted);
      const trend=el('td');trend.append(sparkline(u.sparkline));
      const last=el('td','',localDate(u.last_seen));
      row.append(identity,moduleTd,percent,act,cumulative,legacy,trend,last);fragment.append(row);
    }
    tbody.append(fragment);
  }
  async function loadData() {
    if(loading)return;
    loading=true;
    const refresh=$('telemetryRefresh');if(refresh)refresh.disabled=true;
    const warning=$('telemetryError');if(warning)warning.hidden=true;
    try{
      const params=new URLSearchParams({period:$('telemetryPeriod')?.value||'7d', module:$('telemetryModule')?.value||'All'});
      if(params.get('period')==='range'){
        params.set('from',$('telemetryFrom')?.value||'');params.set('to',$('telemetryTo')?.value||'');
      }
      const res=await fetch('/api/telemetry/data?'+params.toString(),{cache:'no-store',credentials:'same-origin'});
      const payload=await res.json();
      if(!res.ok)throw Error(payload.error||`Server responded ${res.status}`);
      latest=payload;users=Object.values(payload.user_insights||{});
      renderKPIs(payload);renderCharts(payload);renderUsers();
    }catch(err){
      console.error('Compliance telemetry:',err);
      if(warning){warning.hidden=false;warning.textContent='Unable to load reliable telemetry: '+err.message;}
      setText('telemetryStatus','DATA UNAVAILABLE');
      // Never replace unavailable figures with zero.
    }finally{loading=false;if(refresh)refresh.disabled=false;}
  }
  function init(){
    $('telemetryPeriod')?.addEventListener('change',()=>{
      $('telemetryRangeFields').hidden=$('telemetryPeriod').value!=='range';
      if($('telemetryPeriod').value!=='range')loadData();
    });
    $('telemetryModule')?.addEventListener('change',loadData);
    $('telemetryFrom')?.addEventListener('change',()=>{if($('telemetryTo')?.value)loadData();});
    $('telemetryTo')?.addEventListener('change',()=>{if($('telemetryFrom')?.value)loadData();});
    $('telemetryRefresh')?.addEventListener('click',loadData);
    $('tableSearch')?.addEventListener('input',renderUsers);
    document.querySelectorAll('#insightsTable th[data-sort]').forEach(th=>{
      function change(){const next=th.dataset.sort;if(next===sortBy)sortAsc=!sortAsc;else{sortBy=next;sortAsc=true;}renderUsers();}
      th.addEventListener('click',change);
      th.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();change();}});
    });
    loadData();
    setInterval(()=>{if(document.visibilityState==='visible')loadData();},60000);
  }
  document.addEventListener('DOMContentLoaded',init);
})();
