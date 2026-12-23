/* static/index.js */
(function () {
  const qs = (s, r=document) => r.querySelector(s);
  const binModal = qs('#binModal');

  if (binModal) {
    // #binModal is defined inside <main class="wrap" id="mainContent"> in
    // index.html. style.css gives main.wrap `position:relative; z-index:2`,
    // which makes main.wrap its own stacking context. Once that happens, no
    // z-index set on #binModal can ever out-rank the left sidebar (nav has
    // z-index:9000) -- the modal's z-index only competes *inside*
    // main.wrap's context, and that whole context (z-index:2) still loses
    // to nav. That's why the sidebar was painting on top of the inspection
    // modal. The fix: move the modal to be a direct child of <body>, the
    // same way #editModal and #fgMoveWarningModal already do further down
    // in this file, so it stacks in the root context alongside nav.
    if (binModal.parentElement !== document.body) {
      document.body.appendChild(binModal);
    }

    const closeBtn = qs('#binModalClose');
    const cancelBtn = qs('#cancelMoveBtn');
    if (closeBtn) closeBtn.addEventListener('click', () => binModal.style.display = 'none');
    if (cancelBtn) cancelBtn.addEventListener('click', () => binModal.style.display = 'none');
    binModal.addEventListener('click', (e) => {
      if (e.target === binModal) binModal.style.display = 'none';
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && binModal.style.display !== 'none') binModal.style.display = 'none';
    });
  }
})();

let EXCLUDED_BINS = new Set();
let moveState = { active:false, fromBin:null, item:null };
const q  = (s, r=document) => r.querySelector(s);
const qa = (s, r=document) => Array.from(r.querySelectorAll(s));
const CANVAS_PAD_X = 200;
const CANVAS_PAD_Y = 900;

function showLayoutError(msg){
  const existing = q('.layout-error');
  if (existing) existing.remove();
  const div = document.createElement('div');
  div.className = 'layout-error';
  div.textContent = msg;
  const container = q('.container');
  if (container) container.insertBefore(div, container.firstChild);
}

function num(v, fallback=0){
  const n = Number(v);
  return Number.isFinite(n) ? n : fallback;
}

function getPos(obj){
  const left = (obj && (obj.left ?? obj.x_pos ?? obj.x)) ?? 0;
  const top  = (obj && (obj.top  ?? obj.y_pos ?? obj.y)) ?? 0;
  return { left: num(left), top: num(top) };
}

function computeCanvasBounds(layout){
  let minX = Infinity, minY = Infinity, maxX = 0, maxY = 0;
  const zones = (layout && layout.zones) ? layout.zones : [];
  const labels = (layout && layout.labels) ? layout.labels : [];

  zones.forEach(z=>{
    const p = getPos(z);
    const w = num(z.width, 0);
    const h = num(z.height, 0);
    minX = Math.min(minX, p.left);
    minY = Math.min(minY, p.top);
    maxX = Math.max(maxX, p.left + w);
    maxY = Math.max(maxY, p.top + h);
  });

  labels.forEach(l=>{
    const p = getPos(l);
    const w = num(l.width, 0);
    const h = num(l.height, 14);
    minX = Math.min(minX, p.left);
    minY = Math.min(minY, p.top);
    maxX = Math.max(maxX, p.left + w);
    maxY = Math.max(maxY, p.top + h);
  });

  if (!Number.isFinite(minX)) minX = 0;
  if (!Number.isFinite(minY)) minY = 0;

  const shiftX = minX < 0 ? Math.ceil(Math.abs(minX)) + 40 : 0;
  const shiftY = minY < 0 ? Math.ceil(Math.abs(minY)) + 40 : 0;

  maxX = Math.max(maxX + shiftX, 3600);
  maxY = Math.max(maxY + shiftY, 2000);

  return {
    minX, minY, shiftX, shiftY,
    width:  Math.ceil(maxX + CANVAS_PAD_X),
    height: Math.ceil(maxY + CANVAS_PAD_Y),
  };
}

function getZoneText(z) {
  const bin = String(z.bin ?? z.bin_id ?? z.id ?? '').trim();
  if (bin) return bin;

  const raw = String(z.zone ?? z.text ?? z.name ?? '').trim();
  if (!raw) return '';

  if (raw === 'BEAM_WELDING') return '';
  return raw;
}

// Strictly standardise the names to prevent visual clutter
function getStandardizedStatus(status) {
  if (!status || status === "Empty" || String(status).trim() === "") return "";
  const s = String(status).toUpperCase();
  if (s.includes("WIP")) return "WIP";
  if (s.includes("FG")) return "FG";
  if (s.includes("COIL")) return "COIL";
  return status; 
}

function applyZoneTextStyle(el, z) {
  const zoneText = getZoneText(z);
  const width = num(z.width, 0);
  const height = num(z.height, 0);
  const isBeamBin = /^BWP[A-Z0-9]+$/i.test(zoneText);

  if (isBeamBin) {
    el.style.fontSize = '9px';
    el.style.fontWeight = '700';
    el.style.lineHeight = '1.05';
    el.style.padding = '1px';
    el.style.whiteSpace = 'normal';
    el.style.wordBreak = 'break-word';
    el.style.overflowWrap = 'anywhere';
    el.style.alignItems = 'center';
    el.style.justifyContent = 'center';
    el.style.textAlign = 'center';
    if (width <= 42 || height <= 22) {
      el.style.fontSize = '8px';
    }
  }
}

function classifyZone(z) {
  const std = getStandardizedStatus(z.inventory_status);
  if (std === 'FG') return 'FG';
  if (std === 'WIP') return 'WIP';

  const raw = String(z.zone ?? z.text ?? z.name ?? '').trim().toUpperCase();
  if (!raw || raw === 'LAYOUT') return 'WIP';
  if (raw.includes('TRAILER LOADING POINT')) return 'Trailer Loading Point';
  if (raw.includes('BEAM_WELDING') || raw.includes('BEAM WELDING')) return 'BEAM WELDING';
  if (raw === 'SCRAP') return 'Scrap';
  if (raw === 'WOOD') return 'Wood';
  if (raw.includes('PLASMA')) return 'Plasma Cutting M/c';
  if (raw.includes('SCALE PIT')) return 'Scale Pit';
  if (raw.includes('MIX PLATE')) return 'MIX PLATE';
  if (raw.includes('PSFS')) return 'PSFS';
  if (raw.includes('RAIL LINE')) return 'RAIL LINE';
  if (raw.includes('FG ROAD')) return 'FG ROAD';
  if (raw.includes('LOADING POINT')) return 'LOADING POINT';
  if (raw.includes('ROLLER TROLLY') || raw.includes('ROLLER TROLLEY') || raw.includes('ROLLER')) return 'ROLLER';
  if (raw.includes('SLAB WALKWAY') || raw.includes('SLAB')) return 'SLAB';
  if (raw.includes('PANEL')) return 'PANEL';
  if (raw.includes('LEVELLING') || raw.includes('LEVELING')) return 'LEVELLING';
  if (raw.includes('TPI LOCATION')) return 'TPI LOCATION';
  if (raw.includes('BOTTAM STAND') || raw.includes('BOTTOM STAND')) return 'BOTTOM STAND';
  if (raw.includes('DEFFECTIVE') || raw.includes('DEFECTIVE')) return 'DEFECTIVE';
  if (raw.includes('DUST DRUM')) return 'DUST DRUM';
  if (raw.includes('FEBRICATION') || raw.includes('FABRICATION')) return 'FABRICATION WORK';
  if (raw.includes('H.FG.D.')) return 'H.FG.D.';
  if (raw.includes('SCALE BOX')) return 'SCALE BOX';
  if (raw.includes('WOODEN BOX')) return 'WOODEN BOX';
  if (raw.includes('SCRAPBOX') || raw.includes('SCRAP BOX')) return 'SCRAPBOX';
  if (raw.includes('FG')) return 'FG';
  return 'WIP';
}

function renderLayout(layout){
  const canvas = q('#yard-canvas');
  if (!canvas) return;
  canvas.innerHTML = '';

  const inferred = computeCanvasBounds(layout);
  const jsonW = num(layout && layout.canvas ? layout.canvas.width : 0, 0);
  const jsonH = num(layout && layout.canvas ? layout.canvas.height : 0, 0);
  const cw = Math.max(inferred.width, jsonW || 0, 3600);
  const ch = Math.max(inferred.height, jsonH || 0, 2000);
  canvas.style.width  = String(cw) + 'px';
  canvas.style.height = String(ch) + 'px';

  const labels = (layout && layout.labels) ? layout.labels : [];
  labels.forEach(l => {
    const txt = (l.text ?? l.label ?? '') || '';
    if (String(txt).trim() === 'BEAM_WELDING') return;

    const el = document.createElement('div');
    el.className = 'label';
    el.textContent = txt;
    const p = getPos(l);
    el.style.left = String(p.left + inferred.shiftX) + 'px';
    el.style.top  = String(p.top + inferred.shiftY) + 'px';
    if (l.width != null) {
      el.style.width = String(num(l.width)) + 'px';
      el.style.textAlign = 'center';
    }
    if (l.style && typeof l.style === 'object') {
      Object.entries(l.style).forEach(([k,v]) => { try { el.style[k] = v; } catch(e){} });
    }
    canvas.appendChild(el);
  });

  const zones = (layout && layout.zones) ? layout.zones : [];
  zones.forEach(z => {
    const el = document.createElement('div');
    const cls = new Set(['zone']);
    const addMany = (arr) => (arr || []).forEach(c => cls.add(c));
    addMany(z.classes);
    addMany(z.classList);
    if (typeof z.className === 'string') z.className.split(/\s+/).filter(Boolean).forEach(c => cls.add(c));
    if (typeof z.zone === 'string' && z.zone.trim()) cls.add(z.zone.trim());

    const binName = getZoneText(z);
    const stdStatus = getStandardizedStatus(z.inventory_status);

    // Map standardized status to your existing CSS background colors
    if (stdStatus === 'WIP') cls.add('WIP');
    if (stdStatus === 'FG') cls.add('FG');
    if (stdStatus === 'COIL') cls.add('Coil'); 

    el.className = Array.from(cls).join(' ');

    // Render multi-line logic vertically stacked so it clearly shows on the UI
    if (binName && stdStatus) {
      el.style.flexDirection = 'column';
      el.innerHTML = `<span style="line-height:1.1">${binName}</span><span style="font-size:0.85em; font-weight:800; color:inherit; background:rgba(255,255,255,0.45); border-radius:3px; padding:0 3px; margin-top:2px;">${stdStatus}</span>`;
    } else {
      el.textContent = binName;
    }

    const p = getPos(z);
    el.style.left   = String(p.left + inferred.shiftX) + 'px';
    el.style.top    = String(p.top + inferred.shiftY) + 'px';
    el.style.width  = String(num(z.width)) + 'px';
    el.style.height = String(num(z.height)) + 'px';

    const bin = z.bin ?? z.bin_id ?? z.id ?? '';
    if (bin) el.dataset.bin = String(bin).replace(/\s+/g, '').toUpperCase();

    el.dataset.binType = classifyZone(z);

    applyZoneTextStyle(el, z);
    canvas.appendChild(el);
  });
}

async function loadLayoutJson(){
  // Only rely on the Flask context variable to avoid 404 network errors
  if (LAYOUT_FROM_FLASK && (LAYOUT_FROM_FLASK.zones || LAYOUT_FROM_FLASK.labels)) {
    const hasKey = (LAYOUT_FROM_FLASK.zones || []).some(z => 'inventory_status' in z);
    if (!hasKey) {
      showLayoutError("BACKEND DATA MISMATCH: Your Flask server is serving the old layout. Please ensure your Python app.py code is reading the newly merged file located at yard_logic/full_yard_layout.json.");
    }
    return LAYOUT_FROM_FLASK;
  }

  // Safe fallback specifically requesting the established API
  const t = new Date().getTime();
  try {
    const res = await fetch('/api/layout?v=' + t, { credentials: 'same-origin', headers: { 'Cache-Control': 'no-cache' } });
    if (!res.ok) throw new Error('API returned ' + res.status);
    const data = await res.json();
    return data;
  } catch (e) {
    throw new Error('Unable to securely load layout JSON from server backend.');
  }
}

function ensureEditModal(){
  if (q('#editModal')) return;
  
  const style = document.createElement('style');
  style.textContent = `
    #editModal{display:none; position:fixed; inset:0; background:rgba(0,0,0,.65); backdrop-filter:blur(4px); z-index:9999; font-family: ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,Arial;}
    #editModal .modal-content{background:var(--surface); border-radius:16px; width:760px; max-width:95vw; margin:6vh auto; padding:24px; box-shadow:var(--shadow-card); border:1px solid var(--surface-border);}
    #editModal h3{ margin:0; font-size:20px; font-weight:800; color:var(--text-primary); }
    #editCloseBtn{border:none; background:transparent; font-size:26px; cursor:pointer; color:var(--text-secondary); transition:opacity 0.2s;}
    #editCloseBtn:hover{opacity:0.8;}
    #editForm{display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:14px; margin-top:16px;}
    #editForm label{ display:block; font-size:13px; font-weight:600; color:var(--text-primary); margin-bottom:4px; }
    #editForm input,#editForm select{width:100%; box-sizing:border-box; padding:10px 12px; border:1px solid var(--surface-border); border-radius:8px; font-size:13px; background:rgba(128,128,128,0.03); color:var(--text-primary); outline:none; transition:border-color 0.2s;}
    #editForm input:focus,#editForm select:focus{border-color:#3b82f6; box-shadow:0 0 0 3px rgba(59,130,246,0.15);}
    #editActions{ display:flex; gap:10px; justify-content:flex-end; margin-top:24px; }
    #editSaveBtn{background:#1abc9c; color:#fff; border:none; border-radius:8px; padding:10px 18px; font-size:14px; font-weight:700; cursor:pointer;}
    #editCancelBtn{background:transparent; color:var(--text-primary); border:1px solid var(--surface-border); border-radius:8px; padding:10px 18px; font-size:14px; font-weight:700; cursor:pointer;}
    #editCancelBtn:hover{background:rgba(128,128,128,0.05);}
  `;
  document.head.appendChild(style);

  const el = document.createElement('div');
  el.id = 'editModal';
  el.innerHTML = `
    <div class="modal-content">
      <div style="display:flex;align-items:center;justify-content:space-between">
        <h3>Edit Item</h3>
        <button id="editCloseBtn" aria-label="Close">×</button>
      </div>
      <form id="editForm">
        <input type="hidden" name="plate_id" id="edit_plate_id">
        <label>Type<select name="type" id="edit_type"><option value="">(keep)</option><option>Plate</option><option>Coil</option></select></label>
        <label>Customer<input name="customer" id="edit_customer" /></label>
        <label>Grade<input name="grade" id="edit_grade" /></label>
        <label>Length<input name="length" id="edit_length" type="number" /></label>
        <label>Width<input name="width" id="edit_width" type="number" /></label>
        <label>Thickness<input name="thickness" id="edit_thickness" type="number" step="0.01" /></label>
        <label>Pieces<input name="pieces" id="edit_pieces" type="number" /></label>
        <label>Weight<input name="weight" id="edit_weight" type="number" step="0.01" /></label>
        <label>Status<select name="status" id="edit_status"><option value="">(keep)</option><option>Finished Good</option><option>WIP</option><option>Rejected</option><option>Dispatched</option></select></label>
        <label>Dispatch Mode<select name="dispatch_mode" id="edit_dispatch_mode"><option value="">(keep)</option><option value="Rail">Rail</option><option value="Truck">Truck</option></select></label>
      </form>
      <div id="editActions">
        <button id="editSaveBtn" type="button">Save</button>
        <button id="editCancelBtn" type="button">Cancel</button>
      </div>
    </div>
  `;
  document.body.appendChild(el);
  q('#editCloseBtn').onclick = () => closeEditModal();
  q('#editCancelBtn').onclick = () => closeEditModal();
  q('#editSaveBtn').onclick = async () => {
    const form = q('#editForm');
    const fd = new FormData(form);
    const body = new URLSearchParams();
    for (const [k,v] of fd.entries()) body.append(k, v);
    try{
      const res = await fetch('/edit', {method:'POST', headers:{'Content-Type':'application/x-www-form-urlencoded','X-Requested-With':'fetch'}, body, credentials:'same-origin'});
      if(!res.ok) throw new Error((await res.text()) || 'Edit failed');
      const id = body.get('plate_id');
      const found = findItemById(id);
      if(found){
        const it = found.item;
        ['type','customer','grade','length','width','thickness','pieces','weight','status','dispatch_mode'].forEach(k=>{
          const v = body.get(k);
          if(v !== null && v !== '') it[k] = (/^\d+(\.\d+)?$/.test(v) ? Number(v) : v);
        });
        const zEl = document.querySelector('.zone[data-bin="' + found.bin + '"]');
        if(zEl) buildTooltip(zEl, found.bin);
      }
      closeEditModal();
      alert('Saved.');
    }catch(err){ alert((err && err.message) ? err.message : 'Edit failed'); }
  };
}

function openEditModal(item){
  ensureEditModal();
  q('#edit_plate_id').value   = item.plate_id ?? '';
  q('#edit_type').value       = item.type ?? '';
  q('#edit_customer').value   = item.customer ?? '';
  q('#edit_grade').value      = item.grade ?? '';
  q('#edit_length').value     = item.length ?? '';
  q('#edit_width').value      = item.width ?? '';
  q('#edit_thickness').value  = item.thickness ?? '';
  q('#edit_pieces').value     = item.pieces ?? '';
  q('#edit_weight').value     = item.weight ?? '';
  q('#edit_status').value     = item.status ?? '';
  q('#edit_dispatch_mode').value = item.dispatch_mode ?? '';
  q('#editModal').style.display='block';
}
function closeEditModal(){ q('#editModal').style.display='none'; }

function enterMoveMode(fromBin, item){
  moveState = { active:true, fromBin, item };
  qa('.zone').forEach(z => {
    const zbin = z.dataset.bin;
    if (!zbin) return;
    if (EXCLUDED_BINS.has(zbin)) z.classList.add('not-allowed');
    else if (zbin === fromBin) z.classList.add('not-allowed');
    else z.classList.add('highlight');
  });
}
function exitMoveMode(){
  moveState = { active:false, fromBin:null, item:null };
  qa('.zone').forEach(z => z.classList.remove('highlight','not-allowed'));
}

/* ============================================================
   BIN INSPECTION MODAL (replaces the old click-to-Add/Assign flow)
   ------------------------------------------------------------
   A normal bin click NEVER creates or assigns material any more.
   It opens a read-oriented panel: what is physically here (TOP->BOTTOM,
   with compliance against the frozen FG Master), and what live material
   should be here according to FG Master REV-1 joined against the
   currently synchronized live inventory. "Start Move"/"Edit" are still
   available from the current-stack selection, reusing the existing
   move/edit workflows untouched.
============================================================ */

function makeTextCell(v){
  const td = document.createElement('td');
  td.textContent = (v === null || v === undefined) ? '' : v;
  return td;
}

function complianceBadgeSpan(code){
  const span = document.createElement('span');
  const map = { CORRECT:['ok','✓'], WRONG:['warn','⚠'], UNKNOWN:['unk','?'], NA:['na','—'] };
  const pair = map[code] || map.NA;
  span.className = 'fg-badge ' + pair[0];
  span.textContent = pair[1];
  return span;
}

function expectedStatusLabel(status){
  if (status === 'HERE') return '✓ Already Here';
  if (status === 'VALID_ELSEWHERE') return '✓ In Another Valid Master Bin';
  if (status === 'CANDIDATE') return '→ Candidate for this bin';
  return status || '';
}

function expectedReasonText(status, currentBin){
  if (status === 'HERE') return 'Currently in this bin';
  if (status === 'VALID_ELSEWHERE') return 'Already in a valid master bin: ' + currentBin;
  if (status === 'CANDIDATE') return 'Should move here';
  return '';
}

function renderBinMasterSummary(bin, masterInfo, counts){
  const wrap = document.createElement('div');

  if (!masterInfo || !masterInfo.mapped) {
    const note = document.createElement('div');
    note.className = 'bin-summary-note';
    if (masterInfo && masterInfo.is_cd_working) {
      note.textContent = 'WORKING BAY — NO PERMANENT CUSTOMER ALLOCATION. Normalising / Levelling route. After completion: <40 mm → EF Master, ≥40 mm → AC Master.';
    } else if (masterInfo && masterInfo.is_de_working) {
      note.textContent = 'DE WORKING BAY — NO PERMANENT FG CUSTOMER ALLOCATION.';
    } else {
      note.textContent = 'NO FIXED FG CUSTOMER MASTER';
    }
    wrap.appendChild(note);
    return wrap;
  }

  const grid = document.createElement('div');
  grid.className = 'bin-summary-grid';
  const customerNames = Array.from(new Set(
    (masterInfo.customers || []).map(c => c.sold_to_customer || c.ship_to_customer).filter(Boolean)
  ));

  function addField(label, value, cls){
    const item = document.createElement('div');
    if (cls === 'wide') item.classList.add('wide');
    const l = document.createElement('span'); l.className = 'lbl'; l.textContent = label;
    const v = document.createElement('span'); v.className = 'val' + (cls && cls !== 'wide' ? ' ' + cls : '');
    v.textContent = (value === null || value === undefined || value === '') ? '(none)' : value;
    item.append(l, v);
    grid.appendChild(item);
  }

  addField('Bin', bin);
  addField('Master Revision', FG_MASTER ? FG_MASTER.revision : 'REV-1');
  addField('Type', masterInfo.dedicated_locked ? '🔒 Dedicated / Locked' : 'Shared');
  addField('Route', masterInfo.route + (masterInfo.route === 'EF' ? ' (<40 mm)' : ' (\u226540 mm)'));
  addField('Assigned Customer(s)', customerNames.join(', '), 'wide');
  addField('Current Items', counts.current_count ?? 0);
  addField('Correct', counts.correct_count ?? 0, 'ok');
  addField('Wrong', counts.wrong_count ?? 0, 'warn');
  addField('Unknown', counts.unknown_count ?? 0);
  addField('Expected Live Material', counts.expected_count ?? 0);

  wrap.appendChild(grid);
  return wrap;
}

async function fetchBinInspection(bin){
  const res = await fetch('/api/fg-bin-inspection/' + encodeURIComponent(bin), { credentials: 'same-origin' });
  if (!res.ok) throw new Error('Inspection API returned ' + res.status);
  return res.json();
}

async function openBinInspection(bin){
  const modal = q('#binModal');
  const tbody = q('#binItemsTable');
  const expectedTbody = q('#binExpectedItemsTable');
  const summaryEl = q('#binMasterSummary');
  const selectedCard = q('#selectedCard');
  const selId = q('#selId');
  const selMeta = q('#selMeta');
  const startBtn = q('#startMoveBtn');
  const editBtn  = q('#editBtn');

  q('#binModalTitle').textContent = 'BIN ' + bin + ' — LIVE vs FG MASTER';
  modal.dataset.bin = bin;
  tbody.innerHTML = '<tr><td colspan="12" style="text-align:center;padding:12px;color:var(--text-secondary);">Loading…</td></tr>';
  expectedTbody.innerHTML = '';
  summaryEl.innerHTML = '';
  selectedCard.style.display = 'none';
  startBtn.disabled = true;
  editBtn.disabled  = true;
  modal.style.display = 'grid';

  // Single read-only request per clicked bin, reading the application's
  // already-synchronized live inventory -- never a direct Google Sheet
  // fetch, never a database write.
  let inspection = null;
  try {
    inspection = await fetchBinInspection(bin);
  } catch (e) {
    tbody.innerHTML = '<tr><td colspan="12" style="text-align:center;padding:12px;color:#ef4444;">Inspection data unavailable — showing Live Yard bin contents only.</td></tr>';
  }

  const complianceByPlateId = new Map();
  if (inspection && Array.isArray(inspection.current_items)) {
    inspection.current_items.forEach(ci => complianceByPlateId.set(String(ci.plate_id), ci));
  }

  // The stack itself is rendered from the client-side `assigned_bins` (not
  // the fetched inspection payload) so Edit/Start Move keep working against
  // the exact same object references the existing move/edit flow mutates.
  const items = (assigned_bins[bin] || []);
  const displayed = items.slice().reverse(); // stored oldest(bottom)->newest(top); reverse for TOP->BOTTOM display

  tbody.innerHTML = '';
  if (displayed.length === 0) {
    tbody.innerHTML = '<tr><td colspan="12" style="font-style:italic;color:var(--text-secondary);text-align:center;padding:12px;">No material currently in this bin.</td></tr>';
  } else {
    displayed.forEach((it, idx) => {
      const ci = complianceByPlateId.get(String(it.plate_id)) || {};
      const code = ci.compliance || 'NA';
      const expectedBins = ci.expected_bins || [];

      const tr = document.createElement('tr');
      const radioTd = document.createElement('td');
      const radio = document.createElement('input');
      radio.type = 'radio'; radio.name = 'selItem'; radio.value = it.plate_id || '';
      if (idx === 0) radio.checked = true;
      radioTd.appendChild(radio);
      tr.appendChild(radioTd);
      tr.appendChild(makeTextCell(idx + 1));
      const compTd = document.createElement('td');
      compTd.appendChild(complianceBadgeSpan(code));
      tr.appendChild(compTd);
      tr.appendChild(makeTextCell(it.plate_id));
      tr.appendChild(makeTextCell(it.customer));
      tr.appendChild(makeTextCell(it.thickness));
      tr.appendChild(makeTextCell(it.width));
      tr.appendChild(makeTextCell(it.length));
      tr.appendChild(makeTextCell(it.pieces));
      tr.appendChild(makeTextCell(it.weight));
      tr.appendChild(makeTextCell(it.grade));
      tr.appendChild(makeTextCell(it.Material_Status || it.status));
      tr.appendChild(makeTextCell(expectedBins.length ? expectedBins.join(', ') : '—'));
      tbody.appendChild(tr);
    });
    const f = displayed[0];
    selectedCard.style.display = 'block';
    selId.textContent = f.plate_id || '';
    selMeta.textContent = [f.type,f.grade,f.length,(f.pieces? (f.pieces + ' pcs') : ''),f.status].filter(Boolean).join(' • ');
    startBtn.disabled = false;
    editBtn.disabled  = false;
  }

  tbody.onchange = (e)=>{
    if(e.target && e.target.name==='selItem'){
      const f=findItemById(e.target.value); if(!f) return;
      selectedCard.style.display='block';
      selId.textContent=f.item.plate_id || '';
      selMeta.textContent=[f.item.type,f.item.grade,f.item.length,(f.item.pieces? (f.item.pieces + ' pcs') : ''),f.item.status].filter(Boolean).join(' • ');
      startBtn.disabled = false;
      editBtn.disabled  = false;
    }
  };

  editBtn.onclick = () => {
    const r=document.querySelector('input[name="selItem"]:checked'); if(!r) return;
    const sel=findItemById(r.value); if(!sel) return;
    openEditModal(sel.item);
  };

  startBtn.onclick = () => {
    const r=document.querySelector('input[name="selItem"]:checked');
    if(!r){ alert('Select an item first.'); return; }
    const sel=findItemById(r.value);
    if(!sel){ alert('Selected item not found.'); return; }
    modal.style.display = 'none';
    enterMoveMode(sel.bin, sel.item);
    setTimeout(()=>alert('Move ' + sel.item.plate_id + ': click a destination bin, or press Esc to cancel.'), 0);
  };

  // Master summary + "should be here" section.
  const masterInfo = inspection ? inspection.master : null;
  const summaryCounts = inspection ? inspection.summary : {
    current_count: displayed.length, correct_count: 0, wrong_count: 0, unknown_count: 0, expected_count: 0,
  };
  // NEW: read-only YARD ZONE section (functional zone, LP, anchor, protected,
  // conflict, next stage). Sits above the legacy FG Master summary.
  summaryEl.appendChild(renderYardZoneSummary(bin));
  summaryEl.appendChild(renderBinMasterSummary(bin, masterInfo, summaryCounts));

  expectedTbody.innerHTML = '';
  const expectedRows = (inspection && Array.isArray(inspection.expected_live_items)) ? inspection.expected_live_items : [];
  if (!masterInfo || !masterInfo.mapped) {
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 7;
    td.style.cssText = 'font-style:italic;color:var(--text-secondary);text-align:center;padding:12px;';
    td.textContent = (masterInfo && masterInfo.is_cd_working) ? 'CD is a working bay — no permanent customer allocation to compare against.'
      : (masterInfo && masterInfo.is_de_working) ? 'DE is a working bay — no permanent customer allocation to compare against.'
      : 'No fixed FG customer master for this bin.';
    tr.appendChild(td);
    expectedTbody.appendChild(tr);
  } else if (expectedRows.length === 0) {
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 7;
    td.style.cssText = 'font-style:italic;color:var(--text-secondary);text-align:center;padding:12px;';
    td.textContent = "No live material currently matches this bin's assigned customer(s).";
    tr.appendChild(td);
    expectedTbody.appendChild(tr);
  } else {
    expectedRows.forEach(r => {
      const tr = document.createElement('tr');
      tr.appendChild(makeTextCell(expectedStatusLabel(r.status)));
      tr.appendChild(makeTextCell(r.plate_id));
      tr.appendChild(makeTextCell(r.customer));
      tr.appendChild(makeTextCell(r.thickness));
      tr.appendChild(makeTextCell(r.current_bin));
      tr.appendChild(makeTextCell((r.expected_bins || []).length ? r.expected_bins.join(', ') : '—'));
      tr.appendChild(makeTextCell(expectedReasonText(r.status, r.current_bin)));
      if (r.status === 'CANDIDATE') tr.classList.add('fg-row-candidate');
      expectedTbody.appendChild(tr);
    });
  }
}

function findItemById(id){
  for(const bin in assigned_bins){
    const idx = (assigned_bins[bin]||[]).findIndex(x => String(x.plate_id)===String(id));
    if(idx !== -1) return {bin, item: assigned_bins[bin][idx]};
  }
  return null;
}

function buildTooltip(zone, bin){
  const old = zone.querySelector('.tooltip'); if (old) old.remove();
  const tip = document.createElement('div');
  tip.className = 'tooltip';
  
  const cardCSS = 'min-width:260px;max-width:340px;background:var(--surface);border:1px solid var(--surface-border);border-radius:12px;box-shadow:var(--shadow-card);overflow:hidden';
  const headCSS = 'background:linear-gradient(135deg, var(--brand-blue) 0%, var(--brand-blue-2) 100%);color:#fff;font-weight:800;font-size:14px;padding:12px 14px';
  const bodyCSS = 'padding:12px 14px; color:var(--text-primary);';
  const rowCSS  = 'padding:8px 10px;border-bottom:1px solid var(--surface-border);font-size:12px;vertical-align:top;';
  const thCSS   = 'width:42%;text-align:left;color:var(--text-secondary);font-weight:700;' + rowCSS;
  const tdCSS   = rowCSS;
  const btnCSS  = 'border:none;border-radius:8px;padding:8px 12px;font-size:12px;font-weight:700;cursor:pointer;transition:opacity 0.2s';
  const primaryBtn = 'background:#1abc9c;color:#fff;';

  if (EXCLUDED_BINS.has(bin)) {
    const wrap = document.createElement('div');
    wrap.style.cssText = cardCSS;
    const head = document.createElement('div');
    head.style.cssText = headCSS;
    head.textContent = 'Bin ' + bin;
    const body = document.createElement('div');
    body.style.cssText = bodyCSS;
    body.innerHTML = '<div style="display:flex;align-items:center;gap:8px;padding:10px;background:rgba(239,68,68,0.1);border:1px solid rgba(239,68,68,0.3);border-radius:8px;color:#ef4444;"><strong>Non-Storage area</strong></div>';
    wrap.append(head, body);
    tip.appendChild(wrap);
    zone.appendChild(tip);
    return;
  }

  const card = document.createElement('div');
  card.style.cssText = cardCSS;
  const header = document.createElement('div');
  header.style.cssText = headCSS;
  header.textContent = 'Bin ' + bin;
  card.appendChild(header);
  const body = document.createElement('div');
  body.style.cssText = bodyCSS;
  const actions = document.createElement('div');
  actions.style.cssText = 'display:flex;gap:10px;margin-bottom:12px';

  const viewBtn = document.createElement('button');
  viewBtn.textContent = 'View Details';
  viewBtn.style.cssText = btnCSS + ';' + primaryBtn;
  viewBtn.onmouseenter = () => viewBtn.style.opacity = '0.8';
  viewBtn.onmouseleave = () => viewBtn.style.opacity = '1';
  viewBtn.onclick = (ev)=>{ ev.stopPropagation(); openBinInspection(bin); };

  actions.append(viewBtn);
  body.appendChild(actions);
  
  const tbl = document.createElement('table');
  tbl.style.cssText='width:100%;border-collapse:collapse;table-layout:fixed';
  const items = (assigned_bins[bin]||[]);
  
  if(items.length===0){
    const empty = document.createElement('div');
    empty.style.cssText = 'font-style:italic;color:var(--text-secondary);padding:10px 0;font-size:13px;text-align:center;border:1px dashed var(--surface-border);border-radius:8px;';
    empty.textContent = '(no items)';
    body.appendChild(empty);
  } else {
    items.forEach((entry, idx)=>{
      Object.entries(entry).forEach(([k,v])=>{
        if(k==='urgency') return;
        const label=(k==='plate_id')?'Plate/Coil ID':k;
        const tr=document.createElement('tr');
        const th=document.createElement('th');
        const td=document.createElement('td');
        th.style.cssText = thCSS;
        td.style.cssText = tdCSS;
        th.textContent = label;
        td.textContent = (v==null?'':v);
        tr.append(th, td);
        tbl.appendChild(tr);
      });
      if(idx<items.length-1){
        const sep = document.createElement('tr');
        const cell = document.createElement('td');
        cell.colSpan = 2;
        cell.style.cssText = 'padding:6px 0';
        cell.innerHTML = '<hr style="border:none;border-top:2px dotted var(--surface-border)">';
        sep.appendChild(cell);
        tbl.appendChild(sep);
      }
    });
    body.appendChild(tbl);
  }

  // Additive PROPOSED FG MASTER section. Never replaces the live table above.
  const masterSection = buildMasterTooltipSection(bin, items);
  if (masterSection) body.appendChild(masterSection);

  card.appendChild(body);
  tip.appendChild(card);
  zone.appendChild(tip);
}

async function fetchExclusions() {
  const res = await fetch('/api/bins', { credentials: 'same-origin' });
  const data = await res.json();
  EXCLUDED_BINS = new Set((data && data.excluded_bins) ? data.excluded_bins : []);
}

function persistGeometryToLocalStorage(){
  try { localStorage.setItem('BIN_GEOMETRY_V1', JSON.stringify(window.__BIN_SIZE_MAP || {})); }
  catch (e) {}
}

function hexToRgba(hex, alpha) {
  if (hex.length === 4) {
    hex = '#' + hex[1] + hex[1] + hex[2] + hex[2] + hex[3] + hex[3];
  }
  let r = parseInt(hex.slice(1, 3), 16),
      g = parseInt(hex.slice(3, 5), 16),
      b = parseInt(hex.slice(5, 7), 16);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

const BIN_TYPE_COLORS = {
  "WIP": "#fbbf24", 
  "FG": "#4ade80", 
  "MIX PLATE": "#c084fc", 
  "PSFS": "#f472b6", 
  "RAIL LINE": "#94a3b8", 
  "LOADING POINT": "#f87171", 
  "FG ROAD": "#cbd5e1",
  "ROLLER": "#60a5fa", 
  "SLAB": "#f97316", 
  "PANEL": "#34d399", 
  "LEVELLING": "#a78bfa", 
  "TPI LOCATION": "#fb7185", 
  "BOTTOM STAND": "#a3e635", 
  "DEFECTIVE": "#dc2626", 
  "DUST DRUM": "#d97706", 
  "FABRICATION WORK": "#2563eb", 
  "H.FG.D.": "#059669", 
  "SCALE BOX": "#0284c7", 
  "WOODEN BOX": "#78350f", 
  "SCRAPBOX": "#475569", 
  "BEAM WELDING": "#facc15", 
  "Trailer Loading Point": "#ef4444", 
  "Scrap": "#334155", 
  "Wood": "#b45309", 
  "Plasma Cutting M/c": "#e879f9", 
  "Scale Pit": "#0ea5e9"
};

/* Filter logic */
function setupFilters() {
  const lpSelect = document.getElementById('lpSelect');
  const lpResetBtn = document.getElementById('lpResetBtn');
  const binTypeSelect = document.getElementById('binTypeSelect');
  const binTypeResetBtn = document.getElementById('binTypeResetBtn');

  if (!lpSelect || !lpResetBtn || !binTypeSelect || !binTypeResetBtn) return;

  // NEW Yard Zone model: ONLY LP3 / LP7 / LP9 / LP11 / LP12 are active dispatch
  // loading points. LP1 / LP2 / LP4 are retired from the dispatch selector
  // (their areas are WIP / Segregation now). The physical LP objects stay in
  // the drawing and backend constants are untouched.
  const RETIRED_LP_KEYS = ['LP1', 'LP2', 'LP4'];
  Array.from(lpSelect.options).forEach(opt => {
    if (RETIRED_LP_KEYS.includes(String(opt.value).trim().toUpperCase())) opt.remove();
  });

  // Static FALLBACK territories, used only if /api/yard-zone-master could not
  // be loaded. When the zone master is available it is the single source of
  // truth (see applyLpHighlight), so no conflicting mapping is kept here.
  const LOADING_POINTS = {
    "LP3":  { prefix: "EF",    startCol: 55, endCol: 67, rows: ["A","B","C","D","E","F","G"] },
    "LP7":  { prefix: "DE",    startCol: 66, endCol: 67, rows: ["A","B","C","D","E","F","G"] },
    "LP9":  { prefix: "AC",    startCol: 62, endCol: 67, rows: ["A","B","C","D","E","F","G"] },
    "LP11": { prefix: "CTLDE", startCol: 14, endCol: 17, rows: ["A","B","C","D","E","F"] },
    "LP12": { prefix: "CTLCD", startCol: 14, endCol: 17, rows: ["A","B","C","D","E","F"] }
  };

  function applyLpHighlight(lpKey) {
    document.querySelectorAll('.zone.highlight-orange').forEach(el => el.classList.remove('highlight-orange'));
    if (!lpKey) return;
    const useZoneMaster = YZ_BY_BIN.size > 0 && (YZ_DATA.active_lps || []).includes(lpKey);
    const rule = LOADING_POINTS[lpKey];
    if (!useZoneMaster && !rule) return;

    if (useZoneMaster) {
      document.querySelectorAll('.zone').forEach(el => {
        const rec = YZ_BY_BIN.get(el.dataset.bin || '');
        if (rec && rec.zone === 'DISPATCH' && rec.assigned_lp === lpKey) el.classList.add('highlight-orange');
      });
      return;
    }

    const targetBins = new Set();
    if (!rule.startsWith) {
      for (let c = rule.startCol; c <= rule.endCol; c++) {
        rule.rows.forEach(r => targetBins.add(`${rule.prefix}${c}${r}`));
      }
      if (rule.extra) rule.extra.forEach(b => targetBins.add(b));
    }

    document.querySelectorAll('.zone').forEach(el => {
      const bin = el.dataset.bin || "";
      if (!bin) return;
      if (rule.startsWith) {
        if (bin.startsWith(rule.startsWith)) el.classList.add('highlight-orange');
      } else {
        if (targetBins.has(bin)) el.classList.add('highlight-orange');
      }
    });
  }

  function applyBinTypeHighlight(typeKey) {
    document.querySelectorAll('.zone.highlight-type').forEach(el => {
      el.classList.remove('highlight-type');
      el.style.removeProperty('--hl-color');
      el.style.removeProperty('--hl-bg');
    });
    if (!typeKey) return;
    
    const color = BIN_TYPE_COLORS[typeKey] || '#3b82f6';
    const bgColor = hexToRgba(color, 0.65);

    document.querySelectorAll('.zone').forEach(el => {
      if (el.dataset.binType === typeKey) {
        el.style.setProperty('--hl-color', color);
        el.style.setProperty('--hl-bg', bgColor);
        el.classList.add('highlight-type');
      }
    });
  }

  lpSelect.addEventListener('change', (e) => {
    binTypeSelect.value = "";
    applyBinTypeHighlight(""); 
    applyLpHighlight(e.target.value);
  });

  lpResetBtn.addEventListener('click', () => {
    lpSelect.value = "";
    applyLpHighlight("");
  });

  binTypeSelect.addEventListener('change', (e) => {
    lpSelect.value = "";
    applyLpHighlight(""); 
    applyBinTypeHighlight(e.target.value);
  });

  binTypeResetBtn.addEventListener('click', () => {
    binTypeSelect.value = "";
    applyBinTypeHighlight("");
  });
}

/* ============================================================
   FROZEN PROPOSED FG CUSTOMER-BIN MASTER MAPPING (EF / AC overlay)
   ------------------------------------------------------------
   Purely additive read-only layer over the existing rendered yard.
   Joins to the physical yard through the existing `data-bin`
   attribute only. Never mutates LAYOUT_FROM_FLASK, `assigned_bins`,
   or any base zone class (.zone/.FG/.WIP/highlight-orange/highlight-type).
============================================================ */
let FG_MASTER = null;
let FG_MASTER_MODE = 'live';
let MASTER_BY_BIN = new Map();      // bin -> {route, customers[], allocation_type, dedicated_locked, ...}
let MASTER_BINS_BY_CUSTOMER = new Map(); // normalized customer -> Set(bin)
let FG_SHOW_DEDICATED_ONLY = false;
let FG_SHOW_SHARED_ONLY = false;
let FG_SELECTED_CUSTOMER = '';
let MASTER_BINS_BY_SOLD_TO_ID = new Map();  // sold_to_id -> Set(bin)
let MASTER_BINS_BY_SHIP_TO_ID = new Map();  // ship_to_id -> Set(bin)

function normalizeCustomerName(value) {
  return String(value || '').trim().replace(/\s+/g, ' ').toUpperCase();
}

// Conservative ID normalizer: preserves alphanumeric IDs like "JSPL-1613",
// never coerces to a number, never strips letters/hyphens.
function normalizeCustomerId(value) {
  if (value === null || value === undefined) return '';
  const s = String(value).trim();
  return s;
}

function isCdWorkingBin(bin) {
  return /^CD/i.test(String(bin || ''));
}

function isDeWorkingBin(bin) {
  return /^DE/i.test(String(bin || ''));
}

function getMasterForBin(bin) {
  return MASTER_BY_BIN.get(String(bin || '').toUpperCase()) || null;
}

function getMasterBinsForCustomer(customer) {
  const key = normalizeCustomerName(customer);
  if (!key) return [];
  return Array.from(MASTER_BINS_BY_CUSTOMER.get(key) || []);
}

function getLiveCustomersForBin(bin) {
  return (assigned_bins[bin] || [])
    .map(it => it.customer)
    .filter(Boolean);
}

function getLiveBinsForCustomer(customer) {
  const key = normalizeCustomerName(customer);
  if (!key) return [];
  // Pull in any master customer records sharing this name so ID-aware
  // matching (where live items happen to carry IDs) also works here.
  const masterRecords = [];
  MASTER_BY_BIN.forEach(entry => {
    (entry.customers || []).forEach(c => {
      if (normalizeCustomerName(c.sold_to_customer) === key || normalizeCustomerName(c.ship_to_customer) === key) {
        masterRecords.push(c);
      }
    });
  });
  const out = [];
  for (const bin in assigned_bins) {
    const hit = (assigned_bins[bin] || []).some(it => {
      const identity = getLiveCustomerIdentity(it);
      if (identity.normalizedCustomerName === key) return true;
      return masterRecords.some(c => masterCustomerMatchesItem(c, identity));
    });
    if (hit) out.push(bin);
  }
  return out;
}

/* ---------- centralized identity matching (ID-first, exact-name fallback) ----------
   Live plate/coil records currently expose only a plain "customer" name field
   (see the Assign form and the bin-modal table: Type/Plate.Coil ID/Customer/
   Grade/Length/Pieces/Status -- no Sold-to/Ship-to ID column). If the backend
   ever starts including identity IDs on live items, these opportunistic key
   checks pick them up automatically with zero further change; until then this
   safely falls back to exact normalized customer name, as required. */
function getLiveCustomerIdentity(item) {
  item = item || {};
  const soldToId = normalizeCustomerId(
    item.sold_to_id ?? item.soldToId ?? item.SoldToID ?? item.sold_to ?? null
  );
  const shipToId = normalizeCustomerId(
    item.ship_to_id ?? item.shipToId ?? item.ShipToID ?? item.ship_to ?? null
  );
  const customerName = (item.customer ?? item.Customer ?? '').toString().trim();
  return {
    soldToId,
    shipToId,
    customerName,
    normalizedCustomerName: normalizeCustomerName(customerName),
  };
}

// masterCustomer: one entry from entry.customers[] (has sold_to_id, sold_to_customer,
// ship_to_id, ship_to_customer). itemIdentity: from getLiveCustomerIdentity().
// Hierarchy: Sold-to ID exact match > Ship-to ID exact match > exact normalized name.
// No fuzzy/substring/startsWith matching, ever.
function masterCustomerMatchesItem(masterCustomer, itemIdentity) {
  if (!masterCustomer || !itemIdentity) return false;
  const mSoldToId = normalizeCustomerId(masterCustomer.sold_to_id);
  const mShipToId = normalizeCustomerId(masterCustomer.ship_to_id);

  if (itemIdentity.soldToId && mSoldToId && itemIdentity.soldToId === mSoldToId) return true;
  if (itemIdentity.shipToId && mShipToId && itemIdentity.shipToId === mShipToId) return true;

  if (!itemIdentity.normalizedCustomerName) return false;
  const mSoldName = normalizeCustomerName(masterCustomer.sold_to_customer);
  const mShipName = normalizeCustomerName(masterCustomer.ship_to_customer);
  return itemIdentity.normalizedCustomerName === mSoldName
      || itemIdentity.normalizedCustomerName === mShipName;
}

// 'EF' for <40mm, 'AC' for >=40mm, or null if thickness is unavailable/invalid.
// Never invents a route when thickness can't be determined.
function getExpectedRouteForThickness(thickness) {
  const t = Number(thickness);
  if (thickness === null || thickness === undefined || thickness === '' || !Number.isFinite(t)) return null;
  return t < 40 ? 'EF' : 'AC';
}

function getRouteForBin(bin) {
  const b = String(bin || '').toUpperCase();
  if (b.startsWith('EF')) return 'EF';
  if (b.startsWith('AC')) return 'AC';
  if (b.startsWith('CD')) return 'CD';
  return null;
}

// All EF/AC master bins whose customer list matches this identity, optionally
// filtered to one route. A customer can legitimately have several valid bins.
function getMasterBinsForItemIdentity(identity, route) {
  const out = [];
  MASTER_BY_BIN.forEach((entry, bin) => {
    if (route && entry.route !== route) return;
    if ((entry.customers || []).some(c => masterCustomerMatchesItem(c, identity))) out.push(bin);
  });
  return out.sort();
}

function rebuildAllTooltips() {
  qa('.zone').forEach(zoneEl => {
    const bin = zoneEl.dataset.bin || '';
    if (bin && !EXCLUDED_BINS.has(bin)) buildTooltip(zoneEl, bin);
  });
}

// Re-apply whatever FG Master view is currently selected (used after master
// data finishes loading, and after tooltip rebuilds triggered by mode changes).
function reapplyCurrentMasterMode() {
  if (FG_MASTER_MODE === 'master') {
    applyMasterOverlay();
    applyDedicatedSharedFilter();
  } else if (FG_MASTER_MODE === 'variance') {
    applyVarianceView();
  } else if (FG_MASTER_MODE === 'customer' && FG_SELECTED_CUSTOMER) {
    applyCustomerMasterView(FG_SELECTED_CUSTOMER);
  }
}

async function loadFgMaster() {
  const statusEl = q('#fgMasterStatus');
  try {
    const res = await fetch('/api/fg-bin-master', { credentials: 'same-origin' });
    if (!res.ok) throw new Error('API returned ' + res.status);
    const data = await res.json();
    FG_MASTER = data;

    MASTER_BY_BIN = new Map();
    MASTER_BINS_BY_CUSTOMER = new Map();
    MASTER_BINS_BY_SOLD_TO_ID = new Map();
    MASTER_BINS_BY_SHIP_TO_ID = new Map();
    const customerNames = new Set();

    ['EF', 'AC'].forEach(route => {
      const bins = (data.routes && data.routes[route] && data.routes[route].bins) || {};
      Object.entries(bins).forEach(([bin, entry]) => {
        const binUpper = bin.toUpperCase();
        MASTER_BY_BIN.set(binUpper, entry);
        (entry.customers || []).forEach(c => {
          [c.sold_to_customer, c.ship_to_customer].forEach(name => {
            if (!name) return;
            customerNames.add(name.trim());
            const key = normalizeCustomerName(name);
            if (!MASTER_BINS_BY_CUSTOMER.has(key)) MASTER_BINS_BY_CUSTOMER.set(key, new Set());
            MASTER_BINS_BY_CUSTOMER.get(key).add(binUpper);
          });
          const soldId = normalizeCustomerId(c.sold_to_id);
          if (soldId) {
            if (!MASTER_BINS_BY_SOLD_TO_ID.has(soldId)) MASTER_BINS_BY_SOLD_TO_ID.set(soldId, new Set());
            MASTER_BINS_BY_SOLD_TO_ID.get(soldId).add(binUpper);
          }
          const shipId = normalizeCustomerId(c.ship_to_id);
          if (shipId) {
            if (!MASTER_BINS_BY_SHIP_TO_ID.has(shipId)) MASTER_BINS_BY_SHIP_TO_ID.set(shipId, new Set());
            MASTER_BINS_BY_SHIP_TO_ID.get(shipId).add(binUpper);
          }
        });
      });
    });

    const list = q('#fgCustomerList');
    if (list) {
      list.innerHTML = '';
      Array.from(customerNames).sort().forEach(name => {
        const opt = document.createElement('option');
        opt.value = name;
        list.appendChild(opt);
      });
    }

    if (statusEl) {
      statusEl.textContent = data.status === 'FROZEN_PROPOSED'
        ? `FG Master ${data.revision} loaded (${MASTER_BY_BIN.size} bins).`
        : 'FG Master not yet frozen.';
    }

    // Persistent dedicated/shared classification is independent of the
    // FG Master View mode and must be visible immediately, including in
    // Live Yard mode.
    applyPersistentMasterClassification();

    // Tooltips built during page init ran before this data existed, so the
    // PROPOSED FG MASTER section was missing from the very first hover.
    // Rebuild once now that the lookup maps are complete, then reapply
    // whatever master view mode is currently selected.
    rebuildAllTooltips();
    reapplyCurrentMasterMode();
  } catch (e) {
    showFgMasterWarning('FG Master mapping unavailable. Live Yard remains available.');
    throw e;
  }
}

function showFgMasterWarning(msg) {
  const statusEl = q('#fgMasterStatus');
  if (statusEl) statusEl.textContent = msg;
}

/* ---------- persistent dedicated/shared classification ----------
   Independent of FG_MASTER_MODE: applied once master data loads and never
   touched by clearMasterOverlay() / any reset handler, so the operator can
   always immediately see which bins are Dedicated/Locked vs Shared, even
   in Live Yard mode. */
function applyPersistentMasterClassification() {
  qa('.zone').forEach(zoneEl => {
    zoneEl.classList.remove('master-persistent-dedicated', 'master-persistent-shared');
    const oldBadge = zoneEl.querySelector('.master-persistent-badge');
    if (oldBadge) oldBadge.remove();

    const bin = zoneEl.dataset.bin || '';
    if (!bin) return;
    const entry = getMasterForBin(bin);
    if (!entry) return;

    const badge = document.createElement('span');
    badge.className = 'master-persistent-badge';
    if (entry.dedicated_locked) {
      zoneEl.classList.add('master-persistent-dedicated');
      badge.classList.add('dedicated');
      badge.textContent = '🔒';
    } else {
      zoneEl.classList.add('master-persistent-shared');
      badge.classList.add('shared');
      badge.textContent = 'S';
    }
    zoneEl.appendChild(badge);
  });
}

/* ---------- overlay clear / apply ---------- */
function clearMasterBadges() {
  qa('.zone .master-badge').forEach(el => el.remove());
}

function clearMasterOverlay() {
  qa('.zone').forEach(z => {
    z.classList.remove(
      'master-shared', 'master-dedicated', 'master-working-cd',
      'master-correct', 'master-mixed', 'master-wrong', 'master-empty',
      'master-customer-target', 'master-customer-current', 'master-dimmed'
    );
  });
  clearMasterBadges();
}

function addMasterBadge(zoneEl, text) {
  const badge = document.createElement('span');
  badge.className = 'master-badge';
  badge.textContent = text;
  zoneEl.appendChild(badge);
}

function updateMasterBadges() {
  clearMasterBadges();
  qa('.zone').forEach(zoneEl => {
    const bin = zoneEl.dataset.bin || '';
    if (!bin) return;
    const entry = getMasterForBin(bin);
    if (entry) {
      const tag = entry.dedicated_locked ? 'D' : 'S';
      addMasterBadge(zoneEl, `${entry.customer_count}C · ${tag}`);
    } else if (isCdWorkingBin(bin)) {
      addMasterBadge(zoneEl, 'WORKING');
    }
  });
}

function applyMasterOverlay() {
  qa('.zone').forEach(zoneEl => {
    const bin = zoneEl.dataset.bin || '';
    if (!bin) return;
    const entry = getMasterForBin(bin);
    if (entry) {
      zoneEl.classList.add(entry.dedicated_locked ? 'master-dedicated' : 'master-shared');
    } else if (isCdWorkingBin(bin)) {
      zoneEl.classList.add('master-working-cd');
    }
  });
  updateMasterBadges();
}

/* ---------- compliance / variance ---------- */
// Single source of truth for bin compliance. Uses ID-first / exact-name
// identity matching and never counts unknown identity as automatically correct.
function computeBinComplianceDetail(bin) {
  const entry = getMasterForBin(bin);
  if (!entry) return null; // not a mapped EF/AC master bin

  const items = (assigned_bins[bin] || []);
  if (items.length === 0) return { status: 'EMPTY', matched: 0, unmatched: 0, unknown: 0, total: 0 };

  let matched = 0, unmatched = 0, unknown = 0;
  items.forEach(item => {
    const identity = getLiveCustomerIdentity(item);
    const hasIdentity = !!(identity.soldToId || identity.shipToId || identity.normalizedCustomerName);
    if (!hasIdentity) { unknown++; return; }
    const isMatch = (entry.customers || []).some(c => masterCustomerMatchesItem(c, identity));
    if (isMatch) matched++; else unmatched++;
  });

  let status;
  if (matched > 0 && unmatched === 0 && unknown === 0) status = 'CORRECT';
  else if (matched === 0 && unmatched === 0 && unknown > 0) status = 'UNKNOWN';
  else if (matched === 0 && unmatched > 0) status = 'WRONG';
  else status = 'MIXED'; // matched>0 with some unmatched/unknown mixed in

  return { status, matched, unmatched, unknown, total: items.length };
}

function calculateBinCompliance(bin) {
  const detail = computeBinComplianceDetail(bin);
  return detail ? detail.status : null;
}

function applyVarianceView() {
  const counts = { CORRECT: 0, MIXED: 0, WRONG: 0, EMPTY: 0, UNKNOWN: 0 };
  qa('.zone').forEach(zoneEl => {
    const bin = zoneEl.dataset.bin || '';
    if (!bin) return;
    const entry = getMasterForBin(bin);
    if (entry) {
      const detail = computeBinComplianceDetail(bin);
      if (detail && detail.status !== 'UNKNOWN') {
        zoneEl.classList.add('master-' + detail.status.toLowerCase());
        counts[detail.status] = (counts[detail.status] || 0) + 1;
      }
    } else if (isCdWorkingBin(bin)) {
      zoneEl.classList.add('master-working-cd');
    }
  });
  updateMasterBadges();
  renderFgLegend('variance', counts);
}

function refreshMasterComplianceForBins(bins) {
  if (FG_MASTER_MODE !== 'variance' || !FG_MASTER) return;
  (bins || []).forEach(bin => {
    if (!bin) return;
    const zoneEl = q('.zone[data-bin="' + bin + '"]');
    if (!zoneEl) return;
    zoneEl.classList.remove('master-correct', 'master-mixed', 'master-wrong', 'master-empty');
    const detail = computeBinComplianceDetail(bin);
    if (detail && detail.status !== 'UNKNOWN') zoneEl.classList.add('master-' + detail.status.toLowerCase());
  });
}

/* ---------- customer search view ---------- */
function applyCustomerMasterView(customerName) {
  FG_SELECTED_CUSTOMER = customerName || '';
  const proposedBins = new Set(getMasterBinsForCustomer(customerName));
  const currentBins = new Set(getLiveBinsForCustomer(customerName));

  qa('.zone').forEach(zoneEl => {
    const bin = zoneEl.dataset.bin || '';
    if (!bin) return;
    const isMasterBin = MASTER_BY_BIN.has(bin);
    if (!customerName) {
      zoneEl.classList.remove('master-dimmed');
    } else if (proposedBins.has(bin) || currentBins.has(bin)) {
      zoneEl.classList.remove('master-dimmed');
    } else if (isMasterBin) {
      zoneEl.classList.add('master-dimmed');
    }
    zoneEl.classList.toggle('master-customer-target', proposedBins.has(bin));
    zoneEl.classList.toggle('master-customer-current', currentBins.has(bin) && !proposedBins.has(bin));
  });

  renderFgLegend('customer', { proposed: proposedBins.size, current: currentBins.size });
}

/* ---------- dedicated / shared quick filters (within Proposed Master mode) ---------- */
function applyDedicatedSharedFilter() {
  qa('.zone').forEach(zoneEl => {
    const bin = zoneEl.dataset.bin || '';
    const entry = getMasterForBin(bin);
    if (!entry) return;
    let dim = false;
    if (FG_SHOW_DEDICATED_ONLY && !entry.dedicated_locked) dim = true;
    if (FG_SHOW_SHARED_ONLY && entry.dedicated_locked) dim = true;
    zoneEl.classList.toggle('master-dimmed', dim);
  });
}

function showDedicatedBins() {
  FG_SHOW_DEDICATED_ONLY = !FG_SHOW_DEDICATED_ONLY;
  if (FG_SHOW_DEDICATED_ONLY) FG_SHOW_SHARED_ONLY = false;
  q('#fgShowDedicatedBtn').classList.toggle('active', FG_SHOW_DEDICATED_ONLY);
  q('#fgShowSharedBtn').classList.remove('active');
  applyDedicatedSharedFilter();
}

function showSharedBins() {
  FG_SHOW_SHARED_ONLY = !FG_SHOW_SHARED_ONLY;
  if (FG_SHOW_SHARED_ONLY) FG_SHOW_DEDICATED_ONLY = false;
  q('#fgShowSharedBtn').classList.toggle('active', FG_SHOW_SHARED_ONLY);
  q('#fgShowDedicatedBtn').classList.remove('active');
  applyDedicatedSharedFilter();
}

/* ---------- legend ---------- */
function renderFgLegend(mode, counts) {
  const el = q('#fgMasterLegend');
  if (!el) return;
  if (mode === 'live') { el.style.display = 'none'; el.innerHTML = ''; return; }

  let html = '<span class="fg-legend-title">FG MASTER ' + (FG_MASTER ? FG_MASTER.revision : '') + ' — FROZEN</span>';
  if (mode === 'master') {
    html += swatch('#6366f1', 'Shared') + swatch('#a855f7', 'Dedicated') + swatch('#38bdf8', 'CD Working Bay');
  } else if (mode === 'variance') {
    html += swatch('#22c55e', 'Correct: ' + (counts.CORRECT || 0))
          + swatch('#f59e0b', 'Mixed: ' + (counts.MIXED || 0))
          + swatch('#ef4444', 'Wrong: ' + (counts.WRONG || 0))
          + swatch('#9ca3af', 'Empty: ' + (counts.EMPTY || 0));
  } else if (mode === 'customer') {
    html += swatch('#ec4899', 'Proposed bin(s): ' + (counts.proposed || 0))
          + swatch('#0ea5e9', 'Current live bin(s): ' + (counts.current || 0));
  }
  el.innerHTML = html;
  el.style.display = 'flex';
}

function swatch(color, label) {
  return '<span class="fg-legend-item"><span class="fg-swatch" style="background:' + color + '"></span>' + label + '</span>';
}

/* ---------- tooltip extension (additive) ---------- */
function buildMasterTooltipSection(bin, liveItems) {
  const entry = getMasterForBin(bin);
  const cdWorking = isCdWorkingBin(bin);
  if (!entry && !cdWorking) return null;

  const wrap = document.createElement('div');
  wrap.style.cssText = 'margin-top:12px;padding-top:10px;border-top:2px dotted var(--surface-border);';

  const title = document.createElement('div');
  title.style.cssText = 'font-weight:800;font-size:11px;letter-spacing:.4px;color:var(--text-secondary);margin-bottom:6px;';
  title.textContent = 'PROPOSED FG MASTER';
  wrap.appendChild(title);

  if (cdWorking && !entry) {
    const box = document.createElement('div');
    box.style.cssText = 'font-size:12px;padding:8px;border-radius:8px;background:rgba(56,189,248,0.12);border:1px solid rgba(56,189,248,0.35);';
    box.innerHTML = '<strong>WORKING BAY — NO PERMANENT CUSTOMER ALLOCATION</strong><br>' +
      'Normalising / Levelling working route.<br>After completion: &lt;40&nbsp;mm → EF Master, ≥40&nbsp;mm → AC Master.';
    wrap.appendChild(box);
    return wrap;
  }

  const lines = document.createElement('div');
  lines.style.cssText = 'font-size:12px;line-height:1.6;';
  const revision = FG_MASTER ? FG_MASTER.revision : 'REV-1';
  let html = '';
  if (entry.dedicated_locked) html += '<div>🔒 <strong>DEDICATED MASTER BIN</strong></div>';
  html += `<div><strong>Route:</strong> ${entry.route} ${entry.route === 'EF' ? '(&lt;40 mm)' : '(&ge;40 mm)'}</div>`;
  html += `<div><strong>Revision:</strong> ${revision}</div>`;
  html += `<div><strong>Allocation:</strong> ${entry.dedicated_locked ? 'Dedicated' : 'Shared'}</div>`;
  html += `<div><strong>Customers:</strong> ${entry.customer_count}</div>`;
  html += `<div><strong>Estimated Demand:</strong> ${Number(entry.estimated_demand_t || 0).toLocaleString(undefined,{maximumFractionDigits:2})} T</div>`;
  const names = (entry.customers || []).map(c => c.sold_to_customer || c.ship_to_customer).filter(Boolean);
  if (names.length) {
    html += '<div style="margin-top:4px;"><strong>Assigned Customers:</strong><br>' +
      names.map(n => '• ' + n).join('<br>') + '</div>';
  }
  lines.innerHTML = html;
  wrap.appendChild(lines);

  // Live-vs-master compliance summary
  const detail = computeBinComplianceDetail(bin);
  if (detail) {
    const live = document.createElement('div');
    live.style.cssText = 'font-size:12px;line-height:1.6;margin-top:8px;padding-top:8px;border-top:1px dotted var(--surface-border);';
    let liveHtml = `<div style="font-weight:800;font-size:11px;letter-spacing:.4px;color:var(--text-secondary);margin-bottom:4px;">LIVE YARD — ${detail.status}</div>`;
    liveHtml += `<div>Matching items/customers: ${detail.matched}</div>`;
    liveHtml += `<div>Non-master items/customers: ${detail.unmatched}</div>`;
    if (detail.unknown > 0) liveHtml += `<div>Unknown identity: ${detail.unknown}</div>`;
    live.innerHTML = liveHtml;
    wrap.appendChild(live);
  }

  return wrap;
}

/* ---------- mode switching ---------- */
function setFgMasterMode(mode) {
  FG_MASTER_MODE = mode;
  clearMasterOverlay();

  const searchInput = q('#fgCustomerSearch');
  const isCustomerMode = mode === 'customer';
  if (searchInput) {
    searchInput.disabled = !isCustomerMode;
    if (!isCustomerMode) searchInput.value = '';
  }
  if (!isCustomerMode) FG_SELECTED_CUSTOMER = '';

  if (mode === 'live') {
    renderFgLegend('live', {});
  } else if (mode === 'master') {
    applyMasterOverlay();
    applyDedicatedSharedFilter();
    renderFgLegend('master', {});
  } else if (mode === 'variance') {
    applyVarianceView();
  } else if (mode === 'customer') {
    renderFgLegend('customer', { proposed: 0, current: 0 });
    if (FG_SELECTED_CUSTOMER) applyCustomerMasterView(FG_SELECTED_CUSTOMER);
  }

  // Re-apply live tooltips so the additive PROPOSED FG MASTER section reflects the new mode.
  rebuildAllTooltips();
}

function resetMasterView() {
  const viewSelect = q('#fgMasterView');
  if (viewSelect) viewSelect.value = 'live';
  const searchInput = q('#fgCustomerSearch');
  if (searchInput) { searchInput.value = ''; searchInput.disabled = true; }
  FG_SHOW_DEDICATED_ONLY = false;
  FG_SHOW_SHARED_ONLY = false;
  const dedBtn = q('#fgShowDedicatedBtn'); if (dedBtn) dedBtn.classList.remove('active');
  const shrBtn = q('#fgShowSharedBtn'); if (shrBtn) shrBtn.classList.remove('active');
  setFgMasterMode('live');
}

async function generateFgMasterReport() {
  const btn = q('#fgGenerateReportBtn');
  const status = q('#fgReportStatus');
  if (btn) btn.disabled = true;
  if (status) { status.textContent = 'Generating Excel...'; status.className = 'fg-report-status working'; }
  try {
    const res = await fetch('/api/fg-master-report/download', { credentials:'same-origin' });
    if (!res.ok) {
      let detail = 'Report generation failed (' + res.status + ')';
      try { const j = await res.json(); detail = j.detail || j.error || detail; } catch(e) {}
      throw new Error(detail);
    }
    const blob = await res.blob();
    const cd = res.headers.get('Content-Disposition') || '';
    const m = cd.match(/filename\*?=(?:UTF-8''|")?([^";]+)/i);
    const filename = m ? decodeURIComponent(m[1].replace(/"/g,'')) : 'Yard_to_Dispatch_Zone_Plan.xlsx';
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = filename; document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1500);
    if (status) { status.textContent = 'Excel generated.'; status.className = 'fg-report-status ok'; }
  } catch (err) {
    if (status) { status.textContent = err.message || 'Report generation failed.'; status.className = 'fg-report-status error'; }
    alert(err.message || 'Dispatch movement plan generation failed.');
  } finally { if (btn) btn.disabled = false; }
}

async function sendFgMasterWhatsappReport() {
  const btn = q('#fgSendWhatsappBtn');
  const status = q('#fgReportStatus');
  if (!confirm('Generate the latest Yard to Dispatch Zone Movement Plan and send it to the existing Plate Mill Yard Management WhatsApp program?')) return;
  if (btn) btn.disabled = true;
  if (status) { status.textContent = 'Generating and sending...'; status.className = 'fg-report-status working'; }
  try {
    const res = await fetch('/api/fg-master-report/send-whatsapp', { method:'POST', credentials:'same-origin', headers:{'X-Requested-With':'fetch'} });
    let data = {};
    try { data = await res.json(); } catch(e) {}
    if (!res.ok || !data.ok) throw new Error(data.error || data.detail || ('WhatsApp send failed (' + res.status + ')'));
    const s = data.summary || {};
    if (status) { status.textContent = 'WhatsApp sent: ' + (s.eligible_t ?? 0) + ' T eligible, ' + (s.move_now_t ?? 0) + ' T to move, ' + (s.staging_bins_used ?? 0) + ' staging bins.'; status.className = 'fg-report-status ok'; }
    alert('Dispatch Staging Movement Plan sent successfully.\n\nEligible: ' + (s.eligible_t ?? '-') + ' T\nAllocated: ' + (s.allocated_t ?? '-') + ' T\nTO MOVE: ' + (s.move_now_t ?? '-') + ' T\nAlready staged / keep: ' + (s.already_staged_t ?? '-') + ' T\nStaging bins used: ' + (s.staging_bins_used ?? '-'));
  } catch (err) {
    if (status) { status.textContent = err.message || 'WhatsApp send failed.'; status.className = 'fg-report-status error'; }
    alert(err.message || 'WhatsApp send failed.');
  } finally { if (btn) btn.disabled = false; }
}

function setupFgMasterControls() {
  const viewSelect = q('#fgMasterView');
  const searchInput = q('#fgCustomerSearch');
  const dedBtn = q('#fgShowDedicatedBtn');
  const shrBtn = q('#fgShowSharedBtn');
  const resetBtn = q('#fgMasterResetBtn');
  const reportBtn = q('#fgGenerateReportBtn');
  const whatsappBtn = q('#fgSendWhatsappBtn');
  if (!viewSelect) return;

  viewSelect.addEventListener('change', (e) => setFgMasterMode(e.target.value));

  if (searchInput) {
    searchInput.addEventListener('change', (e) => {
      if (FG_MASTER_MODE !== 'customer') return;
      applyCustomerMasterView(e.target.value.trim());
    });
  }
  if (dedBtn) dedBtn.addEventListener('click', showDedicatedBins);
  if (shrBtn) shrBtn.addEventListener('click', showSharedBins);
  if (resetBtn) resetBtn.addEventListener('click', resetMasterView);
  if (reportBtn) reportBtn.addEventListener('click', generateFgMasterReport);
  if (whatsappBtn) whatsappBtn.addEventListener('click', sendFgMasterWhatsappReport);

  // FG Master View starts on Live Yard: the existing page must look and
  // behave exactly as before until an operator opts in.
  renderFgLegend('live', {});
}

/* ============================================================
   PRE-MOVE FG MASTER VALIDATION
   ------------------------------------------------------------
   Warning-only. Never blocks an operational move -- the operator can
   always Continue / Override. Never writes anything back into the
   frozen master; only the existing /move request is ever issued.
============================================================ */
const FG_WARNING_PRIORITY = {
  DEDICATED_BIN_CONFLICT: 0,
  ROUTE_MISMATCH: 1,
  WRONG_MASTER_BIN: 2,
  THICKNESS_UNAVAILABLE: 3,
  CD_WORKING_ROUTE: 4,
};

function validateFgMasterMove(item, fromBin, toBin) {
  const warnings = [];
  if (!FG_MASTER) return { ok: true, warnings, identity: getLiveCustomerIdentity(item) };

  const identity = getLiveCustomerIdentity(item);
  const hasIdentity = !!(identity.soldToId || identity.shipToId || identity.normalizedCustomerName);
  const destRoute = getRouteForBin(toBin);
  const destEntry = getMasterForBin(toBin);
  const thickness = (item && item.thickness !== undefined && item.thickness !== null && item.thickness !== '')
    ? Number(item.thickness) : null;
  const expectedRoute = getExpectedRouteForThickness(thickness);

  // A) Dedicated / locked bin conflict.
  if (destEntry && destEntry.dedicated_locked) {
    const isReserved = (destEntry.customers || []).some(c => masterCustomerMatchesItem(c, identity));
    if (!isReserved) {
      const reservedFor = Array.from(new Set(
        (destEntry.customers || []).map(c => c.sold_to_customer || c.ship_to_customer).filter(Boolean)
      ));
      warnings.push({
        type: 'DEDICATED_BIN_CONFLICT', severity: 'warning',
        destination: toBin, reservedFor,
        selectedCustomer: identity.customerName || '(unknown identity)',
        identityUnknown: !hasIdentity,
      });
    }
  }

  // B) Thickness / route mismatch (EF/AC only -- CD is handled separately as informational).
  if (expectedRoute && (destRoute === 'EF' || destRoute === 'AC') && destRoute !== expectedRoute) {
    warnings.push({
      type: 'ROUTE_MISMATCH', severity: 'warning',
      thickness, expectedRoute, destRoute, destination: toBin,
    });
  }

  // C) Wrong proposed master bin -- only meaningful when the destination is
  // itself a mapped EF/AC master bin and the customer's identity is known.
  if (destEntry && hasIdentity) {
    const routeForLookup = expectedRoute || destEntry.route;
    const validBins = getMasterBinsForItemIdentity(identity, routeForLookup);
    if (validBins.length > 0 && !validBins.includes(toBin)) {
      warnings.push({
        type: 'WRONG_MASTER_BIN', severity: 'warning',
        destination: toBin, proposedBins: validBins,
        customerName: identity.customerName,
      });
    }
  }

  // D) Thickness unavailable -- informational only, never blocks.
  if (thickness === null && destEntry) {
    warnings.push({
      type: 'THICKNESS_UNAVAILABLE', severity: 'info',
      message: 'Thickness unavailable — route-specific validation could not be completed.',
    });
  }

  // E) CD is a working route, never a permanent master destination -- informational only.
  if (destRoute === 'CD') {
    warnings.push({
      type: 'CD_WORKING_ROUTE', severity: 'info',
      message: 'CD is a working route. After processing: <40 mm → EF Master, ≥40 mm → AC Master.',
    });
  }

  warnings.sort((a, b) => (FG_WARNING_PRIORITY[a.type] ?? 9) - (FG_WARNING_PRIORITY[b.type] ?? 9));

  return { ok: !warnings.some(w => w.severity === 'warning'), warnings, identity };
}

function ensureFgMoveWarningModal() {
  if (q('#fgMoveWarningModal')) return;

  const style = document.createElement('style');
  style.textContent = `
    #fgMoveWarningModal{display:none; position:fixed; inset:0; background:rgba(0,0,0,.65); backdrop-filter:blur(4px); z-index:10000; place-items:center; padding:20px;}
    #fgMoveWarningModal .modal-content{background:var(--surface); border-radius:16px; width:520px; max-width:95vw; max-height:88vh; overflow:auto; margin:0; padding:22px; box-shadow:var(--shadow-card); border:1px solid var(--surface-border);}
    #fgMoveWarningModal h3{margin:0 0 4px; font-size:18px; font-weight:800; color:var(--text-primary);}
    #fgMoveWarningModal .fg-move-meta{font-size:12px; color:var(--text-secondary); margin-bottom:14px; line-height:1.6;}
    #fgMoveWarningModal .fg-warn-card{border-radius:10px; padding:10px 12px; margin-bottom:10px; font-size:13px; line-height:1.5;}
    #fgMoveWarningModal .fg-warn-card.warn{background:rgba(239,68,68,0.1); border:1px solid rgba(239,68,68,0.35); color:var(--text-primary);}
    #fgMoveWarningModal .fg-warn-card.info{background:rgba(56,189,248,0.1); border:1px solid rgba(56,189,248,0.35); color:var(--text-primary);}
    #fgMoveWarningModal .fg-warn-title{font-weight:800; margin-bottom:4px;}
    #fgMoveWarningModal .fg-warn-actions{display:flex; gap:10px; justify-content:flex-end; margin-top:16px;}
    #fgMoveWarningModal .fg-warn-actions button{border-radius:8px; padding:10px 16px; font-weight:700; font-size:13px; cursor:pointer; border:none;}
    #fgMoveWarningModal #fgWarnCancelBtn{background:transparent; border:1px solid var(--surface-border); color:var(--text-primary);}
    #fgMoveWarningModal #fgWarnCancelBtn:hover{background:rgba(128,128,128,0.05);}
    #fgMoveWarningModal #fgWarnOverrideBtn{background:#ef4444; color:#fff;}
    #fgMoveWarningModal #fgWarnOverrideBtn:hover{opacity:.85;}
  `;
  document.head.appendChild(style);

  const el = document.createElement('div');
  el.id = 'fgMoveWarningModal';
  el.innerHTML = `
    <div class="modal-content">
      <h3>Move Validation</h3>
      <div class="fg-move-meta" id="fgWarnMeta"></div>
      <div id="fgWarnList"></div>
      <div class="fg-warn-actions">
        <button id="fgWarnCancelBtn" type="button">Cancel Move</button>
        <button id="fgWarnOverrideBtn" type="button">Continue / Override</button>
      </div>
    </div>
  `;
  document.body.appendChild(el);
}

function fgWarningCardHtml(w) {
  if (w.type === 'DEDICATED_BIN_CONFLICT') {
    return `<div class="fg-warn-title">⚠ DEDICATED FG MASTER BIN</div>` +
      `<div>Destination: <strong>${w.destination}</strong></div>` +
      `<div>Reserved For: <strong>${(w.reservedFor || []).join(', ') || '(unspecified)'}</strong></div>` +
      `<div>Selected Material Customer: <strong>${w.selectedCustomer}</strong></div>` +
      `<div>This bin is Dedicated / Locked in FG Master ${FG_MASTER ? FG_MASTER.revision : ''}.</div>`;
  }
  if (w.type === 'ROUTE_MISMATCH') {
    return `<div class="fg-warn-title">⚠ ROUTE MISMATCH</div>` +
      `<div>Thickness: <strong>${w.thickness} mm</strong></div>` +
      `<div>Expected FG Route: <strong>${w.expectedRoute}</strong></div>` +
      `<div>Selected Destination: <strong>${w.destination}</strong> (${w.destRoute})</div>` +
      `<div>Rule: Thickness ${w.expectedRoute === 'EF' ? '<40 mm → EF' : '>=40 mm → AC'}</div>`;
  }
  if (w.type === 'WRONG_MASTER_BIN') {
    return `<div class="fg-warn-title">⚠ NOT PROPOSED MASTER BIN</div>` +
      `<div>Customer: <strong>${w.customerName || '(unknown)'}</strong></div>` +
      `<div>Selected Destination: <strong>${w.destination}</strong></div>` +
      `<div>Proposed Master Bin(s): <strong>${w.proposedBins.join(', ')}</strong></div>` +
      `<div>This destination is outside the frozen FG Master ${FG_MASTER ? FG_MASTER.revision : ''} allocation.</div>`;
  }
  if (w.type === 'THICKNESS_UNAVAILABLE') {
    return `<div class="fg-warn-title">ℹ Thickness Unavailable</div><div>${w.message}</div>`;
  }
  if (w.type === 'CD_WORKING_ROUTE') {
    return `<div class="fg-warn-title">ℹ CD Working Route</div><div>${w.message}</div>`;
  }
  return `<div class="fg-warn-title">${w.type}</div>`;
}

// Resolves true if the operator explicitly chooses Continue / Override,
// false on Cancel. Default is Cancel -- Enter must never approve an override.
function showFgMasterMoveWarning(validation, ctx) {
  ensureFgMoveWarningModal();
  const modal = q('#fgMoveWarningModal');
  const meta = q('#fgWarnMeta');
  const list = q('#fgWarnList');
  const cancelBtn = q('#fgWarnCancelBtn');
  const overrideBtn = q('#fgWarnOverrideBtn');

  meta.innerHTML =
    `<div>Plate: <strong>${(ctx.item && ctx.item.plate_id) || ''}</strong></div>` +
    `<div>Customer: <strong>${validation.identity.customerName || '(unknown)'}</strong></div>` +
    `<div>From: <strong>${ctx.fromBin}</strong> &nbsp;→&nbsp; To: <strong>${ctx.toBin}</strong></div>`;

  list.innerHTML = '';
  validation.warnings.forEach(w => {
    const card = document.createElement('div');
    card.className = 'fg-warn-card ' + (w.severity === 'warning' ? 'warn' : 'info');
    card.innerHTML = fgWarningCardHtml(w);
    list.appendChild(card);
  });

  return new Promise(resolve => {
    let settled = false;
    const cleanup = () => {
      cancelBtn.onclick = null;
      overrideBtn.onclick = null;
      modal.removeEventListener('click', onBackdrop);
    };
    const finish = (result) => {
      if (settled) return;
      settled = true;
      modal.style.display = 'none';
      cleanup();
      resolve(result);
    };
    const onBackdrop = (e) => { if (e.target === modal) finish(false); };

    cancelBtn.onclick = () => finish(false);
    overrideBtn.onclick = () => finish(true);
    modal.addEventListener('click', onBackdrop);

    modal.style.display = 'grid';
  });
}

/* ============================================================
   YARD ZONE MASTER  --  PHASE 1 (READ-ONLY PLANNING + VISUALISATION)
   ------------------------------------------------------------
   WIP / FINISHING -> SEGREGATION -> DISPATCH STAGING -> LP -> TRUCK
   Active dispatch loading points: LP3 / LP7 / LP9 / LP11 / LP12 only.

   PHYSICAL LAYOUT  !=  FUNCTIONAL ZONE  !=  LIVE MATERIAL  !=  FUTURE TRUCK LOT
   These are four separate layers:
     - physical layout : full_yard_layout.json (geometry only, never touched)
     - functional zone : /api/yard-zone-master (this section renders it)
     - live material   : assigned_bins (never mutated here)
     - truck lot       : Phase 2, not created or written in Phase 1

   The zone layer joins to the rendered yard through `data-bin` ONLY and is
   purely additive: `yz-*` classes + a `.yz-badge` child. It never replaces
   .FG / .WIP / highlight-orange / highlight-type / master-* classes and it
   performs no writes (no /move, no SQLite, no layout change). All business
   logic (zone rules, protected bins, conflicts) lives in the backend module
   yard_zone_master.py; this file only renders what the API supplies.
============================================================ */
let YZ_DATA = null;
let YZ_BY_BIN = new Map();      // bin -> zone record from the API
let YZ_MODE = 'flow';
let YZ_ELS = null;              // cached [{el, bin, badge}] (layout renders once)
let YZ_LABEL_ELS = null;

const YZ_CLASSES = ['yz-wip', 'yz-seg', 'yz-disp', 'yz-coil', 'yz-protected', 'yz-anchor', 'yz-dim', 'yz-focus'];
const YZ_ZONE_CLASS = { WIP_FINISHING: 'yz-wip', SEGREGATION: 'yz-seg', DISPATCH: 'yz-disp', COIL_PRESERVED: 'yz-coil' };
const YZ_ZONE_LETTER = { WIP_FINISHING: 'W', SEGREGATION: 'S', DISPATCH: 'D', COIL_PRESERVED: 'C' };
const YZ_VIEW_OPTIONS = [
  ['live', 'Live Yard'],
  ['flow', 'Material Flow'],
  ['wip', 'WIP / Finishing'],
  ['seg', 'Segregation'],
  ['dispatch', 'Dispatch'],
  ['LP3', 'LP3'],
  ['LP7', 'LP7'],
  ['LP9', 'LP9'],
  ['LP11', 'LP11'],
  ['LP12', 'LP12'],
];

function yzZoneLabel(zone) {
  const labels = (YZ_DATA && YZ_DATA.zone_labels) || {};
  return labels[zone] || zone || '—';
}

function yzZoneEls() {
  if (YZ_ELS) return YZ_ELS;
  YZ_ELS = [];
  qa('.zone').forEach(el => {
    const bin = el.dataset.bin || '';
    if (bin) YZ_ELS.push({ el, bin, badge: null });
  });
  return YZ_ELS;
}

// Drawing labels for the retired LPs (LP1/LP2/LP4) are only dimmed in zone
// views -- the physical objects are never deleted or moved.
function yzLabelEls() {
  if (YZ_LABEL_ELS) return YZ_LABEL_ELS;
  YZ_LABEL_ELS = qa('.label').filter(l => /^LP\s*(1|2|4)$/i.test((l.textContent || '').trim()));
  return YZ_LABEL_ELS;
}

function yzPredicate(mode) {
  if (mode === 'wip') return r => r.zone === 'WIP_FINISHING';
  if (mode === 'seg') return r => r.zone === 'SEGREGATION';
  if (mode === 'dispatch') return r => r.zone === 'DISPATCH';
  if (/^LP\d+$/.test(mode)) return r => r.zone === 'DISPATCH' && r.assigned_lp === mode;
  return () => true;
}

async function loadYardZoneMaster() {
  const statusEl = q('#yardZoneStatus');
  try {
    const res = await fetch('/api/yard-zone-master', { credentials: 'same-origin' });
    if (!res.ok) throw new Error('API returned ' + res.status);
    const data = await res.json();
    YZ_DATA = data;
    YZ_BY_BIN = new Map(Object.entries(data.bins || {}));
    if (statusEl) {
      statusEl.textContent = `Zone master ${data.revision} (${data.status}, read-only): ${YZ_BY_BIN.size} bins.`;
      statusEl.classList.remove('error');
    }
    const sel = q('#yardZoneView');
    if (sel) sel.disabled = false;
    if (YZ_MODE !== 'live') yzApply();
  } catch (e) {
    if (statusEl) {
      statusEl.textContent = 'Yard zone data unavailable. Live Yard remains available.';
      statusEl.classList.add('error');
    }
    throw e;
  }
}

function yzRenderLegend(hit) {
  const el = q('#yardZoneLegend');
  if (!el) return;
  if (YZ_MODE === 'live') { el.style.display = 'none'; el.innerHTML = ''; return; }
  const sw = (cls, label) => '<span class="yz-legend-item"><span class="yz-swatch ' + cls + '"></span>' + label + '</span>';
  let html = '<span class="yz-legend-title">YARD ZONE ' + (YZ_DATA ? YZ_DATA.revision : '') + ' — PROPOSED / READ-ONLY</span>'
    + sw('yz-sw-wip', 'WIP / FINISHING')
    + sw('yz-sw-seg', 'SEGREGATION')
    + sw('yz-sw-disp', 'DISPATCH STAGING')
    + sw('yz-sw-anchor', 'ACTIVE LP ANCHOR')
    + sw('yz-sw-protected', 'SPECIAL PROCESS / PROTECTED')
    + sw('yz-sw-coil', 'COIL / PRESERVED');
  if (hit) {
    let note = 'Showing ' + hit.count + ' rendered bin(s)';
    const lpc = YZ_DATA && YZ_DATA.lp_counts && YZ_DATA.lp_counts[YZ_MODE];
    if (lpc) note += ' of ' + lpc.dispatch_bins + ' in ' + YZ_MODE + ' territory (' + hit.anchors + ' anchor(s))';
    html += '<span class="yz-legend-note">' + note + '</span>';
  }
  el.innerHTML = html;
  el.style.display = 'flex';
}

// Additive overlay. Every call first strips ALL temporary yz-* state, so
// switching modes (or Reset) can never leave stale highlights behind.
function yzApply() {
  const els = yzZoneEls();
  els.forEach(o => {
    // Only touch elements that actually carry yz-* state (skips ~all bins in Live mode).
    // The resulting class SET is identical to before; classList may only de-duplicate
    // repeated tokens already present in the layout JSON class strings.
    if (o.el.className.indexOf('yz-') !== -1) o.el.classList.remove(...YZ_CLASSES);
    if (o.badge) { o.badge.remove(); o.badge = null; }
  });
  yzLabelEls().forEach(l => l.classList.remove('yz-retired-lp'));

  if (YZ_MODE === 'live' || !YZ_BY_BIN.size) {
    document.body.classList.remove('yz-active');
    yzRenderLegend(null);
    return;
  }
  document.body.classList.add('yz-active');
  yzLabelEls().forEach(l => l.classList.add('yz-retired-lp'));

  const focus = YZ_MODE !== 'flow';
  const pred = yzPredicate(YZ_MODE);
  let count = 0, anchors = 0;

  els.forEach(o => {
    const r = YZ_BY_BIN.get(o.bin);
    if (focus) {
      if (!r || !pred(r)) { o.el.classList.add('yz-dim'); return; }
      o.el.classList.add('yz-focus');
    } else if (!r || r.zone === 'UNCLASSIFIED') {
      return;
    }
    count++;
    const zoneCls = YZ_ZONE_CLASS[r.zone];
    if (zoneCls) o.el.classList.add(zoneCls);
    if (r.protected) o.el.classList.add('yz-protected');
    const isAnchor = !!(r.is_lp_anchor && r.zone === 'DISPATCH');
    if (isAnchor) { o.el.classList.add('yz-anchor'); anchors++; }

    const badge = document.createElement('span');
    badge.className = 'yz-badge' + (isAnchor ? ' anchor' : '');
    if (isAnchor) {
      const wide = parseFloat(o.el.style.width) >= 44;
      badge.textContent = (wide ? '🚚 ' : '') + (r.assigned_lp || 'LP');
    } else {
      badge.textContent = YZ_ZONE_LETTER[r.zone] || '';
    }
    o.el.appendChild(badge);
    o.badge = badge;
  });

  yzRenderLegend({ count, anchors });
}

function setYardZoneMode(mode) {
  YZ_MODE = YZ_VIEW_OPTIONS.some(o => o[0] === mode) ? mode : 'live';
  if (YZ_MODE !== 'live') {
    // A zone view replaces the older temporary filters instead of stacking on them.
    const lpSel = q('#lpSelect');
    if (lpSel && lpSel.value) {
      lpSel.value = '';
      qa('.zone.highlight-orange').forEach(e => e.classList.remove('highlight-orange'));
    }
    const btSel = q('#binTypeSelect');
    if (btSel && btSel.value) {
      btSel.value = '';
      qa('.zone.highlight-type').forEach(e => {
        e.classList.remove('highlight-type');
        e.style.removeProperty('--hl-color');
        e.style.removeProperty('--hl-bg');
      });
    }
  }
  yzApply();
}

// Reset Yard Zone View: back to Live Yard. Physical layout, live FG/WIP
// colouring and all data are untouched; no page reload.
function resetYardZoneView() {
  const sel = q('#yardZoneView');
  if (sel) sel.value = 'flow';
  setYardZoneMode('flow');
}

function suspendYardZoneForOtherFilter() {
  const sel = q('#yardZoneView');
  if (sel) sel.value = 'live';
  setYardZoneMode('live');
}

function setupYardZoneControls() {
  if (q('#yardZoneGroup')) return;
  const group = document.createElement('div');
  group.id = 'yardZoneGroup';
  group.className = 'yz-group';

  const label = document.createElement('label');
  label.className = 'yz-label';
  label.setAttribute('for', 'yardZoneView');
  label.textContent = 'Yard Zone View:';

  const sel = document.createElement('select');
  sel.id = 'yardZoneView';
  sel.className = 'yz-select';
  sel.disabled = true; // enabled once the zone master has loaded
  YZ_VIEW_OPTIONS.forEach(([v, t]) => {
    const o = document.createElement('option');
    o.value = v; o.textContent = t;
    sel.appendChild(o);
  });
  sel.value = 'flow';

  const reset = document.createElement('button');
  reset.type = 'button';
  reset.id = 'yardZoneResetBtn';
  reset.className = 'yz-btn';
  reset.textContent = 'Reset Yard Zone View';

  const status = document.createElement('span');
  status.id = 'yardZoneStatus';
  status.className = 'yz-status';
  status.textContent = 'Loading yard zone master…';

  group.append(label, sel, reset, status);

  const toolbar = q('#top-toolbar');
  if (toolbar) {
    toolbar.appendChild(group);
  } else {
    const canvas = q('#yard-canvas');
    const host = canvas && canvas.parentElement;
    if (host && host.parentElement) {
      const bar = document.createElement('div');
      bar.className = 'yz-standalone-bar';
      bar.appendChild(group);
      host.parentElement.insertBefore(bar, host);
    }
  }

  const legend = document.createElement('div');
  legend.id = 'yardZoneLegend';
  legend.style.display = 'none';
  const fgLegend = q('#fgMasterLegend');
  if (fgLegend && fgLegend.parentElement) {
    fgLegend.parentElement.insertBefore(legend, fgLegend.nextSibling);
  } else {
    const canvas = q('#yard-canvas');
    const host = canvas && canvas.parentElement;
    if (host && host.parentElement) host.parentElement.insertBefore(legend, host);
  }

  sel.addEventListener('change', (e) => setYardZoneMode(e.target.value));
  reset.addEventListener('click', resetYardZoneView);

  // Mutual exclusivity with the older selectors: choosing a Loading Point /
  // Bin Type highlight, or any FG Master view, returns to Live Yard so the
  // two overlay systems never fight over the same bins.
  ['#lpSelect', '#binTypeSelect'].forEach(id => {
    const other = q(id);
    if (other) other.addEventListener('change', (e) => {
      if (e.target.value && YZ_MODE !== 'live') suspendYardZoneForOtherFilter();
    });
  });
  const fgView = q('#fgMasterView');
  if (fgView) fgView.addEventListener('change', (e) => {
    if (e.target.value !== 'live' && YZ_MODE !== 'live') suspendYardZoneForOtherFilter();
  });
}

/* ---------- YARD ZONE section of the bin inspection modal ---------- */
function renderYardZoneSummary(bin) {
  const wrap = document.createElement('div');
  wrap.className = 'yz-modal-section';
  const title = document.createElement('div');
  title.className = 'yz-modal-title';
  title.textContent = 'YARD ZONE';
  wrap.appendChild(title);

  const r = YZ_BY_BIN.get(bin);
  if (!YZ_DATA || !r) {
    const note = document.createElement('div');
    note.className = 'bin-summary-note';
    note.textContent = !YZ_DATA
      ? 'Yard zone data unavailable — Live Yard unaffected.'
      : 'No yard zone record for this bin (not listed in Bin_List / outside the zoning scope).';
    wrap.appendChild(note);
    return wrap;
  }

  const grid = document.createElement('div');
  grid.className = 'bin-summary-grid';
  function addField(lbl, value, cls) {
    const item = document.createElement('div');
    if (cls === 'wide') item.classList.add('wide');
    const l = document.createElement('span'); l.className = 'lbl'; l.textContent = lbl;
    const v = document.createElement('span'); v.className = 'val' + (cls && cls !== 'wide' ? ' ' + cls : '');
    v.textContent = (value === null || value === undefined || value === '') ? '—' : value;
    item.append(l, v);
    grid.appendChild(item);
  }

  addField('Bin', bin);
  addField('Bay', r.bay);
  addField('Existing Bin Type', r.bin_type);
  addField('Functional Zone', yzZoneLabel(r.zone));
  addField('Zone Role', r.role, 'wide');
  addField('Assigned Active LP', r.assigned_lp);
  addField('Is LP Anchor?', r.is_lp_anchor ? 'YES' : 'NO', r.is_lp_anchor ? 'ok' : '');
  addField('Protected / Special?', r.protected ? 'YES — ' + r.bin_type + ' preserved' : 'NO');
  addField('Conflict?', r.conflict ? 'YES' : 'NO', r.conflict ? 'warn' : '');
  if (r.conflict) {
    addField('Conflict Resolution',
      'Proposed ' + yzZoneLabel(r.conflict.proposed_zone) + ' vs existing ' + r.conflict.existing_type + ' → ' + r.conflict.resolution,
      'wide');
  }
  addField('Next Material Stage', r.next_stage, 'wide');
  if (r.zone === 'SEGREGATION' || r.zone === 'DISPATCH') {
    addField('Truck Lot', 'Truck-lot tracking (lot, target, staged weight, compliance) arrives in Phase 2. No lots are created in Phase 1.', 'wide');
  }
  wrap.appendChild(grid);
  return wrap;
}

document.addEventListener('DOMContentLoaded', () => {
  (async function init() {
    ensureEditModal();
    let layout = null;
    try{
      layout = await loadLayoutJson();
      renderLayout(layout);
    }catch(e){
      showLayoutError('Layout could not be loaded. Check /api/layout (or pass layout_json from Flask). Error: ' + ((e && e.message) ? e.message : e));
      return;
    }

    try { await fetchExclusions(); } catch(e){ EXCLUDED_BINS = new Set(); }
    document.addEventListener('keydown',(e)=>{ if(e.key==='Escape' && moveState.active) exitMoveMode(); });
    window.__BIN_SIZE_MAP = window.__BIN_SIZE_MAP || {};

    qa('.zone').forEach(zone=>{
      const bin = zone.dataset.bin || '';
      if (!bin) return;
      buildTooltip(zone, bin);
      if (EXCLUDED_BINS.has(bin)) {
        zone.style.cursor='not-allowed';
        zone.addEventListener('click', (e)=>{ e.stopPropagation(); }, { passive:true });
        return;
      }
      zone.style.cursor='pointer';
      zone.addEventListener('click', async ()=>{
        const toBin = zone.dataset.bin;
        if(moveState.active){
          if(!toBin || toBin === moveState.fromBin) return;
          try{
            // Optional, non-blocking FG Master pre-move validation. If master
            // data never loaded (or failed), validateFgMasterMove() returns
            // ok:true immediately and the move proceeds exactly as before.
            const validation = validateFgMasterMove(moveState.item, moveState.fromBin, toBin);
            if (!validation.ok) {
              const proceed = await showFgMasterMoveWarning(validation, {
                item: moveState.item, fromBin: moveState.fromBin, toBin,
              });
              if (!proceed) { exitMoveMode(); return; }
            }

            const body=new URLSearchParams();
            body.set('plate_id', moveState.item.plate_id);
            body.set('new_bin', toBin);
            const res=await fetch('/move',{method:'POST', headers:{ 'Content-Type':'application/x-www-form-urlencoded','X-Requested-With':'fetch' }, body, credentials:'same-origin'});
            if(!res.ok) throw new Error((await res.text()) || 'Move failed');
            const fromList=assigned_bins[moveState.fromBin]||[];
            const idx=fromList.findIndex(x=>String(x.plate_id)===String(moveState.item.plate_id));
            if(idx!==-1) fromList.splice(idx,1);
            moveState.item.bin = toBin;
            // Physical stacking is oldest-first (index 0 = bottom, matching
            // the backend's ascending time ordering / seq). A freshly moved
            // item is the newest thing in the destination bin, so it belongs
            // at the END of the array (top of the stack), not the front.
            (assigned_bins[toBin] ||= []).push(moveState.item);
            const fromEl=document.querySelector('.zone[data-bin="' + moveState.fromBin + '"]');
            const toEl=document.querySelector('.zone[data-bin="' + toBin + '"]');
            if(fromEl) buildTooltip(fromEl, moveState.fromBin);
            if(toEl) buildTooltip(toEl, toBin);
            // Recalculate (never rewrite) master compliance visuals for the two affected bins.
            refreshMasterComplianceForBins([moveState.fromBin, toBin]);
            exitMoveMode();
            alert('Moved ' + moveState.item.plate_id + ' -> ' + toBin);
          }catch(err){
            alert((err && err.message) ? err.message : 'Move failed');
            exitMoveMode();
          }
          return;
        }
        // A normal click is inspection-only; it must never create or assign material.
        openBinInspection(toBin);
      });
    });
    persistGeometryToLocalStorage();
    setupFilters();

    // FG Master is a separate, optional layer. Its failure must never
    // prevent the core Live Yard page from working.
    try {
      setupFgMasterControls();
      await loadFgMaster();
    } catch (e) {
      showFgMasterWarning('FG Master mapping unavailable. Live Yard remains available.');
    }

    // Yard Zone Master (Phase 1, read-only). Independent of the FG Master:
    // its failure must never affect the Live Yard.
    try {
      setupYardZoneControls();
      await loadYardZoneMaster();
    } catch (e) {
      /* status text already shown by loadYardZoneMaster() */
    }
  })();
});