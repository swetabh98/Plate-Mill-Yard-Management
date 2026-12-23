"""Shared, administrator-controlled VISUAL crane configuration for the 3D Yard.

This module stores only crane drawing/simulation settings.  It never moves
material, writes inventory, or connects to plant crane controls / PLC / SCADA.
Existing 3D geometry and motion logic remain in yard_3d_crane_demo.js.

API:
  GET /api/yard-cranes/config          approved shared configuration; login required
  GET /api/yard-cranes/config?since=N  lightweight version check
  PUT /api/yard-cranes/config          admin-only, optimistic version + CSRF

The original exported JSON is an optional ONE-TIME seed if placed alongside
app.py as yard_crane_visual_configuration.json.  Once saved, PostgreSQL is the
single source of truth: restarting never replaces administrators' changes.
"""

from __future__ import annotations

import hmac
import json
import logging
import math
import os
import re
import secrets
from collections import defaultdict
from datetime import datetime, timezone
from functools import cmp_to_key
from pathlib import Path

from flask import jsonify, make_response, request, session
from sqlalchemy import text

_LOG = logging.getLogger(__name__)
_MAX_BODY_BYTES = 128 * 1024
_MAX_CRANES = 64
_MAX_PER_BAY = 16
_HALF = {"EOT": 66.0, "SG": 59.0}
_MIN_LANE_GAP = 36.0
_BAY_PREFIXES = (
    ("CTL DE", "CTLDE"), ("CTL CD", "CTLCD"),
    ("BWP G", "BWPG"), ("BWP H", "BWPH"),
    ("EF", "EF"), ("DE", "DE"), ("CD", "CD"), ("AC", "AC"),
)
_BAY_NAMES = {entry[0] for entry in _BAY_PREFIXES}
_FIELDS = ("id", "bay", "type", "ltStart", "ltEnd", "ctStart", "ctEnd",
           "parkLT", "parkCT", "runway", "fixedEnd", "carryY")


class CraneConfigError(ValueError):
    """User-supplied visual configuration fails established simulator limits."""


def _norm(s):
    return re.sub(r"[^A-Z0-9]", "", str(s or "").strip().upper())


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _require(condition, message):
    if not condition:
        raise CraneConfigError(message)


def _directional(values):
    if len(values) < 2:
        return False
    increasing = values[-1] > values[0]
    if abs(values[-1] - values[0]) < 10:
        return False
    for previous, current in zip(values, values[1:]):
        if increasing and current < previous - 20:
            return False
        if not increasing and current > previous + 20:
            return False
    return True


def _yard_geometry(layout_provider):
    """Recreate the pre-existing JS bin centers for server-side validation.

    The JS view computes x=(x_pos+width/2)-1800 and
    z=(y_pos+height/2)-1000.  This intentionally does not alter that layout.
    """
    layout = layout_provider()
    centers = {}
    for zone in (layout.get("zones") or []):
        code = re.sub(r"\s+", "", str(zone.get("bin") or "").upper())
        if not code:
            continue
        try:
            x = float(zone["x_pos"]) + float(zone["width"]) / 2 - 1800
            z = float(zone["y_pos"]) + float(zone["height"]) / 2 - 1000
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(x) and math.isfinite(z):
            centers[code] = (x, z)

    parsed = defaultdict(list)
    for code, (x, z) in centers.items():
        normalized = _norm(code)
        for bay, prefix in _BAY_PREFIXES:
            if not normalized.startswith(prefix):
                continue
            match = re.fullmatch(r"(\d{1,4})([A-Z])", normalized[len(prefix):])
            if match:
                parsed[bay].append({"n": int(match.group(1)), "row": match.group(2),
                                    "x": x, "z": z})
            break

    result = {}
    for bay in _BAY_NAMES:
        entries = parsed[bay]
        stations = sorted({b["n"] for b in entries})
        rows = sorted({b["row"] for b in entries})
        sx = {n: sum(b["x"] for b in entries if b["n"] == n) /
              sum(b["n"] == n for b in entries) for n in stations}
        rz = {r: sum(b["z"] for b in entries if b["row"] == r) /
              sum(b["row"] == r for b in entries) for r in rows}
        valid = (len(entries) >= 4 and len(stations) >= 2 and len(rows) >= 2 and
                 _directional([sx[n] for n in stations]) and
                 _directional([rz[r] for r in rows]))
        result[bay] = {"bins": entries, "stations": sx, "rows": rz, "valid": valid}
    return result


def _natural_id(value):
    return [(0, int(p)) if p.isdigit() else (1, p.casefold())
            for p in re.split(r"(\d+)", value)]


def _compare_runway(a, b, stations):
    ax = stations.get(a["parkLT"]) if a["parkLT"] is not None else None
    bx = stations.get(b["parkLT"]) if b["parkLT"] is not None else None
    if ax is not None and bx is not None and ax != bx:
        return -1 if ax < bx else 1
    aa, bb = _natural_id(a["id"]), _natural_id(b["id"])
    return (aa > bb) - (aa < bb)


def validate_cranes(raw_cranes, layout_provider):
    """Validate the same supported properties / physical ranges as the JS UI.

    This is server validation, not a certification of crane safety clearances.
    """
    _require(isinstance(raw_cranes, list), "The configuration must contain a cranes array.")
    _require(len(raw_cranes) <= _MAX_CRANES, "Too many cranes (maximum 64).")
    geometry = _yard_geometry(layout_provider)
    cleaned = []
    seen = set()
    counts = defaultdict(int)

    for raw in raw_cranes:
        _require(isinstance(raw, dict), "Each crane must be an object.")
        c = {key: raw.get(key) for key in _FIELDS}
        for field in ("id", "bay", "type", "ctStart", "ctEnd", "runway", "fixedEnd"):
            _require(isinstance(c[field], str), f"Crane {field} must be text.")
        crane_id, bay = c["id"], c["bay"]
        b = geometry.get(bay)
        _require(bay in _BAY_NAMES and b is not None and b["valid"],
                 f"{crane_id}: bay {bay} has no reliable numeric LT / lettered CT coordinates.")
        _require(bool(re.fullmatch(r"[A-Z0-9-]{4,32}", crane_id)), f"Invalid crane ID: {crane_id}")
        _require(crane_id not in seen, f"Duplicate crane ID: {crane_id}")
        seen.add(crane_id)
        counts[bay] += 1
        _require(counts[bay] <= _MAX_PER_BAY, f"{bay}: maximum 16 cranes per bay.")
        _require(c["type"] in _HALF, f"{crane_id}: crane must be EOT or SG.")
        s0, s1 = c["ltStart"], c["ltEnd"]
        _require(_is_int(s0) and _is_int(s1) and s0 < s1 and
                 s0 in b["stations"] and s1 in b["stations"],
                 f"{crane_id}: LT endpoints must be increasing real station numbers in {bay}.")
        r0, r1 = c["ctStart"], c["ctEnd"]
        _require(r0 < r1 and r0 in b["rows"] and r1 in b["rows"],
                 f"{crane_id}: CT endpoints must be real rows in {bay}.")
        pl, pc = c["parkLT"], c["parkCT"]
        _require(pl is None or (_is_int(pl) and s0 <= pl <= s1 and pl in b["stations"]),
                 f"{crane_id}: LT parking must lie within the selected station range.")
        _require(pc is None or (isinstance(pc, str) and r0 <= pc <= r1 and pc in b["rows"]),
                 f"{crane_id}: CT parking must lie within the selected row range.")
        _require(c["runway"] in ("main", "secondary"), f"{crane_id}: choose a supported runway group.")
        _require(c["fixedEnd"] in ("start", "end"), f"{crane_id}: choose the fixed leg row side.")
        carry = c["carryY"]
        _require(isinstance(carry, (int, float)) and not isinstance(carry, bool) and
                 math.isfinite(carry) and
                 (760 <= carry <= 850 if c["type"] == "EOT" else 370 <= carry <= 430),
                 f"{crane_id}: illustrative carrying height is outside the supported range.")
        _require(not (c["type"] == "SG" and bay == "EF" and
                     (s1 > 50 or r0 < "A" or r1 > "E")),
                 f"{crane_id}: EF semi-gantries are restricted through EF50 / rows A-E.")
        reachable = [z for z in b["bins"] if s0 <= z["n"] <= s1 and r0 <= z["row"] <= r1]
        _require(len(reachable) >= 2, f"{crane_id}: at least two real bins must be reachable.")
        cleaned.append(c)

    # Port the existing shared runway checks so a forged direct API request
    # cannot bypass the JavaScript validation.
    groups = defaultdict(list)
    for c in cleaned:
        groups[(c["bay"], c["type"], c["runway"])].append(c)
    runways = []
    specs = []
    for (bay, crane_type, runway_name), group in groups.items():
        b = geometry[bay]
        first = group[0]
        if crane_type == "SG":
            _require(all(c["ctStart"] == first["ctStart"] and
                         c["ctEnd"] == first["ctEnd"] and
                         c["fixedEnd"] == first["fixedEnd"] for c in group),
                     f"{bay}|SG|{runway_name}: shared semi-gantry runway sides must agree.")
        z_values = [z["z"] for c in group for z in b["bins"]
                    if c["ctStart"] <= z["row"] <= c["ctEnd"]]
        x_values = [b["stations"][s] for c in group for s in (c["ltStart"], c["ltEnd"])]
        zmin, zmax = min(z_values) - 105, max(z_values) + 105
        xmin, xmax = min(x_values) - 115, max(x_values) + 115
        ordered = sorted(group, key=cmp_to_key(lambda a, bb: _compare_runway(a, bb, b["stations"])))
        span = (xmax - xmin) / len(group)
        inset = _HALF[crane_type] + _MIN_LANE_GAP / 2
        _require(span > 2 * inset + 12,
                 f"{bay}|{crane_type}|{runway_name}: runway too short for {len(group)} protected LT slots.")
        runway = {"bay": bay, "type": crane_type, "name": runway_name,
                  "zmin": zmin, "zmax": zmax, "xmin": xmin, "xmax": xmax}
        runways.append(runway)
        for i, c in enumerate(ordered):
            x0 = b["stations"][c["ltStart"]]
            x1 = b["stations"][c["ltEnd"]]
            lower = max(min(x0, x1), xmin + i * span + inset)
            upper = min(max(x0, x1), xmin + (i + 1) * span - inset)
            _require(upper > lower + 12,
                     f"{c['id']}: no free LT travel slot. Adjust its range/parking or crane count.")
            park = ((lower + upper) / 2 if c["parkLT"] is None
                    else b["stations"][c["parkLT"]])
            _require(lower <= park <= upper,
                     f"{c['id']}: parking station outside protected LT slot. Choose Auto.")
            specs.append({"config": c, "runway": runway, "park": park})

    for i, a in enumerate(runways):
        for b in runways[i+1:]:
            if a["bay"] != b["bay"] or a["type"] != b["type"]:
                continue
            _require(not (a["zmin"] - 30 <= b["zmax"] and b["zmin"] - 30 <= a["zmax"] and
                          a["xmin"] - 30 <= b["xmax"] and b["xmin"] - 30 <= a["xmax"]),
                     f"{a['bay']}: same-level runway envelopes overlap.")
    for i, a in enumerate(specs):
        for b in specs[i+1:]:
            if (a["config"]["type"] == b["config"]["type"] and
                a["runway"] is b["runway"]):
                _require(abs(a["park"] - b["park"]) >=
                         _HALF[a["config"]["type"]] * 2 + _MIN_LANE_GAP,
                         f"Crane parking positions are too close: {a['config']['id']}, {b['config']['id']}.")
    return cleaned


def _as_json(value):
    return json.loads(value) if isinstance(value, str) else value


def _row_summary(row, include_cranes=True):
    result = {"version": int(row["version"]), "initialized": bool(row["initialized"]),
              "updatedBy": row["updated_by"],
              "updatedAt": row["updated_at"].isoformat() if row["updated_at"] else None}
    if include_cranes:
        result["cranes"] = _as_json(row["cranes_json"])
    return result


def _no_cache(payload, status=200):
    response = make_response(jsonify(payload), status)
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Vary"] = "Cookie"
    return response


def ensure_crane_configuration_schema(engine, app_root, layout_provider):
    """Add ONLY crane-specific tables; seed from supplied export once, if present."""
    with engine.begin() as con:
        con.execute(text("""
            CREATE TABLE IF NOT EXISTS yard_crane_configuration (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                version BIGINT NOT NULL DEFAULT 0,
                initialized BOOLEAN NOT NULL DEFAULT FALSE,
                cranes_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                updated_by TEXT,
                updated_at TIMESTAMPTZ
            )
        """))
        con.execute(text("""
            CREATE TABLE IF NOT EXISTS yard_crane_configuration_history (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                version BIGINT NOT NULL,
                cranes_json JSONB NOT NULL,
                changed_by TEXT NOT NULL,
                changed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                action TEXT NOT NULL
            )
        """))
        con.execute(text("""
            INSERT INTO yard_crane_configuration (id, version, initialized, cranes_json)
            VALUES (1, 0, FALSE, CAST('[]' AS JSONB))
            ON CONFLICT (id) DO NOTHING
        """))

    # A previously saved configuration must not be revalidated or replaced from
    # the seed file when the application restarts.
    with engine.connect() as con:
        current = con.execute(text("""
            SELECT version, initialized FROM yard_crane_configuration WHERE id=1
        """)).mappings().one()
    if current["initialized"] or int(current["version"]) != 0:
        return

    seed_path = Path(os.environ.get("YARD_CRANE_SEED_PATH") or
                     (Path(app_root) / "yard_crane_visual_configuration.json"))
    if not seed_path.is_file():
        _LOG.info("Crane configuration JSON seed not found (%s); admins may import through 3D manager.", seed_path)
        return

    # Validate the existing layout + complete seed BEFORE acquiring the DB row lock.
    try:
        raw = seed_path.read_bytes()
        if len(raw) > _MAX_BODY_BYTES:
            raise CraneConfigError("Initial crane JSON exceeds 128 KB.")
        decoded = json.loads(raw.decode("utf-8-sig"))
        cranes = decoded if isinstance(decoded, list) else decoded.get("cranes")
        validated = validate_cranes(cranes, layout_provider)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        _LOG.error("Initial crane JSON was NOT imported: %s", exc)
        return

    with engine.begin() as con:
        row = con.execute(text("""
            SELECT version, initialized FROM yard_crane_configuration WHERE id=1 FOR UPDATE
        """)).mappings().one()
        if row["initialized"] or int(row["version"]) != 0:
            return  # NEVER overwrite centrally saved administrator changes.
        serialized = json.dumps(validated, ensure_ascii=False, allow_nan=False)
        con.execute(text("""
            UPDATE yard_crane_configuration
            SET version=1, initialized=TRUE, cranes_json=CAST(:data AS JSONB),
                updated_by='Initial approved JSON import', updated_at=CURRENT_TIMESTAMP
            WHERE id=1
        """), {"data": serialized})
        con.execute(text("""
            INSERT INTO yard_crane_configuration_history
                (version, cranes_json, changed_by, action)
            VALUES (1, CAST(:data AS JSONB), 'Initial approved JSON import', 'INITIAL_IMPORT')
        """), {"data": serialized})
        _LOG.info("Imported %s shared visual cranes from %s", len(validated), seed_path)


def register_crane_configuration_routes(app, engine, get_user_db, layout_provider):
    """Register isolated read/admin-write endpoints, with no other Yard side effects."""
    def current_user():
        user_id = session.get("user_id")
        if not user_id:
            return None
        # Recheck current database role and approval at EACH request.  A stale
        # signed session alone must never authorize an administrator update.
        db = get_user_db()
        user = db.execute(
            "SELECT id, name, is_admin, is_approved FROM users WHERE id=?", (user_id,)
        ).fetchone()
        if not user or not bool(user["is_approved"]):
            return None
        return {"id": user["id"], "name": str(user["name"]),
                "can_edit": bool(user["is_admin"]) and bool(session.get("is_admin"))}

    @app.get("/api/yard-cranes/config")
    def get_yard_crane_configuration():
        user = current_user()
        if not user:
            return _no_cache({"error": "Login with an approved account to view cranes."}, 401)
        with engine.connect() as con:
            row = con.execute(text("""
                SELECT version, initialized, cranes_json, updated_by, updated_at
                FROM yard_crane_configuration WHERE id=1
            """)).mappings().one()
        response = _row_summary(row)
        since = request.args.get("since")
        if since is not None and since.isdecimal() and int(since) == response["version"]:
            response = _row_summary(row, include_cranes=False)
            response["changed"] = False
        else:
            response["changed"] = True
        response["canEdit"] = user["can_edit"]
        if user["can_edit"]:
            csrf = session.get("yard_crane_csrf")
            if not csrf:
                csrf = secrets.token_urlsafe(32)
                session["yard_crane_csrf"] = csrf
            response["csrfToken"] = csrf
        return _no_cache(response)

    @app.put("/api/yard-cranes/config")
    def save_yard_crane_configuration():
        user = current_user()
        if not user:
            return _no_cache({"error": "Login required."}, 401)
        if not user["can_edit"]:
            return _no_cache({"error": "Only approved administrators may save crane configurations."}, 403)
        csrf = request.headers.get("X-Yard-Crane-CSRF") or ""
        saved_csrf = session.get("yard_crane_csrf") or ""
        if not saved_csrf or not hmac.compare_digest(csrf, saved_csrf):
            return _no_cache({"error": "Crane editor session expired. Refresh the page and try again."}, 403)
        if not request.is_json:
            return _no_cache({"error": "Use a JSON request body."}, 415)
        if request.content_length is not None and request.content_length > _MAX_BODY_BYTES:
            return _no_cache({"error": "Crane configuration exceeds 128 KB."}, 413)
        body_bytes = request.stream.read(_MAX_BODY_BYTES + 1)
        if len(body_bytes) > _MAX_BODY_BYTES:
            return _no_cache({"error": "Crane configuration exceeds 128 KB."}, 413)
        try:
            body = json.loads(body_bytes.decode("utf-8"))
            _require(isinstance(body, dict), "Expected a JSON object.")
            version = body.get("baseVersion")
            _require(_is_int(version) and version >= 0, "Missing valid baseVersion.")
            cranes = validate_cranes(body.get("cranes"), layout_provider)
        except (CraneConfigError, ValueError, UnicodeError, TypeError) as exc:
            return _no_cache({"error": str(exc) or "Invalid crane configuration."}, 400)

        serialized = json.dumps(cranes, ensure_ascii=False, allow_nan=False)
        changed_by = f"{user['name']} (user #{user['id']})"
        with engine.begin() as con:
            row = con.execute(text("""
                SELECT version FROM yard_crane_configuration WHERE id=1 FOR UPDATE
            """)).mappings().one()
            actual_version = int(row["version"])
            if version != actual_version:
                return _no_cache({"error": "Another administrator saved a newer crane configuration. "
                                           "Export your draft, then reopen the manager to reload it.",
                                  "version": actual_version, "conflict": True}, 409)
            next_version = actual_version + 1
            con.execute(text("""
                UPDATE yard_crane_configuration
                SET version=:version, initialized=TRUE, cranes_json=CAST(:data AS JSONB),
                    updated_by=:who, updated_at=CURRENT_TIMESTAMP
                WHERE id=1
            """), {"version": next_version, "data": serialized, "who": changed_by})
            con.execute(text("""
                INSERT INTO yard_crane_configuration_history
                    (version, cranes_json, changed_by, action)
                VALUES (:version, CAST(:data AS JSONB), :who, 'ADMIN_SAVE')
            """), {"version": next_version, "data": serialized, "who": changed_by})
        return _no_cache({"ok": True, "version": next_version, "initialized": True,
                          "cranes": cranes, "updatedBy": changed_by,
                          "updatedAt": datetime.now(timezone.utc).isoformat(),
                          "canEdit": True})
