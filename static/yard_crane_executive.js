/*
 * Yard Command Centre | read-only executive view of the existing 3D simulation.
 * No network calls, live PLC/SCADA access, database writes or crane commands.
 * The illustrative safety checks are NOT certified industrial anti-collision logic.
 */
export function createYardExecutive({ cranes, THREE, scene, onEnter, onExit,
  onWholeYard, onFocusBay, onFocusCrane }) {
  const overlay = document.getElementById('yard-exec-overlay');
  if (!overlay || !cranes) return null;
  // Escape base.html sidebar/main wrappers for a true whole-screen presentation.
  if (overlay.parentNode !== document.body) document.body.appendChild(overlay);
  const $ = id => document.getElementById(id);
  const els = {
    launch: $('efCraneExecutive'), close: $('yardExecClose'),
    run: $('yardExecRun'), stop: $('yardExecStop'), reset: $('yardExecReset'),
    total: $('yardExecTotal'), bays: $('yardExecBays'), active: $('yardExecActive'),
    delayed: $('yardExecWaiting'), progress: $('yardExecProgress'),
    summary: $('yardExecSummary'), bay: $('yardExecBay'),
    bayTiles: $('yardExecBayTiles'), craneList: $('yardExecCraneList'),
    details: $('yardExecCraneDetails'), feed: $('yardExecFeed'),
    viewAll: $('yardExecViewAll'), fullscreen: $('yardExecFullscreen'),
    trail: $('yardExecTrails'), labels: $('yardExecLabels'),
    detailsToggle: $('yardExecDetailsToggle'), detailsClose: $('yardExecDetailsClose'),
    stageSubtitle: $('yardExecStageSubtitle'), mobileCount: $('yardExecMobileCount')
  };
  const BAYS = [
    ['EF', 'EF Bay'], ['DE', 'DE Bay'], ['CD', 'CD Bay'], ['AC', 'AC Bay'],
    ['BWP G', 'BWP-G'], ['BWP H', 'BWP-H'],
    ['CTL DE', 'CTL DE'], ['CTL CD', 'CTL CD']
  ];
  let open = false;
  let bayFilter = 'ALL';
  let chosenId = null;
  let lastDraw = 0;
  let lastStatuses = new Map();
  let lastMode = 'idle';
  let savedLabels = true;
  let canvasReturn = null;
  let trailsOn = true;
  const feed = [];
  const trailPoints = new Map();
  const trailLines = new Map();
  const trailGroup = new THREE.Group();
  trailGroup.name = 'Executive presentation-only movement trails';
  const trailColors = { EOT: 0xffc54a, SG: 0x38d5cb };

  function node(tag, className, text) {
    const e = document.createElement(tag);
    if (className) e.className = className;
    if (text !== undefined) e.textContent = String(text);
    return e;
  }
  function addFeed(description) {
    const stamp = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    feed.unshift({ stamp, description });
    if (feed.length > 35) feed.length = 35;
  }
  function clearTrails() {
    trailPoints.clear();
    for (const line of trailLines.values()) {
      trailGroup.remove(line);
      line.geometry.dispose();
      line.material.dispose();
    }
    trailLines.clear();
  }
  function updateTrails(items) {
    if (!trailsOn) return;
    for (const item of items) {
      if (!(cranes.isRunning && item.status !== 'PARKED')) continue;
      const pts = trailPoints.get(item.id) || [];
      const y = item.type === 'SG' ? 655 : 1080;
      const point = new THREE.Vector3(item.x, y, item.z);
      if (pts.length && point.distanceTo(pts[pts.length - 1]) < 12) continue;
      pts.push(point);
      if (pts.length > 70) pts.shift();
      trailPoints.set(item.id, pts);
      if (pts.length < 2) continue;
      let line = trailLines.get(item.id);
      const geometry = new THREE.BufferGeometry().setFromPoints(pts);
      if (line) {
        line.geometry.dispose();
        line.geometry = geometry;
      } else {
        line = new THREE.Line(geometry, new THREE.LineBasicMaterial({
          color: trailColors[item.type] || 0xffffff, transparent: true,
          opacity: .82, depthTest: false, depthWrite: false
        }));
        line.renderOrder = 12000;
        trailGroup.add(line);
        trailLines.set(item.id, line);
      }
    }
  }
  function classify(item) {
    const s = item.status || 'PARKED';
    if (s.startsWith('BLOCKED')) return ['blocked', 'Cancelled'];
    if (s.startsWith('WAITING')) return ['waiting', 'Waiting'];
    if (s === 'PARKED') return ['parked', 'Parked'];
    if (s === 'COMPLETED') return ['completed', 'Complete'];
    return ['running', 'In motion'];
  }
  function button(label, cls = '') {
    const b = node('button', cls, label);
    b.type = 'button';
    return b;
  }
  function setBay(bay, moveCamera = true) {
    bayFilter = BAYS.some(x => x[0] === bay) ? bay : 'ALL';
    if (els.bay) els.bay.value = bayFilter;
    chosenId = null;
    if (moveCamera) {
      if (bayFilter === 'ALL') onWholeYard?.();
      else onFocusBay?.(bayFilter);
      if (window.matchMedia?.('(max-width: 1090px)').matches) {
        overlay.classList.remove('yard-exec-details-open');
      }
    }
    render(true);
  }
  function selectCrane(id) {
    const item = cranes.snapshot().find(x => x.id === id);
    if (!item) return;
    chosenId = id;
    if (bayFilter !== item.bay) bayFilter = item.bay;
    if (els.bay) els.bay.value = bayFilter;
    onFocusCrane?.(item);
    render(true);
    overlay.classList.remove('yard-exec-details-open');
  }
  function fillBaySelector() {
    const s = els.bay;
    if (!s) return;
    s.replaceChildren();
    s.appendChild(new Option('Entire Yard · All Bays', 'ALL'));
    for (const [key, label] of BAYS) s.appendChild(new Option(label, key));
    s.value = bayFilter;
  }
  function renderBayTiles(items) {
    if (!els.bayTiles) return;
    const fragment = document.createDocumentFragment();
    for (const [key, label] of BAYS) {
      const set = items.filter(x => x.bay === key);
      const active = set.filter(x => classify(x)[0] === 'running').length;
      const held = set.filter(x => ['blocked','waiting'].includes(classify(x)[0])).length;
      const b = button('', 'yard-exec-bay' + (bayFilter === key ? ' selected' : ''));
      b.dataset.bay = key;
      b.setAttribute('aria-pressed', String(bayFilter === key));
      const left = node('span', 'yard-exec-bay-name', label);
      const right = node('span', 'yard-exec-bay-stats', set.length + ' units');
      const dot = node('span', 'yard-exec-bay-dot' + (held ? ' has-alert' : active ? ' in-motion' : ''));
      b.append(left, right, dot);
      fragment.appendChild(b);
    }
    els.bayTiles.replaceChildren(fragment);
  }
  function renderCraneList(items) {
    if (!els.craneList) return;
    const scroll = els.craneList.scrollTop;
    const set = bayFilter === 'ALL' ? items : items.filter(x => x.bay === bayFilter);
    const frag = document.createDocumentFragment();
    for (const item of set) {
      const [kind, short] = classify(item);
      const entry = button('', 'yard-exec-crane' + (chosenId === item.id ? ' selected' : ''));
      entry.dataset.crane = item.id;
      const top = node('span', 'yard-exec-crane-first');
      top.append(node('strong', '', item.id), node('span', 'yard-exec-pill ' + kind, short));
      const sub = node('span', 'yard-exec-crane-second', item.bay + ' · ' + (item.type === 'EOT' ? 'Overhead EOT' : 'Semi-gantry'));
      entry.append(top, sub);
      frag.appendChild(entry);
    }
    if (!set.length) frag.appendChild(node('div', 'yard-exec-empty', 'No cranes configured for this bay.'));
    els.craneList.replaceChildren(frag);
    els.craneList.scrollTop = scroll;
  }
  function renderDetails(items) {
    if (!els.details) return;
    const c = items.find(x => x.id === chosenId);
    els.details.replaceChildren();
    if (!c) {
      els.details.appendChild(node('div', 'yard-exec-empty', 'Select a crane to inspect position, route and status.'));
      return;
    }
    const rows = [
      ['Crane', c.id], ['Bay / type', c.bay + ' / ' + (c.type === 'EOT' ? 'EOT' : 'Semi-gantry')],
      ['Simulation status', c.status],
      ['LT / CT', Math.round(c.x) + ' / ' + Math.round(c.z) + ' (3D units)'],
      ['Hoist', Math.round(c.y) + ' (3D units)'],
      ['Plate / Batch', c.plateId || '—'],
      ['Pickup bin', c.route?.source || '—'],
      ['Placement bin', c.route?.destination || '—'],
      ['Cycle progress', Math.round((c.progress || 0) * 100) + '%'],
      ['Data origin', 'SIMULATION ONLY']
    ];
    const grid = node('dl', 'yard-exec-detail-grid');
    for (const [label, value] of rows) {
      grid.append(node('dt', '', label), node('dd', '', value));
    }
    els.details.appendChild(grid);
  }
  function renderFeed() {
    if (!els.feed) return;
    const frag = document.createDocumentFragment();
    for (const entry of feed.slice(0, 9)) {
      const line = node('div', 'yard-exec-feed-item');
      line.append(node('span', '', entry.stamp), node('div', '', entry.description));
      frag.appendChild(line);
    }
    if (!feed.length) frag.appendChild(node('div', 'yard-exec-empty', 'Simulation events will appear here. No live feed is connected.'));
    els.feed.replaceChildren(frag);
  }
  function countDone(items) {
    return items.filter(x => ['COMPLETED', 'BLOCKED - SAFELY CANCELLED'].includes(x.status)).length;
  }
  function render(force = false) {
    if (!open && !force) return;
    const items = cranes.snapshot();
    const active = items.filter(x => classify(x)[0] === 'running').length;
    const waiting = items.filter(x => ['waiting', 'blocked'].includes(classify(x)[0])).length;
    const bays = new Set(items.map(x => x.bay));
    const totalProgress = items.length ? items.reduce((a,x) => a + (x.progress || 0), 0) / items.length : 0;
    if (els.total) els.total.textContent = String(items.length);
    if (els.bays) els.bays.textContent = String(bays.size);
    if (els.active) els.active.textContent = String(active);
    if (els.delayed) els.delayed.textContent = String(waiting);
    if (els.mobileCount) els.mobileCount.textContent = items.length + ' cranes';
    if (els.progress) {
      const pct = Math.round(totalProgress * 100);
      els.progress.style.width = pct + '%';
      els.progress.parentElement?.setAttribute('aria-valuenow', String(pct));
    }
    if (els.summary) {
      els.summary.textContent = cranes.isRunning
        ? 'Coordinated simulation in progress · ' + countDone(items) + '/' + items.length + ' cycles finished'
        : countDone(items) && items.length && countDone(items) === items.length
          ? 'Simulation complete · Original material locations retained'
          : 'System ready · Illustrative crane motion only';
    }
    if (els.stageSubtitle) els.stageSubtitle.textContent = bayFilter === 'ALL'
      ? 'Entire Yard · ' + bays.size + ' configured bays' : (BAYS.find(x => x[0] === bayFilter)?.[1] || bayFilter);
    if (els.run) els.run.disabled = cranes.isRunning || !items.length;
    if (els.stop) els.stop.disabled = !cranes.isRunning;
    renderBayTiles(items);
    renderCraneList(items);
    renderDetails(items);
    renderFeed();
  }
  function observe(items) {
    const liveIds = new Set(items.map(x => x.id));
    for (const item of items) {
      const previous = lastStatuses.get(item.id);
      if (previous !== item.status) {
        // Skip noisy per-frame phase updates; surface operational milestones.
        const milestone = classify(item)[0];
        const oldKind = previous ? classify({ status: previous })[0] : null;
        if (previous && (milestone !== oldKind || milestone === 'waiting' || milestone === 'blocked')) {
          addFeed(item.id + ' · ' + item.status);
        }
        lastStatuses.set(item.id, item.status);
      }
    }
    for (const id of lastStatuses.keys()) if (!liveIds.has(id)) lastStatuses.delete(id);
  }
  function update(timestamp) {
    if (!open) return;
    const now = Number.isFinite(timestamp) && timestamp > 0 ? timestamp : performance.now();
    if (now - lastDraw < 320) return;
    lastDraw = now;
    const items = cranes.snapshot();
    const nextMode = cranes.simulationMode;
    if (nextMode !== lastMode) {
      if (nextMode !== 'idle') { clearTrails(); addFeed('Visual demonstration started · ' + items.length + ' cranes configured.'); }
      lastMode = nextMode;
    }
    observe(items);
    updateTrails(items);
    render();
  }
  function enter() {
    if (open) return;
    const modal = document.getElementById('yard-crane-manager');
    if (modal && !modal.hidden) return;
    savedLabels = cranes.labelsVisible;
    cranes.ensureVisible();
    open = true;
    bayFilter = 'ALL';
    chosenId = null;
    lastDraw = 0;
    lastStatuses = new Map(cranes.snapshot().map(x => [x.id, x.status]));
    lastMode = cranes.simulationMode;
    fillBaySelector();
    overlay.hidden = false;
    // Reparent the existing renderer container (not its canvas context or data).
    const canvas = document.getElementById('canvas-container');
    const slot = $('yardExecCanvasSlot');
    if (canvas && slot) {
      canvasReturn = { parent: canvas.parentNode, next: canvas.nextSibling };
      slot.appendChild(canvas);
    }
    overlay.setAttribute('aria-hidden', 'false');
    document.body.classList.add('yard-executive-open');
    scene.add(trailGroup);
    onEnter?.();
    if (els.labels) els.labels.setAttribute('aria-pressed', String(cranes.labelsVisible));
    if (els.trail) els.trail.setAttribute('aria-pressed', String(trailsOn));
    addFeed('Yard Command Centre opened · SIMULATION mode. No live telemetry connection.');
    render(true);
    els.close?.focus();
  }
  function exit() {
    if (!open) return;
    open = false;
    if (canvasReturn) {
      const canvas = document.getElementById('canvas-container');
      if (canvas && canvasReturn.parent) {
        if (canvasReturn.next && canvasReturn.next.parentNode === canvasReturn.parent) {
          canvasReturn.parent.insertBefore(canvas, canvasReturn.next);
        } else canvasReturn.parent.appendChild(canvas);
      }
      canvasReturn = null;
    }
    overlay.hidden = true;
    overlay.setAttribute('aria-hidden', 'true');
    overlay.classList.remove('yard-exec-details-open');
    document.body.classList.remove('yard-executive-open');
    scene.remove(trailGroup);
    clearTrails();
    cranes.setLabelsVisible(savedLabels);
    if (document.fullscreenElement && document.exitFullscreen) void document.exitFullscreen().catch(() => {});
    onExit?.();
    els.launch?.focus();
  }
  if (els.launch) els.launch.disabled = false;
  els.launch?.addEventListener('click', enter);
  els.close?.addEventListener('click', exit);
  els.run?.addEventListener('click', () => { cranes.ensureVisible(); cranes.runEntireYard(); render(true); });
  els.stop?.addEventListener('click', () => { cranes.stop(false); clearTrails(); addFeed('All simulated cranes stopped and restored to parking.'); render(true); });
  els.reset?.addEventListener('click', () => { cranes.stop(true); clearTrails(); addFeed('Visual simulation reset. No material transactions.'); render(true); });
  els.viewAll?.addEventListener('click', () => setBay('ALL'));
  els.bay?.addEventListener('change', () => setBay(els.bay.value));
  els.bayTiles?.addEventListener('click', e => {
    const key = e.target.closest('button[data-bay]')?.dataset.bay;
    if (key) setBay(key);
  });
  els.craneList?.addEventListener('click', e => {
    const id = e.target.closest('button[data-crane]')?.dataset.crane;
    if (id) selectCrane(id);
  });
  els.trail?.addEventListener('click', () => {
    trailsOn = !trailsOn;
    els.trail.setAttribute('aria-pressed', String(trailsOn));
    if (!trailsOn) clearTrails();
  });
  els.labels?.addEventListener('click', () => {
    cranes.setLabelsVisible(!cranes.labelsVisible);
    els.labels.setAttribute('aria-pressed', String(cranes.labelsVisible));
  });
  els.detailsToggle?.addEventListener('click', () => overlay.classList.toggle('yard-exec-details-open'));
  els.detailsClose?.addEventListener('click', () => overlay.classList.remove('yard-exec-details-open'));
  els.fullscreen?.addEventListener('click', () => {
    if (document.fullscreenElement) {
      if (document.exitFullscreen) void document.exitFullscreen().catch(() => {});
    } else if (document.documentElement.requestFullscreen) {
      void document.documentElement.requestFullscreen().catch(() => {
        addFeed('Fullscreen was blocked by browser settings.'); render(true);
      });
    }
  });
  window.addEventListener('keydown', e => { if (open && e.key === 'Escape' && !document.fullscreenElement) exit(); });
  for (const target of [overlay.querySelector('.yard-exec-header'),
    overlay.querySelector('.yard-exec-kpis'), overlay.querySelector('.yard-exec-side'),
    overlay.querySelector('.yard-exec-bottom')].filter(Boolean)) {
    for (const type of ['mousedown','pointerdown','mousemove','wheel','touchstart','touchmove','click']) {
      target.addEventListener(type, e => e.stopPropagation(), { passive: true });
    }
  }
  // This is the stable format a future approved, read-only telemetry adapter can target.
  // Today every state is explicitly SIMULATION, never LIVE.
  return {
    update, open: enter, close: exit,
    get isOpen() { return open; },
    getUnifiedState() {
      return { schemaVersion: 1, mode: 'SIMULATION', liveConnected: false,
        cranes: cranes.snapshot().map(x => ({ ...x, source: 'SIMULATION', liveTimestamp: null })) };
    }
  };
}
