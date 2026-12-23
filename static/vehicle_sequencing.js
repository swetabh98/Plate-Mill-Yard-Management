(() => {
  "use strict";

  const POLL_MS = 15000;
  const API_TIMEOUT_MS = 35000;
  const SEEN_ALERTS_KEY = "vehicleSequencingSeenAlertsV5";
  const SOUND_PREF_KEY = "vehicleSequencingSoundV5";
  const IST_TZ = "Asia/Kolkata";

  const STATUS_LABELS = {
    I: "Entered Plant",
    T: "Ready for Loading",
    W: "Loading Done - Do PGI",
    G: "Billing Done - Send to Gate",
    O: "Gate Out - Done",
  };

  const $ = (id) => document.getElementById(id);
  const els = {
    refresh: $("vsRefreshBtn"),
    sound: $("vsSoundBtn"),
    mute: $("vsMuteBtn"),
    boardDot: $("vsBoardDot"),
    boardState: $("vsBoardState"),
    lastUpdated: $("vsLastUpdated"),
    error: $("vsError"),

    gateHealth: $("vsGateHealth"),
    materialHealth: $("vsMaterialHealth"),
    matchHealth: $("vsMatchHealth"),
    persistenceHealth: $("vsPersistenceHealth"),

    kpiInside: $("vsKpiInside"),
    kpiSend: $("vsKpiSend"),
    kpiHold: $("vsKpiHold"),
    kpiReview: $("vsKpiReview"),
    kpiPgi: $("vsKpiPgi"),
    kpiCompleted: $("vsKpiCompleted"),

    kpiEntered: $("vsKpiEntered"),
    kpiT: $("vsKpiT"),
    kpiLoadingComplete: $("vsKpiLoadingComplete"),
    kpiBillingComplete: $("vsKpiBillingComplete"),
    kpiSecurity: $("vsKpiSecurity"),
    kpiRequired: $("vsKpiRequired"),
    kpiFG: $("vsKpiFG"),
    kpiWIP: $("vsKpiWIP"),
    kpiRehandling: $("vsKpiRehandling"),
    kpiBatches: $("vsKpiBatches"),
    kpiTRouted: $("vsKpiTRouted"),

    readyQueueCount: $("vsReadyQueueCount"),
    nextTruck: $("vsNextTruck"),
    nextAfter: $("vsNextAfter"),
    lpNextGrid: $("vsLpNextGrid"),

    alertPanel: $("vsAlertPanel"),
    alertCount: $("vsAlertCount"),
    alertSummary: $("vsAlertSummary"),
    alertRows: $("vsAlertRows"),

    vehicleCount: $("vsVehicleCount"),
    vehicleSearch: $("vsVehicleSearch"),
    vehicleFilterBar: $("vsVehicleFilterBar"),
    vehicleRows: $("vsVehicleRows"),
    workloadRows: $("vsWorkloadRows"),

    doAwaitingCount: $("vsDoAwaitingCount"),
    doLinkedCount: $("vsDoLinkedCount"),
    doReviewCount: $("vsDoReviewCount"),
    awaitingCount: $("vsAwaitingCount"),
    awaitingNote: $("vsAwaitingNote"),
    awaitingRows: $("vsAwaitingRows"),

    completedCount: $("vsCompletedCount"),
    completedRows: $("vsCompletedRows"),
    dataContract: $("vsDataContract"),
    debug: $("vsDebug"),
    toasts: $("vsToastStack"),
  };

  let snapshot = null;
  let loading = false;
  let audioCtx = null;
  let vehicleFilter = "ALL";
  let searchText = "";
  let lastStructuralSignature = "";
  let detailVersion = "";
  const expandedVehicleKeys = new Set();
  const detailCache = new Map();
  const detailLoading = new Map();

  function esc(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  function num(value) {
    const n = Number(value);
    return Number.isFinite(n) ? n : null;
  }

  function fmtTons(value, digits = 2) {
    const n = num(value);
    return n === null ? "-" : `${n.toFixed(digits)} T`;
  }

  function fmtDateTime(value) {
    if (!value) return "-";
    const d = new Date(value);
    if (Number.isNaN(d.getTime())) return String(value);
    return new Intl.DateTimeFormat("en-IN", {
      timeZone: IST_TZ,
      day: "2-digit",
      month: "short",
      year: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: true,
    }).format(d);
  }

  function fmtClock(value) {
    if (!value) return "-";
    const d = new Date(value);
    if (Number.isNaN(d.getTime())) return String(value);
    return new Intl.DateTimeFormat("en-IN", {
      timeZone: IST_TZ,
      hour: "2-digit",
      minute: "2-digit",
      hour12: true,
    }).format(d);
  }

  function fmtDurationMinutes(minutes) {
    const n = num(minutes);
    if (n === null) return "-";
    const rounded = Math.max(0, Math.floor(n));
    const d = Math.floor(rounded / 1440);
    const h = Math.floor((rounded % 1440) / 60);
    const m = rounded % 60;
    if (d) return `${d}d ${h}h ${m}m`;
    if (h) return `${h}h ${m}m`;
    return `${m}m`;
  }

  function statusLabel(code) {
    const key = String(code || "").trim().toUpperCase().slice(0, 1);
    return STATUS_LABELS[key] || "Check Truck Status";
  }

  function loadJSON(key, fallback) {
    try {
      const raw = localStorage.getItem(key);
      return raw ? JSON.parse(raw) : fallback;
    } catch (_) {
      return fallback;
    }
  }

  function saveJSON(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch (_) { /* optional */ }
  }

  function soundPref() {
    return Object.assign({ enabled: false, muted: false }, loadJSON(SOUND_PREF_KEY, {}));
  }

  function updateSoundButtons() {
    const pref = soundPref();
    if (els.sound) els.sound.textContent = pref.enabled ? "Alerts enabled" : "Enable alerts";
    if (els.mute) {
      els.mute.disabled = !pref.enabled;
      els.mute.textContent = pref.muted ? "Unmute" : "Mute";
    }
  }

  function ensureAudioContext() {
    if (!audioCtx) {
      const AudioContext = window.AudioContext || window.webkitAudioContext;
      if (!AudioContext) return null;
      audioCtx = new AudioContext();
    }
    if (audioCtx.state === "suspended") audioCtx.resume().catch(() => {});
    return audioCtx;
  }

  function tone(freq, delayMs, durationMs, volume = 0.03) {
    const ctx = ensureAudioContext();
    if (!ctx) return;
    const start = ctx.currentTime + delayMs / 1000;
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "sine";
    osc.frequency.setValueAtTime(freq, start);
    gain.gain.setValueAtTime(0.0001, start);
    gain.gain.exponentialRampToValueAtTime(volume, start + 0.015);
    gain.gain.exponentialRampToValueAtTime(0.0001, start + durationMs / 1000);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start(start);
    osc.stop(start + durationMs / 1000 + 0.03);
  }

  function playAlertSound(severity) {
    const pref = soundPref();
    if (!pref.enabled || pref.muted) return;
    const s = String(severity || "INFO").toUpperCase();
    if (s === "CRITICAL") {
      tone(520, 0, 130, 0.05); tone(520, 210, 130, 0.05); tone(650, 420, 180, 0.05);
    } else if (s === "URGENT") {
      tone(540, 0, 130, 0.04); tone(760, 180, 170, 0.04);
    } else if (s === "SUCCESS") {
      tone(650, 0, 110, 0.03); tone(880, 120, 160, 0.03);
    } else if (s === "WARNING") {
      tone(470, 0, 170, 0.03);
    } else {
      tone(620, 0, 110, 0.02);
    }
  }

  function toast(title, message, severity = "INFO") {
    if (!els.toasts) return;
    const item = document.createElement("div");
    item.className = "vs-toast";
    item.dataset.severity = String(severity || "INFO").toUpperCase();
    item.innerHTML = `<strong>${esc(title)}</strong><span>${esc(message)}</span>`;
    els.toasts.appendChild(item);
    setTimeout(() => item.remove(), String(severity).toUpperCase() === "CRITICAL" ? 9000 : 6000);
  }

  async function apiJSON(url, options = {}) {
    const headers = Object.assign({ Accept: "application/json" }, options.headers || {});
    if (options.body && !(options.body instanceof FormData)) headers["Content-Type"] = "application/json";
    const controller = new AbortController();
    const timeoutId = window.setTimeout(() => controller.abort(), API_TIMEOUT_MS);
    try {
      const response = await fetch(url, Object.assign({ cache: "no-store" }, options, { headers, signal: controller.signal }));
      const text = await response.text();
      let data;
      try { data = text ? JSON.parse(text) : {}; } catch (_) { data = { raw: text }; }
      if (!response.ok) throw new Error(data?.error || text || `${response.status} ${response.statusText}`);
      return data;
    } catch (error) {
      if (controller.signal.aborted) throw new Error(`Vehicle Sequencing API timed out after ${Math.round(API_TIMEOUT_MS / 1000)} seconds.`);
      throw error;
    } finally {
      window.clearTimeout(timeoutId);
    }
  }

  function badge(text, kind = "") {
    return `<span class="vs-badge${kind ? ` vs-badge-${kind}` : ""}">${esc(text)}</span>`;
  }

  function stateKind(state) {
    if (["SEND_TO_LOADING_POINT", "SECURITY_RELEASE", "COMPLETED"].includes(state)) return "success";
    if (["HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING", "HOLD_FOR_SHARED_MATERIAL"].includes(state)) return "critical";
    if (state === "REVIEW_REQUIRED") return "warn";
    if (state === "PGI_REQUIRED") return "urgent";
    return "info";
  }

  function stageDisplay(v) {
    const source = String(v?.source_vehicle_status || "");
    const effective = String(v?.effective_vehicle_status || source);
    const sourceText = v?.source_vehicle_status_label || statusLabel(source);
    const effectiveText = v?.effective_vehicle_status_label || statusLabel(effective);
    return {
      text: effectiveText,
      note: effective && effective !== source ? `Gate feed still shows ${sourceText}` : "",
    };
  }

  function routeList(v) {
    const selected = Array.isArray(v?.selected_loading_points) ? v.selected_loading_points.filter(Boolean) : [];
    if (selected.length) return selected;
    return v?.recommended_loading_point ? [v.recommended_loading_point] : [];
  }

  function routeText(v) {
    const route = routeList(v);
    if (!route.length) return "Loading point not confirmed";
    return route.join(" -> ");
  }

  function simpleActionMeta(v) {
    const state = String(v?.derived_action_state || "");
    const route = routeList(v);
    const lpText = route.length ? route.join(" -> ") : "LOADING POINT";
    if (state === "SEND_TO_LOADING_POINT") return { label: `SEND TO ${lpText}`, short: "LOAD NOW", kind: "success" };
    if (state === "PLAN_LOADING_POINT") return { label: `KEEP READY FOR ${lpText}`, short: "KEEP READY", kind: "info" };
    if (state === "HOLD_FOR_SHARED_MATERIAL") return { label: "WAIT - EARLIER TRUCK", short: "WAIT", kind: "critical" };
    if (["HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING"].includes(state)) return { label: "WAIT - PLATES NOT READY", short: "WAIT", kind: "critical" };
    if (state === "REVIEW_REQUIRED") return { label: "CHECK DATA", short: "CHECK DATA", kind: "warn" };
    if (state === "PGI_REQUIRED") {
      const mins = Number(v?.elapsed_alert_minutes || 0);
      if (mins >= 30) return { label: "PGI DELAY", short: "PGI DELAY", kind: "critical" };
      if (mins >= 10) return { label: "DO PGI NOW", short: "DO PGI", kind: "urgent" };
      return { label: "DO PGI", short: "DO PGI", kind: "urgent" };
    }
    if (state === "SECURITY_RELEASE") return { label: "SEND TO GATE", short: "SEND TO GATE", kind: "success" };
    if (state === "COMPLETED") return { label: "DONE", short: "DONE", kind: "success" };
    return { label: "CHECK", short: "CHECK", kind: "warn" };
  }

  function alertActionMeta(alert) {
    return simpleActionMeta({
      derived_action_state: alert?.derived_action_state,
      recommended_loading_point: alert?.loading_point,
      selected_loading_points: alert?.loading_point ? [alert.loading_point] : [],
      elapsed_alert_minutes: alert?.details?.pgi_pending_minutes,
    });
  }

  function simpleReason(v) {
    const state = String(v?.derived_action_state || "");
    if (v?.do_plan_authoritative && v.do_validation_detail && ["HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING", "REVIEW_REQUIRED"].includes(state)) return v.do_validation_detail;
    if (v?.do_plan_authoritative && state === "SEND_TO_LOADING_POINT") return `Dispatch-approved ${v.created_do_id || "DO"} batches are all live FG.`;
    if (state === "HOLD_FOR_SHARED_MATERIAL") {
      const trucks = (v.shared_blocking_vehicles || []).map((x) => x.vehicle_no).filter(Boolean);
      return trucks.length ? `Plates are kept for earlier truck ${trucks.join(", ")}.` : "The same Batch IDs are kept for an earlier truck.";
    }
    if (["HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING"].includes(state)) {
      const shortfall = num(v.overall_shortfall) || 0;
      const wip = num(v.overall_wip_weight) || 0;
      if (wip > 0) return `${fmtTons(shortfall)} short. ${fmtTons(wip)} is still WIP.`;
      return `${fmtTons(shortfall)} of FG is still short.`;
    }
    if (state === "REVIEW_REQUIRED") {
      const first = (v.decision_reasons || [])[0] || {};
      const code = String(first.code || "");
      if (code === "MATERIAL_STATUS_UNKNOWN") return "Some matching plates do not have Status FG or WIP.";
      if (code === "REQUIRED_QTY_MISSING") return "Truck delivery quantity is missing.";
      if (["GATE_SO_ITEM_AMBIGUOUS", "GATE_SAP_JOIN_MISSING"].includes(code)) return "SO / Item is missing or unclear.";
      if (code === "SAP_MATERIAL_NOT_FOUND") return "No matching material was found for this SO / Item.";
      if (code === "STATUS_CONFLICT") return "Truck status is conflicting in the Gate data.";
      return first.title || first.detail || "Source data must be checked before loading.";
    }
    if (state === "PGI_REQUIRED") return `Loading is complete. PGI pending ${fmtDurationMinutes(v.elapsed_alert_minutes)}.`;
    if (state === "SECURITY_RELEASE") return "Billing / PGI is complete.";
    if (state === "SEND_TO_LOADING_POINT") return "Correct FG plates are ready and selected for this truck.";
    if (state === "PLAN_LOADING_POINT") return "Correct FG plates are ready. Keep this route ready before tare.";
    return v?.decision_summary || "Check current instruction.";
  }

  function nextActionText(v) {
    const state = String(v?.derived_action_state || "");
    if (v?.do_plan_authoritative && state === "SEND_TO_LOADING_POINT") return `Send truck to ${routeText(v)} and load ONLY the approved ${v.created_do_id || "DO"} Batch IDs.`;
    if (v?.do_plan_authoritative && ["HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING"].includes(state)) return "Keep the truck waiting. Finish exactly the approved WIP batches; no substitute is chosen.";
    if (v?.do_plan_authoritative && state === "REVIEW_REQUIRED") return (v.decision_reasons || [])[0]?.action || "Supervisor: resolve the approved DO batch problem with Dispatch.";
    if (state === "HOLD_FOR_SHARED_MATERIAL") return "Wait until the earlier truck loads, then refresh.";
    if (["HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING"].includes(state)) {
      const shortfall = num(v.overall_shortfall) || 0;
      return `Finish at least ${fmtTons(shortfall)} for the short SO / Item, then recheck.`;
    }
    if (state === "REVIEW_REQUIRED") {
      const first = (v.decision_reasons || [])[0] || {};
      const code = String(first.code || "");
      if (code === "MATERIAL_STATUS_UNKNOWN") return "Correct the material sheet Status to FG or WIP.";
      if (code === "REQUIRED_QTY_MISSING") return "Correct the delivery quantity in the Gate data.";
      if (["GATE_SO_ITEM_AMBIGUOUS", "GATE_SAP_JOIN_MISSING"].includes(code)) return "Correct SO Number and SO Item in the Gate data.";
      return first.action || "Call Logistics / Supervisor and correct the source data.";
    }
    if (state === "PGI_REQUIRED") return "Complete PGI / billing now.";
    if (state === "SECURITY_RELEASE") return "Send the truck to the gate after the normal security check.";
    if (state === "SEND_TO_LOADING_POINT") return `Send truck to ${routeText(v)} and load only the selected Batch IDs.`;
    if (state === "PLAN_LOADING_POINT") return `Keep truck ready for ${routeText(v)}. Do not send before tare is complete.`;
    return "Follow supervisor instruction.";
  }

  function plateName(item) {
    return String(item?.batch || item?.pk_mat_batch || item?.material_number || "-");
  }

  function groupByBin(items) {
    const map = new Map();
    (items || []).forEach((raw) => {
      const item = raw || {};
      const bin = String(item.current_bin || item.batch_storage_bin || "BIN NOT RECORDED").trim() || "BIN NOT RECORDED";
      if (!map.has(bin)) map.set(bin, { bin, total: 0, items: [] });
      const group = map.get(bin);
      group.items.push(item);
      group.total += Number(item.qty || 0);
    });
    return [...map.values()].sort((a, b) => a.bin.localeCompare(b.bin, undefined, { numeric: true }));
  }

  function batchGroupsHTML(items, options = {}) {
    const list = Array.isArray(items) ? items : [];
    if (!list.length) return `<div class="vs-empty-inline">No Batch IDs are available.</div>`;
    const groups = groupByBin(list);
    const maxGroups = Number.isFinite(options.maxGroups) ? options.maxGroups : groups.length;
    const shownGroups = groups.slice(0, maxGroups);
    const html = shownGroups.map((group) => {
      const shown = group.items.slice(0, Number.isFinite(options.maxPerGroup) ? options.maxPerGroup : group.items.length);
      const rows = shown.map((item) => `
        <div class="vs-batch-line">
          <strong>${esc(plateName(item))}</strong>
          <span>${esc(fmtTons(item.qty, 3))}</span>
        </div>`).join("");
      const extra = group.items.length > shown.length ? `<small>+ ${group.items.length - shown.length} more Batch ID(s) in this bin</small>` : "";
      return `
        <div class="vs-bin-group">
          <div class="vs-bin-head"><strong>${esc(group.bin)}</strong><span>${group.items.length} batch${group.items.length === 1 ? "" : "es"} / ${esc(fmtTons(group.total))}</span></div>
          <div class="vs-batch-lines">${rows}</div>
          ${extra}
        </div>`;
    }).join("");
    const hiddenGroups = groups.length - shownGroups.length;
    return `${html}${hiddenGroups > 0 ? `<div class="vs-more-note">+ ${hiddenGroups} more bin group(s)</div>` : ""}`;
  }

  function blockerPreviewHTML(v) {
    const batches = Array.isArray(v.shared_blocking_batch_preview) ? v.shared_blocking_batch_preview : [];
    const trucks = Array.isArray(v.shared_blocking_vehicles) ? v.shared_blocking_vehicles : [];
    const truckText = trucks.map((x) => x.vehicle_no).filter(Boolean).join(", ") || "earlier truck";
    if (!batches.length) return `<div class="vs-action-note is-bad"><strong>Earlier truck:</strong> ${esc(truckText)}</div>`;
    const rows = batches.slice(0, 6).map((item) => `
      <div class="vs-batch-line">
        <strong>${esc(plateName(item))}</strong>
        <span>${esc(item.current_bin || "Bin not recorded")} / ${esc(fmtTons(item.qty, 3))}</span>
      </div>`).join("");
    return `
      <div class="vs-blocker-box">
        <div class="vs-blocker-head"><span>DO NOT USE FOR THIS TRUCK</span><strong>Kept for ${esc(truckText)}</strong></div>
        <div class="vs-batch-lines">${rows}</div>
      </div>`;
  }

  function wipPreviewHTML(v) {
    const items = Array.isArray(v.wip_batch_preview) ? v.wip_batch_preview : [];
    if (!items.length) return "";
    return `
      <div class="vs-plate-box is-wip">
        <div class="vs-plate-box-title"><strong>FINISH THESE FIRST</strong><span>WIP plates for this truck</span></div>
        ${batchGroupsHTML(items, { maxGroups: 3, maxPerGroup: 4 })}
      </div>`;
  }

  function selectedPlatePreviewHTML(v) {
    const items = Array.isArray(v.plate_plan_preview) ? v.plate_plan_preview : [];
    if (!items.length) return `<div class="vs-empty-inline">Selected Batch IDs will appear here when the truck is ready.</div>`;
    return `
      <div class="vs-plate-box is-ready">
        <div class="vs-plate-box-title"><strong>LOAD THESE PLATES</strong><span>${esc(v.plate_plan_count ?? items.length)} selected batch${Number(v.plate_plan_count ?? items.length) === 1 ? "" : "es"} / ${esc(fmtTons(v.plate_plan_total_qty ?? 0))}</span></div>
        ${batchGroupsHTML(items, { maxGroups: 3, maxPerGroup: 4 })}
      </div>`;
  }

  // ---- Dispatch Created-DO integration (display only; all data comes from the API) ----
  const DO_READINESS_KIND = { READY: "success", WIP: "warn", MISSING: "critical", AMBIGUOUS: "critical", CHANGED: "warn", EXCLUDED: "critical", DISPATCHED: "critical", UNKNOWN: "warn" };

  function doLinkKind(status) {
    if (status === "LINKED") return "success";
    if (status === "MULTIPLE") return "critical";
    if (status === "UNAVAILABLE") return "info";
    return "warn";
  }

  function doChipHTML(v) {
    if (!v || !v.do_link_status) return "";
    const kind = doLinkKind(v.do_link_status);
    let extra = "";
    const vs = String(v.do_validation_status || "");
    if (v.do_link_status === "LINKED" && vs && !["READY", "AFTER_LOADING", "NOT_EVALUATED"].includes(vs)) {
      extra = badge(v.do_validation_label || vs, vs === "MATERIAL_HOLD" ? "critical" : "warn");
    }
    const detail = v.do_link_status !== "LINKED" && v.do_link_detail ? `<small class="vs-do-detail">${esc(v.do_link_detail)}</small>` : "";
    return `<div class="vs-do-chip-row">${badge(v.do_link_label || v.do_link_status, kind)}${extra}</div>${detail}`;
  }

  function doBatchCardHTML(b) {
    const released = b.reservation_state === "RELEASED";
    const kind = released ? "" : (DO_READINESS_KIND[b.readiness] || "info");
    const status = released ? "RELEASED" : (b.readiness && b.readiness !== "NOT_EVALUATED" ? b.readiness : (b.reservation_state || "ACTIVE"));
    const bins = b.current_bin && b.current_bin !== b.original_bin
      ? `${esc(b.original_bin || "-")} &rarr; <b>${esc(b.current_bin)}</b>`
      : esc(b.current_bin || b.original_bin || "-");
    const live = b.live_qty != null && Math.abs(Number(b.live_qty) - Number(b.planned_weight_t || 0)) > 0.0005
      ? ` <small>(live ${esc(fmtTons(b.live_qty, 3))})</small>` : "";
    return `
      <div class="vs-do-batch${released ? " is-released" : ""}">
        <div class="vs-do-batch-top"><strong>${esc(b.batch || "-")}</strong>${badge(status, kind)}</div>
        <div class="vs-do-batch-row"><span>SO / Item</span><b>${esc(b.so_no || "-")} / ${esc(b.so_item || "-")}</b></div>
        <div class="vs-do-batch-row"><span>Weight</span><b>${esc(fmtTons(b.planned_weight_t, 3))}${live}</b></div>
        <div class="vs-do-batch-row"><span>Bin</span><b>${bins}</b></div>
        <div class="vs-do-batch-row"><span>Live Status</span><b>${esc(b.live_status || (released ? "-" : "not checked"))}</b></div>
        ${b.issue ? `<div class="vs-do-batch-issue">${esc(b.issue)}</div>` : ""}
        ${released ? `<div class="vs-do-batch-issue">Released in Dispatch${b.release_reason ? `: ${esc(b.release_reason)}` : ""}. Do not load.</div>` : ""}
      </div>`;
  }

  function doPlanBoxHTML(v, full = false) {
    const all = Array.isArray(v.do_batches) ? v.do_batches : [];
    const active = all.filter((b) => b.reservation_state !== "RELEASED");
    const released = all.filter((b) => b.reservation_state === "RELEASED");
    const hold = String(v.do_validation_status || "") === "MATERIAL_HOLD";
    const review = !["READY", "MATERIAL_HOLD", "AFTER_LOADING"].includes(String(v.do_validation_status || ""));
    const cls = hold ? "is-wip" : review ? "is-wip" : "is-ready";
    const planned = num(v.do_planned_weight_t) || 0;
    const activeW = num(v.do_active_weight_t);
    const reduced = released.length > 0 ? ` &bull; originally ${esc(fmtTons(planned, 3))}` : "";
    const finishing = v.do_finishing_detail ? `<div class="vs-do-finishing is-${esc(String(v.do_finishing_status || "").toLowerCase())}"><small>FINISHING (Dispatch plan)</small><strong>${esc(v.do_finishing_detail)}</strong>${v.finishing_action && full ? `<span>${esc(v.finishing_action)}</span>` : ""}</div>` : "";
    return `
      <div class="vs-plate-box ${cls} vs-do-plan">
        <div class="vs-plate-box-title"><strong>${hold ? "FINISH THESE APPROVED PLATES" : "LOAD ONLY THESE APPROVED PLATES"}</strong><span>${esc(v.created_do_id || "")} &bull; ${active.length} active batch${active.length === 1 ? "" : "es"} / ${esc(fmtTons(activeW ?? planned, 3))}${reduced}</span></div>
        <div class="vs-do-meta">
          <div><small>Loading point</small><strong>${esc(v.do_assigned_loading_point || "Not set")}</strong></div>
          <div><small>Target bin</small><strong>${esc(v.do_target_bin || "-")}</strong></div>
          <div><small>Dispatch prep</small><strong>${esc(v.do_priority_label || "-")}</strong></div>
        </div>
        ${finishing}
        <div class="vs-do-batch-grid">${active.map(doBatchCardHTML).join("") || `<div class="vs-empty-inline">No active reserved batch remains.</div>`}</div>
        ${released.length ? `<div class="vs-do-released-title">Released from this DO (${released.length})</div><div class="vs-do-batch-grid">${released.map(doBatchCardHTML).join("")}</div>` : ""}
      </div>`;
  }

  function doIndependentHTML(v) {
    const d = v.independent_sequencing;
    if (!d) return "";
    const notes = Array.isArray(v.independent_sequencing_notes) ? v.independent_sequencing_notes : [];
    return `<section class="vs-detail-section"><h3>Independent Sequencing Check (diagnostic only)</h3>
      <p class="vs-detail-copy">Vehicle Sequencing's own calculation is shown for comparison. It does <b>not</b> change the approved Dispatch plan.</p>
      <div class="vs-timeline-grid"><div><small>Independent route</small><strong>${esc((d.selected_loading_points || []).join(" -> ") || d.recommended_loading_point || "-")}</strong></div>
      <div><small>Approved route</small><strong>${esc(v.do_assigned_loading_point || "-")}</strong></div>
      <div><small>Different?</small><strong>${d.loading_point_differs ? "Yes (diagnostic)" : "No"}</strong></div></div>
      ${notes.length ? reasonTableHTML(notes) : ""}</section>`;
  }

  function vehicleMetricsHTML(v) {
    const required = num(v.overall_required_qty);
    const fg = num(v.overall_fg_weight) || 0;
    const wip = num(v.overall_wip_weight) || 0;
    const shortfall = num(v.overall_shortfall);
    const unknown = num(v.overall_unknown_status_weight ?? v.overall_blank_weight) || 0;
    return `
      <div class="vs-metric"><small>Truck Needs</small><strong>${esc(required === null ? "Missing" : fmtTons(required))}</strong></div>
      <div class="vs-metric is-good"><small>FG Ready</small><strong>${esc(fmtTons(fg))}</strong></div>
      <div class="vs-metric is-warn"><small>WIP</small><strong>${esc(fmtTons(wip))}</strong></div>
      <div class="vs-metric ${shortfall !== null && shortfall > 0 ? "is-bad" : "is-good"}"><small>Short</small><strong>${esc(shortfall === null ? "-" : fmtTons(shortfall))}</strong></div>
      ${unknown > 0 ? `<div class="vs-metric is-check"><small>Check Status</small><strong>${esc(fmtTons(unknown))}</strong></div>` : ""}`;
  }

  function elapsedInfo(v) {
    const state = String(v?.derived_action_state || "");
    if (state === "PGI_REQUIRED") return { iso: v.gross_datetime, label: "PGI waiting" };
    if (state === "SECURITY_RELEASE") return { iso: v.pgi_datetime, label: "Ready for gate" };
    if (v.source_vehicle_status === "T") return { iso: v.tare_datetime, label: "After tare" };
    if (v.source_vehicle_status === "I") return { iso: v.gate_entry_datetime, label: "Inside plant" };
    return { iso: null, label: "" };
  }

  function operationalBodyHTML(v) {
    const state = String(v.derived_action_state || "");
    if (v.do_plan_authoritative && Array.isArray(v.do_batches) && v.do_batches.length && ["SEND_TO_LOADING_POINT", "PLAN_LOADING_POINT", "HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING", "REVIEW_REQUIRED"].includes(state)) return doPlanBoxHTML(v);
    if (["SEND_TO_LOADING_POINT", "PLAN_LOADING_POINT"].includes(state)) return selectedPlatePreviewHTML(v);
    if (["HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING"].includes(state)) return wipPreviewHTML(v);
    if (state === "HOLD_FOR_SHARED_MATERIAL") return blockerPreviewHTML(v);
    if (state === "REVIEW_REQUIRED") return `<div class="vs-action-note is-warn"><strong>WHAT TO DO:</strong> ${esc(nextActionText(v))}</div>`;
    if (state === "PGI_REQUIRED") return `<div class="vs-action-note is-process"><strong>WHAT TO DO:</strong> Complete PGI / billing now.</div>`;
    if (state === "SECURITY_RELEASE") return `<div class="vs-action-note is-good"><strong>WHAT TO DO:</strong> Send the truck to the gate after the normal security check.</div>`;
    return "";
  }

  function vehicleCardHTML(v, index) {
    const state = String(v.derived_action_state || "REVIEW_REQUIRED");
    const meta = simpleActionMeta(v);
    const stage = stageDisplay(v);
    const elapsed = elapsedInfo(v);
    const open = expandedVehicleKeys.has(v.vehicle_key);
    const lpQueue = v.loading_point_queue_position ? `Queue ${v.loading_point_queue_position} of ${v.loading_point_queue_length || "?"}` : "";
    return `
      <article class="vs-vehicle-card" data-state="${esc(state)}" data-vehicle-key="${esc(v.vehicle_key)}">
        <div class="vs-vehicle-card-head">
          <div class="vs-vehicle-identity">
            <span class="vs-order-no">#${index + 1}</span>
            <div><strong class="vs-truck-no">${esc(v.vehicle_no || "-")}</strong><small>Gate ${esc(v.gate_entry_no || "-")} • ${esc(stage.text)}</small>${stage.note ? `<small>${esc(stage.note)}</small>` : ""}</div>
          </div>
          <div class="vs-primary-action is-${esc(meta.kind)}"><span>${esc(meta.short)}</span><strong>${esc(meta.label)}</strong></div>
        </div>

        <div class="vs-vehicle-card-main">
          <div class="vs-truck-summary">
            <div class="vs-customer-line"><strong>${esc(v.customer || "Customer not available")}</strong>${v.ship_city ? `<span>${esc(v.ship_city)}</span>` : ""}</div>
            ${doChipHTML(v)}
            <div class="vs-route-line"><small>WHERE TRUCK GOES</small><strong>${esc(routeText(v))}</strong>${lpQueue ? `<span>${esc(lpQueue)}</span>` : ""}</div>
            <div class="vs-reason-line"><small>WHY</small><strong>${esc(simpleReason(v))}</strong></div>
            <div class="vs-do-line"><small>WHAT TO DO</small><strong>${esc(nextActionText(v))}</strong></div>
            ${elapsed.iso ? `<div class="vs-wait-line"><span>${esc(elapsed.label)}</span><strong class="vs-live-elapsed" data-start-iso="${esc(elapsed.iso)}">-</strong></div>` : ""}
            <div class="vs-metrics">${vehicleMetricsHTML(v)}</div>
          </div>
          <div class="vs-operator-plan">${operationalBodyHTML(v)}</div>
        </div>

        <div class="vs-vehicle-card-foot">
          <button type="button" class="vs-btn vs-btn-small" data-toggle-vehicle="${esc(v.vehicle_key)}">${open ? "Hide details" : "Show all plates / details"}</button>
          ${v.source_vehicle_status === "T" && v.recommended_loading_point ? `<span class="vs-foot-note">${esc(v.recommended_loading_point)} • ${esc(v.primary_loading_bay || "")} bay</span>` : ""}
        </div>
        ${open ? detailPlaceholder(v.vehicle_key) : ""}
      </article>`;
  }

  function detailPlaceholder(vehicleKey) {
    const cached = detailCache.get(vehicleKey);
    const content = cached ? vehicleDetailHTML(cached) : `<div class="vs-detail-loading">Loading full truck details...</div>`;
    return `<div class="vs-vehicle-detail-host" data-detail-for="${esc(vehicleKey)}">${content}</div>`;
  }

  function allWipBatches(v) {
    const map = new Map();
    (v.deliveries || []).forEach((line) => {
      (line.batches || []).forEach((b) => {
        if (b.classification !== "WIP" || b.special_category) return;
        const key = String(b.batch_id || `${b.batch}|${b.batch_storage_bin}|${b.qty}`);
        if (!map.has(key)) map.set(key, Object.assign({}, b, { current_bin: b.current_bin || b.batch_storage_bin || "" }));
      });
    });
    return [...map.values()];
  }

  function platePlanFullHTML(v) {
    const items = Array.isArray(v.plate_plan) ? v.plate_plan : [];
    if (!items.length) return `<div class="vs-empty-inline">No selected Batch IDs are assigned to this truck right now.</div>`;
    return `
      <div class="vs-full-plate-plan">
        <div class="vs-full-plan-head">
          <div><small>Truck route</small><strong>${esc(routeText(v))}</strong></div>
          <div><small>Total selected</small><strong>${esc(items.length)} batches / ${esc(fmtTons(v.plate_plan_total_qty ?? 0))}</strong></div>
        </div>
        ${batchGroupsHTML(items)}
      </div>`;
  }

  function reasonTableHTML(reasons) {
    const list = Array.isArray(reasons) ? reasons : [];
    if (!list.length) return `<div class="vs-detail-empty">No additional exception is recorded.</div>`;
    return `<div class="vs-table-wrap"><table class="vs-reason-table"><thead><tr><th>Problem / Note</th><th>What it means</th><th>What to do</th></tr></thead><tbody>${list.map((r) => `
      <tr><td data-label="Problem"><strong>${esc(r.title || "Data note")}</strong></td><td data-label="Meaning">${esc(r.detail || "")}</td><td data-label="Action">${esc(r.action || "Review source data.")}</td></tr>`).join("")}</tbody></table></div>`;
  }

  function technicalBatchTableHTML(line) {
    const batches = Array.isArray(line.batches) ? line.batches : [];
    if (!batches.length) return `<div class="vs-detail-empty">No current material rows matched this SO / Item.</div>`;
    return `<details class="vs-inline-details"><summary>${batches.length} material batch row${batches.length === 1 ? "" : "s"}</summary><div class="vs-table-wrap"><table class="vs-batch-table"><thead><tr><th>Batch</th><th>Qty</th><th>Status</th><th>Bin</th><th>LP</th><th>Note</th></tr></thead><tbody>${batches.map((b) => {
      const cls = String(b.classification || "UNKNOWN");
      const status = b.status || cls || "UNKNOWN";
      const kind = cls === "FG" && !b.special_category ? "success" : cls === "WIP" ? "warn" : "critical";
      return `<tr><td data-label="Batch"><strong>${esc(plateName(b))}</strong><small>${esc(b.material_number || "")}</small></td><td data-label="Qty">${esc(fmtTons(b.qty, 3))}</td><td data-label="Status">${badge(status, kind)}${b.special_label ? ` ${badge(b.special_label, "critical")}` : ""}</td><td data-label="Bin">${esc(b.batch_storage_bin || "-")}</td><td data-label="LP">${esc(b.loading_point || "-")}</td><td data-label="Note">${esc(b.exclusion_reason || b.handling_note || "-")}</td></tr>`;
    }).join("")}</tbody></table></div></details>`;
  }

  function deliveryTableHTML(v) {
    const lines = Array.isArray(v.deliveries) ? v.deliveries : [];
    if (!lines.length) return `<div class="vs-detail-empty">No delivery / SO lines are available.</div>`;
    return `<div class="vs-table-wrap"><table class="vs-delivery-table"><thead><tr><th>Order</th><th>Match</th><th>Need</th><th>FG</th><th>WIP</th><th>Check Status</th><th>Short</th><th>Route / Batches</th></tr></thead><tbody>${lines.map((line) => `
      <tr>
        <td data-label="Order"><strong>Del ${esc(line.delivery_no || "-")}</strong><small>SO ${esc(line.so_no || "-")} • Item ${esc(line.so_item || "-")}</small></td>
        <td data-label="Match">${esc(String(line.match_method || "NONE").replaceAll("_", " "))}</td>
        <td data-label="Need">${esc(line.required_qty == null ? "Missing" : fmtTons(line.required_qty))}</td>
        <td data-label="FG">${esc(fmtTons(line.fg_weight))}</td>
        <td data-label="WIP">${esc(fmtTons(line.wip_weight))}</td>
        <td data-label="Check Status">${esc(fmtTons(line.unknown_status_weight ?? line.blank_weight))}</td>
        <td data-label="Short">${esc(line.shortfall == null ? "Pending" : fmtTons(line.shortfall))}</td>
        <td data-label="Route / Batches"><strong>${esc([line.recommended_loading_point, ...(line.secondary_loading_points || [])].filter(Boolean).join(" -> ") || "-")}</strong>${technicalBatchTableHTML(line)}</td>
      </tr>`).join("")}</tbody></table></div>`;
  }

  function sharedPoolHTML(v) {
    const items = Array.isArray(v.shared_pool_allocations) ? v.shared_pool_allocations : [];
    if (!items.length) return "";
    return `<div class="vs-table-wrap"><table class="vs-shared-table"><thead><tr><th>SO / Item</th><th>FG in Yard</th><th>This Truck Needs</th><th>Can Use Now</th><th>Short</th></tr></thead><tbody>${items.map((x) => `
      <tr><td data-label="SO / Item">${esc(String(x.pool_key || "-").replace("SO_ITEM|", "").replace("|", " / "))}</td><td data-label="FG in Yard">${esc(fmtTons(x.pool_available_fg))}</td><td data-label="Needs">${esc(fmtTons(x.vehicle_demand))}</td><td data-label="Can Use">${esc(fmtTons(x.allocated_fg))}</td><td data-label="Short">${esc(fmtTons(x.allocation_shortfall))}</td></tr>`).join("")}</tbody></table></div>`;
  }

  function doApprovedListOnlyHTML(v) {
    const all = Array.isArray(v.do_batches) ? v.do_batches : [];
    return `<div class="vs-plate-box"><div class="vs-plate-box-title"><strong>APPROVED LOAD (from Dispatch)</strong><span>${all.length} batch(es) / ${esc(fmtTons(v.do_planned_weight_t, 3))} &bull; ${esc(v.do_assigned_loading_point || "-")} &bull; ${esc(v.do_target_bin || "-")}</span></div><div class="vs-do-batch-grid">${all.map(doBatchCardHTML).join("")}</div></div>`;
  }

  function vehicleDetailHTML(v) {
    const state = String(v.derived_action_state || "");
    let operatorSection = "";
    if (v.created_do_id && Array.isArray(v.do_batches) && v.do_batches.length) {
      operatorSection = `<section class="vs-detail-section"><h3>Dispatch-Approved Load ${esc(v.created_do_id)}</h3>${doChipHTML(v)}${v.do_plan_authoritative ? doPlanBoxHTML(v, true) : doApprovedListOnlyHTML(v)}</section>`;
    } else if (["SEND_TO_LOADING_POINT", "PLAN_LOADING_POINT"].includes(state)) {
      operatorSection = `<section class="vs-detail-section"><h3>Load These Plates</h3>${platePlanFullHTML(v)}</section>`;
    } else if (["HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING"].includes(state)) {
      const wip = allWipBatches(v);
      operatorSection = `<section class="vs-detail-section"><h3>Finish These WIP Plates First</h3><p class="vs-detail-copy">Truck is short by <strong>${esc(fmtTons(v.overall_shortfall))}</strong>. Finish enough WIP for the affected SO / Item, then refresh.</p>${batchGroupsHTML(wip)}</section>`;
    } else if (state === "HOLD_FOR_SHARED_MATERIAL") {
      operatorSection = `<section class="vs-detail-section"><h3>Plates Kept for Earlier Truck</h3>${batchGroupsHTML((v.shared_blocking_batches || []).map((x) => Object.assign({}, x, { current_bin: x.current_bin || "" })))}</section>`;
    } else {
      operatorSection = `<section class="vs-detail-section"><h3>What To Do</h3><div class="vs-action-note is-${esc(stateKind(state))}">${esc(nextActionText(v))}</div></section>`;
    }

    const timeline = [
      ["Entered Plant", v.gate_entry_datetime],
      ["Tare Done", v.tare_datetime],
      ["Loading Done", v.gross_datetime],
      ["PGI / Billing", v.pgi_datetime],
      ["Gate Out", v.gate_out_datetime],
    ];
    const tat = [
      ["Tare -> Loading", v.tat?.t_to_w_minutes],
      ["Loading -> Billing", v.tat?.w_to_g_minutes],
      ["Billing -> Gate Out", v.tat?.g_to_o_minutes],
      ["Tare -> Gate Out", v.tat?.t_to_o_minutes],
    ];

    return `
      <div class="vs-vehicle-detail">
        ${operatorSection}
        <details class="vs-supervisor-vehicle-details">
          <summary>Supervisor details</summary>
          <div class="vs-supervisor-vehicle-body">
            <div class="vs-detail-topline"><strong>${esc(v.vehicle_no || "-")}</strong><span>${badge(stageDisplay(v).text, stateKind(state))}</span><span>Gate ${esc(v.gate_entry_no || "-")}</span><span>${esc(v.customer || "")}</span></div>
            <section class="vs-detail-section"><h3>Journey Timeline</h3><div class="vs-timeline-grid">${timeline.map(([label, value]) => `<div><small>${esc(label)}</small><strong>${esc(fmtDateTime(value))}</strong></div>`).join("")}</div><div class="vs-tat-grid">${tat.map(([label, value]) => `<div><small>${esc(label)}</small><strong>${esc(fmtDurationMinutes(value))}</strong></div>`).join("")}</div></section>
            ${v.do_link_status ? `<section class="vs-detail-section"><h3>Created DO Link</h3><div class="vs-timeline-grid"><div><small>Status</small><strong>${esc(v.do_link_label || "-")}</strong></div><div><small>DO ID</small><strong>${esc(v.created_do_id || "-")}</strong></div><div><small>DO loading date</small><strong>${esc(v.do_loading_date || "-")}</strong></div><div><small>DO created</small><strong>${esc(fmtDateTime(v.do_created_at))}</strong></div><div><small>SO / Items</small><strong>${esc((v.do_so_items || []).join(", ") || "-")}</strong></div></div>${(v.do_match_basis || []).length ? `<p class="vs-detail-copy">Matched on: ${esc(v.do_match_basis.join(" • "))}</p>` : ""}${v.do_link_detail ? `<p class="vs-detail-copy">${esc(v.do_link_detail)}</p>` : ""}${(v.do_candidates || []).length > 1 ? `<p class="vs-detail-copy">Candidate DOs: ${esc(v.do_candidates.map((c) => c.created_do_id).join(", "))}</p>` : ""}</section>` : ""}
            ${doIndependentHTML(v)}
            <section class="vs-detail-section"><h3>Why This Instruction Is Shown</h3>${reasonTableHTML(v.decision_reasons)}</section>
            ${v.shared_pool_allocations?.length ? `<section class="vs-detail-section"><h3>Shared Plate Check</h3>${sharedPoolHTML(v)}</section>` : ""}
            <section class="vs-detail-section"><h3>SO / Item Plate Check</h3>${deliveryTableHTML(v)}</section>
          </div>
        </details>
      </div>`;
  }

  async function loadVehicleDetail(vehicleKey) {
    if (!vehicleKey) return null;
    if (detailCache.has(vehicleKey)) return detailCache.get(vehicleKey);
    if (detailLoading.has(vehicleKey)) return detailLoading.get(vehicleKey);
    const promise = apiJSON(`/api/vehicle_sequencing/vehicle/${encodeURIComponent(vehicleKey)}/details`)
      .then((data) => {
        if (!data?.vehicle) throw new Error(data?.error || "Vehicle detail is unavailable.");
        detailCache.set(vehicleKey, data.vehicle);
        return data.vehicle;
      })
      .finally(() => detailLoading.delete(vehicleKey));
    detailLoading.set(vehicleKey, promise);
    return promise;
  }

  async function ensureExpandedDetail(vehicleKey) {
    if (!expandedVehicleKeys.has(vehicleKey)) return;
    const host = document.querySelector(`.vs-vehicle-detail-host[data-detail-for="${CSS.escape(vehicleKey)}"]`);
    if (!host) return;
    if (detailCache.has(vehicleKey)) {
      host.innerHTML = vehicleDetailHTML(detailCache.get(vehicleKey));
      return;
    }
    host.innerHTML = `<div class="vs-detail-loading">Loading full truck details...</div>`;
    try {
      const detail = await loadVehicleDetail(vehicleKey);
      if (!expandedVehicleKeys.has(vehicleKey)) return;
      const target = document.querySelector(`.vs-vehicle-detail-host[data-detail-for="${CSS.escape(vehicleKey)}"]`);
      if (target) target.innerHTML = vehicleDetailHTML(detail);
    } catch (error) {
      const target = document.querySelector(`.vs-vehicle-detail-host[data-detail-for="${CSS.escape(vehicleKey)}"]`);
      if (target) target.innerHTML = `<div class="vs-detail-error">${esc(error.message || String(error))}</div>`;
    }
  }

  function setHealthState(element, state) {
    if (!element) return;
    element.classList.remove("is-live", "is-stale", "is-error", "is-warn");
    if (state === "LIVE" || state === "OK") element.classList.add("is-live");
    else if (["STALE_DATA", "USING_LAST_VALID_SNAPSHOT"].includes(state)) element.classList.add("is-stale");
    else if (state === "WARN") element.classList.add("is-warn");
    else element.classList.add("is-error");
  }

  function sourceHealthInfo(health) {
    const state = String(health?.state || "ERROR");
    const stateLabel = state === "LIVE" ? "Live" : state === "USING_LAST_VALID_SNAPSHOT" ? "Using last good data" : state === "STALE_DATA" ? "Data getting old" : "Data problem";
    const age = num(health?.cache_age_seconds);
    const ageText = age !== null ? ` • ${Math.round(age)}s old` : "";
    return { state, text: `${stateLabel}${ageText}` };
  }

  function renderSourceHealth(element, health) {
    if (!element) return;
    const info = sourceHealthInfo(health);
    setHealthState(element, info.state);
    const strong = element.querySelector("strong");
    if (strong) strong.textContent = info.text;
  }

  function renderBoardHealth(data) {
    const gateState = String(data?.source_health?.gate?.state || "ERROR");
    const materialState = String(data?.source_health?.material?.state || "ERROR");
    const live = gateState === "LIVE" && materialState === "LIVE" && data?.ok !== false;
    const cached = [gateState, materialState].some((x) => ["STALE_DATA", "USING_LAST_VALID_SNAPSHOT"].includes(x));
    if (els.boardDot) {
      els.boardDot.classList.remove("is-live", "is-stale", "is-error");
      els.boardDot.classList.add(live ? "is-live" : cached ? "is-stale" : "is-error");
    }
    if (els.boardState) els.boardState.textContent = live ? "LIVE" : cached ? "USING LAST GOOD DATA" : "DATA CHECK NEEDED";
    if (els.lastUpdated) els.lastUpdated.textContent = data?.generated_at ? fmtClock(data.generated_at) : "-";

    renderSourceHealth(els.gateHealth, data?.source_health?.gate || {});
    renderSourceHealth(els.materialHealth, data?.source_health?.material || {});

    const mh = data?.matching_health || {};
    const t = num(mh.t_vehicles) ?? 0;
    const routed = num(mh.t_with_loading_point) ?? 0;
    const coverage = num(mh.t_route_coverage_pct) ?? (t ? 100 * routed / t : 100);
    if (els.matchHealth) {
      setHealthState(els.matchHealth, t === 0 || coverage >= 99.9 ? "LIVE" : coverage >= 70 ? "WARN" : "ERROR");
      const strong = els.matchHealth.querySelector("strong");
      if (strong) strong.textContent = `${routed}/${t} ready-for-loading trucks routed • ${coverage.toFixed(0)}%`;
    }

    if (els.persistenceHealth) {
      const ok = data?.persistence_health?.ok !== false;
      setHealthState(els.persistenceHealth, ok ? "LIVE" : "WARN");
      const strong = els.persistenceHealth.querySelector("strong");
      if (strong) strong.textContent = ok ? "Healthy" : "History database needs attention";
    }
  }

  function renderError(data, caughtError = null) {
    if (!els.error) return;
    const persistenceErrors = Array.isArray(data?.persistence_health?.errors) ? data.persistence_health.errors : [];
    const persistenceMessage = persistenceErrors.length ? `History database issue: ${persistenceErrors[0]?.operation || "operation"}. Live vehicle/material data is still shown.` : "";
    const message = caughtError?.message || data?.error || persistenceMessage;
    if (!message) {
      els.error.hidden = true;
      els.error.textContent = "";
      return;
    }
    els.error.hidden = false;
    els.error.textContent = message;
  }

  function renderKpis(counters) {
    const c = counters || {};
    if (els.kpiInside) els.kpiInside.textContent = c.vehicles_inside_plant ?? 0;
    if (els.kpiSend) els.kpiSend.textContent = c.send_now ?? 0;
    if (els.kpiHold) els.kpiHold.textContent = c.wait_total ?? 0;
    if (els.kpiReview) els.kpiReview.textContent = c.review_required ?? 0;
    if (els.kpiPgi) els.kpiPgi.textContent = c.pgi_pending ?? 0;
    if (els.kpiCompleted) els.kpiCompleted.textContent = c.completed_today ?? 0;

    if (els.kpiEntered) els.kpiEntered.textContent = c.entered_before_tare ?? 0;
    if (els.kpiT) els.kpiT.textContent = c.tare_complete ?? c.t_vehicles ?? 0;
    if (els.kpiLoadingComplete) els.kpiLoadingComplete.textContent = c.loading_complete_pgi_pending ?? 0;
    if (els.kpiBillingComplete) els.kpiBillingComplete.textContent = c.billing_complete_security ?? 0;
    if (els.kpiSecurity) els.kpiSecurity.textContent = c.security_release ?? 0;
    if (els.kpiRequired) els.kpiRequired.textContent = fmtTons(c.active_required_qty ?? 0);
    if (els.kpiFG) els.kpiFG.textContent = fmtTons(c.active_fg_weight ?? c.active_finished_status_weight ?? 0);
    if (els.kpiWIP) els.kpiWIP.textContent = fmtTons(c.active_wip_weight ?? 0);
    if (els.kpiRehandling) els.kpiRehandling.textContent = fmtTons(c.active_planned_load_weight ?? 0);
    if (els.kpiBatches) els.kpiBatches.textContent = c.active_unique_batches ?? 0;
    if (els.kpiTRouted) els.kpiTRouted.textContent = `${c.t_with_loading_point ?? 0}/${c.t_vehicles ?? 0}`;
  }

  function renderNextTruck(data) {
    const ready = (data?.vehicles || []).filter((v) => v.derived_action_state === "SEND_TO_LOADING_POINT");
    if (els.readyQueueCount) els.readyQueueCount.textContent = String(ready.length);
    if (!els.nextTruck || !els.nextAfter) return;
    if (!ready.length) {
      els.nextTruck.innerHTML = `<div class="vs-empty-card"><strong>No truck is ready to load right now.</strong><span>Check WAIT and CHECK DATA trucks below.</span></div>`;
      els.nextAfter.innerHTML = "";
      return;
    }
    const v = ready[0];
    els.nextTruck.innerHTML = `
      <button type="button" class="vs-next-truck-card" data-open-vehicle="${esc(v.vehicle_key)}">
        <span class="vs-next-label">NEXT TRUCK</span>
        <strong class="vs-next-number">${esc(v.vehicle_no || "-")}</strong>
        <span class="vs-next-route">SEND TO ${esc(routeText(v))}</span>
        <span class="vs-next-load">${esc(v.plate_plan_count ?? 0)} Batch IDs • ${esc(fmtTons(v.plate_plan_total_qty ?? 0))}</span>
        <span class="vs-next-cta">LOAD NOW</span>
      </button>`;
    const after = ready.slice(1, 4);
    els.nextAfter.innerHTML = after.length ? `<strong>Next after this</strong>${after.map((x, i) => `<button type="button" data-open-vehicle="${esc(x.vehicle_key)}"><b>${i + 1}.</b> ${esc(x.vehicle_no || "-")} <span>${esc(routeText(x))}</span></button>`).join("")}` : `<span>No other LOAD NOW truck is waiting.</span>`;
  }

  function workloadVehicle(snapshotData, key) {
    return (snapshotData?.vehicles || []).find((v) => String(v.vehicle_key || "") === String(key || ""));
  }

  function renderLpNext(items) {
    if (!els.lpNextGrid) return;
    const list = Array.isArray(items) ? items : [];
    els.lpNextGrid.innerHTML = list.map((item) => {
      const first = (item.vehicles || [])[0];
      if (!first) return `<div class="vs-lp-next-card is-empty"><div><strong>${esc(item.loading_point || "-")}</strong><span>${esc(item.operating_bay || "")} bay</span></div><small>No truck queued</small></div>`;
      const v = workloadVehicle(snapshot, first.vehicle_key);
      const label = v?.derived_action_state === "SEND_TO_LOADING_POINT" ? "NEXT - LOAD" : "KEEP READY";
      return `<button type="button" class="vs-lp-next-card" data-open-vehicle="${esc(first.vehicle_key)}"><div><strong>${esc(item.loading_point || "-")}</strong><span>${esc(item.operating_bay || "")} bay</span></div><b>${esc(first.vehicle_no || "-")}</b><small>${esc(label)}${Number(item.active_vehicles || 0) > 1 ? ` • ${Number(item.active_vehicles) - 1} more waiting` : ""}</small></button>`;
    }).join("") || `<div class="vs-empty-card">Loading point queues are unavailable.</div>`;
  }

  function alertReason(alert) {
    const type = String(alert?.alert_type || "");
    const d = alert?.details || {};
    if (type === "SHARED_FG_POOL_CONTENTION") return "Same Batch IDs are already kept for an earlier truck.";
    if (["VEHICLE_MATERIAL_HOLD", "HOLD_MATERIAL_NOT_READY"].includes(type)) return d.why || "Required FG plates are not ready.";
    if (type === "PGI_REQUIRED") return `Loading is complete. PGI pending ${fmtDurationMinutes(d.pgi_pending_minutes)}.`;
    if (type === "SECURITY_RELEASE") return "Billing / PGI is complete.";
    if (type === "MATERIAL_STATUS_UNKNOWN") return "Some plates do not have Status FG or WIP.";
    return d.headline || d.why || alert?.message || "Check this truck.";
  }

  function alertAction(alert) {
    const type = String(alert?.alert_type || "");
    const d = alert?.details || {};
    if (type === "SHARED_FG_POOL_CONTENTION") return "Keep truck waiting. Do not use the blocked Batch IDs.";
    if (["VEHICLE_MATERIAL_HOLD", "HOLD_MATERIAL_NOT_READY"].includes(type)) return d.action || "Keep truck waiting and finish the short WIP first.";
    if (type === "PGI_REQUIRED") return "Complete PGI / billing now.";
    if (type === "SECURITY_RELEASE") return "Send truck to gate after security check.";
    return d.action || "Check source data before loading.";
  }

  function importantAlerts(alerts) {
    return (Array.isArray(alerts) ? alerts : []).filter((alert) => {
      const state = String(alert?.derived_action_state || "");
      const type = String(alert?.alert_type || "");
      return [
        "HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING", "HOLD_FOR_SHARED_MATERIAL",
        "REVIEW_REQUIRED", "PGI_REQUIRED", "SECURITY_RELEASE",
      ].includes(state) || [
        "VEHICLE_MATERIAL_HOLD", "HOLD_MATERIAL_NOT_READY", "SHARED_FG_POOL_CONTENTION",
        "PGI_REQUIRED", "SECURITY_RELEASE",
      ].includes(type);
    });
  }

  function renderAlerts(alerts) {
    const list = importantAlerts(alerts);
    const rank = { CRITICAL: 1, URGENT: 2, WARNING: 3, SUCCESS: 4, INFO: 5 };
    list.sort((a, b) => (rank[String(a.severity || "INFO").toUpperCase()] || 9) - (rank[String(b.severity || "INFO").toUpperCase()] || 9));
    if (els.alertCount) els.alertCount.textContent = String(list.length);
    if (els.alertSummary) {
      const counts = new Map();
      list.forEach((a) => {
        const meta = alertActionMeta(a);
        counts.set(meta.short, (counts.get(meta.short) || 0) + 1);
      });
      els.alertSummary.innerHTML = [...counts.entries()].map(([label, count]) => `${badge(label, "info")} <b>${count}</b>`).join(" ") || badge("No alert pending", "success");
    }
    if (!els.alertRows) return;
    els.alertRows.innerHTML = list.length ? list.map((alert) => {
      const meta = alertActionMeta(alert);
      const acknowledged = Boolean(alert.acknowledged);
      const seen = acknowledged
        ? `<span class="vs-seen">Seen${alert.acknowledged_by ? ` by ${esc(alert.acknowledged_by)}` : ""}</span>`
        : `<button type="button" class="vs-btn vs-btn-small" data-ack-alert="${esc(alert.alert_id)}">Mark seen</button>`;
      return `<article class="vs-alert-card is-${esc(meta.kind)}"><div class="vs-alert-card-top"><span>${esc(meta.short)}</span><strong>${esc(alert.vehicle_no || "-")}</strong><small>${esc(alert.vehicle_status_label || statusLabel(alert.vehicle_status))}</small></div><div class="vs-alert-card-body"><strong>${esc(alertReason(alert))}</strong><span>${esc(alertAction(alert))}</span></div><div class="vs-alert-card-actions"><button type="button" class="vs-link-btn" data-open-vehicle="${esc(alert.vehicle_key || "")}">Open truck</button>${seen}</div></article>`;
    }).join("") : `<div class="vs-empty-card"><strong>No important alert is pending.</strong></div>`;
  }

  function vehicleSearchHaystack(v) {
    const deliveryBits = (v.deliveries || []).flatMap((d) => [d.delivery_no, d.so_no, d.so_item]);
    const plateBits = [...(v.plate_plan_preview || []), ...(v.material_batch_preview || []), ...(v.wip_batch_preview || [])].flatMap((p) => [p.batch, p.pk_mat_batch, p.current_bin, p.target_loading_point, p.target_bay, p.status]);
    return [
      v.vehicle_no, v.gate_entry_no, v.customer, v.ship_city, v.recommended_loading_point,
      v.derived_action_state, v.source_vehicle_status_label, v.effective_vehicle_status_label,
      v.created_do_id, v.created_do_key, v.do_link_label, v.do_link_status, v.do_target_bin, v.do_assigned_loading_point,
      ...(v.do_so_numbers || []), ...(v.do_so_items || []), ...(v.do_candidates || []).flatMap((c) => [c.created_do_id, c.created_do_key]),
      ...(v.do_batches || []).flatMap((b) => [b.batch, b.pk_mat_batch, b.so_no, b.so_item, b.original_bin, b.current_bin, b.target_bin]),
      ...deliveryBits, ...plateBits,
    ].map((x) => String(x || "").toLowerCase()).join(" ");
  }

  function vehicleFilterMatch(v) {
    const state = String(v.derived_action_state || "");
    const source = String(v.source_vehicle_status || "");
    if (vehicleFilter === "T" && source !== "T") return false;
    if (vehicleFilter === "SEND" && state !== "SEND_TO_LOADING_POINT") return false;
    if (vehicleFilter === "HOLD" && !["HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING", "HOLD_FOR_SHARED_MATERIAL"].includes(state)) return false;
    if (vehicleFilter === "REVIEW" && state !== "REVIEW_REQUIRED") return false;
    if (vehicleFilter === "W" && state !== "PGI_REQUIRED") return false;
    if (vehicleFilter === "SECURITY" && state !== "SECURITY_RELEASE") return false;
    if (vehicleFilter === "I" && source !== "I") return false;
    if (vehicleFilter === "DOLINKED" && v.do_link_status !== "LINKED") return false;
    if (vehicleFilter === "DONF" && v.do_link_status !== "NOT_FOUND") return false;
    if (vehicleFilter === "DOREVIEW" && !["MULTIPLE", "REVIEW", "RESTORED", "UNAVAILABLE"].includes(v.do_link_status) && !(v.do_link_status === "LINKED" && !["READY", "AFTER_LOADING"].includes(String(v.do_validation_status || "")))) return false;
    if (searchText && !vehicleSearchHaystack(v).includes(searchText)) return false;
    return true;
  }

  function filteredVehicles() {
    return (snapshot?.vehicles || []).filter(vehicleFilterMatch);
  }

  function renderVehicles() {
    if (!els.vehicleRows) return;
    const shown = filteredVehicles();
    if (els.vehicleCount) els.vehicleCount.textContent = `${shown.length}/${snapshot?.vehicles?.length ?? 0}`;
    els.vehicleRows.innerHTML = shown.length ? shown.map(vehicleCardHTML).join("") : `<div class="vs-empty-card"><strong>No active truck matches this filter/search.</strong></div>`;
    expandedVehicleKeys.forEach((key) => ensureExpandedDetail(key));
    updateElapsedClocks();
  }

  function renderDoKpis(data) {
    const c = data?.counters || {};
    if (els.doAwaitingCount) els.doAwaitingCount.textContent = c.do_awaiting_gate_entry ?? 0;
    if (els.doLinkedCount) els.doLinkedCount.textContent = c.do_linked ?? 0;
    if (els.doReviewCount) els.doReviewCount.textContent = c.do_match_review ?? 0;
  }

  function renderAwaiting(data) {
    const list = Array.isArray(data?.awaiting_gate_entry_dos) ? data.awaiting_gate_entry_dos : [];
    const integ = data?.do_integration || {};
    if (els.awaitingCount) els.awaitingCount.textContent = String(list.length);
    if (els.awaitingNote) {
      const state = String(integ.state || "");
      if (state === "UNAVAILABLE") els.awaitingNote.innerHTML = `<div class="vs-action-note is-warn"><strong>Created DO data is unavailable.</strong> DO status is unverified; nothing here means "no DO". Normal sequencing continues. ${esc(integ.error || "")}</div>`;
      else if (state === "UNVERIFIED") els.awaitingNote.innerHTML = `<div class="vs-action-note is-warn"><strong>Gate data is unavailable,</strong> so DO matching was not attempted.</div>`;
      else els.awaitingNote.innerHTML = "";
    }
    if (!els.awaitingRows) return;
    if (!list.length) {
      els.awaitingRows.innerHTML = `<div class="vs-empty-card"><strong>No Created DO is waiting for Gate Entry.</strong></div>`;
      return;
    }
    els.awaitingRows.innerHTML = list.map((d) => `
      <article class="vs-awaiting-card" data-do-key="${esc(d.created_do_key)}">
        <div class="vs-awaiting-head">
          <div><strong class="vs-truck-no">${esc(d.vehicle_number || "-")}</strong><small>${esc(d.created_do_id || "-")}</small></div>
          ${badge(d.status || "Awaiting Gate Entry", "info")}
        </div>
        <div class="vs-awaiting-grid">
          <div><small>Loading date</small><b>${esc(d.loading_date || "-")}</b></div>
          <div><small>DO created</small><b>${esc(fmtDateTime(d.created_at))}</b></div>
          <div><small>Planned load</small><b>${esc(fmtTons(d.planned_weight_t, 3))}</b></div>
          <div><small>Loading point</small><b>${esc(d.assigned_loading_point || "Not set")}</b></div>
          <div><small>Target bin</small><b>${esc(d.target_bin || "-")}</b></div>
          <div><small>Active batches</small><b>${esc(d.active_batch_count ?? 0)}${Number(d.released_batch_count || 0) ? ` of ${esc(d.original_batch_count)} (${esc(d.released_batch_count)} released)` : ""}</b></div>
          <div class="is-wide"><small>SO / Items</small><b>${esc((d.so_items || d.so_numbers || []).join(", ") || "-")}</b></div>
          <div class="is-wide"><small>Customer / Ship-to city</small><b>${esc((d.customers || []).join(", ") || "-")}${(d.ship_cities || []).length ? ` &bull; ${esc(d.ship_cities.join(", "))}` : ""}</b></div>
        </div>
        ${d.review_note ? `<div class="vs-action-note is-warn">${esc(d.review_note)}</div>` : ""}
      </article>`).join("");
  }

  function renderWorkload(items) {
    if (!els.workloadRows) return;
    const list = Array.isArray(items) ? items : [];
    els.workloadRows.innerHTML = list.map((item) => {
      const vehicles = Array.isArray(item.vehicles) ? item.vehicles : [];
      const rows = vehicles.map((q, index) => {
        const full = workloadVehicle(snapshot, q.vehicle_key);
        const meta = full ? simpleActionMeta(full) : { short: statusLabel(q.status), kind: "info" };
        return `<button type="button" class="vs-queue-row" data-open-vehicle="${esc(q.vehicle_key || "")}"><span class="vs-queue-pos">${index === 0 ? "NEXT" : `#${index + 1}`}</span><strong>${esc(q.vehicle_no || "-")}</strong><small>${esc(meta.short)}</small>${Number(q.stop_count || 1) > 1 ? `<span>Stop ${esc(q.stop_no)}/${esc(q.stop_count)}</span>` : ""}</button>`;
      }).join("");
      return `<article class="vs-queue-card"><div class="vs-queue-head"><div><strong>${esc(item.loading_point || "-")}</strong><span>${esc(item.operating_bay || "")} bay</span></div><b>${esc(item.active_vehicles ?? 0)} truck${Number(item.active_vehicles || 0) === 1 ? "" : "s"}</b></div><div class="vs-queue-list">${rows || `<div class="vs-queue-empty">No truck queued</div>`}</div></article>`;
    }).join("") || `<div class="vs-empty-card">Loading point queue is unavailable.</div>`;
  }

  function renderCompleted(data) {
    const list = Array.isArray(data?.queues?.completed_today) ? data.queues.completed_today : [];
    if (els.completedCount) els.completedCount.textContent = String(list.length);
    if (!els.completedRows) return;
    els.completedRows.innerHTML = list.length ? list.map((v) => `<tr><td data-label="Vehicle"><strong>${esc(v.vehicle_no || "-")}</strong><small>Gate ${esc(v.gate_entry_no || "-")}</small></td><td data-label="Customer / City">${esc(v.customer || "-")}${v.ship_city ? `<small>${esc(v.ship_city)}</small>` : ""}</td><td data-label="Entered">${esc(fmtDateTime(v.gate_entry_datetime))}</td><td data-label="Tare Done">${esc(fmtDateTime(v.tare_datetime))}</td><td data-label="Gate Out">${esc(fmtDateTime(v.gate_out_datetime))}</td><td data-label="Total TAT"><strong>${esc(fmtDurationMinutes(v.tat?.t_to_o_minutes))}</strong></td></tr>`).join("") : `<tr><td colspan="6" class="vs-empty-cell">No completed vehicles are present in today's live Gate feed.</td></tr>`;
  }

  function contractChip(ok, label, detail) {
    return `<span class="vs-contract-chip ${ok ? "is-ok" : "is-missing"}"><b>${ok ? "OK" : "!"}</b><span>${esc(label)}<small>${esc(detail)}</small></span></span>`;
  }

  function renderDataContract(data) {
    if (!els.dataContract) return;
    const m = data?.matching_health || {};
    const total = num(m.delivery_lines_total) ?? 0;
    const direct = num(m.delivery_lines_matched_by_so_item) ?? 0;
    const recovery = (num(m.delivery_lines_matched_by_so_only) ?? 0) + (num(m.delivery_lines_matched_by_delivery) ?? 0) + (num(m.delivery_lines_matched_by_material_number) ?? 0);
    const unmatched = num(m.delivery_lines_unmatched) ?? 0;
    const missingQty = num(m.delivery_lines_missing_qty) ?? 0;
    const lookupReady = (num(data?.debug?.material_lookup_keys) ?? 0) > 0;
    els.dataContract.innerHTML = `<div class="vs-contract-copy"><strong>Active Gate -> Material matching</strong><span>${total} lines • ${direct} direct SO/Item • ${recovery} safe recovery • ${unmatched} unresolved • ${missingQty} missing quantity</span></div><div class="vs-contract-chips">${contractChip(Boolean(m.gate_has_so_no && m.gate_has_so_item), "Gate SO / Item", "main join")}${contractChip(Boolean(m.gate_has_delivery_qty), "Delivery Qty", "truck requirement")}${contractChip(lookupReady, "Material SO / Item index", "lookup ready")}</div>`;
  }

  function renderDebug(data) {
    if (!els.debug) return;
    els.debug.textContent = JSON.stringify({
      version: data?.version,
      payload_mode: data?.payload_mode,
      generated_at: data?.generated_at,
      source_health: data?.source_health,
      persistence_health: data?.persistence_health,
      counters: data?.counters,
      matching_health: data?.matching_health,
      debug: data?.debug,
    }, null, 2);
  }

  function processAlertEvents(alerts) {
    const seen = loadJSON(SEEN_ALERTS_KEY, {});
    let changed = false;
    importantAlerts(alerts).forEach((alert) => {
      if (!alert?.alert_id) return;
      const signature = `${alert.severity || "INFO"}|${alert.escalation_level || "BASE"}`;
      if (seen[alert.alert_id] !== signature) {
        const meta = alertActionMeta(alert);
        toast(meta.short, alertReason(alert), alert.severity || "INFO");
        playAlertSound(alert.severity || "INFO");
        seen[alert.alert_id] = signature;
        changed = true;
      }
    });
    const keys = Object.keys(seen);
    if (keys.length > 500) {
      keys.slice(0, keys.length - 500).forEach((key) => delete seen[key]);
      changed = true;
    }
    if (changed) saveJSON(SEEN_ALERTS_KEY, seen);
  }

  function structuralSignature(data) {
    const raw = JSON.stringify({
      version: data?.version,
      counters: data?.counters,
      vehicles: data?.vehicles,
      active_alerts: data?.active_alerts,
      loading_point_workload: data?.loading_point_workload,
      matching_health: data?.matching_health,
      completed_today: data?.queues?.completed_today,
      awaiting_gate_entry_dos: data?.awaiting_gate_entry_dos,
      do_integration: data?.do_integration,
      persistence_health: data?.persistence_health,
    });
    let hash = 5381;
    for (let i = 0; i < raw.length; i += 1) hash = ((hash << 5) + hash) ^ raw.charCodeAt(i);
    return `${raw.length}:${hash >>> 0}`;
  }

  // A cached vehicle detail must never outlive a change of the approved DO plan.
  function pruneStaleDetails(data) {
    (data?.vehicles || []).forEach((v) => {
      const cached = detailCache.get(v.vehicle_key);
      if (cached && String(cached.do_signature || "") !== String(v.do_signature || "")) detailCache.delete(v.vehicle_key);
    });
  }

  function renderAll(data) {
    snapshot = data;
    renderBoardHealth(data);
    renderError(data);
    renderKpis(data.counters);
    processAlertEvents(data.active_alerts || []);

    if (detailVersion !== data?.version) {
      detailVersion = data?.version || "";
      detailCache.clear();
    }

    const sig = structuralSignature(data);
    if (sig !== lastStructuralSignature) {
      lastStructuralSignature = sig;
      renderNextTruck(data);
      renderLpNext(data.loading_point_workload || []);
      renderAlerts(data.active_alerts || []);
      renderDoKpis(data);
      renderAwaiting(data);
      pruneStaleDetails(data);
      renderVehicles();
      renderWorkload(data.loading_point_workload || []);
      renderCompleted(data);
      renderDataContract(data);
      renderDebug(data);
    }
    updateElapsedClocks();
  }

  async function refresh(force = false) {
    if (loading) return;
    loading = true;
    const previousLabel = els.refresh?.textContent || "Refresh live data";
    if (els.refresh) {
      els.refresh.disabled = true;
      els.refresh.textContent = force ? "Refreshing live data..." : "Refreshing...";
    }
    if (force) detailCache.clear();
    try {
      const url = new URL("/api/vehicle_sequencing", window.location.origin);
      if (force) url.searchParams.set("force", "1");
      const data = await apiJSON(url.toString());
      renderAll(data);
    } catch (error) {
      renderError(snapshot || {}, error);
      if (els.boardDot) {
        els.boardDot.classList.remove("is-live", "is-stale");
        els.boardDot.classList.add("is-error");
      }
      if (els.boardState) els.boardState.textContent = "REFRESH FAILED";
      toast("Refresh failed", error.message || String(error), "WARNING");
    } finally {
      loading = false;
      if (els.refresh) {
        els.refresh.disabled = false;
        els.refresh.textContent = previousLabel;
      }
    }
  }

  function updateElapsedClocks() {
    document.querySelectorAll(".vs-live-elapsed[data-start-iso]").forEach((el) => {
      const start = new Date(el.dataset.startIso || "");
      if (Number.isNaN(start.getTime())) { el.textContent = "-"; return; }
      const minutes = Math.max(0, (Date.now() - start.getTime()) / 60000);
      el.textContent = fmtDurationMinutes(minutes);
    });
  }

  async function acknowledge(alertId, button) {
    if (!alertId) return;
    button.disabled = true;
    button.textContent = "Saving...";
    try {
      await apiJSON(`/api/vehicle_sequencing/alerts/${encodeURIComponent(alertId)}/ack`, { method: "POST", body: JSON.stringify({}) });
      toast("Alert marked seen", "The alert stays active until the real condition is cleared.", "INFO");
      lastStructuralSignature = "";
      await refresh(false);
    } catch (error) {
      button.disabled = false;
      button.textContent = "Mark seen";
      toast("Could not mark alert seen", error.message || String(error), "WARNING");
    }
  }

  function setFilter(filter) {
    vehicleFilter = filter || "ALL";
    els.vehicleFilterBar?.querySelectorAll("button[data-vs-filter]").forEach((btn) => btn.classList.toggle("is-active", btn.dataset.vsFilter === vehicleFilter));
    renderVehicles();
  }

  function scrollToVehicle(vehicleKey) {
    if (!vehicleKey || !snapshot) return;
    vehicleFilter = "ALL";
    searchText = "";
    if (els.vehicleSearch) els.vehicleSearch.value = "";
    setFilter("ALL");
    expandedVehicleKeys.add(vehicleKey);
    renderVehicles();
    window.setTimeout(() => {
      const card = document.querySelector(`.vs-vehicle-card[data-vehicle-key="${CSS.escape(vehicleKey)}"]`);
      card?.scrollIntoView({ behavior: "smooth", block: "center" });
      ensureExpandedDetail(vehicleKey);
    }, 40);
  }

  document.addEventListener("click", (event) => {
    const scrollButton = event.target.closest("button[data-scroll-target]");
    if (scrollButton) {
      const target = document.querySelector(scrollButton.dataset.scrollTarget || "");
      if (target instanceof HTMLDetailsElement) target.open = true;
      target?.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }

    const dashboardFilter = event.target.closest("button[data-dashboard-filter]");
    if (dashboardFilter) {
      setFilter(dashboardFilter.dataset.dashboardFilter || "ALL");
      document.querySelector(".vs-active-panel")?.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }

    const ack = event.target.closest("button[data-ack-alert]");
    if (ack) {
      acknowledge(ack.dataset.ackAlert, ack);
      return;
    }

    const openVehicle = event.target.closest("button[data-open-vehicle]");
    if (openVehicle) {
      scrollToVehicle(openVehicle.dataset.openVehicle);
      return;
    }

    const toggle = event.target.closest("button[data-toggle-vehicle]");
    if (toggle) {
      const key = toggle.dataset.toggleVehicle;
      if (!key) return;
      if (expandedVehicleKeys.has(key)) expandedVehicleKeys.delete(key); else expandedVehicleKeys.add(key);
      renderVehicles();
      if (expandedVehicleKeys.has(key)) ensureExpandedDetail(key);
      return;
    }

    const filter = event.target.closest("button[data-vs-filter]");
    if (filter) setFilter(filter.dataset.vsFilter || "ALL");
  });

  if (els.vehicleSearch) {
    els.vehicleSearch.addEventListener("input", () => {
      searchText = String(els.vehicleSearch.value || "").trim().toLowerCase();
      renderVehicles();
    });
  }

  if (els.refresh) els.refresh.addEventListener("click", () => refresh(true));

  if (els.sound) {
    els.sound.addEventListener("click", () => {
      const pref = soundPref();
      pref.enabled = true;
      pref.muted = false;
      saveJSON(SOUND_PREF_KEY, pref);
      ensureAudioContext();
      updateSoundButtons();
      playAlertSound("INFO");
      toast("Alert sound enabled", "New or more urgent vehicle alerts can play a browser tone.", "INFO");
    });
  }

  if (els.mute) {
    els.mute.addEventListener("click", () => {
      const pref = soundPref();
      if (!pref.enabled) return;
      pref.muted = !pref.muted;
      saveJSON(SOUND_PREF_KEY, pref);
      if (!pref.muted) ensureAudioContext();
      updateSoundButtons();
    });
  }

  document.addEventListener("pointerdown", () => {
    if (soundPref().enabled) ensureAudioContext();
  }, { once: true });

  window.addEventListener("unhandledrejection", (event) => {
    const reason = event.reason;
    const name = String(reason?.name || "");
    const message = String(reason?.message || reason || "");
    if (name === "AbortError" && /transition was skipped/i.test(message)) event.preventDefault();
  });

  updateSoundButtons();
  refresh(false);
  setInterval(() => refresh(false), POLL_MS);
  setInterval(updateElapsedClocks, 1000);
})();
