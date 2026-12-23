/* Yard telemetry v2. No employee productivity inference; estimated foreground usage.
   Compatible with ordinary HTTP on the plant LAN; does not require Web Crypto. */
(function () {
  'use strict';
  if (window.__yardTelemetryV2Installed) return;
  window.__yardTelemetryV2Installed = true;
  if (/^\/(login|register)(\/|$)/.test(location.pathname)) return;

  const LEASE = 'yard_telemetry_v2_foreground_owner';
  // A new storage key prevents old wall-clock-based requests from blocking V2.
  const PENDING = 'yard_telemetry_v2_pending_receipt_v1';
  const TIME_BASIS = 'server-receipt-v1';
  const MAX_REPORT_AGE_MS = 90000;
  let sequence = 0;
  const IDLE_AFTER = 60000;
  const IDLE_CAP = 300000;
  const FLUSH_EVERY = 30000;
  const MAX_PENDING = 32;
  const tickMs = 1000;
  let tabId = makeId();
  let lastInteraction = performance.now();
  let lastTick = performance.now();
  let active = 0;
  let idle = 0;
  let lastReport = performance.now();
  let sending = false;
  let stopped = false;
  let pending = readQueue();
  let retryAfter = 0; // based on performance.now(), not a wall clock
  let lastDiagnostic = '';
  let lastDiagnosticAt = 0;
  // Inspect in DevTools: window.__yardTelemetryV2Status (no names/credentials).
  const status = window.__yardTelemetryV2Status = {
    installed: true, lastHttpStatus: null, lastServerStatus: null,
    lastError: null, lastSuccessAt: null, pending: pending.length
  };

  function diagnostic(level, message) {
    const now = Date.now();
    if (message === lastDiagnostic && now - lastDiagnosticAt < 60000) return;
    lastDiagnostic = message;
    lastDiagnosticAt = now;
    if (level === 'error') console.error('[Yard Telemetry]', message);
    else console.warn('[Yard Telemetry]', message);
  }

  function makeId() {
    let output = '';
    for (let i = 0; i < 32; i++) output += Math.floor(Math.random() * 16).toString(16);
    return output;
  }
  function readJson(key, fallback) {
    try { return JSON.parse(localStorage.getItem(key) || 'null') || fallback; }
    catch (_) { return fallback; }
  }
  function readQueue() {
    try {
      const value = JSON.parse(sessionStorage.getItem(PENDING) || '[]');
      // performance.now() is only meaningful within this document lifetime.
      // Never misdate an old, unacknowledged navigation's events as new activity.
      return Array.isArray(value) ? value.filter(e => e && e.tabId === tabId &&
        e.timeBasis === TIME_BASIS && Number.isFinite(e.queuedAtMono)).slice(-MAX_PENDING) : [];
    } catch (_) { return []; }
  }
  function saveQueue() {
    status.pending = pending.length;
    try { sessionStorage.setItem(PENDING, JSON.stringify(pending.slice(-MAX_PENDING))); }
    catch (_) { /* Storage can be disabled; keep in memory. */ }
  }
  function currentLease() { return readJson(LEASE, {}); }
  function visible() { return document.visibilityState === 'visible'; }
  function isOwner() {
    if (!visible()) return false;
    const now = Date.now();
    let lease = currentLease();
    if (lease.until < now || !lease.tab) {
      try { localStorage.setItem(LEASE, JSON.stringify({ tab: tabId, until: now + 2800 })); }
      catch (_) { return document.hasFocus(); }
      lease = currentLease();
    }
    if (lease.tab !== tabId) return false;
    try { localStorage.setItem(LEASE, JSON.stringify({ tab: tabId, until: now + 2800 })); }
    catch (_) { /* Continue on this foreground tab. */ }
    return true;
  }
  function takeOwnership() {
    if (!visible()) return;
    try { localStorage.setItem(LEASE, JSON.stringify({ tab: tabId, until: Date.now() + 2800 })); }
    catch (_) { /* Private mode. */ }
  }
  function releaseOwnership() {
    if (currentLease().tab === tabId) {
      try { localStorage.removeItem(LEASE); } catch (_) {}
    }
  }
  function recordInteraction() {
    const now = performance.now();
    if (now - lastInteraction > 1500) lastInteraction = now;
    if (visible()) takeOwnership();
  }
  ['pointerdown', 'keydown', 'wheel', 'scroll', 'touchstart'].forEach(event => {
    window.addEventListener(event, recordInteraction, { passive: true });
  });
  let lastPointer = 0;
  window.addEventListener('pointermove', () => {
    const now = performance.now();
    if (now - lastPointer > 3000) { lastPointer = now; recordInteraction(); }
  }, { passive: true });
  window.addEventListener('focus', () => { lastInteraction = performance.now(); takeOwnership(); });

  function tick() {
    if (stopped) return;
    const now = performance.now();
    const delta = Math.min(Math.max(0, now - lastTick), 3000);
    lastTick = now;
    if (isOwner()) {
      const since = now - lastInteraction;
      if (since < IDLE_AFTER) active += delta;
      else if (since < IDLE_AFTER + IDLE_CAP) idle += delta;
      // Very long unattended foreground pages do not accrue unlimited idle time.
    }
    if (performance.now() - lastReport >= FLUSH_EVERY) flush(false);
    drainQueue();
  }

  function flush(unloading) {
    const elapsed = active + idle;
    lastReport = performance.now();
    if (elapsed >= 1000) {
      // No wall-clock timestamps: browser/server PC time can differ by hours.
      // The backend anchors the bounded duration to PostgreSQL receipt time.
      const event = {
        version: 2, timeBasis: TIME_BASIS,
        eventId: makeId(), tabId, sequence: ++sequence,
        path: location.pathname,
        activeSeconds: +(active / 1000).toFixed(3),
        idleSeconds: +(idle / 1000).toFixed(3),
        queuedAtMono: performance.now(),
      };
      pending.push(event);
      if (pending.length > MAX_PENDING) pending = pending.slice(-MAX_PENDING);
      saveQueue();
      active = idle = 0;
    }
    if (unloading && pending.length && navigator.sendBeacon) {
      try {
        // Beacon is best effort; leave it queued so the same event ID can be retried.
        // Age is measured monotonically; the server can reject old queued
        // activity rather than inventing a calendar hour for it.
        const wire = wireSample(pending[0]);
        if (wire) navigator.sendBeacon('/api/telemetry/ping', new Blob(
          [JSON.stringify(wire)], { type: 'application/json' }));
      } catch (_) {}
    } else {
      drainQueue();
    }
  }
  function wireSample(event) {
    const age = Math.max(0, performance.now() - event.queuedAtMono);
    if (!Number.isFinite(age) || age > MAX_REPORT_AGE_MS) return null;
    const { queuedAtMono, ...publicEvent } = event;
    return { ...publicEvent, ageSeconds: +(age / 1000).toFixed(3) };
  }
  async function drainQueue() {
    if (sending || !pending.length || stopped || !navigator.onLine || performance.now() < retryAfter) return;
    const event = pending[0];
    const wire = wireSample(event);
    if (!wire) {
      // Long outages cannot be assigned an honest hour without a trusted clock.
      pending.shift(); saveQueue();
      status.lastError = 'Old telemetry interval not assigned to a date (offline too long)';
      diagnostic('warn', status.lastError);
      return;
    }
    sending = true;
    try {
      const res = await fetch('/api/telemetry/ping', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(wire), cache: 'no-store', keepalive: true,
      });
      const result = await res.json().catch(() => ({}));
      status.lastHttpStatus = res.status;
      status.lastServerStatus = String(result.status || 'unknown');
      if (res.ok && result.status === 'ok') {
        status.lastSuccessAt = new Date().toISOString();
        status.lastError = null;
        retryAfter = 0;
        if (pending[0] && pending[0].eventId === event.eventId) pending.shift();
        saveQueue();
      } else {
        const reason = String(result.reason || result.error || 'no reason provided').slice(0, 160);
        const description = `POST /api/telemetry/ping: HTTP ${res.status}, ${reason}`;
        status.lastError = description;
        diagnostic('error', description);
        if (res.status === 400 || res.status === 401 || res.status === 403) {
          // A rejected event must not keep the queue blocked indefinitely.
          pending.shift();
          saveQueue();
        } else {
          // Retry transient failures, but do not send a request every second.
          retryAfter = performance.now() + 15000;
        }
      }
    } catch (error) {
      // Retain event and original event ID for retry without double-counting.
      status.lastError = 'Telemetry network error; event queued for retry';
      diagnostic('warn', status.lastError);
      retryAfter = performance.now() + 15000;
    } finally { sending = false; }
  }

  document.addEventListener('visibilitychange', () => {
    lastTick = performance.now();
    if (!visible()) { flush(true); releaseOwnership(); }
    else { lastInteraction = performance.now(); takeOwnership(); drainQueue(); }
  });
  window.addEventListener('pagehide', () => {
    flush(true); releaseOwnership(); stopped = true;
  });
  window.addEventListener('online', drainQueue);
  takeOwnership();
  window.setInterval(tick, tickMs);
})();
