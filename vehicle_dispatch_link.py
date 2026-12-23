"""Read-only Dispatch Created-DO link for Vehicle Sequencing (Hybrid / Option B).

Operating principle
-------------------
DISPATCH DECIDES WHAT TO LOAD.  VEHICLE SEQUENCING DECIDES WHEN AND WHERE THE
VEHICLE PROCEEDS, USING DISPATCH'S APPROVED LOADING PLAN.

This module belongs exclusively to Vehicle Sequencing.  It

* READS the existing Dispatch tables ``dispatch_created_orders`` and
  ``dispatch_created_order_batch_state`` with SELECT statements only;
* never writes, migrates, releases, restores, cancels or re-creates anything;
* never imports ``dispatch`` / ``dispatch_suggestions_citywise`` /
  ``vehicle_sequencing`` (no circular import, no Dispatch initialisation and
  no Dispatch optimiser can be triggered from here);
* uses the SAME database compatibility layer (``yard_pg_db``) and the SAME
  effective database location rule as ``dispatch._created_db_path`` so it never
  opens a second database and never carries its own credentials.

The Dispatch material-identity semantics (``quick_material_identity``) and
vehicle-number normalisation are re-implemented here byte-for-byte compatible
because importing Dispatch is forbidden.  Nothing in this file changes any
Dispatch behaviour.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

LOG = logging.getLogger(__name__)

LINK_VERSION = "2026-12-02.created-do-link.v1"
IST_TZ = timezone(timedelta(hours=5, minutes=30))


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float(str(os.getenv(name, default)).strip()))
    except Exception:
        return max(minimum, default)


# Bounded read window - never scan the whole DO history.
LOOKBACK_DAYS = _env_float("VEHICLE_DO_LOOKBACK_DAYS", 14.0, 1.0)
MAX_ROWS = int(_env_float("VEHICLE_DO_MAX_ROWS", 2000.0, 50.0))
CACHE_SECONDS = _env_float("VEHICLE_DO_CACHE_SECONDS", 10.0, 1.0)
FAILURE_CACHE_SECONDS = _env_float("VEHICLE_DO_FAILURE_CACHE_SECONDS", 5.0, 1.0)
READ_TIMEOUT_SECONDS = _env_float("VEHICLE_DO_READ_TIMEOUT_SECONDS", 8.0, 1.0)

# Journey <-> DO compatibility windows.
MAX_LEAD_HOURS = _env_float("VEHICLE_DO_MAX_LEAD_HOURS", 96.0, 1.0)        # DO created at most this long before Gate Entry
CLOCK_GRACE_MINUTES = _env_float("VEHICLE_DO_CLOCK_GRACE_MINUTES", 10.0, 0.0)  # tolerated clock skew (DO "after" gate entry)
LOADING_DATE_TOLERANCE_DAYS = int(_env_float("VEHICLE_DO_LOADING_DATE_TOLERANCE_DAYS", 1.0, 0.0))
AWAITING_MAX_AGE_HOURS = _env_float("VEHICLE_DO_AWAITING_MAX_AGE_HOURS", 72.0, 1.0)
WEIGHT_MATCH_TOLERANCE = 0.0005  # Dispatch identity compares weight at 3 decimals

LINKED = "LINKED"
MULTIPLE = "MULTIPLE"
REVIEW = "REVIEW"
NOT_FOUND = "NOT_FOUND"
RESTORED = "RESTORED"
UNAVAILABLE = "UNAVAILABLE"


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

def _s(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _alnum(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]+", "", _s(value).upper())


def _to_float(value: Any) -> float:
    try:
        text = _s(value).replace(",", "")
        return float(text) if text else 0.0
    except Exception:
        return 0.0


def normalize_vehicle_number(value: Any) -> str:
    """Upper-case and drop spaces/hyphens/any non-alphanumeric separator.

    Compatible with ``dispatch._normalise_vehicle_number`` (without its
    validation, because a Gate row must never be rejected here).
    """
    return _alnum(value)


# -- Dispatch semantics (needed to interpret persisted reservation identities) --

def dispatch_norm_so_no(value: Any) -> str:
    return " ".join(_s(value).upper().split())


def dispatch_norm_so_item(value: Any) -> str:
    raw = _s(value).upper()
    if not raw:
        return ""
    raw = re.sub(r"\.0+$", "", raw)
    if "|" in raw:
        raw = raw.rsplit("|", 1)[-1]
    groups = re.findall(r"\d+", raw)
    if groups:
        try:
            return str(int(groups[-1]))
        except Exception:
            return groups[-1].lstrip("0") or "0"
    return "".join(ch for ch in raw if ch.isalnum())


def dispatch_norm_bin(value: Any) -> str:
    return _s(value).upper().replace(" ", "")


def material_identity(item: Dict[str, Any]) -> str:
    """Same string Dispatch builds in ``quick_material_identity``.

    Batch | SO No | SO Item | Storage bin | Weight(3dp).  The visible Batch ID alone
    is NOT an identity.
    """
    weight_raw = item.get("weight") if item.get("weight") is not None else item.get("Qty")
    return "|".join([
        _s(item.get("plate_id") or item.get("item_id") or item.get("Batch") or item.get("batch")).upper(),
        dispatch_norm_so_no(item.get("SO_No") or item.get("so_no")),
        dispatch_norm_so_item(item.get("SO_ITEM") or item.get("so_item")),
        dispatch_norm_bin(item.get("bin") or item.get("Batch Storage Bin")),
        f"{max(0.0, _to_float(weight_raw)):.3f}",
    ])


# -- Comparison forms (tolerant to formatting drift; both sides use the same form) --

def cmp_so_no(value: Any) -> str:
    raw = _s(value)
    if not raw:
        return ""
    raw = re.sub(r"\.0+$", "", raw)
    if "|" in raw:
        raw = raw.split("|", 1)[0]
    compact = re.sub(r"[^A-Za-z0-9]", "", raw).upper()
    if compact.isdigit():
        compact = compact.lstrip("0") or "0"
    return compact


def cmp_so_item(value: Any, so_no: Any = None) -> str:
    raw = _s(value)
    if not raw:
        return ""
    raw = re.sub(r"\.0+$", "", raw)
    if "|" in raw:
        raw = raw.rsplit("|", 1)[-1]
    so_norm = cmp_so_no(so_no)
    if so_norm and raw.upper().startswith(so_norm.upper()) and len(raw) > len(so_norm):
        raw = raw[len(so_norm):].lstrip("|- /_")
    groups = re.findall(r"\d+", raw)
    if groups:
        try:
            return str(int(groups[-1]))
        except Exception:
            return groups[-1].lstrip("0") or "0"
    return re.sub(r"[^A-Za-z0-9]", "", raw).upper()


def cmp_bin(value: Any) -> str:
    return _alnum(value)


def cmp_batch(value: Any) -> str:
    return _alnum(value)


def _parse_dt(value: Any) -> Optional[datetime]:
    """Parse an ISO timestamp to an aware datetime (naive values are taken as UTC,
    exactly how Dispatch stores ``created_at`` / ``restored_at``)."""
    text = _s(value)
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_date(value: Any) -> Optional[date]:
    text = _s(value)[:10]
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except Exception:
        return None


def _iso(dt: Optional[datetime], tz: timezone = IST_TZ) -> Optional[str]:
    return dt.astimezone(tz).replace(microsecond=0).isoformat() if dt else None


def _distinct(values: Iterable[Any]) -> List[str]:
    seen: Set[str] = set()
    out: List[str] = []
    for value in values:
        text = _s(value)
        key = text.upper()
        if text and key not in seen:
            seen.add(key)
            out.append(text)
    return out


# ---------------------------------------------------------------------------
# Created-DO record normalisation (defensive: every field may be absent)
# ---------------------------------------------------------------------------

def _row_to_dict(row: Any, columns: Sequence[str]) -> Dict[str, Any]:
    try:
        return dict(row)
    except Exception:
        return dict(zip(columns, row))


def _lot_assigned_lp(lot: Dict[str, Any]) -> str:
    lp = _alnum(lot.get("suggested_loading_point"))
    if lp:
        return lp
    dist = lot.get("loading_point_distribution")
    if isinstance(dist, dict) and dist:
        return _alnum(sorted(dist, key=lambda k: -_to_float(dist[k]))[0])
    for item in lot.get("items") or []:
        if isinstance(item, dict) and _alnum(item.get("suggested_loading_point")):
            return _alnum(item.get("suggested_loading_point"))
    return ""


def normalise_record(rec: Dict[str, Any], released: Dict[Tuple[str, str], Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    do_key = _s(rec.get("do_key"))
    if not do_key:
        return None
    try:
        lot = json.loads(rec.get("snapshot_json")) if _s(rec.get("snapshot_json")) else {}
    except Exception:
        lot = {}
    if not isinstance(lot, dict):
        lot = {}

    vehicle_number = _s(rec.get("vehicle_number") or lot.get("vehicle_number"))
    created_at = _parse_dt(rec.get("created_at"))
    restored_at = _parse_dt(rec.get("restored_at"))
    display_id = _s(rec.get("display_do_id") or lot.get("delivery_order_id") or lot.get("display_do_id") or lot.get("load_id"))

    items: List[Dict[str, Any]] = []
    seen_idents: Set[str] = set()
    for raw in lot.get("items") or []:
        if not isinstance(raw, dict):
            continue
        ident = material_identity(raw).upper()
        if not ident or ident in seen_idents:
            continue  # Dispatch de-duplicates on the same identity
        seen_idents.add(ident)
        state_row = released.get((do_key, ident)) or {}
        is_released = _s(state_row.get("state")).upper() == "RELEASED"
        so_no = _s(raw.get("SO_No") or raw.get("so_no"))
        so_item = _s(raw.get("SO_ITEM") or raw.get("so_item"))
        items.append({
            "ident": ident,
            "batch": _s(raw.get("plate_id") or raw.get("item_id") or raw.get("Batch") or raw.get("batch")),
            "pk_mat_batch": _s(raw.get("PK_Mat_batch")),
            "material_number": _s(raw.get("material_number")),
            "so_no": so_no,
            "so_item": so_item,
            "so_cmp": cmp_so_no(so_no),
            "item_cmp": cmp_so_item(so_item, so_no),
            "original_bin": dispatch_norm_bin(raw.get("bin")),
            "weight": round(max(0.0, _to_float(raw.get("weight") if raw.get("weight") is not None else raw.get("Qty"))), 3),
            "customer": _s(raw.get("customer") or raw.get("sold_to_party_name") or raw.get("ship_to_party_name")),
            "ship_city": _s(raw.get("ship_to_party_city") or raw.get("CustomerCity")),
            "target_bin": dispatch_norm_bin(raw.get("target_loading_bin")),
            "item_lp": _alnum(raw.get("suggested_loading_point")),
            "handling_action": _s(raw.get("handling_action")).upper(),
            "handling_instruction": _s(raw.get("handling_instruction")),
            "released": is_released,
            "released_at": _s(state_row.get("released_at")) if is_released else "",
            "released_by": _s(state_row.get("released_by")) if is_released else "",
            "release_reason": _s(state_row.get("release_reason")) if is_released else "",
        })

    so_pairs: Set[Tuple[str, str]] = {(i["so_cmp"], i["item_cmp"]) for i in items if i["so_cmp"]}
    so_by_so: Dict[str, Set[str]] = defaultdict(set)
    for so, item in so_pairs:
        so_by_so[so].add(item)

    planned = _to_float(lot.get("total_weight"))
    if planned <= 0:
        planned = sum(i["weight"] for i in items)

    target_bin = dispatch_norm_bin(lot.get("target_bin") or lot.get("loading_bin"))
    moves = [m for m in (lot.get("finishing_moves") or lot.get("move_suggestions") or []) if isinstance(m, dict)]

    return {
        "do_key": do_key,
        "display_do_id": display_id or do_key[:10],
        "vehicle_number": vehicle_number,
        "vehicle_norm": normalize_vehicle_number(vehicle_number),
        "created_at": created_at,
        "created_at_iso": _iso(created_at),
        "restored_at": restored_at,
        "restored_at_iso": _iso(restored_at),
        "is_restored": bool(int(_to_float(rec.get("is_restored")) or 0)),
        "loading_date": _parse_date(rec.get("loading_date") or lot.get("loading_date")),
        "plan_id": rec.get("plan_id"),
        "plan_version": rec.get("plan_version"),
        "quick_so": bool(lot.get("quick_so_dispatch")),
        "so_numbers": _distinct(i["so_no"] for i in items) or _distinct(_s(lot.get("SO_No") or lot.get("so_no")).split(",")),
        "so_items": _distinct(f"{i['so_no']}/{i['so_item']}" for i in items if i["so_no"]),
        "so_pairs": so_pairs,
        "so_set": {so for so, _ in so_pairs},
        "so_by_so": dict(so_by_so),
        "customers": _distinct([i["customer"] for i in items]) or _distinct([lot.get("customer")]),
        "ship_cities": _distinct([i["ship_city"] for i in items]) or _distinct([lot.get("CustomerCity")]),
        "planned_weight_t": round(planned, 3),
        "target_bin": target_bin,
        "assigned_lp": _lot_assigned_lp(lot),
        "loading_point_reason": _s(lot.get("loading_point_reason")),
        "priority_label": _s(lot.get("priority_label")),
        "priority_reason": _s(lot.get("priority_reason")),
        "source_bins": _distinct(dispatch_norm_bin(b) for b in (lot.get("source_bins") or [])),
        "consolidation_required": bool(lot.get("consolidation_required")) or bool(moves),
        "finishing_moves": [
            {
                "batch": _s(m.get("plate_id") or m.get("item_id")),
                "so_no": _s(m.get("SO_No")), "so_item": _s(m.get("SO_ITEM")),
                "weight": round(_to_float(m.get("weight")), 3),
                "from_bin": dispatch_norm_bin(m.get("from_bin")), "to_bin": dispatch_norm_bin(m.get("to_bin")),
                "cross_bay": bool(m.get("cross_bay")), "instruction": _s(m.get("instruction")),
            }
            for m in moves
        ],
        "items": items,
    }


def _signature(records: Sequence[Dict[str, Any]]) -> str:
    payload = [
        (
            r["do_key"], r["is_restored"], r["restored_at_iso"], r["created_at_iso"], r["vehicle_norm"],
            r["assigned_lp"], r["target_bin"], len(r["items"]),
            sorted(i["ident"] for i in r["items"] if i["released"]),
        )
        for r in sorted(records, key=lambda x: x["do_key"])
    ]
    return hashlib.sha1(json.dumps(payload, default=str, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Reader (SELECT only, bounded, cached, time-limited, failure isolated)
# ---------------------------------------------------------------------------

_ORDER_COLUMNS = (
    "do_key", "created_at", "snapshot_json", "vehicle_number", "loading_date", "plan_id",
    "plan_version", "display_do_id", "is_restored", "restored_at",
)
_STATE_COLUMNS = (
    "do_key", "material_identity", "batch_id", "so_no", "so_item", "original_weight", "original_bin",
    "state", "released_at", "released_by", "release_reason", "updated_at",
)


class CreatedDoReader:
    """Reads Created DOs from the existing Dispatch store without writing to it."""

    def __init__(self, db_path_provider: Callable[[], str]):
        self._db_path_provider = db_path_provider
        self._lock = threading.Lock()
        self._cache: Optional[Dict[str, Any]] = None
        self._worker: Optional[threading.Thread] = None
        self._worker_started = 0.0

    # ----- public -----------------------------------------------------
    def load(self, force: bool = False) -> Dict[str, Any]:
        """Return ``{"ok", "records", "signature", "error", ...}``; never raises."""
        now = time.monotonic()
        with self._lock:
            cached = self._cache
            if cached is not None and not force:
                ttl = CACHE_SECONDS if cached.get("ok") else FAILURE_CACHE_SECONDS
                if now - cached["at"] < ttl:
                    return cached
            worker = self._worker
            if worker is not None and worker.is_alive():
                # A read is already running (possibly hung). Do not stack readers and
                # do not make every dashboard refresh wait the full timeout again.
                if now - self._worker_started > READ_TIMEOUT_SECONDS:
                    return self._unavailable("Created DO read is still running (timed out)")
            else:
                worker = threading.Thread(target=self._run_read, name="vs-created-do-read", daemon=True)
                self._worker = worker
                self._worker_started = now
                worker.start()
        worker.join(READ_TIMEOUT_SECONDS)
        with self._lock:
            if self._cache is not None and self._cache["at"] >= self._worker_started:
                return self._cache
        return self._unavailable("Created DO read timed out")

    # ----- internals ---------------------------------------------------
    @staticmethod
    def _unavailable(message: str) -> Dict[str, Any]:
        return {
            "ok": False, "state": UNAVAILABLE, "records": [], "signature": "UNAVAILABLE",
            "error": message, "at": time.monotonic(), "row_count": 0, "elapsed_ms": 0,
            "lookback_days": LOOKBACK_DAYS,
        }

    def _run_read(self) -> None:
        started = time.monotonic()
        try:
            records = self._read_once()
            result = {
                "ok": True, "state": "OK", "records": records, "signature": _signature(records),
                "error": "", "at": time.monotonic(), "row_count": len(records),
                "elapsed_ms": int((time.monotonic() - started) * 1000), "lookback_days": LOOKBACK_DAYS,
            }
        except Exception as exc:  # never leak credentials/DSN: only the class and a short message
            LOG.warning("Vehicle Sequencing: Created DO read failed (%s): %s", type(exc).__name__, str(exc)[:200])
            result = self._unavailable(f"{type(exc).__name__}: Created DO store could not be read")
        with self._lock:
            self._cache = result

    def _read_once(self) -> List[Dict[str, Any]]:
        # Same compatibility layer and same location rule Dispatch uses.
        import yard_pg_db as db_layer  # noqa: WPS433 (lazy on purpose)

        db_path = self._db_path_provider()
        cutoff = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)).replace(microsecond=0).isoformat()
        con = db_layer.connect(db_path, timeout=20)
        try:
            con.row_factory = db_layer.Row
            with con:
                order_rows = con.execute(
                    "SELECT do_key,created_at,snapshot_json,vehicle_number,loading_date,plan_id,"
                    "plan_version,display_do_id,COALESCE(is_restored,0) AS is_restored,restored_at "
                    "FROM dispatch_created_orders WHERE created_at >= ? "
                    f"ORDER BY created_at DESC LIMIT {int(MAX_ROWS)}",
                    (cutoff,),
                ).fetchall()
                # Only explicit RELEASED rows matter: a missing row means ACTIVE (older DOs).
                state_rows = con.execute(
                    "SELECT do_key,material_identity,batch_id,so_no,so_item,original_weight,original_bin,"
                    "state,released_at,released_by,release_reason,updated_at "
                    "FROM dispatch_created_order_batch_state "
                    "WHERE UPPER(COALESCE(state,''))='RELEASED' AND do_key IN "
                    "(SELECT do_key FROM dispatch_created_orders WHERE created_at >= ?)",
                    (cutoff,),
                ).fetchall()
        finally:
            try:
                con.close()
            except Exception:
                pass

        released: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for row in state_rows:
            data = _row_to_dict(row, _STATE_COLUMNS)
            key = (_s(data.get("do_key")), _s(data.get("material_identity")).upper())
            if key[0] and key[1]:
                released[key] = data
        records: List[Dict[str, Any]] = []
        for row in order_rows:
            normalised = normalise_record(_row_to_dict(row, _ORDER_COLUMNS), released)
            if normalised is not None:
                records.append(normalised)
        return records


def dispatch_state_db_path(app: Any) -> str:
    """Resolve the Dispatch state DB location exactly like ``dispatch._created_db_path``
    (minus its directory creation: this module must not create anything)."""
    configured = _s(os.environ.get("DISPATCH_STATE_DB_PATH"))
    if configured:
        return configured
    instance_path = _s(getattr(app, "instance_path", "")) or os.path.join(os.path.dirname(os.path.abspath(__file__)), "instance")
    return os.path.join(instance_path, "dispatch_state.sqlite3")


# ---------------------------------------------------------------------------
# Journey <-> Created DO matching (pure, in-memory)
# ---------------------------------------------------------------------------

def _so_evidence(journey: Dict[str, Any], rec: Dict[str, Any]) -> str:
    """EXACT / PARTIAL / UNKNOWN / MISMATCH between Gate SO(/Item) lines and the DO.

    A multi-SO DO is allowed to be represented by only some of its SOs in the Gate
    feed (PARTIAL).  Only a Gate SO (or SO/Item) that the DO does not contain is a
    contradiction.
    """
    gate_sos: Set[str] = journey["gate_sos"]
    if not gate_sos:
        return "UNKNOWN"
    if not gate_sos <= rec["so_set"]:
        return "MISMATCH"
    for so, item in journey["gate_pairs"]:
        known_items = rec["so_by_so"].get(so) or set()
        if item and known_items and item not in known_items:
            return "MISMATCH"
    if journey["gate_pairs_complete"] and journey["gate_pairs"] == rec["so_pairs"]:
        return "EXACT"
    return "PARTIAL"


def _time_check(journey: Dict[str, Any], rec: Dict[str, Any]) -> Tuple[str, Optional[float]]:
    gate_dt: Optional[datetime] = journey.get("gate_dt")
    created = rec.get("created_at")
    if gate_dt is None or created is None:
        return "NO_TIME", None
    gate_ist = gate_dt.astimezone(IST_TZ)
    if gate_ist.hour == 0 and gate_ist.minute == 0 and gate_ist.second == 0:
        # Gate time missing in the source (date only): the whole Gate day is the evidence,
        # so a DO created earlier that same day is not "after" the entry.
        gate_dt = gate_dt + timedelta(hours=23, minutes=59)
    lead_hours = (gate_dt - created).total_seconds() / 3600.0
    if lead_hours < -(CLOCK_GRACE_MINUTES / 60.0):
        return "AFTER_GATE", lead_hours
    if lead_hours > MAX_LEAD_HOURS:
        return "TOO_OLD", lead_hours
    loading_date = rec.get("loading_date")
    if loading_date is not None:
        gate_date = gate_dt.astimezone(IST_TZ).date()
        if abs((gate_date - loading_date).days) > LOADING_DATE_TOLERANCE_DAYS:
            return "LOADING_DATE", lead_hours
    return "OK", lead_hours


def _brief(rec: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "created_do_id": rec["display_do_id"], "created_do_key": rec["do_key"],
        "vehicle_number": rec["vehicle_number"], "loading_date": rec["loading_date"].isoformat() if rec["loading_date"] else "",
        "created_at": rec["created_at_iso"],
    }


def match_journeys(
    journeys: Sequence[Dict[str, Any]],
    records: Sequence[Dict[str, Any]],
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Associate Created DOs with Gate journeys.  Never guesses.

    ``journeys`` items: vehicle_key, vehicle_norm, status, gate_dt (aware | None),
    gate_pairs {(so,item)}, gate_sos {so}, gate_pairs_complete.
    """
    now = now or datetime.now(timezone.utc)
    active = [r for r in records if not r["is_restored"]]
    restored = [r for r in records if r["is_restored"]]
    active_by_vehicle: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    restored_by_vehicle: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in active:
        if r["vehicle_norm"]:
            active_by_vehicle[r["vehicle_norm"]].append(r)
    for r in restored:
        if r["vehicle_norm"]:
            restored_by_vehicle[r["vehicle_norm"]].append(r)

    journeys_by_vehicle: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for j in journeys:
        if j["vehicle_norm"]:
            journeys_by_vehicle[j["vehicle_norm"]].append(j)

    assigned: Dict[str, str] = {}      # do_key -> vehicle_key (LINKED)
    ambiguous: Dict[str, str] = {}     # do_key -> vehicle_key (MULTIPLE)
    review_ref: Dict[str, Dict[str, Any]] = {}  # do_key -> note for awaiting list
    result: Dict[str, Dict[str, Any]] = {}
    notlinked: List[Dict[str, Any]] = []

    def _sorted(js: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return sorted(js, key=lambda j: (j.get("gate_dt") is None, j.get("gate_dt") or now, j["vehicle_key"]))

    for vnorm, js in journeys_by_vehicle.items():
        ordered = _sorted(js)
        dos = active_by_vehicle.get(vnorm, [])
        if not dos:
            notlinked.extend(ordered)
            continue
        for idx, journey in enumerate(ordered):
            elig: Dict[str, Tuple[str, Optional[float], str]] = {}
            for rec in dos:
                t_state, lead = _time_check(journey, rec)
                elig[rec["do_key"]] = (t_state, lead, _so_evidence(journey, rec))
            cands = [
                rec for rec in dos
                if rec["do_key"] not in assigned and rec["do_key"] not in ambiguous
                and elig[rec["do_key"]][0] == "OK" and elig[rec["do_key"]][2] != "MISMATCH"
            ]
            # A DO whose SO evidence is only UNKNOWN for this journey is left for a later
            # journey of the same vehicle that actually shows its SO/Items.
            deferred = []
            for rec in cands:
                if elig[rec["do_key"]][2] != "UNKNOWN":
                    continue
                for later in ordered[idx + 1:]:
                    t2, _ = _time_check(later, rec)
                    if t2 == "OK" and _so_evidence(later, rec) in {"EXACT", "PARTIAL"}:
                        deferred.append(rec["do_key"])
                        break
            cands = [rec for rec in cands if rec["do_key"] not in deferred]
            if len(cands) > 1 and journey["gate_sos"]:
                exact = [rec for rec in cands if elig[rec["do_key"]][2] == "EXACT"]
                if len(exact) == 1:
                    cands = exact
            if len(cands) == 1:
                rec = cands[0]
                t_state, lead, evidence = elig[rec["do_key"]]
                assigned[rec["do_key"]] = journey["vehicle_key"]
                basis = ["Vehicle number matches"]
                if lead is not None:
                    basis.append(f"DO created {max(0.0, lead):.1f} h before Gate Entry")
                basis.append("Loading date compatible" if rec["loading_date"] else "Loading date not recorded in DO")
                basis.append({
                    "EXACT": "Gate SO/Item lines match the DO exactly",
                    "PARTIAL": "Gate SO/Item lines are consistent with the DO (DO may contain more SOs)",
                    "UNKNOWN": "Gate SO/Item not available — matched on vehicle number and timing only",
                }.get(evidence, ""))
                result[journey["vehicle_key"]] = {
                    "status": LINKED, "issue": "", "detail": "", "record": rec, "so_evidence": evidence,
                    "basis": [b for b in basis if b], "candidates": [_brief(rec)],
                }
            elif len(cands) > 1:
                for rec in cands:
                    ambiguous[rec["do_key"]] = journey["vehicle_key"]
                result[journey["vehicle_key"]] = {
                    "status": MULTIPLE, "issue": "MULTIPLE_DOS",
                    "detail": "More than one active Created DO fits this vehicle and Gate Entry: "
                              + ", ".join(rec["display_do_id"] for rec in cands) + ". None was chosen automatically.",
                    "record": None, "so_evidence": "", "basis": [], "candidates": [_brief(rec) for rec in cands],
                }
            else:
                notlinked.append(journey)
                journey["_elig"] = elig  # keep diagnostics for the status derivation below

    # ----- derive status for journeys without a LINKED/MULTIPLE result -----
    unlinked_dos = lambda: [r for r in active if r["do_key"] not in assigned and r["do_key"] not in ambiguous]  # noqa: E731
    for journey in notlinked:
        vk = journey["vehicle_key"]
        if vk in result:
            continue
        stage = journey.get("status")
        vnorm = journey["vehicle_norm"]
        dos = active_by_vehicle.get(vnorm, [])
        elig = journey.pop("_elig", None) or {}
        free = [r for r in dos if r["do_key"] not in assigned and r["do_key"] not in ambiguous]
        so_bad = [r for r in free if elig.get(r["do_key"], ("", None, ""))[0] == "OK" and elig[r["do_key"]][2] == "MISMATCH"]
        if so_bad:
            rec = so_bad[0]
            result[vk] = {
                "status": REVIEW, "issue": "SO_ITEM_MISMATCH",
                "detail": f"Created DO {rec['display_do_id']} for this vehicle lists SO/Item "
                          f"{', '.join(rec['so_items']) or '—'}, which does not agree with the SO/Item lines in the Gate Entry. It was not linked.",
                "record": None, "so_evidence": "MISMATCH", "basis": [], "candidates": [_brief(r) for r in so_bad],
            }
            for r in so_bad:
                review_ref[r["do_key"]] = {"vehicle_key": vk, "note": "A Gate Entry for this vehicle exists but its SO/Items disagree with this DO."}
            continue
        rst = [
            r for r in restored_by_vehicle.get(vnorm, [])
            if _time_check(journey, r)[0] == "OK" and _so_evidence(journey, r) != "MISMATCH"
        ]
        if rst:
            rec = sorted(rst, key=lambda r: r["restored_at"] or r["created_at"] or now, reverse=True)[0]
            result[vk] = {
                "status": RESTORED, "issue": "DO_RESTORED",
                "detail": f"Created DO {rec['display_do_id']} was restored in Dispatch"
                          + (f" at {rec['restored_at_iso']}" if rec["restored_at_iso"] else "")
                          + ". It is no longer an approved loading assignment.",
                "record": None, "so_evidence": "", "basis": [], "candidates": [_brief(rec)],
            }
            result[vk]["restored_do"] = _brief(rec)
            continue
        timing = [
            r for r in free
            if elig.get(r["do_key"], ("", None, ""))[0] in {"AFTER_GATE", "LOADING_DATE", "NO_TIME"}
            and elig[r["do_key"]][2] != "MISMATCH"
        ]
        if timing and stage in {"I", "T"}:
            rec = timing[0]
            code = elig[rec["do_key"]][0]
            reason = {
                "AFTER_GATE": "was created after this Gate Entry",
                "LOADING_DATE": "has a loading date that is not compatible with this Gate Entry",
                "NO_TIME": "cannot be timed against this Gate Entry (date/time missing)",
            }[code]
            result[vk] = {
                "status": REVIEW, "issue": "DO_TIMING",
                "detail": f"Created DO {rec['display_do_id']} for this vehicle {reason}. It was not linked automatically.",
                "record": None, "so_evidence": "", "basis": [], "candidates": [_brief(r) for r in timing],
            }
            for r in timing:
                review_ref[r["do_key"]] = {"vehicle_key": vk, "note": f"A Gate Entry for this vehicle exists but this DO {reason}."}
            continue
        result[vk] = {
            "status": NOT_FOUND, "issue": "DO_NOT_FOUND", "detail": "No active Created DO matches this vehicle and Gate Entry.",
            "record": None, "so_evidence": "", "basis": [], "candidates": [],
        }

    # ----- Vehicle Number Mismatch: only when the SO/Items identify exactly one DO and one journey -----
    free_dos = unlinked_dos()
    claims: Dict[str, List[str]] = defaultdict(list)  # do_key -> journeys whose SO/Items equal the DO's
    journey_by_key = {j["vehicle_key"]: j for j in journeys}
    for vk, link in result.items():
        if link["status"] != NOT_FOUND:
            continue
        j = journey_by_key.get(vk) or {}
        if j.get("status") not in {"I", "T"} or not j.get("gate_pairs") or not j.get("gate_pairs_complete"):
            continue
        for rec in free_dos:
            if rec["vehicle_norm"] == j["vehicle_norm"]:
                continue
            if _time_check(j, rec)[0] == "OK" and _so_evidence(j, rec) == "EXACT":
                claims[rec["do_key"]].append(vk)
    do_by_key = {r["do_key"]: r for r in active}
    journey_claims: Dict[str, List[str]] = defaultdict(list)
    for do_key, vks in claims.items():
        for vk in vks:
            journey_claims[vk].append(do_key)
    for do_key, vks in claims.items():
        if len(vks) != 1 or len(journey_claims[vks[0]]) != 1:
            continue
        vk, rec = vks[0], do_by_key[do_key]
        j = journey_by_key[vk]
        result[vk] = {
            "status": REVIEW, "issue": "VEHICLE_MISMATCH",
            "detail": f"Created DO {rec['display_do_id']} (vehicle {rec['vehicle_number'] or '—'}) has exactly the same SO/Items as this "
                      f"Gate Entry (vehicle {j.get('vehicle_no') or '—'}), but the vehicle numbers differ. Verify before loading; it was not linked.",
            "record": None, "so_evidence": "EXACT", "basis": [], "candidates": [_brief(rec)],
        }
        review_ref[do_key] = {"vehicle_key": vk, "note": f"Gate Entry vehicle {j.get('vehicle_no') or '—'} has identical SO/Items but a different vehicle number."}

    awaiting: List[Dict[str, Any]] = []
    stale = 0
    for rec in sorted(unlinked_dos(), key=lambda r: (r["loading_date"] or date.max, r["created_at"] or now)):
        age_hours = ((now - rec["created_at"]).total_seconds() / 3600.0) if rec["created_at"] else 0.0
        today_ist = now.astimezone(IST_TZ).date()
        if age_hours > AWAITING_MAX_AGE_HOURS and not (rec["loading_date"] and rec["loading_date"] >= today_ist):
            stale += 1
            continue
        awaiting.append({"record": rec, "review": review_ref.get(rec["do_key"])})

    stats = {
        "linked": sum(1 for x in result.values() if x["status"] == LINKED),
        "multiple": sum(1 for x in result.values() if x["status"] == MULTIPLE),
        "review": sum(1 for x in result.values() if x["status"] == REVIEW),
        "restored": sum(1 for x in result.values() if x["status"] == RESTORED),
        "not_found": sum(1 for x in result.values() if x["status"] == NOT_FOUND),
        "awaiting": len(awaiting), "awaiting_stale_hidden": stale, "records_in_window": len(records),
    }
    return {"by_vehicle": result, "awaiting": awaiting, "stats": stats}


# ---------------------------------------------------------------------------
# Exact batch resolution against the live material sheet
# ---------------------------------------------------------------------------

def build_material_index(material_rows: Iterable[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Index live rows by Batch / PK_Mat_batch once per snapshot (not per vehicle)."""
    index: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    seen: Set[Tuple[Any, ...]] = set()
    for row in material_rows or []:
        fingerprint = tuple(row.get(k) for k in (
            "so_no", "so_item", "pk_mat_batch", "batch", "material_number", "batch_storage_bin", "qty", "status", "slocation",
        ))
        if fingerprint in seen:
            continue  # repeated SAP rows of the same physical state
        seen.add(fingerprint)
        keys = {cmp_batch(row.get("batch")), cmp_batch(row.get("pk_mat_batch"))}
        for key in keys:
            if key:
                index[key].append(row)
    return index


def resolve_item(item: Dict[str, Any], index: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    """Find the ONE live row for a DO batch, or say exactly why not.

    IDENTITY  Batch + SO + Item + Bin + Weight all agree (Dispatch identity).
    MOVED     Same Batch/SO/Item/Weight, different bin (physical movement after DO creation).
    CHANGED   Same Batch/SO/Item but a different weight - needs review, never silently accepted.
    AMBIGUOUS More than one candidate - never guessed.
    MISSING   Not present in the live sheet.
    """
    candidates = [
        row for row in index.get(cmp_batch(item["batch"]), [])
        if (not item["so_cmp"] or row.get("so_no") == item["so_cmp"])
        and (not item["item_cmp"] or row.get("so_item") == item["item_cmp"])
    ]
    if not candidates:
        return {"match": "MISSING", "row": None, "candidate_count": 0}
    weight_ok = [r for r in candidates if abs(float(r.get("qty") or 0.0) - item["weight"]) <= WEIGHT_MATCH_TOLERANCE]
    exact = [r for r in weight_ok if cmp_bin(r.get("batch_storage_bin")) == cmp_bin(item["original_bin"])]
    if len(exact) == 1:
        return {"match": "IDENTITY", "row": exact[0], "candidate_count": 1}
    if len(exact) > 1:
        return {"match": "AMBIGUOUS", "row": None, "candidate_count": len(exact)}
    if len(weight_ok) == 1:
        return {"match": "MOVED", "row": weight_ok[0], "candidate_count": 1}
    if len(weight_ok) > 1:
        return {"match": "AMBIGUOUS", "row": None, "candidate_count": len(weight_ok)}
    if len(candidates) == 1:
        return {"match": "CHANGED", "row": candidates[0], "candidate_count": 1}
    return {"match": "AMBIGUOUS", "row": None, "candidate_count": len(candidates)}


def finishing_verification(rec: Dict[str, Any], active_batches: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Compare LIVE bins with the DO's single target bin.  Evidence only - no timestamps invented."""
    target = cmp_bin(rec.get("target_bin"))
    total = len(active_batches)
    if not total:
        return {"status": "UNVERIFIED", "detail": "No active batch to verify.", "total": 0, "at_target": 0, "pending": 0, "unknown": 0}
    if not target:
        return {"status": "UNVERIFIED", "detail": "The DO has no target loading bin recorded.", "total": total, "at_target": 0, "pending": 0, "unknown": total}
    at_target = pending = unknown = 0
    for batch in active_batches:
        live_bin = cmp_bin(batch.get("current_bin"))
        if batch.get("match") in {"MISSING", "AMBIGUOUS"} or not live_bin:
            unknown += 1
        elif live_bin == target:
            at_target += 1
        else:
            pending += 1
    if unknown:
        status, detail = "UNVERIFIED", f"{unknown} of {total} batch(es) cannot be located in live data; movement to {rec.get('target_bin')} is unverified."
    elif pending:
        status = "PENDING"
        detail = f"{at_target} of {total} batch(es) are in target bin {rec.get('target_bin')}; {pending} still elsewhere."
    elif rec.get("consolidation_required"):
        status, detail = "APPEARS_COMPLETE", f"All {total} batch(es) are currently in target bin {rec.get('target_bin')} (live bin evidence only)."
    else:
        status, detail = "NOT_REQUIRED", f"One-bin load: all {total} batch(es) are in {rec.get('target_bin')}."
    return {"status": status, "detail": detail, "total": total, "at_target": at_target, "pending": pending, "unknown": unknown}
