/*
 * YARD CRANE VISUAL SIMULATION WITH CENTRALLY APPROVED CONFIGURATION
 * Backwards-compatible module export: yard_3d_view.js does not change.
 * Reads/writes ONLY visual configuration via authenticated Flask API.
 * No PLC/SCADA commands, inventory writes, or material transactions.
 * The geometry, heights and margins are illustrative, NOT real-world safety clearances.
 */
export function createEFCraneDemo({ THREE, scene, binCenters, itemMeshes, getCamera, getControls }) {
  const panel = document.getElementById('ef-crane-demo-panel');
  if (!panel) return null;
  const $ = id => document.getElementById(id);
  const ui = {
    bay: $('efCraneBay'), select: $('efCraneSelect'), subtitle: $('efCraneSubtitle'),
    run: $('efCraneRun'), runAll: $('efCraneRunAll'), runYard: $('efCraneRunYard'), stop: $('efCraneStop'),
    reset: $('efCraneReset'), visibility: $('efCraneVisibility'),
    follow: $('efCraneFollow'), collapse: $('efCraneCollapse'), configure: $('efCraneConfigure'),
    state: $('efCraneState'), message: $('efCraneMessage'),
    plate: $('efCranePlate'), source: $('efCraneSource'), destination: $('efCraneDestination'),
    progress: $('efCraneProgress'), step: $('efCraneStep'), countdown: $('efCraneCountdown'),
    statusList: $('efCraneStatusList'), unitsTitle: $('efCraneUnitsTitle'),
    summary: $('efCraneSafetySummary')
  };
  const mgr = $('yard-crane-manager');
  const cm = {
    bay: $('cmBay'), list: $('cmList'), baySummary: $('cmBaySummary'),
    addEOT: $('cmAddEOT'), addSG: $('cmAddSG'), close: $('cmClose'), cancel: $('cmCancel'),
    empty: $('cmEmpty'), fields: $('cmFields'), editorTitle: $('cmEditorTitle'),
    id: $('cmCraneId'), type: $('cmCraneType'), ltStart: $('cmLTStart'),
    ltEnd: $('cmLTEnd'), ctStart: $('cmCTStart'), ctEnd: $('cmCTEnd'),
    parkLT: $('cmParkLT'), parkCT: $('cmParkCT'), runway: $('cmRunway'),
    carryY: $('cmCarryY'), semiFields: $('cmSemiFields'), fixedEnd: $('cmFixedEnd'),
    trackSide: $('cmTrackSide'), apply: $('cmApplyCrane'), remove: $('cmDeleteCrane'),
    save: $('cmSaveAll'), defaults: $('cmDefaults'), export: $('cmExport'),
    import: $('cmImport'), importInput: $('cmImportInput'), message: $('cmMessage')
  };

  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  const mix = (a, b, t) => a + (b - a) * t;
  const ease = t => { t = clamp(t, 0, 1); return t * t * (3 - 2 * t); };
  const norm = v => String(v ?? '').trim().toUpperCase().replace(/[^A-Z0-9]/g, '');
  const isPlate = data => !String(data?.type || '').toLowerCase().includes('coil');
  const BAY_DEFS = [
    ['EF', 'EF', 'EF Bay'], ['DE', 'DE', 'DE Bay'],
    ['CD', 'CD', 'CD Bay'], ['AC', 'AC', 'AC Bay'],
    ['BWP G', 'BWPG', 'BWP-G'], ['BWP H', 'BWPH', 'BWP-H'],
    ['CTL DE', 'CTLDE', 'CTL DE Bay'], ['CTL CD', 'CTLCD', 'CTL CD Bay']
  ];
  const BAY_LABELS = Object.fromEntries(BAY_DEFS.map(([k, , title]) => [k, title]));
  const PREFIXES = BAY_DEFS.slice().sort((a, b) => b[1].length - a[1].length);
  const SERVER_URL = '/api/yard-cranes/config';
  const MAX_CRANES = 64;
  const MAX_PER_BAY = 16;
  const EOT_Y = 1030, SEMI_Y = 610;
  const DEFAULT_EOT_CARRY = 815, DEFAULT_SG_CARRY = 408;
  const HALF = { EOT: 66, SG: 59 };
  const MIN_LANE_GAP = 36;
  const CROSS_LEVEL_EXCLUSION_X = HALF.EOT + HALF.SG + 65;
  const CROSS_LEVEL_LOWER_THRESHOLD = SEMI_Y + 110;
  const phaseMs = [3000, 2000, 3000, 5000, 3000, 4000];
  const phaseLabels = [
    'LT/CT to pickup', 'Lowering magnet', 'Lifting plate',
    'LT/CT to placement', 'Placing plate', 'Returning to parking'
  ];
  const CYCLE_MS = phaseMs.reduce((a, b) => a + b, 0);
  const HOLD_MS = 2300;
  const root = new THREE.Group();
  root.name = 'Yard Crane Visual Demonstration - not live plant controls';
  scene.add(root);

  function parseBin(raw) {
    const code = norm(raw);
    const def = PREFIXES.find(([, prefix]) => code.startsWith(prefix));
    if (!def) return null;
    const suffix = code.slice(def[1].length);
    const match = /^(\d{1,4})([A-Z])$/.exec(suffix);
    if (!match) return null; // Never invent station/row positions.
    const p = binCenters[raw];
    return p && Number.isFinite(p.x) && Number.isFinite(p.z)
      ? { code, bay: def[0], n: Number(match[1]), row: match[2], x: p.x, z: p.z }
      : null;
  }

  // Existing 3D page is authoritative for all station and CT-row coordinates.
  const parsedBins = Object.keys(binCenters || {}).map(parseBin).filter(Boolean);
  const parsedBinCodes = new Set(parsedBins.map(b => b.code));
  const bayData = new Map();
  for (const [key, , title] of BAY_DEFS) {
    const entries = parsedBins.filter(b => b.bay === key);
    const stations = [...new Set(entries.map(b => b.n))].sort((a, b) => a - b);
    const rows = [...new Set(entries.map(b => b.row))].sort();
    const average = (values, field) => values.reduce((sum, x) => sum + x[field], 0) / values.length;
    const stationX = new Map(stations.map(n => [n, average(entries.filter(x => x.n === n), 'x')]));
    const rowZ = new Map(rows.map(r => [r, average(entries.filter(x => x.row === r), 'z')]));
    const xNumbers = stations.map(s => stationX.get(s));
    const zNumbers = rows.map(r => rowZ.get(r));
    const directional = values => {
      if (values.length < 2) return false;
      const increasing = values[values.length - 1] > values[0];
      if (Math.abs(values[values.length - 1] - values[0]) < 10) return false;
      for (let i = 1; i < values.length; i++) {
        if (increasing ? values[i] < values[i - 1] - 20 : values[i] > values[i - 1] + 20) return false;
      }
      return true;
    };
    const valid = entries.length >= 4 && stations.length >= 2 && rows.length >= 2 &&
      directional(xNumbers) && directional(zNumbers);
    bayData.set(key, { key, title, bins: entries, stations, rows, stationX, rowZ, valid });
  }

  function say(state, message) {
    if (ui.state) ui.state.textContent = state;
    if (ui.message) ui.message.textContent = message;
    panel.dataset.state = state.toLowerCase().replace(/[^a-z]+/g, '-');
  }
  function managerMessage(message, bad = false) {
    if (cm.message) {
      cm.message.textContent = message;
      cm.message.dataset.error = String(bad);
    }
  }
  const option = (value, text) => {
    const el = document.createElement('option');
    el.value = String(value);
    el.textContent = String(text);
    return el;
  };
  function fillSelect(el, values, current, labeler = x => x) {
    if (!el) return;
    el.textContent = '';
    values.forEach(value => el.appendChild(option(value, labeler(value))));
    if (current !== undefined && current !== null) el.value = String(current);
  }
  const cleanCrane = c => ({
    id: String(c.id || ''), bay: String(c.bay || ''), type: String(c.type || ''),
    ltStart: Number(c.ltStart), ltEnd: Number(c.ltEnd),
    ctStart: String(c.ctStart || ''), ctEnd: String(c.ctEnd || ''),
    parkLT: c.parkLT === null || c.parkLT === '' || c.parkLT === undefined ? null : Number(c.parkLT),
    parkCT: c.parkCT === null || c.parkCT === '' || c.parkCT === undefined ? null : String(c.parkCT),
    runway: String(c.runway || 'main'), fixedEnd: String(c.fixedEnd || 'start'),
    carryY: Number(c.carryY)
  });
  const cloneConfig = data => data.map(c => cleanCrane(c));

  function newDefaultCrane(bay, type, index) {
    const b = bayData.get(bay);
    if (!b || !b.valid) return null;
    const isSG = type === 'SG';
    const permitted = isSG && bay === 'EF'
      ? b.bins.filter(x => x.n <= 50 && x.row >= 'A' && x.row <= 'E')
      : b.bins;
    const stations = [...new Set(permitted.map(x => x.n))].sort((a, b) => a - b);
    const rows = [...new Set(permitted.map(x => x.row))].sort();
    if (stations.length < 2 || rows.length < 2 || (isSG && bay === 'EF' && !stations.includes(50))) return null;
    const prefix = bay === 'EF' ? '' : norm(bay) + '-';
    return cleanCrane({
      id: prefix + (isSG ? 'SG' : 'EOT') + '-' + String(index).padStart(2, '0'),
      bay, type, ltStart: stations[0], ltEnd: stations[stations.length - 1],
      ctStart: rows[0], ctEnd: rows[rows.length - 1],
      parkLT: null, parkCT: null, runway: 'main', fixedEnd: 'start',
      carryY: isSG ? DEFAULT_SG_CARRY : DEFAULT_EOT_CARRY
    });
  }
  function defaults() {
    const result = [];
    for (let i = 1; i <= 5; i++) {
      const c = newDefaultCrane('EF', 'EOT', i);
      if (c) result.push(c);
    }
    for (let i = 1; i <= 2; i++) {
      const c = newDefaultCrane('EF', 'SG', i);
      if (c) result.push(c);
    }
    return result;
  }

  function validateConfig(input) {
    if (!Array.isArray(input)) throw Error('The configuration must contain a cranes array.');
    if (input.length > MAX_CRANES) throw Error('Too many cranes (maximum ' + MAX_CRANES + ').');
    const sanitized = [];
    const ids = new Set();
    const counts = new Map();
    for (const raw of input) {
      if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw Error('Each crane must be an object.');
      const c = cleanCrane(raw);
      const b = bayData.get(c.bay);
      if (!b || !b.valid) throw Error(c.id + ': bay ' + c.bay + ' has no reliable numeric LT and lettered CT coordinates in the loaded layout.');
      if (!/^[A-Z0-9-]{4,32}$/.test(c.id)) throw Error('Invalid crane ID: ' + c.id);
      if (ids.has(c.id)) throw Error('Duplicate crane ID: ' + c.id);
      ids.add(c.id);
      counts.set(c.bay, (counts.get(c.bay) || 0) + 1);
      if (counts.get(c.bay) > MAX_PER_BAY) throw Error(c.bay + ': maximum ' + MAX_PER_BAY + ' cranes per bay.');
      if (c.type !== 'EOT' && c.type !== 'SG') throw Error(c.id + ': crane must be EOT or SG.');
      if (!Number.isInteger(c.ltStart) || !Number.isInteger(c.ltEnd) ||
          c.ltStart >= c.ltEnd || !b.stationX.has(c.ltStart) || !b.stationX.has(c.ltEnd))
        throw Error(c.id + ': LT endpoints must be increasing, real station numbers in ' + c.bay + '.');
      if (c.ctStart >= c.ctEnd || !b.rowZ.has(c.ctStart) || !b.rowZ.has(c.ctEnd))
        throw Error(c.id + ': CT endpoints must be real rows in ' + c.bay + '.');
      if (c.parkLT !== null && (!Number.isInteger(c.parkLT) || c.parkLT < c.ltStart ||
        c.parkLT > c.ltEnd || !b.stationX.has(c.parkLT)))
        throw Error(c.id + ': LT parking must lie within the selected station range.');
      if (c.parkCT !== null && (!b.rowZ.has(c.parkCT) || c.parkCT < c.ctStart || c.parkCT > c.ctEnd))
        throw Error(c.id + ': CT parking must lie within the selected row range.');
      if (c.runway !== 'main' && c.runway !== 'secondary')
        throw Error(c.id + ': choose a supported runway group.');
      if (c.fixedEnd !== 'start' && c.fixedEnd !== 'end')
        throw Error(c.id + ': choose the fixed leg row side.');
      const minCarry = c.type === 'EOT' ? 760 : 370;
      const maxCarry = c.type === 'EOT' ? 850 : 430;
      if (!Number.isFinite(c.carryY) || c.carryY < minCarry || c.carryY > maxCarry)
        throw Error(c.id + ': illustrative carrying height must be ' + minCarry + '-' + maxCarry + '.');
      if (c.type === 'SG' && c.bay === 'EF' &&
          (c.ltEnd > 50 || c.ctStart < 'A' || c.ctEnd > 'E'))
        throw Error(c.id + ': EF semi-gantries are physically restricted through EF50 and rows A-E.');
      const accessible = b.bins.filter(x => x.n >= c.ltStart && x.n <= c.ltEnd &&
        x.row >= c.ctStart && x.row <= c.ctEnd);
      if (accessible.length < 2) throw Error(c.id + ': at least two real bins must be reachable.');
      sanitized.push(c);
    }

    // Each actual shared runway must have one consistent rail gauge and SG orientation.
    const grouped = new Map();
    for (const c of sanitized) {
      const key = c.bay + '|' + c.type + '|' + c.runway;
      if (!grouped.has(key)) grouped.set(key, []);
      grouped.get(key).push(c);
    }
    const runwayGroups = new Map();
    const specs = [];
    for (const [key, group] of grouped) {
      const first = group[0];
      const b = bayData.get(first.bay);
      if (first.type === 'SG' && group.some(c => c.ctStart !== first.ctStart ||
         c.ctEnd !== first.ctEnd || c.fixedEnd !== first.fixedEnd))
        throw Error(key + ': semi-gantries sharing a runway must have identical CT endpoints and leg/track orientation.');
      const allZ = group.flatMap(c => b.bins.filter(x => x.row >= c.ctStart && x.row <= c.ctEnd).map(x => x.z));
      const zMin = Math.min(...allZ) - 105;
      const zMax = Math.max(...allZ) + 105;
      const allX = group.flatMap(c => [b.stationX.get(c.ltStart), b.stationX.get(c.ltEnd)]);
      const xMin = Math.min(...allX) - 115;
      const xMax = Math.max(...allX) + 115;
      const track = { left: xMin, right: xMax };
      // LT order is fixed by parking station when supplied, otherwise by ID.
      const ordered = group.slice().sort((a, bb) => {
        const aPos = a.parkLT === null ? null : b.stationX.get(a.parkLT);
        const bPos = bb.parkLT === null ? null : b.stationX.get(bb.parkLT);
        if (aPos !== null && bPos !== null && aPos !== bPos) return aPos - bPos;
        return a.id.localeCompare(bb.id, undefined, { numeric: true });
      });
      const span = (track.right - track.left) / group.length;
      const inset = HALF[first.type] + MIN_LANE_GAP / 2;
      if (span <= inset * 2 + 12)
        throw Error(key + ': runway is too short for ' + group.length + ' protected LT slots.');
      const runway = {
        key, bay: first.bay, type: first.type, group: first.runway,
        xMin, xMax, zMin, zMax, track,
        fixedEnd: first.fixedEnd, ctStart: first.ctStart, ctEnd: first.ctEnd,
        cranes: ordered.map(c => c.id)
      };
      runwayGroups.set(key, runway);
      for (let i = 0; i < ordered.length; i++) {
        const c = ordered[i];
        const allowedXs = [b.stationX.get(c.ltStart), b.stationX.get(c.ltEnd)];
        const bounds = {
          min: Math.max(Math.min(...allowedXs), xMin + i * span + inset),
          max: Math.min(Math.max(...allowedXs), xMin + (i + 1) * span - inset)
        };
        if (bounds.max <= bounds.min + 12)
          throw Error(c.id + ': no free LT travel slot. Adjust its range/parking or crane count.');
        const fixedParkX = c.parkLT === null ? null : b.stationX.get(c.parkLT);
        if (fixedParkX !== null && (fixedParkX < bounds.min || fixedParkX > bounds.max))
          throw Error(c.id + ': parking station is outside its protected LT slot. Choose Auto.');
        const availableRows = b.rows.filter(row => row >= c.ctStart && row <= c.ctEnd);
        const rowZs = availableRows.map(r => b.rowZ.get(r));
        const ctMin = Math.min(...rowZs) - 32;
        const ctMax = Math.max(...rowZs) + 32;
        const parkedZ = c.parkCT === null ? (ctMin + ctMax) / 2 : b.rowZ.get(c.parkCT);
        specs.push({ config: c, bay: b, runway, lane: {
          ...bounds, park: fixedParkX === null ? (bounds.min + bounds.max) / 2 : fixedParkX
        }, ctMin, ctMax, parkedZ, groupKey: key });
      }
    }
    // Different bays have physically independent crane tracks and collision domains.
    const allRunways = Array.from(runwayGroups.values());
    for (let i = 0; i < allRunways.length; i++) {
      for (let j = i + 1; j < allRunways.length; j++) {
        const a = allRunways[i], b = allRunways[j];
        if (a.bay !== b.bay || a.type !== b.type) continue; // Different bays are independent; EOT/SG are at different heights.
        if (a.zMin - 30 <= b.zMax && b.zMin - 30 <= a.zMax &&
            a.xMin - 30 <= b.xMax && b.xMin - 30 <= a.xMax) {
          throw Error(a.key + ' and ' + b.key + ': same-level runway envelopes overlap. Separate tracks need confirmed non-overlapping geometry.');
        }
      }
    }
    for (let i = 0; i < specs.length; i++) {
      const a = specs[i];
      for (let j = i + 1; j < specs.length; j++) {
        const b = specs[j];
        if (a.config.type !== b.config.type) continue;
        if (a.runway.key === b.runway.key) {
          if (Math.abs(a.lane.park - b.lane.park) <
              HALF[a.config.type] * 2 + MIN_LANE_GAP)
            throw Error('Crane parking positions are too close: ' + a.config.id + ', ' + b.config.id);
        }
      }
    }
    return { config: sanitized, specs, runwayGroups };
  }

  // The database is authoritative. Never silently substitute the old browser
  // cache or the seven EF defaults while awaiting an approved configuration.
  let validated = validateConfig([]);
  let currentRunways = [];
  let activeConfig = cloneConfig(validated.config);
  let selectedBay = 'EF';
  let followed = 'EOT-01';
  let visible = true;
  let running = false;
  let mode = 'idle';
  let runIds = [];
  let currentWave = 0;
  let waveTypes = [];
  // Each bay runs independently; its own SG wave precedes its EOT wave.
  let yardWaves = new Map();
  let labelsVisible = true;
  let lastTick = 0;
  let cranes = [];
  let draft = null;
  let draftSelected = null;
  let priorFocus = null;
  let serverReady = false;
  let serverVersion = 0;
  let canEdit = false;
  let csrfToken = '';
  let serverPending = null;
  let serverRequestInFlight = false;
  let savingConfig = false;
  if (ui.configure) { ui.configure.hidden = true; ui.configure.disabled = true; }

  // Shared materials exist only inside this visual module.
  const material = (color, metalness = 0.3) => new THREE.MeshStandardMaterial({
    color, metalness, roughness: metalness > .5 ? .36 : .62
  });
  const yellow = material(0xf7bd24, .38);
  const yellowBright = material(0xffd449, .25);
  const dark = material(0x233347, .53);
  const steel = material(0x8395a9, .62);
  const orange = material(0xf18a31, .28);
  const teal = material(0x13a59f, .4);
  const tealBright = material(0x59c9c1, .3);
  const wheel = material(0x18202a, .7);
  const cableMat = new THREE.MeshBasicMaterial({ color: 0x233144 });
  const columnMat = material(0x708598, .52);

  function cuboid(parent, w, h, d, x, y, z, mat) {
    const mesh = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), mat);
    mesh.position.set(x, y, z);
    parent.add(mesh);
    return mesh;
  }
  function railSet(runway) {
    const upper = runway.type === 'EOT';
    const b = bayData.get(runway.bay);
    const height = upper ? EOT_Y : SEMI_Y;
    const ends = [runway.zMin, runway.zMax];
    const fixedRow = runway.fixedEnd === 'start' ? runway.ctStart : runway.ctEnd;
    const fixedRowZ = b.rowZ.get(fixedRow);
    const groundIndex = upper ? -1 :
      Math.abs(fixedRowZ - ends[0]) <= Math.abs(fixedRowZ - ends[1]) ? 0 : 1;
    for (const [i, z] of ends.entries()) {
      // EF A-side fixed leg runs on ground rail; opposite E side is elevated track.
      const railY = upper || i !== groundIndex ? height : 12;
      cuboid(root, runway.xMax - runway.xMin, 12, 20,
        (runway.xMin + runway.xMax) / 2, railY + 12, z, dark);
      cuboid(root, runway.xMax - runway.xMin, 6, 12,
        (runway.xMin + runway.xMax) / 2, railY + 21, z, steel);
      for (const x of [runway.xMin, runway.xMax]) {
        cuboid(root, 32, 34, 34, x, railY + 15, z, upper ? yellow : teal);
      }
      if (!upper && i !== groundIndex) {
        for (let k = 0; k <= 5; k++) {
          const x = mix(runway.xMin, runway.xMax, k / 5);
          cuboid(root, 20, height - 18, 22, x, height / 2, z, columnMat);
        }
      }
    }
  }
  function makeLabel(parent, text, color) {
    const canvas = document.createElement('canvas');
    canvas.width = 512;
    canvas.height = 128;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    ctx.fillStyle = '#152539';
    ctx.fillRect(8, 17, 496, 94);
    ctx.strokeStyle = color;
    ctx.lineWidth = 7;
    ctx.strokeRect(9, 18, 493, 92);
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillStyle = '#ffffff';
    ctx.font = 'bold 45px sans-serif';
    ctx.fillText(text, 256, 64);
    const sprite = new THREE.Sprite(new THREE.SpriteMaterial({
      map: new THREE.CanvasTexture(canvas), transparent: true, depthTest: false
    }));
    sprite.position.set(0, 87, 0);
    sprite.scale.set(172, 41, 1);
    parent.add(sprite);
  }
  function makeCrane(spec) {
    const c = spec.config;
    const upper = c.type === 'EOT';
    const height = upper ? EOT_Y : SEMI_Y;
    const track = { left: spec.runway.zMin, right: spec.runway.zMax };
    const centerZ = (track.left + track.right) / 2;
    const halfSpanZ = (track.right - track.left) / 2;
    const bridge = new THREE.Group();
    bridge.name = c.id + (upper ? ' overhead EOT bridge' : ' lower semi-gantry bridge');
    bridge.position.set(spec.lane.park, height, centerZ);
    root.add(bridge);
    const main = upper ? yellow : teal;
    const trim = upper ? yellowBright : tealBright;
    const width = track.right - track.left;
    for (const sideX of [-38, 38]) {
      cuboid(bridge, 24, upper ? 42 : 45, width + 12, sideX, 0, 0, main);
      cuboid(bridge, 27, 8, width + 16, sideX, 25, 0, trim);
      cuboid(bridge, 29, 6, width + 16, sideX, -24, 0, dark);
    }
    for (const atZ of [-halfSpanZ, halfSpanZ]) {
      cuboid(bridge, 124, 19, 34, 0, 5, atZ, main);
      for (const atX of [-42, 42]) for (const offsetZ of [-13, 13]) {
        const w = new THREE.Mesh(new THREE.CylinderGeometry(12, 12, 12, 10), wheel);
        w.rotation.z = Math.PI / 2;
        w.position.set(atX, -30, atZ + offsetZ);
        bridge.add(w);
      }
    }
    if (!upper) {
      const fixedRow = c.fixedEnd === 'start' ? c.ctStart : c.ctEnd;
      const rowZ = spec.bay.rowZ.get(fixedRow);
      const legZ = Math.abs(rowZ - track.left) <= Math.abs(rowZ - track.right)
        ? -halfSpanZ : halfSpanZ;
      // The A-side is the fixed structural leg, but the entire bridge travels in LT.
      // The other side rides on the elevated fixed runway (see railSet).
      cuboid(bridge, 32, height - 38, 42, 0, -(height - 38) / 2 - 12, legZ, teal);
      cuboid(bridge, 108, 24, 65, 0, -(height - 38) - 10, legZ, dark);
      cuboid(bridge, 70, 16, 50, 0, -height + 33, legZ, tealBright);
    }
    const trolley = new THREE.Group();
    trolley.name = c.id + ' CT trolley';
    trolley.position.set(0, -31, 0);
    bridge.add(trolley);
    cuboid(trolley, 108, 18, 87, 0, 0, 0, upper ? orange : tealBright);
    cuboid(trolley, 79, 13, 69, 0, 14, 0, dark);
    cuboid(trolley, 53, 19, 50, 0, -14, 0, steel);
    for (const x of [-39, 39]) for (const z of [-32, 32]) {
      const w = new THREE.Mesh(new THREE.CylinderGeometry(11, 11, 11, 10), wheel);
      w.rotation.z = Math.PI / 2;
      w.position.set(x, -16, z);
      trolley.add(w);
    }
    const magnet = new THREE.Group();
    magnet.name = c.id + ' hoist and magnet';
    trolley.add(magnet);
    cuboid(magnet, 101, 19, 54, 0, 0, 0, dark);
    cuboid(magnet, 108, 7, 59, 0, -12, 0, steel);
    cuboid(magnet, 73, 10, 34, 0, 14, 0, main);
    const cables = [];
    for (const x of [-31, 31]) for (const z of [-17, 17]) {
      cables.push(cuboid(trolley, 2.5, 1, 2.5, x, -20, z, cableMat));
    }
    makeLabel(bridge, c.id, upper ? '#ffd044' : '#55d5ce');
    const markerGroup = new THREE.Group();
    markerGroup.name = c.id + ' temporary visual markers';
    root.add(markerGroup);
    const crane = {
      id: c.id, bay: c.bay, type: c.type, config: c,
      lane: spec.lane, height, centerZ, track,
      ctMin: spec.ctMin, ctMax: spec.ctMax, carry: c.carryY,
      park: { x: spec.lane.park, z: spec.parkedZ, y: c.carryY },
      bridge, trolley, magnet, cables, markerGroup,
      pose: null, task: null, status: 'PARKED'
    };
    crane.pose = { ...crane.park };
    return crane;
  }

  function disposeCraneObjects() {
    root.traverse(obj => {
      if (obj.geometry && obj.geometry.dispose) obj.geometry.dispose();
      if (obj.isSprite && obj.material) {
        obj.material.map?.dispose?.();
        obj.material.dispose?.();
      }
    });
    while (root.children.length) root.remove(root.children[0]);
  }
  function buildModels(plan) {
    stop(false);
    disposeCraneObjects();
    currentRunways = Array.from(plan.runwayGroups.values());
    for (const runway of currentRunways) railSet(runway);
    cranes = plan.specs.map(makeCrane);
    cranes.forEach(c => {
      putPose(c, { ...c.park });
      c.bridge.traverse(obj => { if (obj.isSprite) obj.visible = labelsVisible; });
    });
    root.visible = visible;
  }
  function findCrane(id) { return cranes.find(c => c.id === id) || null; }
  function overlappingZ(a, b, margin = 0) {
    return a.ctMin - margin <= b.ctMax && b.ctMin - margin <= a.ctMax;
  }
  function putPose(crane, pose) {
    crane.pose = { x: pose.x, z: pose.z, y: pose.y };
    crane.bridge.position.x = pose.x;
    crane.trolley.position.z = pose.z - crane.centerZ;
    const trolleyWorldY = crane.height - 31;
    const localMagY = pose.y - trolleyWorldY;
    crane.magnet.position.y = localMagY;
    const top = -21;
    const bottom = localMagY + 16;
    const cableLength = Math.max(2, top - bottom);
    for (const cable of crane.cables) {
      cable.scale.y = cableLength;
      cable.position.y = (top + bottom) / 2;
    }
  }
  function isSafePose(crane, pose) {
    const EPS = 1e-5;
    if (!Number.isFinite(pose.x) || !Number.isFinite(pose.y) || !Number.isFinite(pose.z)) return false;
    if (pose.x < crane.lane.min - EPS || pose.x > crane.lane.max + EPS) return false;
    if (pose.z < crane.ctMin - EPS || pose.z > crane.ctMax + EPS) return false;
    if (pose.y < 28 || pose.y > crane.carry + EPS) return false;
    // Stationary elevated semi-gantry rail/columns are obstacles even when
    // the semi-gantry bridge itself is parked far away.
    if (crane.type === 'EOT' && pose.y < CROSS_LEVEL_LOWER_THRESHOLD) {
      for (const runway of currentRunways) {
        if (runway.bay !== crane.bay || runway.type !== 'SG') continue;
        const b = bayData.get(runway.bay);
        const fixedRow = runway.fixedEnd === 'start' ? runway.ctStart : runway.ctEnd;
        const fixedZ = b.rowZ.get(fixedRow);
        const elevatedZ = Math.abs(fixedZ - runway.zMin) < Math.abs(fixedZ - runway.zMax)
          ? runway.zMax : runway.zMin;
        if (pose.x >= runway.xMin - 70 && pose.x <= runway.xMax + 70 &&
            Math.abs(pose.z - elevatedZ) < 80) return false;
      }
    }
    for (const other of cranes) {
      if (other === crane || other.bay !== crane.bay) continue;
      if (other.type === crane.type) {
        // Any same-level bridge whose physical CT spans overlap must retain LT separation.
        if (overlappingZ(crane, other, 40) &&
            Math.abs(pose.x - other.pose.x) < HALF[crane.type] * 2 + MIN_LANE_GAP - EPS) return false;
      } else {
        const eot = crane.type === 'EOT' ? { pose, ctMin: crane.ctMin, ctMax: crane.ctMax } : other;
        const sg = crane.type === 'SG' ? { pose, ctMin: crane.ctMin, ctMax: crane.ctMax } : other;
        if (eot.pose.y < CROSS_LEVEL_LOWER_THRESHOLD &&
            eot.pose.z >= sg.ctMin - 90 && eot.pose.z <= sg.ctMax + 90 &&
            Math.abs(eot.pose.x - sg.pose.x) < CROSS_LEVEL_EXCLUSION_X - EPS) return false;
      }
    }
    return true;
  }
  function isSafeSweep(crane, target) {
    // Subdivide the whole traversed segment, not just its last endpoint.
    const from = crane.pose;
    const steps = Math.max(1, Math.ceil(Math.max(
      Math.abs(target.x - from.x) / 12,
      Math.abs(target.z - from.z) / 20,
      Math.abs(target.y - from.y) / 18
    )));
    for (let i = 1; i <= steps; i++) {
      const t = i / steps;
      if (!isSafePose(crane, {
        x: mix(from.x, target.x, t), z: mix(from.z, target.z, t),
        y: mix(from.y, target.y, t)
      })) return false;
    }
    return true;
  }

  function mark(crane, code, color) {
    const loc = binCenters[code];
    if (!loc) return;
    const ring = new THREE.Mesh(
      new THREE.RingGeometry(32, 45, 28),
      new THREE.MeshBasicMaterial({ color, side: THREE.DoubleSide,
        transparent: true, opacity: .88, depthTest: false, depthWrite: false })
    );
    ring.rotation.x = -Math.PI / 2;
    ring.position.set(loc.x, 29, loc.z);
    ring.renderOrder = 10005;
    crane.markerGroup.add(ring);
  }
  function clearMarkers(crane) {
    for (const ring of crane.markerGroup.children.slice()) {
      crane.markerGroup.remove(ring);
      ring.geometry.dispose();
      ring.material.dispose();
    }
  }
  function cleanupTask(crane) {
    const task = crane.task;
    if (!task) { clearMarkers(crane); return; }
    if (task.fakeLift) {
      task.fakeLift.parent?.remove(task.fakeLift);
      if (task.ownsLiftGeometry) task.fakeLift.geometry.dispose();
      task.fakeLift.material.dispose();
      task.fakeLift = null;
    }
    if (task.sample) {
      task.sample.parent?.remove(task.sample);
      task.sample.geometry.dispose();
      task.sample.material.dispose();
      task.sample = null;
    }
    if (task.originalMesh) {
      task.originalMesh.visible = task.originalVisible;
      task.originalMesh = null;
    }
    clearMarkers(crane);
    crane.task = null;
  }
  function plateTops() {
    const highest = new Map();
    const allTops = new Map();
    for (const entry of itemMeshes || []) {
      const mesh = entry?.mesh;
      if (!mesh) continue;
      const code = norm(mesh.userData?.bin);
      if (!binCenters[code] || !parsedBinCodes.has(code)) continue;
      const h = mesh.geometry?.parameters?.height || 2;
      const top = mesh.position.y + h * Math.abs(mesh.scale?.y || 1) / 2;
      if (top > (allTops.get(code) ?? 25)) allTops.set(code, top);
      if (!isPlate(mesh.userData) || mesh.visible === false) continue;
      const prior = highest.get(code);
      if (!prior || top > prior.top) highest.set(code, { mesh, top });
    }
    return { highest, allTops };
  }
  function availableBin(crane, b) {
    const cfg = crane.config;
    if (b.bay !== crane.bay) return false;
    if (b.n < cfg.ltStart || b.n > cfg.ltEnd || b.row < cfg.ctStart || b.row > cfg.ctEnd) return false;
    if (b.x < crane.lane.min || b.x > crane.lane.max) return false;
    if (b.z < crane.ctMin || b.z > crane.ctMax) return false;
    if (crane.type === 'SG' && crane.bay === 'EF' && !(b.n <= 50 && b.row <= 'E')) return false;
    if (crane.type === 'EOT') {
      // Exclude pickups/drops near the fixed elevated SG runway and columns.
      // Carry-height travel above them is still allowed where clear.
      for (const runway of currentRunways) {
        if (runway.bay !== crane.bay || runway.type !== 'SG') continue;
        const bay = bayData.get(runway.bay);
        const fixedRow = runway.fixedEnd === 'start' ? runway.ctStart : runway.ctEnd;
        const fixedZ = bay.rowZ.get(fixedRow);
        const elevatedZ = Math.abs(fixedZ - runway.zMin) < Math.abs(fixedZ - runway.zMax)
          ? runway.zMax : runway.zMin;
        if (b.x >= runway.xMin - 70 && b.x <= runway.xMax + 70 &&
            Math.abs(b.z - elevatedZ) < 80) return false;
      }
      // Do not lower near any lower bridge on a conflicting CT span.
      const sgCranes = cranes.filter(c => c.bay === crane.bay && c.type === 'SG');
      if (sgCranes.some(s => b.z >= s.ctMin - 90 && b.z <= s.ctMax + 90 &&
          Math.abs(b.x - s.pose.x) < CROSS_LEVEL_EXCLUSION_X + 10)) return false;
    }
    return true;
  }
  function hasClearCargoCorridor(source, destination, allTops, crane) {
    const dx = destination.x - source.x;
    const dz = destination.z - source.z;
    const lengthSq = dx * dx + dz * dz;
    for (const [code, top] of allTops) {
      if (code === source.code || code === destination.code || parseBin(code)?.bay !== crane.bay) continue;
      if (top < crane.carry - 65) continue;
      const p = binCenters[code];
      if (!p) continue;
      const t = lengthSq > 1e-8
        ? clamp(((p.x - source.x) * dx + (p.z - source.z) * dz) / lengthSq, 0, 1) : 0;
      if (Math.hypot(p.x - (source.x + t * dx), p.z - (source.z + t * dz)) < 85) return false;
    }
    return true;
  }
  function makeRoute(crane) {
    const { highest, allTops } = plateTops();
    const candidates = bayData.get(crane.bay).bins.filter(b => availableBin(crane, b) &&
      (allTops.get(b.code) ?? 25) < crane.carry - 85);
    if (candidates.length < 2) return null;
    const real = candidates.filter(b => {
      const p = highest.get(b.code);
      if (!p) return false;
      const liftedHalfX = (p.mesh.geometry?.parameters?.width || 0) *
        Math.abs(p.mesh.scale?.x || 1) / 2;
      return liftedHalfX <= HALF[crane.type] &&
        p.top < crane.carry - 85 &&
        p.top >= (allTops.get(b.code) ?? 25) - 2 &&
        p.mesh.position.x >= crane.lane.min && p.mesh.position.x <= crane.lane.max;
    });
    const useReal = real.length > 0;
    const startCandidates = useReal ? real : candidates;
    const source = startCandidates[Math.floor(Math.random() * startCandidates.length)];
    let destinations = candidates.filter(b => b.code !== source.code &&
      hasClearCargoCorridor(source, b, allTops, crane));
    if (!destinations.length) return null;
    const farther = destinations.filter(b => Math.hypot(b.x - source.x, b.z - source.z) > 95);
    if (farther.length) destinations = farther;
    const destination = destinations[Math.floor(Math.random() * destinations.length)];
    const realMesh = useReal ? highest.get(source.code).mesh : null;
    const thickness = realMesh?.geometry?.parameters?.height || 3;
    const actualY = realMesh?.position.y;
    const sourceTop = realMesh
      ? actualY + thickness * Math.abs(realMesh.scale?.y || 1) / 2
      : Math.min(crane.carry - 75, (allTops.get(source.code) ?? 25) + thickness);
    const destTop = allTops.get(destination.code) ?? 25;
    const destY = Math.min(crane.carry - 75, destTop + thickness / 2);
    const magnetOffset = 21 + thickness / 2;
    return {
      source: source.code, destination: destination.code,
      id: String(realMesh?.userData?.plate_id || 'DEMO-PLATE'),
      actual: !!realMesh, realMesh,
      srcX: realMesh ? realMesh.position.x : source.x,
      srcZ: realMesh ? realMesh.position.z : source.z,
      srcY: realMesh ? actualY : sourceTop - thickness / 2,
      destX: destination.x, destZ: destination.z, destY,
      pickupY: clamp(sourceTop + 21, 30, crane.carry),
      dropY: clamp(destY + magnetOffset, 30, crane.carry),
      thickness, magnetOffset
    };
  }

  function makeTask(crane) {
    const route = makeRoute(crane);
    const task = {
      route, elapsed: 0, phase: -1, done: false, waitMs: 0,
      fakeLift: null, originalMesh: null, originalVisible: false,
      ownsLiftGeometry: false, sample: null
    };
    crane.task = task;
    crane.status = route ? 'ASSIGNED' : 'POSITION ONLY';
    if (route) {
      if (!route.actual) {
        task.sample = new THREE.Mesh(new THREE.BoxGeometry(132, route.thickness, 59),
          material(0x90afc9, .48));
        task.sample.position.set(route.srcX, route.srcY, route.srcZ);
        scene.add(task.sample);
      }
      mark(crane, route.source, 0x23bc78);
      mark(crane, route.destination, 0x2bbcff);
    }
  }
  function lift(crane) {
    const task = crane.task;
    const route = task?.route;
    if (!route || task.fakeLift) return;
    if (route.realMesh) {
      task.originalMesh = route.realMesh;
      task.originalVisible = route.realMesh.visible;
      task.fakeLift = new THREE.Mesh(route.realMesh.geometry, material(0xb9cde0, .66));
      task.fakeLift.scale.copy(route.realMesh.scale);
      task.fakeLift.rotation.copy(route.realMesh.rotation);
      task.fakeLift.position.copy(route.realMesh.position);
      route.realMesh.visible = false;
    } else {
      if (task.sample) task.sample.visible = false;
      task.ownsLiftGeometry = true;
      task.fakeLift = new THREE.Mesh(
        new THREE.BoxGeometry(132, route.thickness, 59), material(0xb9cde0, .66));
      task.fakeLift.position.set(route.srcX, route.srcY, route.srcZ);
    }
    scene.add(task.fakeLift);
  }
  function cargoPosition(crane) {
    const task = crane.task;
    if (!task?.fakeLift || !task.route) return;
    task.fakeLift.position.set(crane.pose.x,
      crane.pose.y - task.route.magnetOffset, crane.pose.z);
  }
  function releaseCargo(crane) {
    const task = crane.task;
    if (task?.fakeLift && task.route) {
      const r = task.route;
      task.fakeLift.position.set(r.destX, r.destY, r.destZ);
    }
  }
  // If no route is reachable inside the protected LT slot, demonstrate only
  // constrained LT/CT/hoist positioning, never invent a physically unsafe lift.
  function poseAt(crane, task, elapsed) {
    const r = task.route;
    const park = crane.park;
    const laneWidth = crane.lane.max - crane.lane.min;
    const xA = r ? r.srcX : clamp(park.x - laneWidth * .19, crane.lane.min, crane.lane.max);
    const xB = r ? r.destX : clamp(park.x + laneWidth * .19, crane.lane.min, crane.lane.max);
    const zA = r ? r.srcZ : clamp(park.z - (crane.ctMax - crane.ctMin) * .2, crane.ctMin, crane.ctMax);
    const zB = r ? r.destZ : clamp(park.z + (crane.ctMax - crane.ctMin) * .2, crane.ctMin, crane.ctMax);
    const lowerY = r ? r.pickupY : crane.carry - 48;
    const destLowerY = r ? r.dropY : crane.carry - 48;
    if (elapsed >= CYCLE_MS) return { ...park };
    let phase = 0;
    let within = elapsed;
    while (phase < phaseMs.length - 1 && within >= phaseMs[phase]) {
      within -= phaseMs[phase];
      phase++;
    }
    const t = ease(within / phaseMs[phase]);
    switch (phase) {
      case 0: return { x: mix(park.x, xA, t), z: mix(park.z, zA, t), y: crane.carry };
      case 1: return { x: xA, z: zA, y: mix(crane.carry, lowerY, t) };
      case 2: return { x: xA, z: zA, y: mix(lowerY, crane.carry, t) };
      case 3: return { x: mix(xA, xB, t), z: mix(zA, zB, t), y: crane.carry };
      case 4: return { x: xB, z: zB, y: mix(crane.carry, destLowerY, t) };
      default: {
        const raise = ease(clamp(within / 1250, 0, 1));
        const back = ease((within - 1250) / (phaseMs[5] - 1250));
        return {
          x: mix(xB, park.x, back), z: mix(zB, park.z, back),
          y: mix(destLowerY, crane.carry, raise)
        };
      }
    }
  }
  function phaseAt(elapsed) {
    if (elapsed >= CYCLE_MS) return 5;
    let remaining = elapsed;
    for (let i = 0; i < phaseMs.length; i++) {
      if (remaining < phaseMs[i]) return i;
      remaining -= phaseMs[i];
    }
    return 5;
  }
  function updateTask(crane, dt) {
    const task = crane.task;
    if (!task || task.done) return;
    const next = Math.min(CYCLE_MS + HOLD_MS, task.elapsed + dt);
    const target = poseAt(crane, task, next);
    if (!isSafeSweep(crane, target)) {
      task.waitMs += dt;
      crane.status = 'WAITING - CLEARANCE';
      // An unresolvable route must terminate cleanly, not hang indefinitely.
      if (task.waitMs >= 6500) {
        cleanupTask(crane);
        putPose(crane, { ...crane.park });
        crane.status = 'BLOCKED - SAFELY CANCELLED';
      }
      return;
    }
    task.waitMs = 0;
    const stage = phaseAt(next);
    if (task.route && next >= 5000 && !task.fakeLift) lift(crane);
    putPose(crane, target);
    if (task.route && next >= 16000) releaseCargo(crane);
    else if (task.fakeLift) cargoPosition(crane);
    task.elapsed = next;
    task.phase = stage;
    crane.status = next >= CYCLE_MS ? 'PLACED - RESTORING' :
      (task.route ? phaseLabels[stage] : 'Position-only ' + phaseLabels[stage]);
    if (next >= CYCLE_MS + HOLD_MS) {
      cleanupTask(crane);
      putPose(crane, { ...crane.park });
      crane.status = 'COMPLETED';
    }
  }
  function finished(crane) {
    return crane.status === 'COMPLETED' || crane.status === 'BLOCKED - SAFELY CANCELLED';
  }

  function selectedCranes() { return cranes.filter(c => c.bay === selectedBay); }
  function selectedCrane() { return findCrane(ui.select?.value) || selectedCranes()[0] || null; }
  function syncControls() {
    const have = selectedCranes().length > 0;
    if (ui.run) ui.run.disabled = running || !visible || !have;
    if (ui.runAll) ui.runAll.disabled = running || !visible || !have;
    if (ui.runYard) ui.runYard.disabled = running || !visible || !cranes.length;
    if (ui.stop) ui.stop.disabled = !running;
    if (ui.select) ui.select.disabled = running || !have;
    if (ui.bay) ui.bay.disabled = running;
    if (ui.visibility) {
      ui.visibility.textContent = visible ? 'Hide Cranes' : 'Show Cranes';
      ui.visibility.setAttribute('aria-pressed', String(visible));
    }
    if (ui.configure) ui.configure.disabled = running || !serverReady || !canEdit || savingConfig;
  }
  function progress(value) {
    const pct = Math.round(clamp(value, 0, 1) * 100);
    if (ui.progress) {
      ui.progress.style.width = pct + '%';
      ui.progress.parentElement?.setAttribute('aria-valuenow', String(pct));
    }
  }
  function refreshPanel() {
    const chosen = selectedCrane();
    const task = chosen?.task;
    const route = task?.route;
    if (ui.plate) ui.plate.textContent = route ? route.id + (route.actual ? '' : ' (SAMPLE)') : '-';
    if (ui.source) ui.source.textContent = route?.source || '-';
    if (ui.destination) ui.destination.textContent = route?.destination || '-';
    if (ui.step) ui.step.textContent = task ? phaseAt(task.elapsed) + 1 + ' / 6' : '0 / 6';
    if (ui.countdown) ui.countdown.textContent = task
      ? Math.ceil(Math.max(0, CYCLE_MS - task.elapsed) / 1000) + 's'
      : running ? 'Scheduled' : '20s';
    if (mode === 'all' || mode === 'yard') {
      const active = runIds.map(findCrane).filter(Boolean);
      const average = active.reduce((sum, c) => sum +
        (finished(c) ? 1 : (c.task ? c.task.elapsed / (CYCLE_MS + HOLD_MS) : 0)), 0) /
        Math.max(1, active.length);
      progress(average);
    } else {
      progress(task ? task.elapsed / (CYCLE_MS + HOLD_MS) : 0);
    }
    if (ui.statusList) {
      ui.statusList.textContent = '';
      for (const c of selectedCranes()) {
        const row = document.createElement('div');
        row.className = 'ef-crane-unit' + (c.id === chosen?.id ? ' is-selected' : '');
        const name = document.createElement('strong');
        name.textContent = c.id;
        const status = document.createElement('span');
        status.textContent = c.status;
        row.append(name, status);
        ui.statusList.appendChild(row);
      }
    }
  }
  function stop(reset = false) {
    const wasRunning = running;
    running = false;
    mode = 'idle';
    currentWave = 0;
    waveTypes = [];
    yardWaves.clear();
    runIds = [];
    for (const c of cranes) {
      cleanupTask(c);
      putPose(c, { ...c.park });
      c.status = 'PARKED';
    }
    syncControls();
    refreshPanel();
    if (reset) say('Ready', 'All crane visualizations returned directly to validated parking positions.');
    else if (wasRunning) say('Stopped', 'All simulated moves stopped. Original displayed plates restored.');
  }
  function startWave(index) {
    currentWave = index;
    const type = waveTypes[index];
    for (const c of cranes) {
      if (!runIds.includes(c.id) || c.type !== type) continue;
      cleanupTask(c);
      putPose(c, { ...c.park });
      makeTask(c);
    }
    const first = cranes.find(c => runIds.includes(c.id) && c.type === type);
    if (first) followed = first.id;
    say('Running', type === 'SG'
      ? selectedBay + ': lower semi-gantries are moving within their protected LT and CT limits.'
      : selectedBay + ': upper EOT cranes are moving in protected LT slots; lower cranes parked.');
  }
  // Plant-wide demonstration: separate bays animate in parallel, while each bay
  // retains its OWN two-stage SG/EOT scheduling and all existing clearance rules.
  // No new physical crane commands or server-side operations are performed.
  function startYardBayWave(bay, index) {
    const state = yardWaves.get(bay);
    if (!state || index >= state.types.length) return;
    state.index = index;
    const type = state.types[index];
    for (const c of cranes) {
      if (c.bay !== bay || c.type !== type || !runIds.includes(c.id)) continue;
      cleanupTask(c);
      putPose(c, { ...c.park });
      makeTask(c);
    }
  }

  function runEntireYard() {
    if (running || !visible || !cranes.length) return false;
    stop(false);
    running = true;
    mode = 'yard';
    runIds = cranes.map(c => c.id);
    for (const bay of BAY_DEFS.map(x => x[0])) {
      const inBay = cranes.filter(c => c.bay === bay);
      if (!inBay.length) continue;
      const types = ['SG', 'EOT'].filter(type => inBay.some(c => c.type === type));
      yardWaves.set(bay, { types, index: 0, done: false });
    }
    for (const bay of yardWaves.keys()) startYardBayWave(bay, 0);
    lastTick = performance.now();
    syncControls();
    refreshPanel();
    say('Running', 'Entire yard: ' + runIds.length + ' cranes across ' + yardWaves.size +
      ' independent bay(s). SG/EOT clearances remain enforced inside each bay.');
    return true;
  }

  function runSelected() {
    if (running || !visible) return;
    const c = selectedCrane();
    if (!c) return;
    stop(false);
    running = true;
    mode = 'selected';
    runIds = [c.id];
    followed = c.id;
    makeTask(c);
    lastTick = performance.now();
    syncControls();
    refreshPanel();
    say('Running', c.id + ': ' + (c.task.route
      ? 'Pickup, LT/CT transfer and placement preview.'
      : 'No two-bin route in its protected slot; positioning only.'));
  }
  function runAll() {
    if (running || !visible) return;
    const set = selectedCranes();
    if (!set.length) return;
    stop(false);
    running = true;
    mode = 'all';
    runIds = set.map(c => c.id);
    waveTypes = ['SG', 'EOT'].filter(type => set.some(c => c.type === type));
    lastTick = performance.now();
    startWave(0);
    syncControls();
    refreshPanel();
  }
  function followCamera() {
    if (!running || !visible || mode === 'yard' || !ui.follow?.checked) return;
    const camera = getCamera?.();
    const controls = getControls?.();
    const c = findCrane(mode === 'selected' ? selectedCrane()?.id : followed);
    if (!camera || !controls || !c) return;
    const center = new THREE.Vector3(c.pose.x, c.height * .5, c.pose.z);
    const range = c.lane.max - c.lane.min;
    const span = Math.max(650, Math.min(1650, range * 1.4));
    const target = camera.isOrthographicCamera
      ? camera.position.clone().add(center.clone().sub(controls.target))
      : new THREE.Vector3(center.x + span * .8, center.y + span * .75, center.z + span * .84);
    controls.target.lerp(center, .075);
    camera.position.lerp(target, .075);
  }
  function update(timestamp) {
    if (!running) return;
    const now = Number.isFinite(timestamp) && timestamp > 0 ? timestamp : performance.now();
    const dt = clamp(now - lastTick, 0, 90);
    lastTick = now;
    if (mode === 'selected') {
      const c = findCrane(runIds[0]);
      if (!c) { stop(); return; }
      updateTask(c, dt);
      if (finished(c)) {
        running = false;
        mode = 'idle';
        say(c.status.startsWith('BLOCKED') ? 'Blocked' : 'Completed',
          c.id + ': ' + (c.status.startsWith('BLOCKED')
            ? 'route safely cancelled; no simulated crossing occurred.'
            : 'cycle finished; original plate positions restored.'));
        syncControls();
      } else if (c.status === 'WAITING - CLEARANCE') {
        say('Waiting', c.id + ' stopped before a protected clearance boundary.');
      }
    } else if (mode === 'yard') {
      // Advance every bay, even if one bay is waiting or has cancelled a route.
      // Within a bay, the established lower/upper wave ordering is retained.
      for (const [bay, state] of yardWaves) {
        if (state.done) continue;
        const currentType = state.types[state.index];
        const active = cranes.filter(c => c.bay === bay && c.type === currentType && runIds.includes(c.id));
        for (const c of active) updateTask(c, dt);
        if (active.every(finished)) {
          if (state.index + 1 < state.types.length) startYardBayWave(bay, state.index + 1);
          else state.done = true;
        }
      }
      if ([...yardWaves.values()].every(state => state.done)) {
        const count = runIds.length;
        const blocked = cranes.filter(c => runIds.includes(c.id) && c.status.startsWith('BLOCKED')).length;
        running = false;
        mode = 'idle';
        say('Completed', 'Plant-wide ' + count + '-crane simulation finished.' +
          (blocked ? ' ' + blocked + ' blocked movement(s) safely cancelled.' : '') +
          ' No original plate positions were changed.');
        syncControls();
      }
    } else if (mode === 'all') {
      const active = cranes.filter(c => runIds.includes(c.id) && c.type === waveTypes[currentWave]);
      for (const c of active) updateTask(c, dt);
      if (active.every(finished)) {
        if (currentWave + 1 < waveTypes.length) startWave(currentWave + 1);
        else {
          running = false;
          mode = 'idle';
          const blocked = runIds.map(findCrane).filter(c => c?.status.startsWith('BLOCKED')).length;
          say('Completed', 'Coordinated ' + selectedBay + ' simulation finished.' +
            (blocked ? ' ' + blocked + ' blocked route(s) safely cancelled.' : '') +
            ' Original plate positions restored.');
          syncControls();
        }
      }
    }
    refreshPanel();
    followCamera();
  }

  function renderSelectors(preferredId = '') {
    const bays = BAY_DEFS.map(x => x[0]);
    fillSelect(ui.bay, bays, selectedBay, k => BAY_LABELS[k]);
    const set = selectedCranes();
    const pick = set.find(c => c.id === preferredId) || set[0] || null;
    fillSelect(ui.select, set.map(c => c.id), pick?.id, id => {
      const crane = findCrane(id);
      return id + (crane?.type === 'EOT' ? ' · Upper EOT' : ' · Lower Semi-Gantry');
    });
    const countEOT = set.filter(c => c.type === 'EOT').length;
    const countSG = set.filter(c => c.type === 'SG').length;
    if (ui.subtitle) ui.subtitle.textContent = selectedBay + ' · ' + countEOT + ' EOT + ' + countSG + ' semi-gantry';
    if (ui.runAll) ui.runAll.textContent = '▶ Run All ' + set.length + ' (Coordinated)';
    if (ui.runYard) ui.runYard.textContent = '▶ Run Entire Yard (' + cranes.length + ' Cranes)';
    if (ui.unitsTitle) ui.unitsTitle.textContent = 'Crane status (' + set.length + ' units)';
    if (ui.summary) ui.summary.textContent = selectedBay === 'EF'
      ? 'EF: five upper EOT and two lower SG by default. SG fixed leg A, elevated track E, LT through EF50, CT rows A-E. Shared LT groups use no-overtaking protected slots. All clearance dimensions are illustrative.'
      : 'Bay ' + selectedBay + ': ' + set.length + ' configured crane(s). Shared LT groups have protected slots and no overtaking. Unknown physical runway dimensions require engineering confirmation.';
    syncControls();
    refreshPanel();
  }
  function setBay(bay) {
    if (!bayData.has(bay) || running) return;
    selectedBay = bay;
    renderSelectors();
    const set = selectedCranes();
    say(set.length ? 'Ready' : 'No cranes', set.length
      ? selectedBay + ': ' + set.length + ' visual crane(s) available.'
      : selectedBay + ': no cranes configured. Open Configure Cranes to add EOT or semi-gantry.');
  }

  // Administrators see the same approved configuration as everyone else.
  function refreshEditorPermission() {
    if (ui.configure) ui.configure.hidden = !canEdit;
    if (!canEdit && mgr?.hidden === false) closeManager();
    syncControls();
  }

  function applySharedConfiguration(payload, source = 'refresh') {
    if (!payload || !Array.isArray(payload.cranes) || !Number.isSafeInteger(payload.version)) {
      throw Error('Server returned an invalid crane configuration payload.');
    }
    const plan = validateConfig(payload.cranes);
    const previousSelection = ui.select?.value || followed;
    buildModels(plan);
    activeConfig = cloneConfig(plan.config);
    serverVersion = payload.version;
    serverReady = true;
    serverPending = null;
    if (typeof payload.canEdit === 'boolean') canEdit = payload.canEdit;
    if (typeof payload.csrfToken === 'string') csrfToken = payload.csrfToken;
    refreshEditorPermission();
    renderSelectors(previousSelection);
    if (source === 'save') {
      say('Ready', activeConfig.length + ' visual cranes saved to PostgreSQL. ' +
        'The approved configuration is shared across browsers.');
    } else if (source === 'initial') {
      say(activeConfig.length ? 'Ready' : 'No cranes', activeConfig.length
        ? 'Loaded ' + activeConfig.length + ' centrally approved cranes from PostgreSQL.'
        : 'No shared crane configuration is saved. An administrator can import the crane JSON and save it.');
    } else {
      say('Ready', 'Shared crane configuration updated to version ' + serverVersion +
        ' (' + activeConfig.length + ' cranes).');
    }
  }

  function applyPendingSharedConfiguration() {
    if (!serverPending || running || mgr?.hidden === false || savingConfig) return;
    const pending = serverPending;
    try {
      applySharedConfiguration(pending);
    } catch (err) {
      serverPending = null;
      console.error('[Crane Demo] Shared update rejected:', err);
      say('Unavailable', 'A newer shared configuration could not be displayed: ' + err.message);
    }
  }

  async function refreshSharedConfiguration(initial = false) {
    if (serverRequestInFlight || savingConfig || (!initial && document.hidden)) return;
    serverRequestInFlight = true;
    try {
      const url = serverReady ? SERVER_URL + '?since=' + encodeURIComponent(serverVersion) : SERVER_URL;
      const response = await fetch(url, {
        method: 'GET', credentials: 'same-origin', cache: 'no-store',
        headers: { 'Accept': 'application/json' }
      });
      const payload = await response.json();
      if (!response.ok) throw Error(payload?.error || 'Server returned HTTP ' + response.status);
      if (typeof payload.canEdit === 'boolean') canEdit = payload.canEdit;
      if (typeof payload.csrfToken === 'string') csrfToken = payload.csrfToken;
      refreshEditorPermission();
      if (payload.changed === false) return;
      if ((running || mgr?.hidden === false) && !initial) {
        serverPending = payload;
        if (mgr?.hidden === false) {
          managerMessage('Another administrator updated the server configuration. ' +
            'Your draft is not overwritten. Export JSON before closing; then reopen to load the newer version.', true);
        }
        return;
      }
      applySharedConfiguration(payload, initial ? 'initial' : 'refresh');
    } catch (err) {
      console.warn('[Crane Demo] Shared configuration unavailable:', err);
      if (initial && !serverReady) {
        say('Unavailable', 'Cannot load shared cranes from server. No browser-local defaults were substituted. ' + err.message);
      } else {
        say('Offline', 'Cannot check server crane updates. The last approved configuration remains visible in this tab; ' +
          'changes cannot be confirmed until the server responds.');
      }
    } finally {
      serverRequestInFlight = false;
      syncControls();
    }
  }

  function getDraftCrane() { return draft?.find(c => c.id === draftSelected) || null; }
  function draftForBay() { return (draft || []).filter(c => c.bay === cm.bay?.value); }
  function updateFixedLabel() {
    if (!cm.fixedEnd || !cm.trackSide) return;
    const start = cm.ctStart.value;
    const end = cm.ctEnd.value;
    const fixed = cm.fixedEnd.value === 'end' ? end : start;
    const tracked = cm.fixedEnd.value === 'end' ? start : end;
    const choices = Array.from(cm.fixedEnd.options);
    if (choices[0]) choices[0].textContent = (start || 'Start-row') + ' side';
    if (choices[1]) choices[1].textContent = (end || 'End-row') + ' side';
    cm.trackSide.value = tracked ? tracked + ' side (opposite ' + fixed + ')' : '';
  }
  function renderDraftList() {
    if (!cm.list) return;
    cm.list.textContent = '';
    const set = draftForBay();
    if (cm.baySummary) {
      const b = bayData.get(cm.bay?.value);
      cm.baySummary.textContent = set.length + ' crane(s): ' +
        set.filter(c => c.type === 'EOT').length + ' EOT · ' +
        set.filter(c => c.type === 'SG').length + ' semi-gantry. ' +
        (!b?.valid ? 'This bay has no unambiguous LT/CT coordinates in the loaded 3D layout.'
          : 'Coordinates validated from the existing bin layout.');
    }
    if (!set.length) {
      const label = document.createElement('div');
      label.className = 'yard-crane-empty';
      label.textContent = 'No cranes configured in this bay.';
      cm.list.appendChild(label);
    }
    for (const c of set) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'yard-crane-list-item' + (c.id === draftSelected ? ' is-active' : '');
      button.dataset.id = c.id;
      const name = document.createElement('strong');
      name.textContent = c.id;
      const sub = document.createElement('small');
      sub.textContent = (c.type === 'EOT' ? 'Upper EOT' : 'Lower semi-gantry') +
        ' · ' + c.ltStart + '-' + c.ltEnd + ' · ' + c.ctStart + '-' + c.ctEnd;
      button.append(name, sub);
      button.addEventListener('click', () => {
        draftSelected = c.id;
        renderDraftList();
        renderEditor();
      });
      cm.list.appendChild(button);
    }
  }
  function renderEditor() {
    const c = getDraftCrane();
    if (cm.empty) cm.empty.hidden = !!c;
    if (cm.fields) cm.fields.hidden = !c;
    if (cm.editorTitle) cm.editorTitle.textContent = c ? 'Edit ' + c.id : 'Crane settings';
    if (!c) return;
    const b = bayData.get(c.bay);
    cm.id.value = c.id;
    cm.type.value = c.type === 'EOT' ? 'Overhead EOT' : 'Semi-Gantry';
    fillSelect(cm.ltStart, b.stations, c.ltStart, n => c.bay + n);
    fillSelect(cm.ltEnd, b.stations, c.ltEnd, n => c.bay + n);
    fillSelect(cm.ctStart, b.rows, c.ctStart);
    fillSelect(cm.ctEnd, b.rows, c.ctEnd);
    fillSelect(cm.parkLT, ['', ...b.stations], c.parkLT === null ? '' : c.parkLT,
      n => n === '' ? 'Auto (protected slot)' : c.bay + n);
    fillSelect(cm.parkCT, ['', ...b.rows], c.parkCT === null ? '' : c.parkCT,
      r => r === '' ? 'Auto (CT centre)' : r);
    cm.runway.value = c.runway;
    cm.carryY.value = String(c.carryY);
    cm.carryY.min = c.type === 'EOT' ? '760' : '370';
    cm.carryY.max = c.type === 'EOT' ? '850' : '430';
    cm.fixedEnd.value = c.fixedEnd;
    if (cm.semiFields) cm.semiFields.hidden = c.type !== 'SG';
    updateFixedLabel();
  }
  function updateDraftFromEditor() {
    const c = getDraftCrane();
    if (!c) return;
    c.ltStart = Number(cm.ltStart.value);
    c.ltEnd = Number(cm.ltEnd.value);
    c.ctStart = cm.ctStart.value;
    c.ctEnd = cm.ctEnd.value;
    c.parkLT = cm.parkLT.value === '' ? null : Number(cm.parkLT.value);
    c.parkCT = cm.parkCT.value || null;
    c.runway = cm.runway.value;
    c.carryY = Number(cm.carryY.value);
    c.fixedEnd = cm.fixedEnd.value;
    updateFixedLabel();
  }
  function newId(bay, type) {
    const prefix = (bay === 'EF' ? '' : norm(bay) + '-') + type + '-';
    const nums = (draft || []).filter(c => c.id.startsWith(prefix))
      .map(c => Number(c.id.slice(prefix.length))).filter(Number.isFinite);
    let n = 1;
    while (nums.includes(n)) n++;
    return n;
  }
  function addCrane(type) {
    if (!draft) return;
    const bay = cm.bay?.value;
    if (!bayData.get(bay)?.valid) {
      managerMessage('Cannot add cranes to ' + bay + ': valid numeric LT stations and CT rows are missing or inconsistent in the loaded layout.', true);
      return;
    }
    if (draft.length >= MAX_CRANES || draftForBay().length >= MAX_PER_BAY) {
      managerMessage('Crane-count safety limit reached.', true);
      return;
    }
    const c = newDefaultCrane(bay, type, newId(bay, type));
    if (!c) {
      managerMessage(bay + ': no usable station / CT-row range exists for the requested crane type.', true);
      return;
    }
    draft.push(c);
    draftSelected = c.id;
    renderDraftList();
    renderEditor();
    managerMessage('Added ' + c.id + ' to your draft. Set its limits and click Validate & Save to Server.');
  }
  function switchManagerBay(bay) {
    const set = (draft || []).filter(c => c.bay === bay);
    draftSelected = set[0]?.id || null;
    if (cm.bay) cm.bay.value = bay;
    renderDraftList();
    renderEditor();
    managerMessage('Editing ' + BAY_LABELS[bay] + '. Nothing is changed until you validate and save.');
  }
  function openManager() {
    if (!mgr || !canEdit || !serverReady || savingConfig) return;
    if (running) stop(false);
    priorFocus = document.activeElement;
    draft = cloneConfig(activeConfig);
    fillSelect(cm.bay, BAY_DEFS.map(x => x[0]), selectedBay, k => BAY_LABELS[k]);
    mgr.hidden = false;
    switchManagerBay(selectedBay);
    cm.close?.focus();
  }
  function closeManager() {
    if (!mgr || savingConfig) return;
    mgr.hidden = true;
    draft = null;
    draftSelected = null;
    if (priorFocus?.focus) priorFocus.focus();
    applyPendingSharedConfiguration();
  }
  function applyDraftCrane() {
    if (!draftSelected) return;
    updateDraftFromEditor();
    renderDraftList();
    try {
      validateConfig(draft);
      managerMessage('Crane settings staged. Click Validate & Save to Server to publish them across browsers.');
    } catch (err) {
      managerMessage('Staged, but not yet safe to apply: ' + err.message, true);
    }
  }
  function removeDraftCrane() {
    if (!draftSelected) return;
    const id = draftSelected;
    draft = draft.filter(c => c.id !== id);
    draftSelected = draftForBay()[0]?.id || null;
    renderDraftList();
    renderEditor();
    managerMessage('Removed ' + id + ' from the draft. The running scene is unchanged until Save.');
  }
  async function saveConfig() {
    if (!draft || savingConfig) return;
    if (!serverReady || !canEdit || !csrfToken) {
      managerMessage('Not saved. An authenticated administrator and a working server connection are required.', true);
      return;
    }
    // Read any field still focused before validating, exactly as before.
    updateDraftFromEditor();
    let plan;
    try {
      plan = validateConfig(draft);
    } catch (err) {
      managerMessage('Not saved. ' + err.message, true);
      return;
    }
    savingConfig = true;
    if (cm.save) cm.save.disabled = true;
    managerMessage('Valid configuration. Saving the approved crane settings to PostgreSQL...');
    try {
      const response = await fetch(SERVER_URL, {
        method: 'PUT', credentials: 'same-origin', cache: 'no-store',
        headers: {
          'Content-Type': 'application/json', 'Accept': 'application/json',
          'X-Yard-Crane-CSRF': csrfToken
        },
        body: JSON.stringify({ baseVersion: serverVersion, cranes: plan.config })
      });
      const payload = await response.json();
      if (!response.ok || payload.ok !== true) {
        throw Error(payload?.error || 'Save failed (HTTP ' + response.status + ').');
      }
      // Never say "saved" until the server confirms the committed transaction.
      selectedBay = cm.bay?.value || selectedBay;
      serverPending = null;
      try {
        applySharedConfiguration(payload, 'save');
      } catch (renderError) {
        console.error('[Crane Demo] Server saved, but local scene could not render:', renderError);
        managerMessage('Saved centrally, but this browser could not render the new scene. ' +
          'Reload this page: ' + renderError.message, true);
        return;
      }
      savingConfig = false;
      closeManager();
    } catch (err) {
      console.warn('[Crane Demo] Central save was not confirmed:', err);
      managerMessage('Save was not confirmed. ' + err.message + ' The draft is preserved. ' +
        'Export JSON before closing if you need a backup.', true);
    } finally {
      savingConfig = false;
      if (cm.save) cm.save.disabled = false;
      syncControls();
    }
  }
  function restoreDraftDefaults() {
    if (!draft) return;
    const standard = defaults();
    if (standard.length !== 7) {
      managerMessage('Full EF defaults unavailable: the expected EF50/A-E bin coordinates were not found.', true);
      return;
    }
    // Reset only EF; do not remove cranes configured in any other bay.
    draft = [...standard, ...draft.filter(c => c.bay !== 'EF')];
    switchManagerBay('EF');
    managerMessage('Original EF five EOT + two SG settings staged; all other bays preserved. Save to confirm.');
  }
  function exportDraft() {
    if (!draft) return;
    updateDraftFromEditor();
    const payload = JSON.stringify({ version: 1, cranes: draft }, null, 2);
    const blob = new Blob([payload], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'yard_crane_visual_configuration.json';
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    managerMessage('Draft configuration exported as JSON.');
  }
  async function importDraft(file) {
    if (!file) return;
    if (file.size > 128 * 1024) {
      managerMessage('JSON file is too large (128 KB maximum).', true);
      return;
    }
    try {
      const parsed = JSON.parse(await file.text());
      const plan = validateConfig(Array.isArray(parsed) ? parsed : parsed?.cranes);
      draft = cloneConfig(plan.config);
      const bay = draft.some(c => c.bay === selectedBay) ? selectedBay :
        (draft[0]?.bay || selectedBay);
      switchManagerBay(bay);
      managerMessage('Imported a valid draft with ' + draft.length + ' crane(s). Save to apply it.');
    } catch (err) {
      managerMessage('Import rejected without changing the scene: ' + err.message, true);
    }
  }

  // Manager event hooks are bound once; no other Yard Management controls touched.
  ui.configure?.addEventListener('click', openManager);
  cm.close?.addEventListener('click', closeManager);
  cm.cancel?.addEventListener('click', closeManager);
  mgr?.querySelector('.yard-crane-backdrop')?.addEventListener('click', closeManager);
  cm.bay?.addEventListener('change', () => switchManagerBay(cm.bay.value));
  cm.addEOT?.addEventListener('click', () => addCrane('EOT'));
  cm.addSG?.addEventListener('click', () => addCrane('SG'));
  cm.apply?.addEventListener('click', applyDraftCrane);
  cm.remove?.addEventListener('click', removeDraftCrane);
  cm.save?.addEventListener('click', () => { void saveConfig(); });
  cm.defaults?.addEventListener('click', restoreDraftDefaults);
  cm.export?.addEventListener('click', exportDraft);
  cm.import?.addEventListener('click', () => cm.importInput?.click());
  cm.importInput?.addEventListener('change', () => {
    const file = cm.importInput.files?.[0];
    void importDraft(file);
    cm.importInput.value = '';
  });
  [cm.ltStart, cm.ltEnd, cm.ctStart, cm.ctEnd, cm.parkLT,
   cm.parkCT, cm.runway, cm.carryY, cm.fixedEnd].forEach(field => {
    field?.addEventListener('change', () => {
      updateDraftFromEditor();
      renderDraftList();
    });
  });
  document.addEventListener('keydown', evt => {
    if (mgr?.hidden !== false) return;
    if (evt.key === 'Escape') {
      evt.preventDefault();
      closeManager();
    } else if (evt.key === 'Tab') {
      const focusables = [...mgr.querySelectorAll('button:not(:disabled), select:not(:disabled), input:not([type="hidden"]):not(:disabled)')]
        .filter(el => !el.hidden && el.getClientRects().length);
      if (!focusables.length) return;
      const first = focusables[0], last = focusables[focusables.length - 1];
      if (evt.shiftKey && document.activeElement === first) {
        evt.preventDefault(); last.focus();
      } else if (!evt.shiftKey && document.activeElement === last) {
        evt.preventDefault(); first.focus();
      }
    }
  });

  // Original crane control IDs and module integration remain intact.
  ui.run?.addEventListener('click', runSelected);
  ui.runAll?.addEventListener('click', runAll);
  ui.runYard?.addEventListener('click', runEntireYard);
  ui.stop?.addEventListener('click', () => stop(false));
  ui.reset?.addEventListener('click', () => stop(true));
  ui.bay?.addEventListener('change', () => setBay(ui.bay.value));
  ui.select?.addEventListener('change', () => {
    const c = selectedCrane();
    if (c) followed = c.id;
    refreshPanel();
  });
  ui.visibility?.addEventListener('click', () => {
    if (running) stop(false);
    visible = !visible;
    root.visible = visible;
    syncControls();
    say(visible ? 'Ready' : 'Hidden', visible
      ? 'Crane models visible. Original yard features unchanged.'
      : 'Crane models hidden. Original 3D Yard unchanged.');
  });
  ui.collapse?.addEventListener('click', () => {
    const collapsed = panel.classList.toggle('is-collapsed');
    ui.collapse.setAttribute('aria-expanded', String(!collapsed));
    ui.collapse.textContent = collapsed
      ? (window.matchMedia?.('(max-width: 768px)').matches ? 'Cranes' : 'Expand')
      : 'Collapse';
  });
  for (const target of [panel, mgr].filter(Boolean)) {
    ['click', 'mousemove', 'pointerdown', 'mousedown', 'wheel', 'touchstart', 'touchmove'].forEach(type => {
      target.addEventListener(type, evt => evt.stopPropagation(), { passive: true });
    });
  }

  // Mobile: unobtrusive collapsed launcher; expanded panel is a scrollable bottom sheet.
  if (window.matchMedia?.('(max-width: 768px)').matches) {
    panel.classList.add('is-collapsed');
    ui.collapse?.setAttribute('aria-expanded', 'false');
    if (ui.collapse) ui.collapse.textContent = 'Cranes';
  }
  buildModels(validated);
  renderSelectors();
  say('Loading', 'Loading the centrally approved visual crane configuration from PostgreSQL...');
  void refreshSharedConfiguration(true);
  const craneRefreshInterval = window.setInterval(() => {
    applyPendingSharedConfiguration();
    void refreshSharedConfiguration();
  }, 15000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) { applyPendingSharedConfiguration(); void refreshSharedConfiguration(); }
  });
  window.addEventListener('focus', () => { void refreshSharedConfiguration(); });
  window.addEventListener('pagehide', () => window.clearInterval(craneRefreshInterval));

  return {
    update, stop, runEntireYard,
    ensureVisible() {
      if (!visible) {
        visible = true;
        root.visible = true;
        syncControls();
        say('Ready', 'Crane models visible. Original Yard Management features unchanged.');
      }
    },
    setLabelsVisible(value) {
      labelsVisible = !!value;
      for (const c of cranes) c.bridge.traverse(obj => {
        if (obj.isSprite) obj.visible = labelsVisible;
      });
    },
    get isRunning() { return running; },
    get simulationMode() { return mode; },
    get labelsVisible() { return labelsVisible; },
    snapshot() {
      return cranes.map(c => ({
        id: c.id, bay: c.bay, type: c.type,
        x: c.pose.x, z: c.pose.z, y: c.pose.y,
        minX: c.lane.min, maxX: c.lane.max,
        minZ: c.ctMin, maxZ: c.ctMax, status: c.status,
        // Structured read-only simulation state for the executive dashboard.
        source: 'SIMULATION', timestamp: null, liveConnected: false,
        progress: finished(c) ? 1 : (c.task ? clamp(c.task.elapsed / (CYCLE_MS + HOLD_MS), 0, 1) : 0),
        phase: c.task ? phaseLabels[phaseAt(c.task.elapsed)] : null,
        plateId: c.task?.route?.id || null,
        fixedRow: c.type === 'SG'
          ? (c.config.fixedEnd === 'start' ? c.config.ctStart : c.config.ctEnd) : null,
        trackRow: c.type === 'SG'
          ? (c.config.fixedEnd === 'start' ? c.config.ctEnd : c.config.ctStart) : null,
        route: c.task?.route ? {
          source: c.task.route.source, destination: c.task.route.destination,
          actual: c.task.route.actual
        } : null
      }));
    },
    configuration() { return cloneConfig(activeConfig); }
  };
}
