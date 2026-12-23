# yard_transactions.py
import json
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from flask import jsonify, render_template, request

def register_transaction_routes(app, helpers):
    engine = helpers['engine']
    _exec = helpers['_exec']
    canon_bin = helpers['canon_bin']
    to_iso_utc_z = helpers['to_iso_utc_z']
    _ISO_FMT_Z = helpers['_ISO_FMT_Z']
    _tx_cache_lock = threading.Lock()
    _tx_cache = OrderedDict()
    _tx_cache_max = 32
    # Match the active history query's sort/filter expressions so SQLite does
    # not repeatedly sort the complete transaction table for LIMIT 500.
    with engine.begin() as con:
        _exec(con, "CREATE INDEX IF NOT EXISTS idx_tx_when_expr ON yard_transactions(substr(COALESCE(event_time,timestamp),1,19) DESC)")
        _exec(con, "CREATE INDEX IF NOT EXISTS idx_tx_action_status_item ON yard_transactions(action,status,item_id)")
        _exec(con, "CREATE INDEX IF NOT EXISTS idx_tx_v2_type_time ON yard_transactions(LOWER(item_type),timestamp DESC,id DESC)")
        _exec(con, "CREATE INDEX IF NOT EXISTS idx_tx_v2_item_history ON yard_transactions(item_id,LOWER(item_type),timestamp,id)")

    def _tx_signature():
        with engine.connect() as con:
            r = _exec(con, "SELECT COUNT(*) AS n, COALESCE(MAX(id),'') AS max_id, COALESCE(MAX(COALESCE(event_time,timestamp)),'') AS changed FROM yard_transactions").mappings().first()
        return (int(r['n'] or 0), str(r['max_id'] or ''), str(r['changed'] or ''))

    # Helpers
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

    def _first_nonempty(*vals):
        for v in vals:
            if v is None: continue
            s = str(v).strip()
            if s and s.lower() != "null": return v
        return None

    def _is_midnight(iso_s: str | None) -> bool:
        return bool(iso_s) and iso_s.endswith("T00:00:00Z")

    # Routes
    @app.get("/transactions")
    def transactions_page():
        return render_template("transactions.html")

    @app.get("/api/transactions")
    def api_transactions(_args=None):
        args = request.args if _args is None else _args
        action = args.get("action")
        method = args.get("method")
        item_type = args.get("item_type")
        edited_only = args.get("edited")
        start = args.get("start")
        end = args.get("end")
        status = args.get("status")
        customer = args.get("customer")
        urgency = args.get("urgency")

        wh, pa = ["1=1"], {}
        cache_key_base = (action or "", method or "", item_type or "", edited_only or "", start or "", end or "", status or "", customer or "", urgency or "")

        if action and action != "all":
            wh.append("LOWER(action)=LOWER(:action)")
            pa["action"] = action
        if method and method != "all":
            wh.append("LOWER(method)=:method")
            pa["method"] = method.replace("_", " ").strip().lower()
        if item_type and item_type != "all":
            wh.append("item_type=:itype")
            pa["itype"] = item_type
        if edited_only == "1":
            wh.append("edited=1")
        if start:
            wh.append("substr(COALESCE(event_time,timestamp),1,10) >= :start")
            pa["start"] = start
        if end:
            wh.append("substr(COALESCE(event_time,timestamp),1,10) <= :end")
            pa["end"] = end
        if status and status != "all":
            wh.append("status=:status")
            pa["status"] = status
        if urgency and urgency != "all":
            wh.append("urgency=:urgency")
            pa["urgency"] = urgency
        if customer:
            pa["cust"] = f"%{customer.lower()}%"
            wh.append("LOWER(customer) LIKE :cust")

        cache_key = (_tx_signature(), cache_key_base, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H"))
        with _tx_cache_lock:
            cached = _tx_cache.get(cache_key)
            if cached is not None:
                _tx_cache.move_to_end(cache_key)
                return jsonify(cached)

        sql = f"""
            SELECT id, item_type, item_id, action, method, source_bin, dest_bin,
                   timestamp, edited, status, customer, urgency,
                   before_snapshot, after_snapshot,
                   COALESCE(event_time, timestamp) AS when_ts,
                   event_time
            FROM yard_transactions
            WHERE {' AND '.join(wh)}
            ORDER BY substr(COALESCE(event_time, timestamp), 1, 19) DESC
            LIMIT 500
        """

        with engine.begin() as con:
            rows = _exec(con, sql, pa).mappings().all()

            ids = list({str(r["item_id"]) for r in rows})
            plate_map = {}
            if ids:
                q = ",".join(f":p{i}" for i in range(len(ids)))
                params = {f"p{i}": v for i, v in enumerate(ids)}
                for pr in _exec(con, f"SELECT plate_id, weight, customer FROM plates WHERE plate_id IN ({q})", params).mappings().all():
                    plate_map[str(pr["plate_id"])] = {"weight": pr["weight"], "customer": pr["customer"]}

        now_dt = datetime.now(timezone.utc)
        out = []

        for r in rows:
            before = _parse_blob(r.get("before_snapshot"))
            after = _parse_blob(r.get("after_snapshot"))
            blob = after or before or {}

            weight = _get_ci(blob, "weight")
            cust_b = _get_ci(blob, "customer")
            po = _get_ci(blob, "po", "po_no", "po_number", "bill", "bill_no")
            transport = _get_ci(blob, "transport", "dispatch_mode", "mode")

            pid = str(r["item_id"])
            if (not weight) and pid in plate_map and plate_map[pid].get("weight"):
                weight = plate_map[pid]["weight"]
            if (not cust_b) and pid in plate_map and plate_map[pid].get("customer"):
                cust_b = plate_map[pid]["customer"]

            raw_start = _first_nonempty(
                _get_ci(after, "added_at", "created_at", "Created On", "createdOn"),
                _get_ci(before, "added_at", "created_at", "Created On", "createdOn"),
                r.get("event_time"),
                r.get("when_ts"),
            )
            age_start_iso = to_iso_utc_z(raw_start)

            if _is_midnight(age_start_iso) and r.get("when_ts"):
                age_start_iso = to_iso_utc_z(r["when_ts"])

            age_hours = None
            if age_start_iso:
                try:
                    start_dt = datetime.strptime(age_start_iso, _ISO_FMT_Z).replace(tzinfo=timezone.utc)
                    diff = now_dt - start_dt
                    age_hours = 0 if diff.total_seconds() < 0 else int(diff.total_seconds() // 3600)
                except Exception:
                    age_hours = None

            out.append({
                "id": r["id"], "item_type": r["item_type"], "item_id": r["item_id"],
                "action": r["action"], "method": r["method"],
                "source_bin": canon_bin(r["source_bin"] or "") if r["source_bin"] else None,
                "dest_bin": canon_bin(r["dest_bin"] or "") if r["dest_bin"] else None,
                "timestamp": age_start_iso or r["when_ts"], "age_start": age_start_iso, "age_hours": age_hours,
                "edited": bool(r["edited"]), "status": r["status"], "customer": cust_b or (r.get("customer") or ""),
                "urgency": r["urgency"], "weight": weight or "", "po": po or "", "transport": transport or "",
                "before_snapshot": before, "after_snapshot": after,
            })

        with _tx_cache_lock:
            _tx_cache[cache_key] = out
            _tx_cache.move_to_end(cache_key)
            while len(_tx_cache) > _tx_cache_max:
                _tx_cache.popitem(last=False)
        return jsonify(out)

    def prewarm_transactions():
        # Populate the exact default UI cache without constructing a fake request.
        return api_transactions(_args={})

    # -------------------------------------------------------------------------
    # Transaction Register V2: read-only, isolated endpoints for the new UI.
    # Existing /api/transactions and its consumers are intentionally unchanged.
    # Every date/filter here uses the *recorded transaction timestamp*, never
    # event_time (historically populated from the material creation timestamp).
    # -------------------------------------------------------------------------
    from datetime import date as _date, timedelta as _timedelta
    from datetime import time as _dtime
    from datetime import timezone as _tz
    from datetime import datetime as _datetime
    from flask import Response, abort, send_file, stream_with_context
    import csv as _csv
    import io as _io
    import re as _re
    import tempfile as _tempfile
    from zoneinfo import ZoneInfo as _ZoneInfo

    _IST = _ZoneInfo('Asia/Kolkata')
    # Transaction Register V2 is intentionally read-only. Google sync can write
    # repeated action="added" observations of the same material. Compare each
    # recorded observation with the preceding recorded state, rather than treating
    # every repeated import as a new physical arrival. Original ledger rows and
    # original actions are NEVER changed.
    _V2_RAW_COLS = """t.id,t.item_type,t.item_id,t.action,t.method,t.source_bin,t.dest_bin,
                      t.timestamp,t.event_time,t.edited,t.status,t.customer,t.urgency,t."user",
                      t.before_snapshot,t.after_snapshot"""
    _V2_JSON_BEFORE = "CASE WHEN BTRIM(COALESCE(t.before_snapshot, '')) IS JSON OBJECT THEN t.before_snapshot::jsonb ELSE '{}'::jsonb END"
    _V2_JSON_AFTER = "CASE WHEN BTRIM(COALESCE(t.after_snapshot, '')) IS JSON OBJECT THEN t.after_snapshot::jsonb ELSE '{}'::jsonb END"

    # The time-window predecessor is read with the EXISTING
    # idx_tx_v2_item_history index (item_id, lower(item_type), timestamp, id).
    # Thus a 1-day/7-day view does NOT have to window-sort the entire ledger.
    # The all-history option is inherently more expensive and should be used
    # deliberately against the large production ledger.
    _V2_CTE = """
        WITH base AS (
            SELECT {raw_cols}, FALSE AS is_prior
            FROM yard_transactions t WHERE {{base_where}}
        ), prior AS MATERIALIZED (
            {{prior_sql}}
        ), parsed AS (
            SELECT t.*,
                   {json_before} AS before_obj,
                   {json_after} AS after_obj
            FROM (SELECT * FROM base UNION ALL SELECT * FROM prior) t
        ), normalized AS (
            SELECT p.*,
                LOWER(BTRIM(COALESCE(p.action,''))) AS act,
                NULLIF(UPPER(REPLACE(REPLACE(BTRIM(COALESCE(p.source_bin,'')),' ',''),'-','')),'') AS from_recorded,
                COALESCE(NULLIF(UPPER(REPLACE(REPLACE(BTRIM(COALESCE(p.dest_bin,'')),' ',''),'-','')),''),
                         NULLIF(UPPER(REPLACE(BTRIM(p.after_obj->>'bin'),' ','')),''),
                         NULLIF(UPPER(REPLACE(BTRIM(p.after_obj->>'bin_code'),' ','')),'')) AS to_recorded,
                COALESCE(NULLIF(UPPER(REPLACE(BTRIM(p.before_obj->>'bin'),' ','')),''),
                         NULLIF(UPPER(REPLACE(BTRIM(p.before_obj->>'bin_code'),' ','')),'')) AS before_bin,
                COALESCE(NULLIF(UPPER(REPLACE(BTRIM(p.after_obj->>'bin'),' ','')),''),
                         NULLIF(UPPER(REPLACE(BTRIM(p.after_obj->>'bin_code'),' ','')),'')) AS after_bin,
                COALESCE(NULLIF(UPPER(BTRIM(p.after_obj->>'status')),''),
                         NULLIF(UPPER(BTRIM(p.after_obj->>'Status')),''),
                         NULLIF(UPPER(BTRIM(p.status)),'')) AS observed_status,
                COALESCE(NULLIF(UPPER(BTRIM(p.before_obj->>'status')),''),
                         NULLIF(UPPER(BTRIM(p.before_obj->>'Status')),'')) AS before_status,
                COALESCE(NULLIF(BTRIM(p.customer),''),
                         NULLIF(BTRIM(p.after_obj->>'customer'),''),
                         NULLIF(BTRIM(p.before_obj->>'customer'),'')) AS customer_at_event,
                COALESCE(NULLIF(BTRIM(p.after_obj->>'weight'),''),
                         NULLIF(BTRIM(p.before_obj->>'weight'),'')) AS raw_weight,
                COALESCE(NULLIF(p.after_obj->>'so_no',''),NULLIF(p.before_obj->>'so_no',''),
                         NULLIF(p.after_obj->>'so',''),NULLIF(p.before_obj->>'so',''),
                         NULLIF(p.after_obj->>'SO No','')) AS so_no,
                COALESCE(NULLIF(p.after_obj->>'so_item',''),NULLIF(p.before_obj->>'so_item',''),
                         NULLIF(p.after_obj->>'SO Item','')) AS so_item,
                COALESCE(NULLIF(p.after_obj->>'Material_Status',''),
                         NULLIF(p.after_obj->>'material_status',''),
                         NULLIF(p.before_obj->>'Material_Status',''),
                         NULLIF(p.before_obj->>'material_status',''),
                         NULLIF(p.status,'')) AS material_status_at_event,
                COALESCE(NULLIF(p.after_obj->>'dispatch_mode',''),
                         NULLIF(p.before_obj->>'dispatch_mode','')) AS dispatch_mode_at_event,
                jsonb_strip_nulls(jsonb_build_object(
                  'customer', NULLIF(BTRIM(p.after_obj->>'customer'),''),
                  'grade', NULLIF(BTRIM(p.after_obj->>'grade'),''),
                  'weight', NULLIF(BTRIM(p.after_obj->>'weight'),''),
                  'pieces', NULLIF(BTRIM(p.after_obj->>'pieces'),''),
                  'length', NULLIF(BTRIM(p.after_obj->>'length'),''),
                  'width', NULLIF(BTRIM(p.after_obj->>'width'),''),
                  'thickness', NULLIF(BTRIM(p.after_obj->>'thickness'),''),
                  'material_status', COALESCE(NULLIF(BTRIM(p.after_obj->>'Material_Status'),''),NULLIF(BTRIM(p.after_obj->>'material_status'),'')),
                  'dispatch_mode', NULLIF(BTRIM(p.after_obj->>'dispatch_mode'),''),
                  'customer_city', NULLIF(BTRIM(p.after_obj->>'CustomerCity'),''),
                  'fi_release', NULLIF(BTRIM(p.after_obj->>'FI_Rel_text'),''),
                  'sbu_release', NULLIF(BTRIM(p.after_obj->>'SBU_RelStatus'),'')
                )) AS detail_state,
                jsonb_strip_nulls(jsonb_build_object(
                  'customer', NULLIF(BTRIM(p.before_obj->>'customer'),''),
                  'grade', NULLIF(BTRIM(p.before_obj->>'grade'),''),
                  'weight', NULLIF(BTRIM(p.before_obj->>'weight'),''),
                  'pieces', NULLIF(BTRIM(p.before_obj->>'pieces'),''),
                  'length', NULLIF(BTRIM(p.before_obj->>'length'),''),
                  'width', NULLIF(BTRIM(p.before_obj->>'width'),''),
                  'thickness', NULLIF(BTRIM(p.before_obj->>'thickness'),''),
                  'material_status', COALESCE(NULLIF(BTRIM(p.before_obj->>'Material_Status'),''),NULLIF(BTRIM(p.before_obj->>'material_status'),'')),
                  'dispatch_mode', NULLIF(BTRIM(p.before_obj->>'dispatch_mode'),''),
                  'customer_city', NULLIF(BTRIM(p.before_obj->>'CustomerCity'),''),
                  'fi_release', NULLIF(BTRIM(p.before_obj->>'FI_Rel_text'),''),
                  'sbu_release', NULLIF(BTRIM(p.before_obj->>'SBU_RelStatus'),'')
                )) AS before_detail_state
            FROM parsed p
        ), ordered AS (
            SELECT n.*,
                   LAG(n.act) OVER w AS prev_act,
                   LAG(n.to_recorded) OVER w AS prev_bin,
                   LAG(n.observed_status) OVER w AS prev_status,
                   LAG(n.detail_state) OVER w AS prev_details,
                   LAG(n.timestamp) OVER w AS prev_timestamp
            FROM normalized n
            WINDOW w AS (PARTITION BY n.item_id,LOWER(n.item_type) ORDER BY n.timestamp,n.id)
        ), evidence AS (
            SELECT o.*,
                   COALESCE(o.from_recorded,o.before_bin) AS explicit_from,
                   CASE WHEN o.act IN ('removed','remove','deleted','delete') THEN NULL ELSE o.to_recorded END AS current_bin,
                   (o.prev_act IS NOT NULL AND o.prev_act NOT IN ('removed','remove','deleted','delete')) AS has_prior_active,
                   (o.to_recorded IS NOT NULL AND o.prev_bin IS NOT NULL AND o.to_recorded <> o.prev_bin
                    AND o.prev_act IS NOT NULL AND o.prev_act NOT IN ('removed','remove','deleted','delete')) AS changed_bin,
                   (COALESCE(o.before_status,o.prev_status) IS NOT NULL AND o.observed_status IS NOT NULL
                    AND COALESCE(o.before_status,o.prev_status) <> o.observed_status
                    AND (o.prev_act IS NULL OR o.prev_act NOT IN ('removed','remove','deleted','delete'))) AS status_changed,
                   ((o.prev_details IS NOT NULL AND o.prev_details <> '{}'::jsonb AND o.detail_state <> '{}'::jsonb
                       AND o.prev_details <> o.detail_state
                       AND o.prev_act NOT IN ('removed','remove','deleted','delete'))
                    OR (o.act IN ('edited','edit') AND o.before_detail_state <> '{}'::jsonb
                        AND o.detail_state <> '{}'::jsonb AND o.before_detail_state <> o.detail_state)) AS details_changed,
                   (o.from_recorded IS NOT NULL AND o.before_bin IS NOT NULL AND o.from_recorded <> o.before_bin
                    OR o.to_recorded IS NOT NULL AND o.after_bin IS NOT NULL AND o.to_recorded <> o.after_bin) AS conflicting_bins
            FROM ordered o WHERE NOT o.is_prior
        ), flags AS (
            SELECT e.*,
                   CASE WHEN e.changed_bin AND e.act IN ('added','add','edited','edit') AND e.prev_timestamp <> e.timestamp
                             AND NOT e.conflicting_bins THEN TRUE ELSE FALSE END AS inferred_move,
                   CASE WHEN e.act IN ('moved','move','edited','edit')
                             AND e.explicit_from IS NOT NULL AND e.to_recorded IS NOT NULL
                             AND e.explicit_from <> e.to_recorded AND NOT e.conflicting_bins
                        THEN TRUE ELSE FALSE END AS explicit_move,
                   CASE
                     WHEN e.conflicting_bins THEN 'Recorded bin columns contradict before/after snapshot'
                     WHEN e.act IN ('moved','move') AND (e.explicit_from IS NULL OR e.to_recorded IS NULL OR e.explicit_from=e.to_recorded)
                         THEN 'Recorded move has missing or unchanged source/destination'
                     WHEN e.changed_bin AND e.prev_timestamp=e.timestamp AND e.act IN ('added','add','edited','edit')
                         THEN 'Conflicting bins recorded in the same second; order unverified'
                     WHEN e.act IN ('added','add') AND e.to_recorded IS NULL THEN 'Addition has no recorded destination bin'
                     WHEN e.prev_timestamp=e.timestamp AND (e.status_changed OR e.details_changed)
                          AND e.act IN ('added','add') THEN 'Different material states recorded in the same second; order unverified'
                     ELSE NULL
                   END AS review_reason
            FROM evidence e
        ), annotated AS (
            SELECT f.id,f.item_type,f.item_id,f.action,f.method,f.timestamp,f.event_time,
                   f.edited,f.status,f.urgency,f."user",
                   CASE WHEN f.inferred_move OR (f.review_reason LIKE 'Conflicting bins recorded%' AND f.prev_bin IS NOT NULL)
                        THEN f.prev_bin ELSE f.explicit_from END AS from_bin,
                   f.to_recorded AS to_bin,
                   f.customer_at_event,f.so_no,f.so_item,f.material_status_at_event,
                   f.dispatch_mode_at_event,f.status_changed,f.details_changed,f.review_reason,
                   CASE
                     WHEN f.review_reason IS NOT NULL THEN 'review'
                     WHEN f.act IN ('removed','remove','deleted','delete') THEN 'removed'
                     WHEN f.explicit_move OR f.inferred_move THEN 'moved'
                     WHEN f.status_changed THEN 'status_change'
                     WHEN f.details_changed THEN 'edited'
                     WHEN f.act IN ('added','add') AND NOT f.has_prior_active THEN 'added'
                     WHEN f.act IN ('added','add') THEN 'repeat'
                     WHEN f.act IN ('edited','edit') THEN 'repeat'
                     ELSE 'other'
                   END AS category,
                   CASE
                     WHEN f.review_reason IS NOT NULL THEN 'review'
                     WHEN f.inferred_move THEN 'observed_bin_change'
                     WHEN f.explicit_move THEN 'recorded_move'
                     WHEN f.status_changed AND f.act IN ('added','add') THEN 'observed_status_change'
                     WHEN f.details_changed AND f.act IN ('added','add') THEN 'observed_detail_change'
                     WHEN f.act IN ('added','add') AND NOT f.has_prior_active THEN 'first_recorded_observation'
                     WHEN f.act IN ('added','add') THEN 'repeat_sync_observation'
                     ELSE 'recorded_action'
                   END AS evidence_basis,
                   CASE WHEN REPLACE(COALESCE(f.raw_weight,''),',','') ~ '^[0-9]+([.][0-9]+)?$'
                        THEN REPLACE(f.raw_weight,',','')::numeric ELSE NULL END AS weight_t
            FROM flags f
        )
    """.replace('{raw_cols}', _V2_RAW_COLS).replace('{json_before}', _V2_JSON_BEFORE).replace('{json_after}', _V2_JSON_AFTER)

    def _v2_dates(args, con):
        """Use PostgreSQL's date, interpreted in IST, as the reporting date."""
        today = _exec(con, "SELECT (NOW() AT TIME ZONE 'Asia/Kolkata')::date").scalar()
        period = (args.get('period') or 'today').strip().lower()
        if period not in ('today','yesterday','7d','mtd','custom','all'):
            raise ValueError('Invalid date period')
        start, end = None, None
        if period == 'today':
            start = end = today
        elif period == 'yesterday':
            start = end = today - _timedelta(days=1)
        elif period == '7d':
            start, end = today - _timedelta(days=6), today
        elif period == 'mtd':
            start, end = today.replace(day=1), today
        elif period == 'custom':
            if not args.get('start') or not args.get('end'):
                raise ValueError('Custom period requires both From and To dates')
            start, end = _date.fromisoformat(args['start']), _date.fromisoformat(args['end'])
            if end < start:
                raise ValueError('To date cannot be earlier than From date')
            if (end - start).days > 3660:
                raise ValueError('Select a period of ten years or less')
        return period, start, end, today

    def _v2_filters(args, con):
        period, start, end, today = _v2_dates(args, con)
        wh = ['1=1']
        pa = {}
        if start is not None:
            start_utc = _datetime.combine(start, _dtime.min, _IST).astimezone(_tz.utc)
            next_utc = _datetime.combine(end + _timedelta(days=1), _dtime.min, _IST).astimezone(_tz.utc)
            # timestamp is stored in the original ISO-Z TEXT format by log_tx.
            fmt = '%Y-%m-%dT%H:%M:%SZ'
            wh.extend(['t.timestamp >= :start_utc', 't.timestamp < :end_utc'])
            pa.update(start_utc=start_utc.strftime(fmt), end_utc=next_utc.strftime(fmt))
        typ = (args.get('item_type') or 'plate').strip().lower()
        if typ not in ('all','plate','coil'):
            raise ValueError('Invalid material type')
        if typ != 'all':
            wh.append('LOWER(t.item_type) = :item_type')
            pa['item_type'] = typ
        return ' AND '.join(wh), pa, {'period':period, 'start':start.isoformat() if start else None, 'end':end.isoformat() if end else None, 'today':today.isoformat(), 'item_type':typ}

    def _v2_where(args, con, *, reporting=False):
        base_where, pa, meta = _v2_filters(args, con)
        outer = ['1=1']
        category = (args.get('category') or 'all').strip().lower()
        if category not in ('all','added','moved','edited','removed','review','status_change','other','repeat'):
            raise ValueError('Invalid action category')
        if category != 'all':
            # A single source observation can contain both a bin movement and
            # a status/detail change. Preserve its primary category while
            # allowing either evidence filter to find it.
            if category == 'status_change':
                outer.append('(category = :category OR (status_changed AND review_reason IS NULL))')
            elif category == 'edited':
                outer.append('(category = :category OR (details_changed AND review_reason IS NULL))')
            else:
                outer.append('category = :category')
            pa['category'] = category
        query = (args.get('q') or '').strip()
        if len(query) > 120:
            raise ValueError('Search is limited to 120 characters')
        if query:
            pa['search'] = '%' + query.replace('\\','\\\\').replace('%','\\%').replace('_','\\_') + '%'
            outer.append("(item_id ILIKE :search ESCAPE '\\' OR COALESCE(customer_at_event,'') ILIKE :search ESCAPE '\\' OR COALESCE(from_bin,'') ILIKE :search ESCAPE '\\' OR COALESCE(to_bin,'') ILIKE :search ESCAPE '\\' OR COALESCE(so_no,'') ILIKE :search ESCAPE '\\' OR COALESCE(so_item,'') ILIKE :search ESCAPE '\\' OR COALESCE(\"user\",'') ILIKE :search ESCAPE '\\')")
        for field, sql_expr in [('from_bin','from_bin'),('to_bin','to_bin')]:
            val = (args.get(field) or '').strip().upper()
            if val:
                if len(val) > 30:
                    raise ValueError('Invalid bin filter')
                pa[field] = '%' + val.replace('%','\\%').replace('_','\\_') + '%'
                outer.append(f"COALESCE({sql_expr},'') ILIKE :{field} ESCAPE '\\'")

        # For a bounded date range, fetch one preceding observation per material
        # with the existing material/time index. This preserves movements that
        # crossed midnight or the requested period boundary.
        if 'start_utc' in pa:
            prior_sql = f"""
                SELECT {_V2_RAW_COLS}, TRUE AS is_prior
                FROM (SELECT DISTINCT LOWER(item_type) AS typ, item_id FROM base) k
                JOIN LATERAL (
                    SELECT * FROM yard_transactions t
                    WHERE t.item_id=k.item_id AND LOWER(t.item_type)=k.typ
                      AND t.timestamp < :start_utc
                    ORDER BY t.timestamp DESC,t.id DESC LIMIT 1
                ) t ON TRUE
            """
        else:
            prior_sql = f'SELECT {_V2_RAW_COLS}, TRUE AS is_prior FROM yard_transactions t WHERE FALSE'
        cte = _V2_CTE.replace('{{base_where}}', base_where).replace('{{prior_sql}}', prior_sql)
        return cte, ' AND '.join(outer), pa, meta

    _V2_FIELDS = """id, item_type, item_id, action, method, from_bin, to_bin, timestamp,
                     event_time, edited, status, customer_at_event, urgency, category,
                     weight_t, so_no, so_item, material_status_at_event,
                     dispatch_mode_at_event, "user" AS operator,
                     evidence_basis, review_reason, status_changed, details_changed"""

    def _v2_result_row(row):
        d = dict(row)
        d['source_bin'] = canon_bin(d['from_bin']) if d.get('from_bin') else None
        d['dest_bin'] = canon_bin(d['to_bin']) if d.get('to_bin') else None
        d['customer'] = d.pop('customer_at_event', None)
        d['weight'] = float(d.pop('weight_t')) if d.get('weight_t') is not None else None
        d['timestamp'] = str(d['timestamp'] or '')
        d['item_type'] = str(d['item_type'] or '')
        # Historic event_time may be a material creation date; disclose, don't
        # substitute it for the actual recorded software transaction timestamp.
        d['legacy_event_time'] = d.pop('event_time', None)
        d.pop('from_bin', None)
        d.pop('to_bin', None)
        return d

    @app.get('/api/transactions/v2')
    def transactions_v2():
        try:
            page = int(request.args.get('page') or 1)
            size = int(request.args.get('page_size') or 50)
            if page < 1 or page > 1000000 or size < 1 or size > 100:
                raise ValueError('Page must be positive and size must be 1–100')
            with engine.connect() as con:
                cte, wh, pa, meta = _v2_where(request.args, con)
                # Count and page in one classification pass; this avoids the
                # previous double scan on every automatic 30-second refresh.
                qpa = dict(pa, limit=size, offset=(page-1)*size)
                sql = cte + f'''SELECT {_V2_FIELDS}, COUNT(*) OVER() AS _full_count
                                 FROM annotated WHERE {wh}
                                 ORDER BY timestamp DESC, id DESC
                                 LIMIT :limit OFFSET :offset'''
                fetched = _exec(con, sql, qpa).mappings().all()
                if fetched:
                    total = int(fetched[0]['_full_count'])
                elif page > 1:
                    # Handle a stale page number after filter/date changes.
                    total = int(_exec(con, cte + f'SELECT COUNT(*) FROM annotated WHERE {wh}', pa).scalar_one())
                else:
                    total = 0
                rows = []
                for raw in fetched:
                    d = dict(raw)
                    d.pop('_full_count', None)
                    rows.append(_v2_result_row(d))
            return jsonify({'rows':rows, 'total':int(total), 'page':page,
                            'page_size':size, 'pages':max(1, (int(total)+size-1)//size),
                            'filters':meta, 'time_basis':'recorded_transaction_timestamp',
                            'source':'recorded_yard_transactions'})
        except (ValueError, TypeError) as exc:
            return jsonify({'error':str(exc)}), 400

    @app.get('/api/transactions/v2/summary')
    def transactions_v2_summary():
        try:
            with engine.connect() as con:
                cte, wh, pa, meta = _v2_where(request.args, con, reporting=True)
                # Materialize only this statement's matching rows. No reporting
                # cache is introduced: committed ledger changes are read each time.
                data = dict(_exec(con, cte + f'''
                    , filtered AS MATERIALIZED (
                        SELECT * FROM annotated WHERE {wh}
                    ), summary_stats AS (
                    SELECT COUNT(*) AS event_count,
                      COUNT(DISTINCT LOWER(item_type) || ':' || item_id) AS distinct_materials,
                      COUNT(*) FILTER (WHERE category='repeat') AS repeat_observations,
                      COUNT(*) FILTER (WHERE category='moved' AND evidence_basis='observed_bin_change') AS observed_bin_changes,
                      COUNT(*) FILTER (WHERE category='added') AS added_events,
                      COUNT(DISTINCT LOWER(item_type) || ':' || item_id) FILTER (WHERE category='added') AS added_materials,
                      SUM(weight_t) FILTER (WHERE category='added') AS added_weight,
                      COUNT(*) FILTER (WHERE category='moved') AS moved_events,
                      COUNT(DISTINCT LOWER(item_type) || ':' || item_id) FILTER (WHERE category='moved') AS moved_materials,
                      SUM(weight_t) FILTER (WHERE category='moved') AS moved_handling_weight,
                      COUNT(DISTINCT UPPER(from_bin)) FILTER (WHERE category='moved') AS source_bins,
                      COUNT(DISTINCT UPPER(to_bin)) FILTER (WHERE category='moved') AS destination_bins,
                      COUNT(*) FILTER (WHERE weight_t IS NULL) AS missing_weights,
                      COUNT(*) FILTER (WHERE category='review') AS movements_needing_review
                    FROM filtered

                    ), unique_moved AS (
                        SELECT SUM(max_weight) AS unique_material_weight FROM (
                            SELECT LOWER(item_type) || ':' || item_id AS material_key,
                                   MAX(weight_t) AS max_weight
                            FROM filtered WHERE category='moved'
                            GROUP BY LOWER(item_type) || ':' || item_id
                        ) x
                    ), last_move AS (
                        SELECT {_V2_FIELDS} FROM filtered WHERE category='moved'
                        ORDER BY timestamp DESC, id DESC LIMIT 1
                    )
                    SELECT s.*, u.unique_material_weight,
                           (SELECT row_to_json(l) FROM last_move l) AS last_movement
                    FROM summary_stats s CROSS JOIN unique_moved u
                ''', pa).mappings().first())
                unique_moved = data.pop('unique_material_weight')
                last_move = data.pop('last_movement')
            out = {k:(float(v) if k.endswith('weight') and v is not None else v) for k,v in dict(data).items()}
            out['unique_moved_weight'] = float(unique_moved) if unique_moved is not None else None
            out['last_movement'] = _v2_result_row(last_move) if last_move else None
            out['filters'] = meta
            return jsonify(out)
        except (ValueError, TypeError) as exc:
            return jsonify({'error':str(exc)}), 400

    @app.get('/api/transactions/v2/detail/<tx_id>')
    def transactions_v2_detail(tx_id):
        with engine.connect() as con:
            row = _exec(con, '''SELECT id, item_id, item_type, action, method,
                                      source_bin, dest_bin, timestamp, event_time,
                                      before_snapshot, after_snapshot, "user", status,
                                      customer, urgency FROM yard_transactions WHERE id=:id''', {'id':tx_id}).mappings().first()
            if row is None:
                return jsonify({'error':'Transaction not found'}), 404
            previous = _exec(con, '''SELECT id,timestamp,action,source_bin,dest_bin,
                                          before_snapshot,after_snapshot,status
                                   FROM yard_transactions
                                   WHERE item_id=:item_id AND LOWER(item_type)=:item_type
                                     AND (timestamp < :time OR (timestamp = :time AND id < :id))
                                   ORDER BY timestamp DESC,id DESC LIMIT 1''',
                             {'item_id':row['item_id'],'item_type':str(row['item_type']).lower(),
                              'time':row['timestamp'],'id':tx_id}).mappings().first()
        d = dict(row)
        d['before_snapshot'] = _parse_blob(d['before_snapshot'])
        d['after_snapshot'] = _parse_blob(d['after_snapshot'])
        if previous:
            prior = dict(previous)
            prior['before_snapshot'] = _parse_blob(prior['before_snapshot'])
            prior['after_snapshot'] = _parse_blob(prior['after_snapshot'])
            d['previous_recorded_observation'] = prior
        else:
            d['previous_recorded_observation'] = None
        return jsonify(d)

    @app.get('/api/transactions/v2/history')
    def transactions_v2_history():
        item_id = (request.args.get('item_id') or '').strip()
        item_type = (request.args.get('item_type') or '').strip().lower()
        if not item_id or len(item_id)>160 or item_type not in ('plate','coil'):
            return jsonify({'error':'An exact Batch ID and item type are required'}), 400
        with engine.connect() as con:
            # Reconstruct the exact material's recorded observations, then show
            # the most recent 1,000 meaningful changes rather than the oldest
            # 1,000 repeated sync rows (some plates have 9,000+ repeats).
            cte = (_V2_CTE.replace('{{base_where}}', 't.item_id=:item_id AND LOWER(t.item_type)=:item_type')
                   .replace('{{prior_sql}}', f'SELECT {_V2_RAW_COLS}, TRUE AS is_prior FROM yard_transactions t WHERE FALSE'))
            sql = cte + f'''SELECT {_V2_FIELDS} FROM annotated
                            WHERE category NOT IN ('repeat','other')
                            ORDER BY timestamp DESC, id DESC LIMIT 1001'''
            rows = [_v2_result_row(r) for r in _exec(con, sql, {'item_id':item_id, 'item_type':item_type}).mappings()]
        recent = list(reversed(rows[:1000]))
        return jsonify({'item_id':item_id,'item_type':item_type,'rows':recent,
                        'truncated':len(rows)>1000, 'source':'recorded_yard_transactions',
                        'history_basis':'evidence_based_changes_excluding_repeat_sync'})

    @app.get('/api/transactions/v2/insights')
    def transactions_v2_insights():
        try:
            with engine.connect() as con:
                cte, wh, pa, _ = _v2_where(request.args, con, reporting=True)
                # All five rankings share one classification/filter pass.
                rankings = _exec(con, cte + f'''
                    , filtered AS MATERIALIZED (
                        SELECT item_id,item_type,from_bin,to_bin,weight_t,"user"
                        FROM annotated WHERE {wh} AND category='moved'
                    )
                    SELECT
                    (SELECT COALESCE(json_agg(r ORDER BY r.events DESC,r.from_bin,r.to_bin),'[]'::json) FROM (

                    SELECT UPPER(from_bin) AS from_bin, UPPER(to_bin) AS to_bin,
                           COUNT(*) AS events, COUNT(DISTINCT item_id) AS materials,
                           SUM(weight_t) AS handling_weight
                    FROM filtered
                    GROUP BY UPPER(from_bin), UPPER(to_bin)
                    ORDER BY events DESC, from_bin, to_bin LIMIT 15
                    ) r) AS routes,
                    (SELECT COALESCE(json_agg(r ORDER BY r.movements DESC,r.item_id),'[]'::json) FROM (

                    SELECT item_id, item_type, COUNT(*) AS movements,
                           SUM(weight_t) AS handling_weight
                    FROM filtered
                    GROUP BY item_id, item_type HAVING COUNT(*) > 1
                    ORDER BY movements DESC, item_id LIMIT 15
                    ) r) AS repeated,
                    (SELECT COALESCE(json_agg(r ORDER BY r.movements DESC,r.operator),'[]'::json) FROM (

                    SELECT COALESCE(NULLIF(BTRIM("user"),''),'Unrecorded') AS operator,
                           COUNT(*) AS movements, SUM(weight_t) AS handling_weight
                    FROM filtered
                    GROUP BY 1 ORDER BY movements DESC, operator LIMIT 15
                    ) r) AS operators,
                    (SELECT COALESCE(json_agg(r ORDER BY r.movements DESC,r.bin),'[]'::json) FROM (

                    SELECT UPPER(to_bin) AS bin, COUNT(*) AS movements,
                           SUM(weight_t) AS handling_weight
                    FROM filtered
                    GROUP BY UPPER(to_bin) ORDER BY movements DESC, bin LIMIT 15
                    ) r) AS inbound,
                    (SELECT COALESCE(json_agg(r ORDER BY r.movements DESC,r.bin),'[]'::json) FROM (

                    SELECT UPPER(from_bin) AS bin, COUNT(*) AS movements,
                           SUM(weight_t) AS handling_weight
                    FROM filtered
                    GROUP BY UPPER(from_bin) ORDER BY movements DESC, bin LIMIT 15
                    ) r) AS outbound
                ''', pa).mappings().first()
                routes = rankings['routes']
                repeated = rankings['repeated']
                operators = rankings['operators']
                inbound = rankings['inbound']
                outbound = rankings['outbound']
            def norm(rows):
                return [{k:(float(v) if k=='handling_weight' and v is not None else v)
                         for k,v in dict(r).items()} for r in rows]
            return jsonify({'routes':norm(routes),'rehandled':norm(repeated), 'operators':norm(operators), 'inbound':norm(inbound), 'outbound':norm(outbound)})
        except (ValueError, TypeError) as exc:
            return jsonify({'error':str(exc)}), 400

    @app.get('/api/transactions/v2/export')
    def transactions_v2_export():
        try:
            with engine.connect() as con:
                cte, wh, pa, _ = _v2_where(request.args, con)
                from openpyxl import Workbook
                wb = Workbook(write_only=True)
                sh = wb.create_sheet('Transactions 1')
                columns = ['When (UTC)','Material Type','Batch / Plate','Event Category',
                           'Original Action','From Bin','To Bin','Weight (T)',
                           'Customer','SO Number','SO Item','Status','Operator',
                           'Method','Recorded ID']
                sh.append(columns)
                idx, sheet_num = 0, 1
                sql = cte + f'''SELECT {_V2_FIELDS} FROM annotated WHERE {wh}
                                 ORDER BY timestamp DESC, id DESC'''
                for raw in _exec(con, sql, pa).mappings():
                    if idx >= 1048575:
                        sheet_num += 1
                        sh = wb.create_sheet(f'Transactions {sheet_num}')
                        sh.append(columns)
                        idx = 0
                    r = _v2_result_row(raw)
                    sh.append([r.get('timestamp'),r.get('item_type'),r.get('item_id'),
                               r.get('category'),r.get('action'),r.get('source_bin'),
                               r.get('dest_bin'),r.get('weight'),r.get('customer'),
                               r.get('so_no'),r.get('so_item'),r.get('material_status_at_event'),
                               r.get('operator'),r.get('method'),r.get('id')])
                    idx += 1
            temp = _tempfile.SpooledTemporaryFile(max_size=8*1024*1024, mode='w+b')
            wb.save(temp)
            temp.seek(0)
            result = send_file(temp, as_attachment=True,
                               download_name='Yard_Transaction_Register.xlsx',
                               mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            result.call_on_close(temp.close)
            return result
        except (ValueError, TypeError) as exc:
            return jsonify({'error':str(exc)}), 400


    return prewarm_transactions
