"""Yard Management telemetry v2.

Read-only reporting over a new, additive PostgreSQL ledger. The legacy
public.user_telemetry and auth.users.time_spent data remain untouched.
Register with register_telemetry_routes(app, engine), as before.
"""
from __future__ import annotations

import logging
import math
import re
import threading
import time
import uuid
from collections import defaultdict
from datetime import date, datetime, time as dt_time, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, jsonify, render_template, request, session
from sqlalchemy import text

LOG = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc
MAX_SAMPLE_SECONDS = 65
# A clock-independent event can only be assigned a calendar hour while the
# client's monotonic queue age remains short and bounded.
MAX_REPORT_AGE_SECONDS = 90
TIME_BASIS = "server-receipt-v1"
CACHE_SECONDS = 15
UUID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
MODULES = {
    "/": "2D Layout",
    "/dashboard": "Dashboard",
    "/3d": "3D Yard",
    "/yard_3d": "3D Yard",
    "/allocator": "Bin Allocator",
    "/dispatch": "Dispatch",
    "/vehicle-sequencing": "Vehicle Sequencing",
    "/vehicle_sequencing": "Vehicle Sequencing",
    "/material-status": "Material Status",
    "/qr-code-generator": "QR Generator",
    "/telemetry": "Compliance",
    "/navigate": "Navigate",
    "/planning-otif": "Planning & OTIF",
    "/performance-aging": "Performance & Aging",
    "/admin": "Admin",
    "/reports": "Reports",
    "/transaction-history": "Transaction History",
}


def format_hm(seconds):
    minutes = max(0, round(float(seconds or 0) / 60))
    return f"{minutes // 60}h {minutes % 60}m"


def module_for_path(path):
    path = str(path or "").split("?", 1)[0].rstrip("/") or "/"
    if path in MODULES:
        return MODULES[path]
    for prefix in sorted(MODULES, key=len, reverse=True):
        if prefix != "/" and path.startswith(prefix + "/"):
            return MODULES[prefix]
    return "Other Pages"


def parse_sample(payload, now=None):
    """Validate monotonic browser durations, never compare wall clocks.

    The optional ``now`` argument is retained for backward-compatible callers;
    the actual database receipt time is obtained inside telemetry_ping().
    Old timestamp-based events must be replaced by the new tracker, rather than
    silently assigning an unknown offline event to the current day.
    """
    if not isinstance(payload, dict) or payload.get("version") != 2:
        raise ValueError("Telemetry tracker version 2 required; reload the page")
    if payload.get("timeBasis") != TIME_BASIS:
        raise ValueError("Clock-independent telemetry tracker required; hard refresh the page")
    ids = {}
    for field in ("eventId", "tabId"):
        value = str(payload.get(field, "")).lower().replace("-", "")
        if not UUID_PATTERN.fullmatch(value):
            raise ValueError(f"Invalid {field}")
        ids[field] = value
    path = str(payload.get("path", ""))
    if (not path.startswith("/") or path.startswith("//") or len(path) > 240
            or "?" in path or "#" in path or "\\" in path or "\x00" in path):
        raise ValueError("Invalid route")
    try:
        active = float(payload["activeSeconds"])
        idle = float(payload["idleSeconds"])
        age = float(payload["ageSeconds"])
        sequence = payload["sequence"]
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        raise ValueError("Invalid monotonic activity sample") from exc
    if isinstance(sequence, bool) or not isinstance(sequence, int) or not (1 <= sequence <= 2**53 - 1):
        raise ValueError("Invalid event sequence")
    if any(not math.isfinite(n) or n < 0 for n in (active, idle, age)):
        raise ValueError("Invalid monotonic duration")
    duration = round(active + idle, 3)
    if not (0 < duration <= MAX_SAMPLE_SECONDS):
        raise ValueError("Activity sample exceeds the maximum interval")
    if age > MAX_REPORT_AGE_SECONDS:
        raise ValueError("Delayed telemetry interval expired; precise hour unknown")
    return {
        "event_id": ids["eventId"], "tab_id": ids["tabId"],
        "page_route": path, "active_seconds": round(active, 3),
        "idle_seconds": round(idle, 3), "duration_seconds": duration,
        "age_seconds": age, "sequence": sequence,
    }


def anchor_sample(sample, database_now):
    """Anchor a *validated* elapsed interval to PostgreSQL receipt time.

    Database clock quality still governs date/shift labels. No browser clock
    timestamp is trusted, so Windows clock differences cannot reject events.
    """
    if database_now.tzinfo is None:
        raise ValueError("PostgreSQL receipt time must include a timezone")
    end = database_now.astimezone(UTC) - timedelta(seconds=sample["age_seconds"])
    start = end - timedelta(seconds=sample["duration_seconds"])
    return {**sample, "interval_start": start, "interval_end": end}


def period_bounds(period, start_text=None, end_text=None, now=None):
    today = (now or datetime.now(IST)).astimezone(IST).date()
    if period == "today":
        start_day = end_day = today
    elif period == "yesterday":
        start_day = end_day = today - timedelta(days=1)
    elif period == "mtd":
        start_day, end_day = today.replace(day=1), today
    elif period == "range":
        try:
            start_day = date.fromisoformat(start_text or "")
            end_day = date.fromisoformat(end_text or "")
        except ValueError as exc:
            raise ValueError("Choose valid From and To dates") from exc
        if start_day > end_day or (end_day - start_day).days > 30 or end_day > today:
            raise ValueError("Date range must be within 31 days and not in the future")
    else:
        period = "7d"
        start_day, end_day = today - timedelta(days=6), today
    start = datetime.combine(start_day, dt_time.min, IST).astimezone(UTC)
    end = datetime.combine(end_day + timedelta(days=1), dt_time.min, IST).astimezone(UTC)
    return period, start_day, end_day, start, end


def _schema(engine):
    """Additive tables only. Never alter/drop the original telemetry ledger."""
    with engine.begin() as con:
        # Keep the original table (and every historical row) exactly as it was.
        # Creating it only matters on a brand-new installation.
        con.execute(text("""
            CREATE TABLE IF NOT EXISTS public.user_telemetry (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                user_id INTEGER, user_name TEXT, page_route TEXT,
                active_seconds INTEGER, idle_seconds INTEGER, timestamp TEXT
            )
        """))
        con.execute(text("""
            CREATE TABLE IF NOT EXISTS public.telemetry_events_v2 (
                event_id TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL,
                user_name TEXT NOT NULL,
                session_id TEXT NOT NULL,
                tab_id TEXT NOT NULL,
                page_route TEXT NOT NULL,
                active_seconds DOUBLE PRECISION NOT NULL CHECK (active_seconds >= 0),
                idle_seconds DOUBLE PRECISION NOT NULL CHECK (idle_seconds >= 0),
                interval_start TIMESTAMPTZ NOT NULL,
                interval_end TIMESTAMPTZ NOT NULL,
                received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CHECK (interval_end > interval_start)
            )
        """))
        con.execute(text("""
            CREATE INDEX IF NOT EXISTS telemetry_v2_interval_end_idx
            ON public.telemetry_events_v2 (interval_end)
        """))
        con.execute(text("""
            CREATE INDEX IF NOT EXISTS telemetry_v2_received_idx
            ON public.telemetry_events_v2 (received_at DESC)
        """))
        con.execute(text("""
            CREATE INDEX IF NOT EXISTS telemetry_v2_user_idx
            ON public.telemetry_events_v2 (user_id, interval_end)
        """))
        con.execute(text("""
            CREATE TABLE IF NOT EXISTS public.telemetry_auth_events (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                user_id BIGINT NOT NULL,
                session_id TEXT NOT NULL,
                event_type TEXT NOT NULL CHECK (event_type IN ('LOGIN', 'LOGOUT')),
                event_time TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """))
        con.execute(text("""
            CREATE INDEX IF NOT EXISTS telemetry_auth_event_time_idx
            ON public.telemetry_auth_events (event_time)
        """))


# The database handles the complex hourly interval-splitting. A 30-second ping
# crossing 00:00 IST or an hour boundary is distributed by actual overlap,
# rather than assigning the entire ping to its end timestamp.
SPLIT_AGG_SQL = text("""
WITH bounded AS (
  SELECT user_id, user_name, session_id, page_route, interval_start, interval_end,
         active_seconds, idle_seconds,
         GREATEST(interval_start, :start_utc) AS s,
         LEAST(interval_end, :end_utc) AS e
  FROM public.telemetry_events_v2
  WHERE interval_end > :start_utc AND interval_start < :end_utc
    AND (:module = 'All' OR
         CASE
           WHEN page_route LIKE '/qr-code-generator%' THEN 'QR Generator'
           WHEN page_route LIKE '/dashboard%' THEN 'Dashboard'
           WHEN page_route LIKE '/dispatch%' THEN 'Dispatch'
           WHEN page_route LIKE '/3d%' OR page_route LIKE '/yard_3d%' THEN '3D Yard'
           WHEN page_route LIKE '/allocator%' THEN 'Bin Allocator'
           WHEN page_route LIKE '/vehicle-sequencing%' OR page_route LIKE '/vehicle_sequencing%' THEN 'Vehicle Sequencing'
           WHEN page_route LIKE '/material-status%' THEN 'Material Status'
           WHEN page_route LIKE '/planning-otif%' THEN 'Planning & OTIF'
           WHEN page_route LIKE '/performance-aging%' THEN 'Performance & Aging'
           WHEN page_route LIKE '/telemetry%' THEN 'Compliance'
           WHEN page_route LIKE '/navigate%' THEN 'Navigate'
           WHEN page_route LIKE '/reports%' THEN 'Reports'
           WHEN page_route LIKE '/admin%' THEN 'Admin'
           WHEN page_route = '/' THEN '2D Layout'
           ELSE 'Other Pages'
         END = :module)
), sections AS (
  SELECT b.user_id, b.user_name, b.page_route, slot.hour_ist,
         GREATEST(0, EXTRACT(EPOCH FROM
           LEAST(b.e, (slot.hour_ist + interval '1 hour') AT TIME ZONE 'Asia/Kolkata')
           - GREATEST(b.s, slot.hour_ist AT TIME ZONE 'Asia/Kolkata')
         )) / NULLIF(EXTRACT(EPOCH FROM (b.interval_end - b.interval_start)),0) AS share
         ,b.active_seconds, b.idle_seconds, b.interval_end
  FROM bounded b CROSS JOIN LATERAL generate_series(
    date_trunc('hour', b.s AT TIME ZONE 'Asia/Kolkata'),
    date_trunc('hour', b.e AT TIME ZONE 'Asia/Kolkata'),
    interval '1 hour'
  ) AS slot(hour_ist)
)
SELECT user_id, MAX(user_name) AS user_name, page_route,
       to_char(hour_ist, 'YYYY-MM-DD') AS day_ist,
       to_char(hour_ist, 'HH24') AS hour_ist,
       trim(to_char(hour_ist, 'Day')) AS weekday_ist,
       ROUND(SUM(active_seconds * share)::numeric, 3) AS active_seconds,
       ROUND(SUM(idle_seconds * share)::numeric, 3) AS idle_seconds,
       MAX(interval_end) AS last_seen
FROM sections WHERE share > 0
GROUP BY user_id, page_route, day_ist, hour_ist, weekday_ist
ORDER BY day_ist, hour_ist
""")


def _summary_from_rows(rows, approved, legacy_count, start_day, end_day, period, selected_module,
                       sessions_today, users_today, last_received, total_pings, login_count,
                        all_time_by_user=None, report_now=None):
    all_time_by_user = all_time_by_user or {}
    report_now = report_now or datetime.now(UTC)
    all_days = [(start_day + timedelta(days=i)).isoformat()
                for i in range((end_day - start_day).days + 1)]
    trend = {d: 0.0 for d in all_days}
    modules = defaultdict(float)
    heatmap = defaultdict(float)
    users = {}
    for a in approved:
        key = str(a["id"])
        users[key] = {
            "user_id": int(a["id"]), "name": a["name"], "email": a.get("email", ""),
            "legacy_all_time_seconds": int(a.get("time_spent") or 0),
            "seven_day_active": 0.0, "seven_day_idle": 0.0,
            "page_breakdown": defaultdict(float), "daily_active": defaultdict(float),
            "last_seen": None, "approved": True,
        }
    total_active = total_idle = 0.0
    for row in rows:
        uid = str(row["user_id"])
        if uid not in users:
            users[uid] = {
                "user_id": int(row["user_id"]), "name": row.get("user_name") or f"User {uid}",
                "email": "", "legacy_all_time_seconds": 0,
                "seven_day_active": 0.0, "seven_day_idle": 0.0,
                "page_breakdown": defaultdict(float), "daily_active": defaultdict(float),
                "last_seen": None, "approved": False,
            }
        act = float(row["active_seconds"] or 0)
        idle = float(row["idle_seconds"] or 0)
        module = module_for_path(row["page_route"])
        day = row["day_ist"]
        total_active += act
        total_idle += idle
        trend[day] = trend.get(day, 0) + act
        modules[module] += act
        heatmap[(row["weekday_ist"], f'{row["hour_ist"]}:00')] += act
        u = users[uid]
        u["seven_day_active"] += act
        u["seven_day_idle"] += idle
        u["page_breakdown"][module] += act
        u["daily_active"][day] += act
        seen = row["last_seen"]
        if seen and (u["last_seen"] is None or seen > u["last_seen"]):
            u["last_seen"] = seen
    for uid, u in users.items():
        breakdown = dict(u["page_breakdown"])
        u["top_page"] = max(breakdown, key=breakdown.get) if breakdown else "—"
        u["page_breakdown"] = breakdown
        u["sparkline"] = [round(u["daily_active"].get(d, 0)/3600, 3) for d in all_days]
        del u["daily_active"]
        u["verified_all_time_seconds"] = float(all_time_by_user.get(uid, 0) or 0)
        u["verified_all_time_formatted"] = format_hm(u["verified_all_time_seconds"])
        u["seven_day_active_formatted"] = format_hm(u["seven_day_active"])
        u["legacy_all_time_formatted"] = format_hm(u["legacy_all_time_seconds"])
        u["last_seen"] = u["last_seen"].astimezone(IST).isoformat() if u["last_seen"] else None
        denom = u["seven_day_active"] + u["seven_day_idle"]
        u["engagement_score"] = round(u["seven_day_active"] * 100 / denom) if denom else None
    most_used = max(modules, key=modules.get) if modules else "—"
    avg_active = total_active / max(1, len(all_days)) / max(1, len([u for u in users.values() if u["seven_day_active"] > 0]))
    ratio = f"{total_active/(total_active+total_idle)*100:.0f}% active" if total_active+total_idle else "N/A"
    freshness = None
    if last_received:
        freshness = max(0, int((report_now.astimezone(UTC) - last_received).total_seconds()))
    health = "NO DATA" if freshness is None else ("FRESH" if freshness <= 120 else "STALE")
    period_label = f"{start_day.isoformat()} to {end_day.isoformat()} (IST)"
    source_notice = ("New tracker only; old telemetry has not been reinterpreted. "
                     "Active time is an estimate, not a measure of employee productivity. "
                      "Calendar times use the PostgreSQL clock; its synchronization is unverified.")
    summary = (
        f"Observed {format_hm(total_active)} of estimated active website use across "
        f"{len([u for u in users.values() if u['seven_day_active'] > 0])} users "
        f"for {period_label}. Most-used module: {most_used}. "
        f"Telemetry source: {health}. "
        "Legacy tracking totals are excluded because their measurement rules were inaccurate."
    )
    return {
        "period": period,
        "period_label": period_label,
        "timezone": "Asia/Kolkata",
        "metric_definition": "Estimated visible, recently interacted website time; not employee working hours",
        "kpi": {
            "total_active_hours": format_hm(total_active), "total_idle_hours": format_hm(total_idle),
            "most_used_module": most_used, "idle_active_ratio": ratio,
            "avg_daily_session": format_hm(avg_active),
            "total_users": len(approved),
            "users_active_today": users_today,
            "sessions_today": sessions_today,
            "login_events_today": login_count,
            "active_pings_period": total_pings,
        },
        "charts": {
            "trend": {d: round(n, 3) for d, n in trend.items()},
            "modules": dict(modules),
            "heatmap": [{"x": h, "y": d, "v": round(v / 3600, 5)}
                        for (d, h), v in heatmap.items()],
        },
        "user_insights": users,
        "ai_summary": summary,  # deterministic, no blocking external model request
        "source": {
            "status": health, "last_received_ist": last_received.astimezone(IST).isoformat() if last_received else None,
            "age_seconds": freshness, "legacy_rows_preserved": legacy_count,
            "new_tracker_only": True, "notice": source_notice,
            "generated_at_ist": report_now.astimezone(IST).isoformat(),
            "clock_reference": "postgresql_receipt", "clock_verified": False,
        },
        "available_modules": ["All"] + sorted({*MODULES.values(), *modules.keys()}),
        "selected_module": selected_module,
    }


_cache_lock = threading.Lock()
_report_cache = {}


def register_telemetry_routes(app, engine):
    _schema(engine)
    bp = Blueprint("telemetry", __name__)

    @bp.post("/api/telemetry/ping")
    def telemetry_ping():
        if not session.get("user_id"):
            return jsonify(status="ignored", reason="not_logged_in"), 401
        try:
            value = parse_sample(request.get_json(silent=True))
        except ValueError as exc:
            # No event contents/credentials are logged: only the validation reason.
            LOG.warning("Telemetry v2 ping rejected: %s", exc)
            return jsonify(status="error", reason=str(exc)), 400
        # A session ID is issued on login; older approved sessions get one lazily.
        if not session.get("telemetry_session_id"):
            session["telemetry_session_id"] = uuid.uuid4().hex
        params = dict(value, user_id=int(session["user_id"]),
                      user_name=str(session.get("user_name", "Unknown"))[:200],
                      session_id=session["telemetry_session_id"])
        stage = "start_transaction"
        try:
            with engine.begin() as con:
                stage = "lock_user"
                # Serialize only this user's telemetry events, not yard operations.
                # Prevent double-counting overlapping intervals from multiple tabs.
                con.execute(text("SELECT pg_advisory_xact_lock(:uid)"), {"uid": int(session["user_id"])})
                # The PostgreSQL clock is the single reference for receipt and
                # reporting. This does not assert that its wall clock is NTP-synced.
                stage = "get_database_clock"
                db_now = con.execute(text("SELECT clock_timestamp()" )).scalar_one()
                params.update(anchor_sample(value, db_now))
                stage = "check_duplicate"
                already = con.execute(text("""
                    SELECT 1 FROM public.telemetry_events_v2 WHERE event_id=:event_id
                """), {"event_id": params["event_id"]}).scalar_one_or_none()
                if already:
                    return jsonify(status="ok", accepted=False, duplicate=True)
                stage = "check_overlap"
                overlap = con.execute(text("""
                    SELECT 1 FROM public.telemetry_events_v2
                    WHERE user_id=:user_id
                      AND interval_end > :interval_start
                      AND interval_start < :interval_end
                      AND GREATEST(interval_start,:interval_start) + INTERVAL '2 seconds'
                          < LEAST(interval_end,:interval_end)
                    LIMIT 1
                """), params).scalar_one_or_none()
                if overlap:
                    return jsonify(status="ok", accepted=False, overlap_suppressed=True)
                stage = "insert_event"
                inserted = con.execute(text("""
                    INSERT INTO public.telemetry_events_v2
                    (event_id,user_id,user_name,session_id,tab_id,page_route,
                     active_seconds,idle_seconds,interval_start,interval_end)
                    VALUES (:event_id,:user_id,:user_name,:session_id,:tab_id,:page_route,
                            :active_seconds,:idle_seconds,:interval_start,:interval_end)
                    ON CONFLICT (event_id) DO NOTHING
                    RETURNING event_id
                """), params).scalar_one_or_none()
            stage = "committed"
            return jsonify(status="ok", accepted=inserted is not None,
                           duplicate=inserted is None)
        except Exception:
            # The server terminal shows which DB operation failed. The client
            # receives only a nonsensitive stage, never SQL or credentials.
            LOG.exception("Telemetry v2 event write failed at stage=%s", stage)
            return jsonify(status="error", reason="database_write_failed", stage=stage), 503

    @bp.get("/telemetry")
    def telemetry_dashboard():
        if not session.get("is_admin"):
            abort(403, "Admin access required for Compliance Dashboard")
        return render_template("telemetry_dashboard.html")

    @bp.get("/api/telemetry/data")
    def telemetry_data():
        if not session.get("is_admin"):
            abort(403)
        period = request.args.get("period", "7d")
        selected_module = request.args.get("module", "All")
        if selected_module not in ("All", *set(MODULES.values()), "Other Pages"):
            return jsonify(error="Invalid module"), 400
        try:
            # Keep period boundaries on the same clock as event receipt.
            # The Windows application-server clock is not used for this.
            with engine.connect() as clock_con:
                report_now = clock_con.execute(text("SELECT clock_timestamp()")).scalar_one()
        except Exception:
            LOG.exception("Telemetry reporting clock lookup failed")
            return jsonify(error="Telemetry time reference unavailable"), 503
        try:
            period, start_day, end_day, start, end = period_bounds(
                period, request.args.get("from"), request.args.get("to"), now=report_now)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        key = (period, start_day.isoformat(), end_day.isoformat(), selected_module)
        with _cache_lock:
            hit = _report_cache.get(key)
            if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
                return jsonify(hit[1])
        today = report_now.astimezone(IST).date()
        today_start = datetime.combine(today, dt_time.min, IST).astimezone(UTC)
        today_end = today_start + timedelta(days=1)
        try:
            with engine.connect() as con:
                rows = con.execute(SPLIT_AGG_SQL, {
                    "start_utc": start, "end_utc": end,
                    "module": selected_module,
                }).mappings().all()
                approved = [dict(r) for r in con.execute(text("""
                    SELECT id, name, email, COALESCE(time_spent,0) AS time_spent
                    FROM auth.users WHERE is_approved=1 ORDER BY name,id
                """)).mappings().all()]
                # Counts since the new tracker was deployed; legacy rows are untouched.
                legacy_count = con.execute(text(
                    "SELECT COUNT(*) FROM public.user_telemetry")).scalar_one()
                overview = con.execute(text("""
                    SELECT COUNT(*) AS pings
                    FROM public.telemetry_events_v2
                    WHERE interval_end > :s AND interval_start < :e
                """), {"s": start, "e": end}).mappings().one()
                # Source health is global, not limited to the selected historical date.
                last_received = con.execute(text("""
                    SELECT received_at FROM public.telemetry_events_v2
                    ORDER BY received_at DESC LIMIT 1
                """)).scalar_one_or_none()
                daily = con.execute(text("""
                    SELECT COUNT(DISTINCT user_id) AS users_today,
                           COUNT(DISTINCT (user_id,session_id)) AS sessions_today
                    FROM public.telemetry_events_v2
                    WHERE interval_end > :s AND interval_start < :e
                """), {"s": today_start, "e": today_end}).mappings().one()
                all_time_by_user = {str(r["user_id"]):float(r["total"] or 0) for r in con.execute(text("""
                    SELECT user_id, SUM(active_seconds) AS total
                    FROM public.telemetry_events_v2 GROUP BY user_id
                """)).mappings().all()}
                login_count = con.execute(text("""
                    SELECT COUNT(*) FROM public.telemetry_auth_events
                    WHERE event_type='LOGIN' AND event_time >= :s AND event_time < :e
                """), {"s": today_start, "e": today_end}).scalar_one()
            result = _summary_from_rows(
                rows, approved, int(legacy_count), start_day, end_day, period, selected_module,
                int(daily["sessions_today"] or 0), int(daily["users_today"] or 0),
                last_received, int(overview["pings"]), int(login_count), all_time_by_user, report_now)
        except Exception:
            LOG.exception("Telemetry reporting query failed")
            return jsonify(error="Telemetry data could not be read; no figures were substituted"), 503
        with _cache_lock:
            _report_cache.clear()
            _report_cache[key] = (time.monotonic(), result)
        return jsonify(result)

    app.register_blueprint(bp)
