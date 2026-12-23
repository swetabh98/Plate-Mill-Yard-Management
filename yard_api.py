# yard_api.py
import re
import json
import threading
import time
import logging
from collections import OrderedDict
from datetime import datetime, timezone
from flask import request, jsonify, abort
from yard_utils import normalize_space, utc_now_iso_z
from yard_bins import canon_bin, runtime_fix_type, BAY_CODES
import yard_google_sheets

LOG = logging.getLogger(__name__)

def _normalize_pid(pid: str) -> str:
    if not pid: return ""
    p = re.sub(r"[\s-]", "", str(pid).upper())
    p = re.sub(r"^(PLATE|PL|COIL|C)", "", p)
    return p.lstrip("0") or p

def _parse_blob(val):
    if not val: return None
    if isinstance(val, dict): return val
    try: return json.loads(val)
    except Exception: return None

def _get_ci(d, *keys):
    if not d: return ""
    lower = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        v = lower.get(str(k).lower())
        if v not in (None, ""): return v
    return ""

def _tx_is_dispatch(row: dict) -> bool:
    a = (row.get("action") or "").lower()
    if a == "removed": return True
    if a == "edited":
        try:
            if row.get("status") and str(row["status"]).lower() == "dispatched": return True
        except Exception: pass
        try:
            after = json.loads(row.get("after_snapshot") or "{}")
            return (after.get("status", "").lower() == "dispatched")
        except Exception: return False
    return False

def _norm_mode(s: str) -> str:
    m = (s or "").strip().upper()
    if not m: return "Unknown"
    if m in ("ZRAL", "RAIL", "BY RAIL"): return "Rail"
    if m in ("ZTLR", "ZTRK", "ZTRL", "TRUCK", "BY TRUCK"): return "Truck"
    if "rail" in m.lower(): return "Rail"
    if "truck" in m.lower(): return "Truck"
    return m.title()

def _extract_mode_from_snapshots(before_blob, after_blob) -> str:
    for blob in (after_blob or {}, before_blob or {}):
        val = _get_ci(blob, "dispatch_mode", "transport", "mode")
        if val: return _norm_mode(val)
    return "Unknown"

def register_api_routes(app, helpers):
    engine = helpers['engine']
    _exec = helpers['_exec']
    _fetchall_dicts = helpers['_fetchall_dicts']
    _inventory_cache_lock = threading.Lock()
    _inventory_cache = OrderedDict()
    _inventory_cache_max = 32
    _locate_index_cache_lock = threading.Lock()
    _locate_index_build_lock = threading.Lock()
    _locate_index_cache = {"signature": None, "data": None}
    with engine.begin() as con:
        _exec(con, "CREATE INDEX IF NOT EXISTS idx_plates_changed_expr ON plates(COALESCE(updated_at,added_at,created_at) DESC)")

    def _inventory_signature():
        with engine.connect() as con:
            r = _exec(con, "SELECT COUNT(*) AS n, COALESCE(MAX(id),0) AS max_id, COALESCE(MAX(COALESCE(updated_at,added_at,created_at)),'') AS changed FROM plates").mappings().first()
        return (int(r['n'] or 0), int(r['max_id'] or 0), str(r['changed'] or ''))
    get_active_bin_entries = helpers['get_active_bin_entries']
    _enrich_layout_bins_for_tools = helpers['_enrich_layout_bins_for_tools']
    _anchors_from_zones = helpers['_anchors_from_zones']
    config_provider = helpers['config_provider']

    def _build_seq_map():
        seq_map = {}
        assigned = get_active_bin_entries()
        for b, items in assigned.items():
            for it in items:
                upid = str(it.get("plate_id", "")).upper()
                seq_map[(upid, b)] = it.get("seq", 0)
        return seq_map

    def _locate_signature():
        # source_version catches an atomic Google snapshot replacement; the
        # plate aggregate catches local moves/edits between imports.
        return (yard_google_sheets.get_source_version(),) + _inventory_signature()

    def _build_locate_index(signature):
        started = time.perf_counter()
        with engine.connect() as con:
            rows = _fetchall_dicts(
                con,
                """SELECT plate_id, bin, type, status, customer, grade,
                          FI_Rel_text,SBU_RelStatus,CustomerCity, length, width, thickness, pieces,
                          COALESCE(updated_at,added_at,created_at) AS t, added_at, created_at, updated_at, raw_json
                   FROM plates""",
            )
        sql_finished = time.perf_counter()
        by_exact, by_norm, by_upper = {}, {}, {}

        def push(mapping, key, index):
            mapping.setdefault(key, set()).add(index)

        for index, row in enumerate(rows):
            plate_id = str(row.get("plate_id") or "").strip()
            if not plate_id:
                continue
            upper_id = plate_id.upper()
            push(by_exact, upper_id, index)
            push(by_norm, _normalize_pid(plate_id), index)
            push(by_upper, upper_id, index)

        indexed_at = time.perf_counter()
        seq_map = _build_seq_map()
        sequenced_at = time.perf_counter()
        LOG.info(
            "PERF locate_index cache_build rows=%d sql=%.3fs index=%.3fs sequence=%.3fs total=%.3fs",
            len(rows), sql_finished - started,
            indexed_at - sql_finished, sequenced_at - indexed_at,
            sequenced_at - started,
        )
        return {
            "signature": signature,
            "rows": rows,
            "by_exact": by_exact,
            "by_norm": by_norm,
            "by_upper": by_upper,
            "seq_map": seq_map,
        }

    def _get_locate_index():
        signature = _locate_signature()
        with _locate_index_cache_lock:
            cached = _locate_index_cache["data"]
            if cached is not None and _locate_index_cache["signature"] == signature:
                return cached
        # A changed plate location must never return a stale bin, so this is
        # deliberately single-flight rather than stale-while-revalidate.
        with _locate_index_build_lock:
            with _locate_index_cache_lock:
                cached = _locate_index_cache["data"]
                if cached is not None and _locate_index_cache["signature"] == signature:
                    return cached
            built = _build_locate_index(signature)
            with _locate_index_cache_lock:
                _locate_index_cache["signature"] = signature
                _locate_index_cache["data"] = built
            return built

    @app.get("/api/locate")
    def api_locate():
        q = (request.args.get("q") or "").strip()
        if not q: return jsonify({"query": [], "found": [], "missing": []})
        tokens = [s for s in re.split(r"[,\s]+", q) if s.strip()]
        tokens_up = [t.upper() for t in tokens]
        tokens_norm = [_normalize_pid(t) for t in tokens]

        locate_index = _get_locate_index()
        rows = locate_index["rows"]
        by_exact = locate_index["by_exact"]
        by_norm = locate_index["by_norm"]
        by_upper = locate_index["by_upper"]
        seq_map = locate_index["seq_map"]

        def emit(idx):
            r = runtime_fix_type(dict(rows[idx]))
            up = str(r["plate_id"]).upper()
            b = canon_bin(str(r.get("bin") or ""))
            return {
                "item_id": up, "bin": b, "seq": seq_map.get((up, b), 0), "type": r.get("type"), "status": r.get("status"),
                "length": r.get("length"), "width": r.get("width"), "thickness": r.get("thickness"), "pieces": r.get("pieces"),
                "grade": r.get("grade"), "customer": r.get("customer"), "FI_Rel_text": r.get("FI_Rel_text"),
                "SBU_RelStatus": r.get("SBU_RelStatus"), "CustomerCity": r.get("CustomerCity"),
                "added_at": r.get("added_at"), "created_at": r.get("created_at"), "updated_at": r.get("updated_at"),
            }

        found, missing = [], []
        for raw, up_tok, norm_tok in zip(tokens, tokens_up, tokens_norm):
            emitted = False
            for idx in sorted(by_exact.get(up_tok, [])):
                found.append(emit(idx))
                emitted = True
            if not emitted:
                for idx in sorted(by_norm.get(norm_tok, [])):
                    found.append(emit(idx))
                    emitted = True
            if not emitted:
                for up_id, idxs in by_upper.items():
                    if up_tok in up_id:
                        for idx in sorted(idxs):
                            found.append(emit(idx))
                            emitted = True
            if not emitted:
                missing.append(raw)

        seen, unique = set(), []
        for f in found:
            key = (f["item_id"], f["bin"], f["seq"])
            if key in seen: continue
            seen.add(key)
            unique.append(f)
        unique.sort(key=lambda r: (r["item_id"], r["bin"], r["seq"]))
        return jsonify({"query": tokens, "found": unique, "missing": missing})

    @app.get("/api/bin")
    def api_bin_detail():
        bin_code = canon_bin((request.args.get("code") or "").strip().upper())
        if not bin_code: abort(400, "Missing ?code=EF42D")
        assigned = get_active_bin_entries()
        items = assigned.get(bin_code, [])
        out = []
        for it in items:
            it2 = dict(it)
            try: it2["raw_json_expanded"] = json.loads(it2.get("raw_json") or "{}")
            except Exception: it2["raw_json_expanded"] = {}
            out.append(it2)
        return jsonify({"bin": bin_code, "count": len(out), "items": out})

    @app.get("/api/bins")
    def api_bins():
        assigned = get_active_bin_entries()
        zones = _enrich_layout_bins_for_tools()
        anchors = _anchors_from_zones(zones)
        bin_counts = {b: len(items) for b, items in assigned.items()}
        return jsonify({"assigned_bins": assigned, "bin_counts": bin_counts, "zones": zones, "excluded_bins": [], "anchors": anchors})

    @app.get("/api/activity/today")
    def api_activity_today():
        try:
            with engine.begin() as con:
                rows = [dict(m) for m in _exec(con, """
                    SELECT id, item_type, item_id, action, method, source_bin, dest_bin, timestamp, edited, before_snapshot, after_snapshot, status, customer, urgency, event_time
                    FROM yard_transactions ORDER BY substr(COALESCE(event_time,timestamp),1,19) DESC
                """).mappings().all()]
                pmodes = _fetchall_dicts(con, "SELECT dispatch_mode, COUNT(*) AS count FROM plates WHERE COALESCE(status,'') != 'Dispatched' AND dispatch_mode IS NOT NULL GROUP BY dispatch_mode")
            
            buckets = {f"{h:02d}": {"added": 0, "removed": 0} for h in range(24)}
            dispatch_breakdown, details = {}, []
            for r in rows:
                before, after = _parse_blob(r.get("before_snapshot")), _parse_blob(r.get("after_snapshot"))
                blob = after or before or {}
                ts = (r.get("event_time") or r.get("timestamp") or "")
                hh = (ts[11:13] if len(ts) >= 13 else "00")
                hh = hh if hh in buckets else "00"
                act = (r.get("action") or "").lower()

                if act == "added": buckets[hh]["added"] += 1
                elif act == "removed": buckets[hh]["removed"] += 1
                elif act == "edited":
                    try:
                        if (r.get("status") or (after or {}).get("status") or "").strip().lower() == "dispatched":
                            buckets[hh]["removed"] += 1
                    except Exception: pass
                
                if _tx_is_dispatch(r):
                    mode = _extract_mode_from_snapshots(before, after)
                    dispatch_breakdown[mode] = dispatch_breakdown.get(mode, 0) + 1
                
                if len(details) < 150:
                    details.append({
                        "timestamp": ts, "action": r.get("action") or "", "item_type": r.get("item_type") or "", "item_id": r.get("item_id") or "",
                        "source_bin": r.get("source_bin") or "", "dest_bin": r.get("dest_bin") or "", "status": r.get("status") or "",
                        "customer": r.get("customer") or "", "urgency": r.get("urgency") or "", "dispatch_mode": _extract_mode_from_snapshots(before, after),
                        "weight": (blob or {}).get("weight") or "",
                    })
            
            labels = [f"{h:02d}" for h in range(24)]
            adds = [buckets[h]["added"] for h in labels]
            dispatch = [buckets[h]["removed"] for h in labels]
            modes = {"Rail": 0, "Truck": 0, "Unknown": 0}
            for row in pmodes: modes[_norm_mode(row["dispatch_mode"])] = modes.get(_norm_mode(row["dispatch_mode"]), 0) + int(row["count"])
            modes_lc = {"rail": modes.get("Rail", 0), "truck": modes.get("Truck", 0), "unknown": modes.get("Unknown", 0)}
            return jsonify({"details": details, "series": {"labels": labels, "adds": adds, "dispatch": dispatch}, "modes": modes_lc, "dispatch_breakdown": dispatch_breakdown})
        except Exception as e:
            labels = [f"{h:02d}" for h in range(24)]
            return jsonify({"details": [], "series": {"labels": labels, "adds": [0]*24, "dispatch": [0]*24}, "modes": {"rail": 0, "truck": 0, "unknown": 0}, "dispatch_breakdown": {}, "error": str(e)})

    @app.get("/api/inventory")
    def api_inventory():
        status = (request.args.get("status") or "").strip()
        item_type = (request.args.get("type") or "").strip()
        since = request.args.get("since")
        until = request.args.get("until")
        limit = int(request.args.get("limit") or 500)
        wh, pa = ["1=1"], {}
        if status: wh.append("status=:status"); pa["status"] = status
        if item_type: wh.append("type=:itype"); pa["itype"] = item_type
        if since: wh.append("(substr(COALESCE(added_at,created_at),1,10) >= :since)"); pa["since"] = since
        if until: wh.append("(substr(COALESCE(added_at,created_at),1,10) <= :until)"); pa["until"] = until
        sql = f"""SELECT plate_id,type,bin,status,customer,urgency,grade,weight,length,width,thickness,pieces,dispatch_mode, FI_Rel_text,SBU_RelStatus,CustomerCity, added_at,created_at,updated_at,raw_json FROM plates WHERE {' AND '.join(wh)} ORDER BY COALESCE(updated_at,added_at,created_at) DESC LIMIT :lim"""
        pa["lim"] = limit
        key = (_inventory_signature(), status, item_type, since or "", until or "", limit)
        with _inventory_cache_lock:
            cached = _inventory_cache.get(key)
            if cached is not None:
                _inventory_cache.move_to_end(key)
                return jsonify(cached)
        with engine.connect() as con:
            rows = [runtime_fix_type(dict(r)) for r in _fetchall_dicts(con, sql, pa)]
        with _inventory_cache_lock:
            _inventory_cache[key] = rows
            _inventory_cache.move_to_end(key)
            while len(_inventory_cache) > _inventory_cache_max:
                _inventory_cache.popitem(last=False)
        return jsonify(rows)

    @app.get("/api/planned_deliveries")
    def api_planned_deliveries():
        status = (request.args.get("status") or "").strip()
        item_type = (request.args.get("type") or "").strip()
        limit = int(request.args.get("limit") or 1000)
        wh, pa = ["COALESCE(status,'') != 'Dispatched'", "dispatch_mode IS NOT NULL"], {}
        if status and status.lower() != "all": wh.append("status=:status"); pa["status"] = status
        if item_type and item_type.lower() != "all": wh.append("type=:itype"); pa["itype"] = item_type
        sql = f"""SELECT plate_id, type, bin, status, customer, weight, dispatch_mode, COALESCE(updated_at, added_at, created_at) AS added_at FROM plates WHERE {' AND '.join(wh)} ORDER BY added_at DESC LIMIT :lim"""
        pa["lim"] = limit
        with engine.begin() as con: rows = [dict(r) for r in _fetchall_dicts(con, sql, pa)]
        summary_counts, summary_weights, out_rows = {"Rail": 0, "Truck": 0}, {"Rail": 0.0, "Truck": 0.0}, []
        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        for r in rows:
            mode = _norm_mode(r.get("dispatch_mode"))
            added = r.get("added_at") or ""
            hours = "—"
            try:
                base = added.replace("Z", "+00:00") if added and added.endswith("Z") else added
                base_dt = datetime.fromisoformat(base)
                if base_dt.tzinfo is None: base_dt = base_dt.replace(tzinfo=timezone.utc)
                diff = now_dt - base_dt.astimezone(timezone.utc)
                hours = max(int(diff.total_seconds() // 3600), 0)
            except Exception: pass
            out_rows.append({"plate_id": r["plate_id"], "status": r.get("status") or "", "bin": canon_bin(r.get("bin") or ""), "customer": r.get("customer") or "", "weight": r.get("weight"), "mode": mode, "added_at": added, "hours": hours})
            if mode in ("Rail", "Truck"):
                summary_counts[mode] += 1
                try: summary_weights[mode] += float(r.get("weight") or 0)
                except: pass
        return jsonify({"rows": out_rows, "summary": {"counts": summary_counts, "weights": summary_weights}})

    @app.get("/api/oracle/test")
    def api_oracle_test():
        cfg = config_provider().get("oracle") or {}
        if not cfg.get("enabled"): return jsonify({"ok": False, "enabled": False, "message": "Oracle disabled.", "at": utc_now_iso_z()}), 400
        try:
            from oracle_client import OracleMESClient
            mes = OracleMESClient(cfg)
            con = mes.connect()
            try:
                cur = con.cursor()
                try:
                    cur.execute("SELECT 1 FROM dual")
                    one = cur.fetchone()
                finally: cur.close()
            finally: con.close()
            return jsonify({"ok": True, "enabled": True, "message": "Oracle connection OK.", "result": (one[0] if one else None), "dsn": (cfg.get("dsn") or ""), "mode": (cfg.get("mode") or ""), "at": utc_now_iso_z()})
        except Exception as e:
            return jsonify({"ok": False, "enabled": True, "message": "Oracle connection FAILED.", "error": str(e), "at": utc_now_iso_z()}), 500

    @app.get("/api/oracle/cache/status")
    def api_oracle_cache_status():
        try:
            with engine.begin() as con:
                row = _exec(con, "SELECT (SELECT COUNT(*) FROM oracle_inventory_snapshot) AS rows, (SELECT MAX(snapshot_at) FROM oracle_inventory_snapshot) AS latest_snapshot, (SELECT ok FROM oracle_sync_log ORDER BY id DESC LIMIT 1) AS last_ok, (SELECT snapshot_at FROM oracle_sync_log ORDER BY id DESC LIMIT 1) AS last_log_time").mappings().first()
            return jsonify({"ok": True, "rows": int(row["rows"] or 0), "latest_snapshot": row["latest_snapshot"], "last_ok": (int(row["last_ok"] or 0) == 1) if row["last_ok"] is not None else None, "last_log_time": row["last_log_time"], "at": utc_now_iso_z()})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e), "at": utc_now_iso_z()}), 500
