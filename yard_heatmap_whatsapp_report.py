"""Automated clickable Yard Heatmap PDF report for Plate Mill Yard Management.

This module deliberately reads only the already-published Dashboard V2 PostgreSQL
snapshot.  It does not fetch Google Sheets, rebuild Dashboard V2, write inventory,
or handle Flask requests.  It can be imported safely by ``app.py`` and can also be
run directly for a PDF-only or explicitly requested WhatsApp test.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import mimetypes
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

try:
    from sqlalchemy import create_engine, text
except ImportError:  # Allows --self-test/PDF renderer validation without a DB client installed.
    create_engine = None
    text = None


LOG = logging.getLogger("yard.heatmap_whatsapp_report")
IST = ZoneInfo("Asia/Kolkata")
ALLOWED_BAYS = ("EF", "AC", "DE", "CD", "CTL", "BWP")
SHIFT_TIMES = (("A", 5, 45), ("B", 13, 45), ("C", 21, 45))
STATE_TERMINAL = {"QUEUED", "FAILED", "REVIEW_REQUIRED"}


class ReportError(RuntimeError):
    """A report-specific failure that must never take down the Yard application."""


class SnapshotUnavailable(ReportError):
    """Dashboard V2 is absent, stale, or between two valid committed versions."""


def _clean(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).replace("\u00a0", " ").strip().split())


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    return _clean(value).lower() in {"1", "true", "yes", "y", "on"}


def _now_ist() -> datetime:
    return datetime.now(IST)


def _iso_now() -> str:
    return _now_ist().replace(microsecond=0).isoformat()


def _parse_datetime(value: Any) -> datetime | None:
    raw = _clean(value)
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST)
        return parsed.astimezone(IST)
    except ValueError:
        pass
    for pattern in (
        "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
        "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d-%m-%Y",
        "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
    ):
        try:
            return datetime.strptime(raw, pattern).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def _fmt_tons(value: Any, digits: int = 2) -> str:
    return f"{_as_float(value):,.{digits}f} T"


def _fmt_age(value: Any) -> str:
    if value in (None, ""):
        return "Age unknown"
    return f"{_as_float(value):.1f} d"


def _safe_filename(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._") or "report"


def _bin_destination(bin_code: str) -> str:
    digest = hashlib.sha1(_clean(bin_code).upper().encode("utf-8")).hexdigest()
    return f"bin_{digest}"


def _mix_hex(hex_a: str, hex_b: str, amount_a: float) -> str:
    """Equivalent fixed-print approximation of CSS color-mix(in srgb,...)."""
    a = hex_a.lstrip("#")
    b = hex_b.lstrip("#")
    rgb_a = tuple(int(a[n:n + 2], 16) for n in (0, 2, 4))
    rgb_b = tuple(int(b[n:n + 2], 16) for n in (0, 2, 4))
    mixed = tuple(round(channel_a * amount_a + channel_b * (1.0 - amount_a)) for channel_a, channel_b in zip(rgb_a, rgb_b))
    return "#" + "".join(f"{channel:02X}" for channel in mixed)


@dataclass(frozen=True)
class ReportConfig:
    root_dir: Path
    report_dir: Path
    state_db_path: Path
    logo_path: Path | None
    whatsapp_enabled: bool
    gateway_url: str
    gateway_api_key: str
    group_alias: str
    source_max_age_seconds: int
    snapshot_wait_seconds: int
    snapshot_poll_seconds: float
    gateway_timeout_seconds: int
    max_pdf_bytes: int
    validate_links: bool
    retention_days: int

    @classmethod
    def from_environment(cls, app_root: str | os.PathLike[str] | None = None) -> "ReportConfig":
        root = Path(app_root or os.getenv("YARD_HEATMAP_APP_ROOT") or Path(__file__).resolve().parent).resolve()
        report_dir = Path(os.getenv("YARD_HEATMAP_REPORT_DIR") or (root / "reports" / "yard_heatmap_whatsapp")).resolve()
        state_db = Path(os.getenv("YARD_HEATMAP_STATE_DB_PATH") or (report_dir / "yard_heatmap_schedule.sqlite3")).resolve()
        configured_logo = _clean(os.getenv("YARD_HEATMAP_LOGO_PATH"))
        default_logo = root / "static" / "jindal-logo.png"
        logo = Path(configured_logo).resolve() if configured_logo else (default_logo if default_logo.is_file() else None)
        enabled_raw = os.getenv("YARD_HEATMAP_WHATSAPP_ENABLED", "1")
        max_mb = _as_float(os.getenv("YARD_HEATMAP_MAX_PDF_MB"), 0.0)
        return cls(
            root_dir=root,
            report_dir=report_dir,
            state_db_path=state_db,
            logo_path=logo if logo and logo.is_file() else None,
            whatsapp_enabled=_as_bool(enabled_raw, True),
            gateway_url=_clean(os.getenv("WHATSAPP_GATEWAY_URL")).rstrip("/"),
            gateway_api_key=_clean(os.getenv("YARD_HEATMAP_GATEWAY_API_KEY")) or _clean(os.getenv("WHATSAPP_GATEWAY_API_KEY")),
            group_alias=(_clean(os.getenv("YARD_HEATMAP_GROUP_ALIAS", "YARD_MANAGEMENT")) or "YARD_MANAGEMENT").upper(),
            source_max_age_seconds=max(30, _as_int(os.getenv("YARD_HEATMAP_MAX_SOURCE_AGE_SECONDS"), 900)),
            snapshot_wait_seconds=max(0, _as_int(os.getenv("YARD_HEATMAP_SNAPSHOT_WAIT_SECONDS"), 90)),
            snapshot_poll_seconds=max(1.0, _as_float(os.getenv("YARD_HEATMAP_SNAPSHOT_POLL_SECONDS"), 5.0)),
            gateway_timeout_seconds=max(15, _as_int(os.getenv("YARD_HEATMAP_GATEWAY_TIMEOUT_SECONDS"), 60)),
            max_pdf_bytes=max(0, int(max_mb * 1024 * 1024)),
            validate_links=_as_bool(os.getenv("YARD_HEATMAP_VALIDATE_PDF_LINKS", "1"), True),
            retention_days=max(0, _as_int(os.getenv("YARD_HEATMAP_RETENTION_DAYS"), 0)),
        )


@dataclass
class DashboardSnapshot:
    payload: dict[str, Any]
    meta: dict[str, Any]
    source: dict[str, Any]
    detail_rows_by_bin: dict[str, list[dict[str, Any]]]
    captured_at: datetime

    @property
    def bins(self) -> list[dict[str, Any]]:
        return list(self.payload.get("bins") or [])


def _table_exists(connection: Any, name: str) -> bool:
    row = connection.execute(
        text(
            """
            SELECT 1 FROM information_schema.tables
            WHERE table_schema='public' AND table_name=:name
            LIMIT 1
            """
        ),
        {"name": name},
    ).first()
    return row is not None


def _snapshot_error(message: str) -> SnapshotUnavailable:
    return SnapshotUnavailable("Dashboard V2 snapshot is not ready: " + message)


def _read_snapshot_once(engine: Any, config: ReportConfig) -> DashboardSnapshot:
    """Read metadata, source state and all material details in one PG MVCC snapshot."""
    if text is None:
        raise ReportError("SQLAlchemy is required to read the prepared PostgreSQL Dashboard V2 snapshot.")
    connection = engine.connect().execution_options(isolation_level="REPEATABLE READ")
    transaction = connection.begin()
    try:
        # The report never writes the PostgreSQL inventory database.  This also
        # makes an accidental write from future edits fail inside this transaction.
        connection.execute(text("SET TRANSACTION READ ONLY"))
        required = ("dashboard_v2_meta", "dashboard_v2_items", "google_sheet_sync_state")
        absent = [name for name in required if not _table_exists(connection, name)]
        if absent:
            raise _snapshot_error("missing table(s): " + ", ".join(absent))

        meta_row = connection.execute(
            text(
                """
                SELECT source_version,source_rows,source_imported_at,built_at,payload_json,build_error
                FROM dashboard_v2_meta WHERE id=1
                """
            )
        ).mappings().first()
        if not meta_row:
            raise _snapshot_error("dashboard_v2_meta has no published row")
        meta = dict(meta_row)
        if _clean(meta.get("build_error")):
            raise _snapshot_error("dashboard build error: " + _clean(meta.get("build_error"))[:500])
        if _parse_datetime(meta.get("built_at")) is None:
            raise _snapshot_error("dashboard build timestamp is unavailable or invalid")
        try:
            payload = json.loads(meta.get("payload_json") or "{}")
        except (TypeError, ValueError) as exc:
            raise _snapshot_error("invalid dashboard payload JSON: " + str(exc)) from exc
        if not isinstance(payload, dict):
            raise _snapshot_error("dashboard payload is not an object")
        bins = payload.get("bins")
        if not isinstance(bins, list) or not bins:
            raise _snapshot_error("dashboard payload has no populated bins")
        thresholds = ((payload.get("aging") or {}).get("thresholds") or {}).get("fg") or {}
        watch, aging, critical = thresholds.get("watch"), thresholds.get("aging"), thresholds.get("critical")
        if any(value in (None, "") for value in (watch, aging, critical)):
            raise _snapshot_error("dashboard payload is missing effective FG aging thresholds")
        if not (0 < _as_float(watch) <= _as_float(aging) <= _as_float(critical)):
            raise _snapshot_error("dashboard payload has invalid effective FG aging thresholds")

        source_row = connection.execute(
            text(
                """
                SELECT source_version,row_count,imported_at,fetched_at,last_error
                FROM google_sheet_sync_state WHERE id=1
                """
            )
        ).mappings().first()
        if not source_row:
            raise _snapshot_error("Google Sheet synchronization state is unavailable")
        source = dict(source_row)
        if _clean(source.get("last_error")):
            raise _snapshot_error("Google Sheet synchronization error: " + _clean(source.get("last_error"))[:500])

        source_version = _as_int(source.get("source_version"))
        meta_version = _as_int(meta.get("source_version"))
        payload_version = _as_int((payload.get("meta") or {}).get("source_version"))
        if not source_version or source_version != meta_version or payload_version != meta_version:
            raise _snapshot_error(
                f"source version mismatch (source={source_version}, dashboard={meta_version}, payload={payload_version})"
            )
        if _as_int(meta.get("source_rows")) and _as_int(source.get("row_count")) != _as_int(meta.get("source_rows")):
            raise _snapshot_error(
                f"source row mismatch (source={_as_int(source.get('row_count'))}, dashboard={_as_int(meta.get('source_rows'))})"
            )

        source_time = _parse_datetime(source.get("fetched_at") or source.get("imported_at"))
        if source_time is None:
            raise _snapshot_error("source freshness timestamp is unavailable")
        source_age = max(0.0, (_now_ist() - source_time).total_seconds())
        if source_age > config.source_max_age_seconds:
            raise _snapshot_error(
                f"source is {source_age:.0f}s old; limit is {config.source_max_age_seconds}s"
            )

        expected_bins: dict[str, dict[str, Any]] = {}
        for raw_bin in bins:
            if not isinstance(raw_bin, Mapping):
                raise _snapshot_error("payload contains an invalid bin entry")
            item = dict(raw_bin)
            code = _clean(item.get("bin")).upper().replace(" ", "")
            bay = _clean(item.get("bay")).upper()
            if not code or bay not in ALLOWED_BAYS:
                raise _snapshot_error(f"payload has invalid populated bin: {code or '(blank)'} / {bay or '(blank)'}")
            if code in expected_bins:
                raise _snapshot_error(f"payload contains duplicate bin {code}")
            item["bin"] = code
            item["bay"] = bay
            expected_bins[code] = item

        codes = list(expected_bins)
        detail_rows = connection.execute(
            text(
                """
                SELECT material_key,batch,pk_mat_batch,material_number,item_type,qty,pieces,bin_code,bin_family,
                       slocation,material_status,category,special_category,customer,customer_city,so_no,so_item,
                       fi_status,sbu_status,dispatch_mode,grade,length,width,thickness,source_entry_at,
                       status_started_at,source_row_no,age_days,reserved,allowed_primary_bin,is_ayrd
                FROM dashboard_v2_items
                WHERE bin_code = ANY(:bin_codes)
                ORDER BY bin_code, COALESCE(age_days,-1) DESC, qty DESC, batch, material_key
                """
            ),
            {"bin_codes": codes},
        ).mappings().all()

        # Reconcile the exact normal/in-scope population used by the Dashboard
        # payload.  Detail sections include every current row in a displayed bin,
        # including a rare special row, but heatmap totals must match exactly.
        normal_rows = connection.execute(
            text(
                """
                SELECT bin_code,qty
                FROM dashboard_v2_items
                WHERE bin_code = ANY(:bin_codes)
                  AND allowed_primary_bin=1
                  AND COALESCE(special_category,'')=''
                  AND COALESCE(is_ayrd,0)=0
                """
            ),
            {"bin_codes": codes},
        ).mappings().all()
        normal_count: dict[str, int] = defaultdict(int)
        normal_weight: dict[str, float] = defaultdict(float)
        for row in normal_rows:
            code = _clean(row.get("bin_code")).upper().replace(" ", "")
            normal_count[code] += 1
            normal_weight[code] += _as_float(row.get("qty"))
        tolerance = max(0.001, _as_float(os.getenv("YARD_HEATMAP_RECONCILIATION_TOLERANCE_T"), 0.01))
        for code, item in expected_bins.items():
            if normal_count.get(code, 0) != _as_int(item.get("count")):
                raise _snapshot_error(
                    f"item reconciliation failed for {code}: payload={_as_int(item.get('count'))}, rows={normal_count.get(code, 0)}"
                )
            if abs(normal_weight.get(code, 0.0) - _as_float(item.get("weight"))) > tolerance:
                raise _snapshot_error(
                    f"weight reconciliation failed for {code}: payload={_as_float(item.get('weight')):.3f}, rows={normal_weight.get(code, 0.0):.3f}"
                )

        grouped: dict[str, list[dict[str, Any]]] = {code: [] for code in codes}
        for row in detail_rows:
            row_dict = dict(row)
            code = _clean(row_dict.get("bin_code")).upper().replace(" ", "")
            if code in grouped:
                grouped[code].append(row_dict)
        transaction.commit()
        return DashboardSnapshot(
            payload=payload,
            meta=meta,
            source=source,
            detail_rows_by_bin=grouped,
            captured_at=_now_ist(),
        )
    except Exception:
        transaction.rollback()
        raise
    finally:
        connection.close()


def wait_for_valid_snapshot(engine: Any, config: ReportConfig) -> DashboardSnapshot:
    """Boundedly wait for Dashboard V2 to publish a source-consistent snapshot."""
    deadline = time.monotonic() + config.snapshot_wait_seconds
    last_error = "Dashboard snapshot has not been read"
    while True:
        try:
            snapshot = _read_snapshot_once(engine, config)
            LOG.info(
                "Yard heatmap snapshot accepted: source_version=%s bins=%s captured=%s",
                snapshot.meta.get("source_version"), len(snapshot.bins), snapshot.captured_at.isoformat(),
            )
            return snapshot
        except SnapshotUnavailable as exc:
            last_error = str(exc)
        except Exception as exc:  # database transport and unexpected read failures
            last_error = f"unable to read Dashboard V2: {exc}"
            LOG.exception("Yard heatmap snapshot read failed")
        if time.monotonic() >= deadline:
            raise SnapshotUnavailable(last_error)
        time.sleep(config.snapshot_poll_seconds)


class SubmissionStore:
    """Small local, transactionally locked ledger for one Yard deployment.

    SQLite ``BEGIN IMMEDIATE`` serializes claims across all local Python
    processes using the same configured state file.  The stable Gateway
    idempotency key is a second, independent guard for any configured
    multi-host deployment.
    """

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._schema_lock = threading.Lock()
        self._schema_ready = False

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=30000")
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            with self._connect() as con:
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS yard_heatmap_report_submissions (
                        job_key TEXT PRIMARY KEY,
                        report_date TEXT NOT NULL,
                        shift TEXT NOT NULL,
                        status TEXT NOT NULL,
                        state_detail TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        claimed_by TEXT,
                        source_version TEXT,
                        source_fetched_at TEXT,
                        pdf_path TEXT,
                        pdf_bytes INTEGER,
                        gateway_message_id TEXT,
                        gateway_status TEXT,
                        gateway_response TEXT,
                        last_error TEXT,
                        attempts INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                con.execute(
                    "CREATE INDEX IF NOT EXISTS idx_yard_heatmap_submission_updated "
                    "ON yard_heatmap_report_submissions(updated_at DESC)"
                )
            self._schema_ready = True

    def claim_scheduled(self, job_key: str, report_date: str, shift: str) -> bool:
        self.ensure_schema()
        now = _iso_now()
        owner = f"{os.getpid()}:{uuid.uuid4().hex[:10]}"
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT status,updated_at FROM yard_heatmap_report_submissions WHERE job_key=?", (job_key,)
            ).fetchone()
            if row:
                status = _clean(row["status"]).upper()
                # A restart during any non-terminal state is uncertain.  It is
                # deliberately escalated instead of being silently resent.  An
                # already terminal state is likewise immutable for a scheduled run.
                if status not in STATE_TERMINAL:
                    con.execute(
                        """
                        UPDATE yard_heatmap_report_submissions
                        SET status='REVIEW_REQUIRED',state_detail='interrupted_previous_run',updated_at=?,
                            last_error=COALESCE(last_error,'Previous run may have reached the Gateway; check Gateway history before retrying.')
                        WHERE job_key=?
                        """,
                        (now, job_key),
                    )
                con.commit()
                return False
            con.execute(
                """
                INSERT INTO yard_heatmap_report_submissions(
                    job_key,report_date,shift,status,state_detail,created_at,updated_at,claimed_by,attempts
                ) VALUES(?,?,?,'PENDING','scheduled_claimed',?,?,?,1)
                """,
                (job_key, report_date, shift, now, now, owner),
            )
            con.commit()
            return True
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def update(self, job_key: str, status: str, *, detail: str = "", **fields: Any) -> None:
        self.ensure_schema()
        allowed = {
            "source_version", "source_fetched_at", "pdf_path", "pdf_bytes",
            "gateway_message_id", "gateway_status", "gateway_response", "last_error",
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        assignments = ["status=?", "state_detail=?", "updated_at=?"]
        values: list[Any] = [status, detail, _iso_now()]
        for key, value in updates.items():
            assignments.append(f"{key}=?")
            values.append(value)
        values.append(job_key)
        with self._connect() as con:
            con.execute(
                f"UPDATE yard_heatmap_report_submissions SET {', '.join(assignments)} WHERE job_key=?",
                values,
            )

    def recent(self, limit: int = 25) -> list[dict[str, Any]]:
        self.ensure_schema()
        with self._connect() as con:
            rows = con.execute(
                """
                SELECT job_key,report_date,shift,status,state_detail,updated_at,source_version,
                       pdf_path,gateway_message_id,gateway_status,last_error,attempts
                FROM yard_heatmap_report_submissions
                ORDER BY updated_at DESC LIMIT ?
                """,
                (max(1, min(limit, 200)),),
            ).fetchall()
        return [dict(row) for row in rows]

    def protected_pdf_paths(self) -> set[str]:
        """Every scheduled report remains protected from automatic deletion.

        A 202 only means queued and even a failed/uncertain report can be needed
        for investigation, so this deliberately protects every ledger-linked PDF.
        """
        self.ensure_schema()
        with self._connect() as con:
            rows = con.execute(
                "SELECT pdf_path FROM yard_heatmap_report_submissions WHERE COALESCE(pdf_path,'')<>''"
            ).fetchall()
        return {str(Path(row["pdf_path"]).resolve()) for row in rows if _clean(row["pdf_path"])}


def cleanup_untracked_reports(config: ReportConfig, store: SubmissionStore) -> int:
    """Apply optional retention only to untracked/manual PDFs.

    Scheduled reports, queued submissions and reports requiring review are never
    deleted by this module.  ``YARD_HEATMAP_RETENTION_DAYS=0`` (the default)
    disables all cleanup.
    """
    if config.retention_days <= 0 or not config.report_dir.is_dir():
        return 0
    cutoff = time.time() - config.retention_days * 86400
    protected = store.protected_pdf_paths()
    removed = 0
    for path in config.report_dir.glob("Yard_Heatmap_*.pdf"):
        try:
            resolved = str(path.resolve())
            if resolved not in protected and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            LOG.warning("Could not apply Yard Heatmap retention to %s", path, exc_info=True)
    if removed:
        LOG.info("Removed %s untracked Yard Heatmap PDF(s) under retention policy", removed)
    return removed


class YardHeatmapPDF:
    """ReportLab vector PDF renderer with internal named destinations."""

    PAGE_SIZE: tuple[float, float]

    def __init__(self, snapshot: DashboardSnapshot, config: ReportConfig):
        try:
            from reportlab.lib import colors
            from reportlab.lib.pagesizes import A3, landscape
            from reportlab.lib.units import mm
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont
            from reportlab.pdfgen import canvas
        except ImportError as exc:  # pragma: no cover - depends on production environment
            raise ReportError("ReportLab is required for Yard Heatmap PDF reporting.") from exc
        self.colors = colors
        self.mm = mm
        self.pdfmetrics = pdfmetrics
        self.TTFont = TTFont
        self.canvas_factory = canvas.Canvas
        self.PAGE_SIZE = landscape(A3)
        self.width, self.height = self.PAGE_SIZE
        self.snapshot = snapshot
        self.config = config
        self.c: Any = None
        self.font = "Helvetica"
        self.font_bold = "Helvetica-Bold"
        self.page_title = ""
        self._details_outline_started = False
        self._expected_link_count = len(snapshot.bins) * 4
        self._bin_by_code = {_clean(b.get("bin")).upper(): b for b in snapshot.bins}

        self.NAVY = self.colors.HexColor("#17365D")
        self.BRAND = self.colors.HexColor("#0047AB")
        self.BLUE = self.colors.HexColor("#3B82F6")
        self.ORANGE = self.colors.HexColor("#F59E0B")
        self.GREEN = self.colors.HexColor("#10B981")
        self.RED = self.colors.HexColor("#EF4444")
        self.TEXT = self.colors.HexColor("#1F2937")
        self.MUTED = self.colors.HexColor("#667085")
        self.GRID = self.colors.HexColor("#D6DEE8")
        self.LIGHT = self.colors.HexColor("#F6F8FB")
        self.WHITE = self.colors.white
        self.tile_colours = {
            "stock1": self.colors.HexColor(_mix_hex("#0047AB", "#FFFFFF", 0.06)),
            "stock2": self.colors.HexColor(_mix_hex("#0047AB", "#FFFFFF", 0.13)),
            "stock3": self.colors.HexColor(_mix_hex("#0047AB", "#FFFFFF", 0.22)),
            "stock4": self.colors.HexColor(_mix_hex("#0047AB", "#FFFFFF", 0.34)),
            "fg": self.colors.HexColor(_mix_hex("#10B981", "#FFFFFF", 0.18)),
            "wip": self.colors.HexColor(_mix_hex("#3B82F6", "#FFFFFF", 0.17)),
            "status_mixed": self.colors.HexColor(_mix_hex("#F59E0B", "#FFFFFF", 0.20)),
            "blank": self.colors.HexColor(_mix_hex("#667085", "#FFFFFF", 0.13)),
            "watch": self.colors.HexColor(_mix_hex("#F59E0B", "#FFFFFF", 0.13)),
            "aging": self.colors.HexColor(_mix_hex("#F59E0B", "#FFFFFF", 0.25)),
            "critical": self.colors.HexColor(_mix_hex("#EF4444", "#FFFFFF", 0.24)),
            "mixed": self.colors.HexColor(_mix_hex("#F59E0B", "#FFFFFF", 0.24)),
            "dim": self.colors.HexColor("#F7F9FC"),
            "unknown": self.colors.HexColor("#EEF1F5"),
        }

    def _register_unicode_fonts(self) -> None:
        candidates = []
        configured = _clean(os.getenv("YARD_HEATMAP_FONT_PATH"))
        if configured:
            candidates.append((Path(configured), Path(configured)))
        candidates.extend([
            (Path("C:/Windows/Fonts/arial.ttf"), Path("C:/Windows/Fonts/arialbd.ttf")),
            (Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"), Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")),
        ])
        for regular, bold in candidates:
            if not regular.is_file():
                continue
            try:
                self.pdfmetrics.registerFont(self.TTFont("YardReportRegular", str(regular)))
                self.font = "YardReportRegular"
                if bold.is_file():
                    self.pdfmetrics.registerFont(self.TTFont("YardReportBold", str(bold)))
                    self.font_bold = "YardReportBold"
                else:
                    self.font_bold = self.font
                return
            except Exception:
                LOG.warning("Could not register Yard Heatmap Unicode font %s", regular, exc_info=True)

    def _text(self, value: Any, limit: int | None = None) -> str:
        text_value = _clean(value) or "Not available"
        if limit and len(text_value) > limit:
            return text_value[: max(1, limit - 1)].rstrip() + "…"
        return text_value

    def _truncate_width(self, value: Any, font_name: str, font_size: float, max_width: float) -> str:
        raw = self._text(value)
        if self.pdfmetrics.stringWidth(raw, font_name, font_size) <= max_width:
            return raw
        ellipsis = "…"
        clipped = raw
        while clipped and self.pdfmetrics.stringWidth(clipped + ellipsis, font_name, font_size) > max_width:
            clipped = clipped[:-1]
        return (clipped.rstrip() + ellipsis) if clipped else ellipsis

    def _round_rect(self, x: float, y: float, width: float, height: float, fill: Any, stroke: Any | None = None, radius: float = 8) -> None:
        self.c.setFillColor(fill)
        self.c.setStrokeColor(stroke or self.GRID)
        self.c.setLineWidth(0.55)
        self.c.roundRect(x, y, width, height, radius, fill=1, stroke=1)

    def _link(self, destination: str, rect: tuple[float, float, float, float]) -> None:
        # ReportLab resolves these forward references when the named destination
        # is later emitted in the same PDF.  The final result is structurally
        # checked by validate_pdf() before a Gateway submission is attempted.
        self.c.linkRect("", destination, Rect=rect, relative=0, thickness=0)

    def _draw_brand_header(self, title: str, subtitle: str = "") -> None:
        self.c.saveState()
        header_h = 16 * self.mm
        self.c.setFillColor(self.NAVY)
        self.c.rect(0, self.height - header_h, self.width, header_h, fill=1, stroke=0)
        self.c.setFillColor(self.ORANGE)
        self.c.rect(0, self.height - header_h, self.width, 1.35 * self.mm, fill=1, stroke=0)
        x = 10 * self.mm
        if self.config.logo_path and self.config.logo_path.is_file():
            try:
                self.c.drawImage(
                    str(self.config.logo_path), x, self.height - 12.3 * self.mm,
                    width=26 * self.mm, height=8 * self.mm, preserveAspectRatio=True, mask="auto",
                )
                x += 30 * self.mm
            except Exception:
                LOG.warning("Yard Heatmap report could not draw logo %s", self.config.logo_path, exc_info=True)
        self.c.setFillColor(self.WHITE)
        self.c.setFont(self.font_bold, 10.5)
        self.c.drawString(x, self.height - 8.8 * self.mm, "JINDAL STEEL — PLATE MILL YARD MANAGEMENT")
        self.c.setFont(self.font, 6.8)
        self.c.drawRightString(self.width - 10 * self.mm, self.height - 8.8 * self.mm, self._truncate_width(title, self.font, 6.8, 95 * self.mm))
        if subtitle:
            self.c.setFillColor(self.MUTED)
            self.c.setFont(self.font, 6.5)
            self.c.drawString(10 * self.mm, self.height - 20.5 * self.mm, subtitle)
        self.c.restoreState()

    def _draw_footer(self) -> None:
        self.c.saveState()
        margin = 10 * self.mm
        y = 8.5 * self.mm
        self.c.setStrokeColor(self.GRID)
        self.c.setLineWidth(0.45)
        self.c.line(margin, y + 3 * self.mm, self.width - margin, y + 3 * self.mm)
        self.c.setFillColor(self.MUTED)
        self.c.setFont(self.font, 6.2)
        version = self._text(self.snapshot.meta.get("source_version"))
        self.c.drawString(margin, y, f"Dashboard V2 snapshot #{version} • Generated {_now_ist().strftime('%d-%m-%Y %H:%M:%S IST')}")
        self.c.drawRightString(self.width - margin, y, f"Page {self.c.getPageNumber()}")
        self.c.restoreState()

    def _finish_page(self) -> None:
        self._draw_footer()
        self.c.showPage()

    def _new_page(self, title: str, subtitle: str = "") -> float:
        self.c.setPageSize(self.PAGE_SIZE)
        self._draw_brand_header(title, subtitle)
        return self.height - 27 * self.mm

    def _bookmark_section(self, title: str, key: str, level: int) -> None:
        self.c.bookmarkPage(key)
        self.c.addOutlineEntry(title, key, level=level, closed=False)

    def _draw_cover(self) -> None:
        self.c.setPageSize(self.PAGE_SIZE)
        self._bookmark_section("Interactive Yard Heatmap Report", "cover", 0)
        self._draw_brand_header("Interactive Yard Heatmap Report")
        margin = 18 * self.mm
        y = self.height - 42 * self.mm
        self.c.setFillColor(self.NAVY)
        self.c.setFont(self.font_bold, 23)
        self.c.drawString(margin, y, "INTERACTIVE YARD HEATMAP REPORT")
        self.c.setFillColor(self.BRAND)
        self.c.setFont(self.font_bold, 10)
        self.c.drawString(margin, y - 9 * self.mm, "PRODUCTION SNAPSHOT • SELF-CONTAINED CLICKABLE PDF")
        self.c.setFillColor(self.MUTED)
        self.c.setFont(self.font, 8.2)
        self.c.drawString(margin, y - 17 * self.mm, "Select any bin tile in a heatmap to open the corresponding complete material detail inside this PDF.")

        source_fetched = _parse_datetime(self.snapshot.source.get("fetched_at") or self.snapshot.source.get("imported_at"))
        source_display = source_fetched.strftime("%d-%m-%Y %I:%M:%S %p IST") if source_fetched else "Not available"
        built = _parse_datetime(self.snapshot.meta.get("built_at"))
        built_display = built.strftime("%d-%m-%Y %I:%M:%S %p IST") if built else "Not available"
        meta_rows = [
            ("Report generated", _now_ist().strftime("%d-%m-%Y %I:%M:%S %p IST")),
            ("Dashboard snapshot version", self._text(self.snapshot.meta.get("source_version"))),
            ("Source synchronization", source_display),
            ("Dashboard built", built_display),
            ("Yard coverage", "EF • AC • DE • CD • CTL • BWP"),
        ]
        card_y = y - 34 * self.mm
        card_h = 11 * self.mm
        for label, value in meta_rows:
            self._round_rect(margin, card_y - card_h, 176 * self.mm, card_h, self.LIGHT, self.GRID, 5)
            self.c.setFillColor(self.MUTED); self.c.setFont(self.font_bold, 6.7)
            self.c.drawString(margin + 4 * self.mm, card_y - 4.4 * self.mm, label.upper())
            self.c.setFillColor(self.TEXT); self.c.setFont(self.font, 8.0)
            self.c.drawString(margin + 61 * self.mm, card_y - 4.5 * self.mm, self._truncate_width(value, self.font, 8.0, 108 * self.mm))
            card_y -= card_h + 2.2 * self.mm

        stock = self.snapshot.payload.get("stock") or {}
        mixed = self.snapshot.payload.get("mixed_lots") or {}
        aging = self.snapshot.payload.get("aging") or {}
        kpis = [
            ("TOTAL STOCK", _fmt_tons((stock.get("normal") or {}).get("weight")), self.BRAND),
            ("FINISHED GOODS", _fmt_tons((stock.get("fg") or {}).get("weight")), self.GREEN),
            ("WIP", _fmt_tons((stock.get("wip") or {}).get("weight")), self.BLUE),
            ("MIXED BINS", str(_as_int(mixed.get("bins"))), self.ORANGE),
            ("CRITICAL AGING", str(self._critical_bin_count()), self.RED),
        ]
        kpi_y = card_y - 5 * self.mm
        kpi_w = 35 * self.mm
        for index, (label, value, colour) in enumerate(kpis):
            x = margin + index * (kpi_w + 3.2 * self.mm)
            self._round_rect(x, kpi_y - 20 * self.mm, kpi_w, 20 * self.mm, self.WHITE, self.GRID, 7)
            self.c.setFillColor(colour); self.c.rect(x, kpi_y - 20 * self.mm, 2.2, 20 * self.mm, fill=1, stroke=0)
            self.c.setFillColor(self.MUTED); self.c.setFont(self.font_bold, 6.2)
            self.c.drawString(x + 4 * self.mm, kpi_y - 6 * self.mm, label)
            self.c.setFillColor(self.TEXT); self.c.setFont(self.font_bold, 10)
            self.c.drawString(x + 4 * self.mm, kpi_y - 13 * self.mm, self._truncate_width(value, self.font_bold, 10, kpi_w - 8 * self.mm))

        nav_y = kpi_y - 33 * self.mm
        self.c.setFillColor(self.NAVY); self.c.setFont(self.font_bold, 11)
        self.c.drawString(margin, nav_y, "REPORT NAVIGATION")
        navigation = [
            ("1", "Stock Heatmap", "section_stock"),
            ("2", "FG / WIP Heatmap", "section_status"),
            ("3", "Aging Heatmap", "section_aging"),
            ("4", "Mixed Lot Heatmap", "section_mixed"),
            ("5", "Bin-Wise Details", "section_details"),
        ]
        nav_y -= 8 * self.mm
        nav_w = 50 * self.mm
        for index, (number, label, destination) in enumerate(navigation):
            column = index % 3
            row = index // 3
            x = margin + column * (nav_w + 4 * self.mm)
            top = nav_y - row * 16 * self.mm
            self._round_rect(x, top - 12 * self.mm, nav_w, 12 * self.mm, self.LIGHT, self.GRID, 6)
            self.c.setFillColor(self.BRAND); self.c.setFont(self.font_bold, 8)
            self.c.drawString(x + 3.5 * self.mm, top - 4.8 * self.mm, number)
            self.c.setFillColor(self.TEXT); self.c.setFont(self.font_bold, 7.4)
            self.c.drawString(x + 9 * self.mm, top - 4.8 * self.mm, label)
            self._link(destination, (x, top - 12 * self.mm, x + nav_w, top))

        note_y = nav_y - 41 * self.mm
        self._round_rect(margin, note_y - 20 * self.mm, 176 * self.mm, 20 * self.mm, self.colors.HexColor("#FFF8E8"), self.ORANGE, 7)
        self.c.setFillColor(self.TEXT); self.c.setFont(self.font_bold, 8)
        self.c.drawString(margin + 4 * self.mm, note_y - 5.5 * self.mm, "OFFLINE NAVIGATION")
        self.c.setFont(self.font, 7.2)
        self.c.drawString(margin + 4 * self.mm, note_y - 11 * self.mm, "PDF internal links work in compatible PDF readers. WhatsApp's built-in preview may not expose them; download/open the PDF in a standard reader if needed.")
        self.c.drawString(margin + 4 * self.mm, note_y - 15.5 * self.mm, "The report is generated from the prepared Yard Management PostgreSQL Dashboard V2 snapshot; no Google Sheet refresh occurs during reporting.")
        self._finish_page()

    def _critical_bin_count(self) -> int:
        thresholds = ((self.snapshot.payload.get("aging") or {}).get("thresholds") or {}).get("fg") or {}
        critical = _as_float(thresholds.get("critical"), 21.0)
        return sum(1 for bin_item in self.snapshot.bins if bin_item.get("max_age_days") is not None and _as_float(bin_item.get("max_age_days")) >= critical)

    def _heatmap_style(self, bin_item: Mapping[str, Any], lens: str) -> tuple[Any, Any, str]:
        if lens == "stock":
            max_weight = max(1.0, *(_as_float(item.get("weight")) for item in self.snapshot.bins))
            ratio = _as_float(bin_item.get("weight")) / max_weight
            if ratio >= 0.75:
                return self.tile_colours["stock4"], self.GRID, "Very high"
            if ratio >= 0.50:
                return self.tile_colours["stock3"], self.GRID, "High"
            if ratio >= 0.25:
                return self.tile_colours["stock2"], self.GRID, "Medium"
            return self.tile_colours["stock1"], self.GRID, "Low"
        if lens == "status":
            total = max(0.0001, _as_float(bin_item.get("weight")))
            fg = _as_float(bin_item.get("fg_weight")) / total
            wip = _as_float(bin_item.get("wip_weight")) / total
            blank = _as_float(bin_item.get("blank_weight")) / total
            if blank > 0.75:
                return self.tile_colours["blank"], self.GRID, "Blank status"
            if fg > 0.75:
                return self.tile_colours["fg"], self.GRID, "FG dominated"
            if wip > 0.75:
                return self.tile_colours["wip"], self.GRID, "WIP dominated"
            return self.tile_colours["status_mixed"], self.GRID, "Mixed status"
        if lens == "aging":
            age = bin_item.get("max_age_days")
            if age in (None, ""):
                return self.tile_colours["unknown"], self.GRID, "Age unknown"
            thresholds = ((self.snapshot.payload.get("aging") or {}).get("thresholds") or {}).get("fg") or {}
            watch = _as_float(thresholds.get("watch"), 8.0)
            aging = _as_float(thresholds.get("aging"), 16.0)
            critical = _as_float(thresholds.get("critical"), 21.0)
            value = _as_float(age)
            if value >= critical:
                return self.tile_colours["critical"], self.colors.HexColor(_mix_hex("#EF4444", "#D6DEE8", 0.40)), "Critical"
            if value >= aging:
                return self.tile_colours["aging"], self.GRID, "Aging"
            if value >= watch:
                return self.tile_colours["watch"], self.GRID, "Watch"
            return self.tile_colours["fg"], self.GRID, "Normal"
        if bool(bin_item.get("mixed")):
            return self.tile_colours["mixed"], self.ORANGE, "Mixed customer bin"
        return self.tile_colours["dim"], self.GRID, "Single customer"

    def _heatmap_detail(self, bin_item: Mapping[str, Any], lens: str) -> str:
        if lens == "stock":
            return f"{_as_float(bin_item.get('weight')):,.1f} T · {_as_int(bin_item.get('count')):,} items"
        if lens == "status":
            return f"FG {_as_float(bin_item.get('fg_weight')):,.1f} · WIP {_as_float(bin_item.get('wip_weight')):,.1f} T"
        if lens == "aging":
            return "Age unknown" if bin_item.get("max_age_days") in (None, "") else f"Oldest {_as_float(bin_item.get('max_age_days')):.1f} d"
        return f"{_as_int(bin_item.get('customer_count')):,} customers" if bin_item.get("mixed") else "Single customer"

    def _heatmap_legend(self, lens: str) -> list[tuple[Any, Any, str]]:
        if lens == "stock":
            return [(self.tile_colours["stock1"], self.GRID, "Low"), (self.tile_colours["stock2"], self.GRID, "Medium"), (self.tile_colours["stock3"], self.GRID, "High"), (self.tile_colours["stock4"], self.GRID, "Very high")]
        if lens == "status":
            return [(self.tile_colours["fg"], self.GRID, "FG dominated"), (self.tile_colours["wip"], self.GRID, "WIP dominated"), (self.tile_colours["status_mixed"], self.GRID, "Mixed status"), (self.tile_colours["blank"], self.GRID, "Blank status")]
        if lens == "aging":
            return [(self.tile_colours["fg"], self.GRID, "Normal"), (self.tile_colours["watch"], self.GRID, "Watch"), (self.tile_colours["aging"], self.GRID, "Aging"), (self.tile_colours["critical"], self.GRID, "Critical"), (self.tile_colours["unknown"], self.GRID, "Age unknown")]
        return [(self.tile_colours["mixed"], self.ORANGE, "Mixed customer bin"), (self.tile_colours["dim"], self.GRID, "Single customer")]

    def _draw_heatmap_heading(self, title: str, lens: str, *, continuation: bool = False) -> float:
        suffix = " — CONTINUED" if continuation else ""
        y = self._new_page(title + suffix, "Interactive Yard View • each bin links to its embedded detail section")
        self.c.setFillColor(self.NAVY); self.c.setFont(self.font_bold, 14)
        self.c.drawString(10 * self.mm, y, title + suffix)
        self.c.setFillColor(self.MUTED); self.c.setFont(self.font, 7.3)
        description = {
            "stock": "Prepared bin weight and item count; blue intensity is based on the current maximum populated-bin weight.",
            "status": "Prepared FG / WIP / blank status mix. Classification order: blank, FG, WIP, then mixed.",
            "aging": "Prepared oldest material age per bin, using the Dashboard V2 effective FG aging thresholds.",
            "mixed": "Prepared customer segregation status. This is separate from FG / WIP mixed status.",
        }[lens]
        self.c.drawString(10 * self.mm, y - 5.5 * self.mm, self._truncate_width(description, self.font, 7.3, self.width - 20 * self.mm))
        legend_y = y - 13 * self.mm
        x = 10 * self.mm
        for fill, stroke, label in self._heatmap_legend(lens):
            self._round_rect(x, legend_y - 3.4 * self.mm, 4 * self.mm, 4 * self.mm, fill, stroke, 1.2)
            self.c.setFillColor(self.MUTED); self.c.setFont(self.font, 6.7)
            self.c.drawString(x + 5.4 * self.mm, legend_y - 2.2 * self.mm, label)
            x += max(28 * self.mm, 7.5 * self.mm + self.pdfmetrics.stringWidth(label, self.font, 6.7))
        return legend_y - 10 * self.mm

    def _render_heatmap(self, title: str, section_key: str, lens: str) -> None:
        y = self._draw_heatmap_heading(title, lens)
        self._bookmark_section(title, section_key, 1)
        left = 10 * self.mm
        right = 10 * self.mm
        label_w = 20 * self.mm
        gap = 2.2 * self.mm
        grid_x = left + label_w + 3 * self.mm
        grid_w = self.width - grid_x - right
        cols = 14
        tile_w = (grid_w - gap * (cols - 1)) / cols
        tile_h = 18 * self.mm
        bottom = 20 * self.mm
        by_bay: dict[str, list[dict[str, Any]]] = {bay: [] for bay in ALLOWED_BAYS}
        for item in self.snapshot.bins:
            bay = _clean(item.get("bay")).upper()
            if bay in by_bay:
                by_bay[bay].append(item)
        for bay in ALLOWED_BAYS:
            entries = sorted(by_bay[bay], key=lambda item: _clean(item.get("bin")))
            if not entries:
                empty_h = 8 * self.mm
                if y - empty_h < bottom:
                    self._finish_page()
                    y = self._draw_heatmap_heading(title, lens, continuation=True)
                self.c.setFillColor(self.BRAND); self.c.setFont(self.font_bold, 7.4)
                self.c.drawString(left, y - 4.8 * self.mm, bay)
                self.c.setFillColor(self.MUTED); self.c.setFont(self.font, 6.5)
                self.c.drawString(grid_x, y - 4.8 * self.mm, "No populated bins in the committed Dashboard V2 snapshot")
                y -= empty_h + 2.4 * self.mm
                continue
            for row_start in range(0, len(entries), cols):
                if y - tile_h < bottom:
                    self._finish_page()
                    y = self._draw_heatmap_heading(title, lens, continuation=True)
                row_entries = entries[row_start:row_start + cols]
                label = bay if row_start == 0 else f"{bay} cont."
                self.c.setFillColor(self.BRAND); self.c.setFont(self.font_bold, 7.4)
                self.c.drawString(left, y - 7.2 * self.mm, label)
                for column, bin_item in enumerate(row_entries):
                    x = grid_x + column * (tile_w + gap)
                    tile_y = y - tile_h
                    fill, stroke, _classification = self._heatmap_style(bin_item, lens)
                    self._round_rect(x, tile_y, tile_w, tile_h, fill, stroke, 3.2 * self.mm)
                    name = self._truncate_width(bin_item.get("bin"), self.font_bold, 7.2, tile_w - 5 * self.mm)
                    detail = self._truncate_width(self._heatmap_detail(bin_item, lens), self.font, 5.75, tile_w - 5 * self.mm)
                    self.c.setFillColor(self.TEXT); self.c.setFont(self.font_bold, 7.2)
                    self.c.drawString(x + 2.5 * self.mm, tile_y + tile_h - 5.5 * self.mm, name)
                    self.c.setFillColor(self.MUTED); self.c.setFont(self.font, 5.75)
                    self.c.drawString(x + 2.5 * self.mm, tile_y + 4.4 * self.mm, detail)
                    self._link(_bin_destination(_clean(bin_item.get("bin")).upper()), (x, tile_y, x + tile_w, tile_y + tile_h))
                y -= tile_h + gap
            y -= 2.4 * self.mm
        self._finish_page()

    def _bin_summary_lines(self, bin_item: Mapping[str, Any], rows: list[dict[str, Any]]) -> list[str]:
        all_weight = sum(_as_float(row.get("qty")) for row in rows)
        oldest = bin_item.get("max_age_days")
        customers = _as_int(bin_item.get("customer_count"))
        mixed = "Mixed customer bin" if bin_item.get("mixed") else "Single customer"
        return [
            f"Heatmap stock: {_as_int(bin_item.get('count')):,} items • {_fmt_tons(bin_item.get('weight'))} • FG {_fmt_tons(bin_item.get('fg_weight'))} • WIP {_fmt_tons(bin_item.get('wip_weight'))} • Blank {_fmt_tons(bin_item.get('blank_weight'))}",
            f"Customers: {customers:,} • {mixed} • Oldest: {_fmt_age(oldest)} • Embedded current records: {len(rows):,} / {_fmt_tons(all_weight)}",
        ]

    def _draw_detail_header(self, bin_item: Mapping[str, Any], rows: list[dict[str, Any]], y: float, continued: bool) -> float:
        code = _clean(bin_item.get("bin")).upper()
        destination = _bin_destination(code)
        try:
            self.c.bookmarkHorizontalAbsolute(destination, y)
        except Exception:
            self.c.bookmarkPage(destination)
        if not continued:
            if not self._details_outline_started:
                self._bookmark_section("Bin-Wise Detailed Material Records", "section_details", 1)
                self._details_outline_started = True
            self.c.addOutlineEntry(f"Bin {code}", destination, level=2, closed=True)
        self._round_rect(10 * self.mm, y - 27 * self.mm, self.width - 20 * self.mm, 25 * self.mm, self.LIGHT, self.GRID, 7)
        self.c.setFillColor(self.NAVY); self.c.setFont(self.font_bold, 12)
        label = f"BIN {code} — COMPLETE MATERIAL DETAILS" + (" — CONTINUED" if continued else "")
        self.c.drawString(14 * self.mm, y - 7 * self.mm, label)
        self.c.setFillColor(self.BRAND); self.c.setFont(self.font_bold, 6.7)
        back_label = "← BACK TO STOCK HEATMAP"
        back_x = self.width - 63 * self.mm
        self.c.drawString(back_x, y - 7 * self.mm, back_label)
        self._link("section_stock", (back_x - 1 * self.mm, y - 10 * self.mm, self.width - 12 * self.mm, y - 3 * self.mm))
        self.c.setFillColor(self.MUTED); self.c.setFont(self.font, 6.7)
        for index, line in enumerate(self._bin_summary_lines(bin_item, rows)):
            self.c.drawString(14 * self.mm, y - (13 + index * 5.2) * self.mm, self._truncate_width(line, self.font, 6.7, self.width - 29 * self.mm))
        return y - 32 * self.mm

    def _draw_material_card(self, row: Mapping[str, Any], number: int, x: float, y_top: float, width: float, height: float) -> None:
        y = y_top - height
        self._round_rect(x, y, width, height, self.WHITE, self.GRID, 5)
        pad = 2.4 * self.mm
        inner = width - 2 * pad
        header = f"#{number}  {self._text(row.get('batch') or row.get('pk_mat_batch'), 50)}"
        self.c.setFillColor(self.NAVY); self.c.setFont(self.font_bold, 6.9)
        self.c.drawString(x + pad, y_top - 4.5 * self.mm, self._truncate_width(header, self.font_bold, 6.9, inner))
        lines = [
            f"PK: {self._text(row.get('pk_mat_batch'), 50)}   •   Material: {self._text(row.get('material_number'), 35)}   •   {self._text(row.get('item_type'), 16)}",
            f"Weight: {_fmt_tons(row.get('qty'), 3)}   •   Pieces: {_as_int(row.get('pieces')):,}   •   Bin: {self._text(row.get('bin_code'), 24)}",
            f"Category: {self._text(row.get('category'), 14)}   •   Status: {self._text(row.get('material_status'), 42)}   •   Special: {self._text(row.get('special_category'), 22)}",
            f"Customer: {self._text(row.get('customer'), 54)}   •   City: {self._text(row.get('customer_city'), 28)}",
            f"SO / Item: {self._text(row.get('so_no'), 22)} / {self._text(row.get('so_item'), 16)}   •   FI: {self._text(row.get('fi_status'), 24)}   •   SBU: {self._text(row.get('sbu_status'), 22)}",
            f"Grade: {self._text(row.get('grade'), 26)}   •   T/W/L: {self._text(row.get('thickness'), 12)} / {self._text(row.get('width'), 12)} / {self._text(row.get('length'), 12)}   •   Age: {_fmt_age(row.get('age_days'))}",
            f"Entry: {self._text(row.get('source_entry_at'), 27)}   •   Status since: {self._text(row.get('status_started_at'), 27)}   •   Reservation: {'Yes' if _as_bool(row.get('reserved')) else 'No'}   •   Mode: {self._text(row.get('dispatch_mode'), 18)}",
        ]
        self.c.setFillColor(self.TEXT); self.c.setFont(self.font, 5.5)
        baseline = y_top - 9.1 * self.mm
        line_gap = 3.25 * self.mm
        for index, line in enumerate(lines):
            self.c.drawString(x + pad, baseline - index * line_gap, self._truncate_width(line, self.font, 5.5, inner))

    def _draw_details(self) -> None:
        # The first detail page has its own target.  Individual bins use a
        # horizontal destination so multiple compact bin sections can share a page.
        y = self._new_page("Bin-Wise Detailed Material Records", "Every material row currently stored for every displayed heatmap bin")
        self._bookmark_section("Bin-Wise Detailed Material Records", "section_details", 1)
        self._details_outline_started = True
        self.c.setFillColor(self.NAVY); self.c.setFont(self.font_bold, 13)
        self.c.drawString(10 * self.mm, y, "BIN-WISE DETAILED MATERIAL RECORDS")
        self.c.setFillColor(self.MUTED); self.c.setFont(self.font, 7)
        self.c.drawString(10 * self.mm, y - 5.2 * self.mm, "Details are embedded from the same committed Dashboard V2 snapshot as the heatmaps. Fields unavailable in the source are shown as Not available.")
        y -= 13 * self.mm

        left = 10 * self.mm
        right = 10 * self.mm
        col_gap = 3.5 * self.mm
        card_w = (self.width - left - right - col_gap) / 2
        card_h = 30.5 * self.mm
        header_need = 34 * self.mm
        bottom = 18 * self.mm

        for bin_item in sorted(self.snapshot.bins, key=lambda item: (ALLOWED_BAYS.index(_clean(item.get("bay")).upper()), _clean(item.get("bin")).upper())):
            code = _clean(bin_item.get("bin")).upper()
            rows = list(self.snapshot.detail_rows_by_bin.get(code, []))
            first_part = True
            row_index = 0
            while first_part or row_index < len(rows):
                if y - header_need - card_h < bottom:
                    self._finish_page()
                    y = self._new_page("Bin-Wise Detailed Material Records", "Continued")
                y = self._draw_detail_header(bin_item, rows, y, continued=not first_part)
                first_part = False
                if not rows:
                    self.c.setFillColor(self.MUTED); self.c.setFont(self.font, 7.2)
                    self.c.drawString(left, y - 5 * self.mm, "No current Dashboard V2 material rows were returned for this displayed bin.")
                    y -= 14 * self.mm
                    break
                while row_index < len(rows):
                    if y - card_h < bottom:
                        break
                    left_row = rows[row_index]
                    self._draw_material_card(left_row, row_index + 1, left, y, card_w, card_h)
                    row_index += 1
                    if row_index < len(rows):
                        right_row = rows[row_index]
                        self._draw_material_card(right_row, row_index + 1, left + card_w + col_gap, y, card_w, card_h)
                        row_index += 1
                    y -= card_h + 2.2 * self.mm
                y -= 2 * self.mm
        self._finish_page()

    def generate(self, output_path: Path) -> dict[str, Any]:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        self._register_unicode_fonts()
        self.c = self.canvas_factory(
            str(output_path), pagesize=self.PAGE_SIZE,
            title="Jindal Steel Plate Mill Yard Interactive Heatmap Report",
            author="Jindal Steel Yard Management",
            pageCompression=1,
        )
        self.c.setTitle("Jindal Steel Plate Mill Yard Interactive Heatmap Report")
        self.c.setAuthor("Jindal Steel Yard Management")
        try:
            self.c.setViewerPreference("PrintScaling", "None")
        except Exception:
            pass
        self._draw_cover()
        self._render_heatmap("STOCK HEATMAP", "section_stock", "stock")
        self._render_heatmap("FG / WIP HEATMAP", "section_status", "status")
        self._render_heatmap("AGING HEATMAP", "section_aging", "aging")
        self._render_heatmap("MIXED LOT HEATMAP", "section_mixed", "mixed")
        self._draw_details()
        self.c.save()
        if not output_path.is_file() or output_path.stat().st_size < 1024:
            raise ReportError("PDF generation did not produce a valid output file")
        if self.config.max_pdf_bytes and output_path.stat().st_size > self.config.max_pdf_bytes:
            raise ReportError(
                f"PDF is {output_path.stat().st_size / 1024 / 1024:.2f} MB, above configured YARD_HEATMAP_MAX_PDF_MB; file retained and not submitted"
            )
        return validate_pdf(output_path, [_clean(item.get("bin")).upper() for item in self.snapshot.bins], self._expected_link_count, required=self.config.validate_links)


def validate_pdf(path: Path, bin_codes: Iterable[str], expected_heatmap_links: int, *, required: bool = True) -> dict[str, Any]:
    """Verify page creation, named destinations and a minimum link count before send."""
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        if required:
            raise ReportError("pypdf is required for clickable-PDF integrity validation. Install pypdf>=4.") from exc
        return {"validated": False, "reason": "pypdf unavailable"}
    try:
        reader = PdfReader(str(path))
        page_count = len(reader.pages)
        if page_count < 6:
            raise ReportError(f"PDF has only {page_count} pages; required report sections are incomplete")
        # ReportLab resolves forward named destinations to direct internal page
        # destinations at save time.  That is valid PDF and more broadly read by
        # Acrobat/mobile viewers, but pypdf therefore does not expose a Names
        # tree.  Validate the final /Dest (or GoTo action) annotations instead.
        named_destinations = set(reader.named_destinations.keys())
        links = 0
        internal_links = 0
        for page in reader.pages:
            for annotation in page.get("/Annots", []) or []:
                resolved = annotation.get_object()
                if resolved.get("/Subtype") == "/Link":
                    links += 1
                    if resolved.get("/Dest") is not None:
                        internal_links += 1
                    else:
                        action = resolved.get("/A")
                        if action and action.get("/S") == "/GoTo":
                            internal_links += 1
        if internal_links < expected_heatmap_links:
            raise ReportError(f"PDF has {internal_links} internal link annotations; expected at least {expected_heatmap_links} heatmap-bin links")
        if "/Outlines" not in reader.trailer["/Root"]:
            raise ReportError("PDF bookmarks are missing")
        return {
            "validated": True,
            "page_count": page_count,
            "link_count": links,
            "internal_link_count": internal_links,
            "named_destination_count": len(named_destinations),
            "embedded_bin_count": len(list(bin_codes)),
        }
    except ReportError:
        raise
    except Exception as exc:
        raise ReportError("PDF integrity validation failed: " + str(exc)) from exc


@dataclass
class GatewayResult:
    state: str
    detail: str
    response_text: str
    error: str
    message_id: str
    gateway_status: str


def classify_gateway_response(status_code: int, payload: Any, response_text: str = "") -> GatewayResult:
    """Pure classifier used by live sends and test/mocked Gateway response checks."""
    body = payload if isinstance(payload, dict) else {}
    message_id = _clean(body.get("message_id") or body.get("id") or body.get("job_id"))
    status = _clean(body.get("status")) or ""
    error = _clean(body.get("error")) or _clean(body.get("message"))
    compact = response_text[:2000]
    if status_code == 202 and bool(body.get("success")):
        return GatewayResult(
            "QUEUED", "gateway_queue_accepted", compact,
            "", message_id, status or "queued",
        )
    if status_code in {401, 403}:
        return GatewayResult("FAILED", "gateway_authorization_failed", compact, error or f"HTTP {status_code}: gateway authorization rejected", message_id, status)
    if status_code == 409:
        return GatewayResult("REVIEW_REQUIRED", "gateway_idempotency_conflict", compact, error or "Gateway returned HTTP 409; check Gateway message history before any retry.", message_id, status)
    if 400 <= status_code < 500:
        return GatewayResult("FAILED", "gateway_rejected", compact, error or f"HTTP {status_code}: gateway rejected the report", message_id, status)
    if status_code >= 500:
        return GatewayResult("FAILED", "gateway_server_error", compact, error or f"HTTP {status_code}: gateway server error", message_id, status)
    return GatewayResult("FAILED", "gateway_unexpected_response", compact, error or f"HTTP {status_code}: unexpected Gateway response", message_id, status)


def build_whatsapp_caption(snapshot: DashboardSnapshot, shift: str) -> str:
    stock = snapshot.payload.get("stock") or {}
    mixed = snapshot.payload.get("mixed_lots") or {}
    generated = _now_ist()
    lines = [
        "*JINDAL STEEL — PLATE MILL YARD MANAGEMENT*",
        "*INTERACTIVE YARD HEATMAP REPORT*",
        "",
        f"Date: {generated.strftime('%d-%m-%Y')}",
        f"Time: {generated.strftime('%I:%M %p')} IST",
        f"Shift: {shift}",
        "",
        "*Report Includes:*",
        "• Stock Heatmap",
        "• FG / WIP Heatmap",
        "• Aging Heatmap",
        "• Mixed Lot Heatmap",
        "• Complete clickable bin-wise material details",
        "",
        "Yard Coverage: EF, AC, DE, CD, CTL, BWP",
        f"Total Stock: {_fmt_tons((stock.get('normal') or {}).get('weight'))}",
        f"Finished Goods: {_fmt_tons((stock.get('fg') or {}).get('weight'))}",
        f"WIP: {_fmt_tons((stock.get('wip') or {}).get('weight'))}",
        f"Mixed Customer Bins: {_as_int(mixed.get('bins'))}",
        f"Critical Aging Bins: {sum(1 for item in snapshot.bins if item.get('max_age_days') is not None and _as_float(item.get('max_age_days')) >= _as_float((((snapshot.payload.get('aging') or {}).get('thresholds') or {}).get('fg') or {}).get('critical'), 21.0))}",
        "",
        "Source: Yard Management Dashboard",
        "*Instructions:* Open the attached PDF and select any bin to view its detailed material records.",
    ]
    return "\n".join(lines)[:1024]


def submit_to_gateway(config: ReportConfig, pdf_path: Path, caption: str, idempotency_key: str) -> GatewayResult:
    if not config.gateway_url.startswith(("http://", "https://")):
        return GatewayResult("FAILED", "gateway_configuration", "", "Set WHATSAPP_GATEWAY_URL to the Gateway website URL (for example its port 8090 URL).", "", "")
    if not config.gateway_api_key:
        return GatewayResult("FAILED", "gateway_configuration", "", "Set YARD_HEATMAP_GATEWAY_API_KEY or WHATSAPP_GATEWAY_API_KEY.", "", "")
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{2,79}", config.group_alias):
        return GatewayResult("FAILED", "gateway_configuration", "", "Set a valid approved YARD_HEATMAP_GROUP_ALIAS (default YARD_MANAGEMENT).", "", "")
    if not pdf_path.is_file():
        return GatewayResult("FAILED", "attachment_missing", "", f"PDF attachment is missing: {pdf_path}", "", "")
    try:
        import requests
    except ImportError as exc:
        return GatewayResult("FAILED", "dependency_missing", "", "requests is required for the existing WhatsApp Gateway client.", "", "")

    endpoint = config.gateway_url + "/api/v1/messages/media"
    data = {
        "recipient_type": "group",
        "group_alias": config.group_alias,
        "message": caption,
        "idempotency_key": idempotency_key[:200],
    }
    try:
        with ExitStack() as stack:
            file_handle = stack.enter_context(pdf_path.open("rb"))
            mime = mimetypes.guess_type(str(pdf_path))[0] or "application/pdf"
            files = [("files", (pdf_path.name, file_handle, mime))]
            with requests.Session() as http:
                # The existing Dispatch client deliberately bypasses Zscaler/etc.
                # for private Gateway/LAN addresses; retain that production behaviour.
                http.trust_env = False
                response = http.post(
                    endpoint,
                    headers={"Authorization": "Bearer " + config.gateway_api_key, "Accept": "application/json"},
                    data=data,
                    files=files,
                    timeout=(5, config.gateway_timeout_seconds),
                    allow_redirects=False,
                )
    except requests.Timeout:
        return GatewayResult("REVIEW_REQUIRED", "gateway_timeout_uncertain", "", "Gateway upload timed out. The report may be queued; check Gateway message history before any retry.", "", "")
    except requests.RequestException as exc:
        return GatewayResult("FAILED", "gateway_connection_failed", "", "Gateway connection failed: " + str(exc)[:500], "", "")
    except OSError as exc:
        return GatewayResult("FAILED", "attachment_read_failed", "", "Unable to read report attachment: " + str(exc)[:500], "", "")
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    result = classify_gateway_response(response.status_code, payload, response.text)
    if response.status_code in {301, 302, 303, 307, 308}:
        return GatewayResult("FAILED", "gateway_redirect", result.response_text, "Gateway URL redirected. Configure the final API URL directly; credentials were not forwarded.", result.message_id, result.gateway_status)
    return result


def _report_output_path(config: ReportConfig, at: datetime | None = None) -> Path:
    at = at or _now_ist()
    filename = f"Yard_Heatmap_{at.strftime('%Y%m%d_%H%M%S')}_IST.pdf"
    return config.report_dir / filename


def generate_pdf_only(engine: Any, config: ReportConfig, *, output_path: Path | None = None) -> tuple[Path, DashboardSnapshot, dict[str, Any]]:
    snapshot = wait_for_valid_snapshot(engine, config)
    path = output_path or _report_output_path(config)
    renderer = YardHeatmapPDF(snapshot, config)
    validation = renderer.generate(path)
    LOG.info("Yard Heatmap PDF generated: %s (%s)", path, validation)
    return path, snapshot, validation


def run_scheduled_shift(engine: Any, config: ReportConfig, shift: str, scheduled_for: datetime) -> dict[str, Any]:
    """Generate and submit a single scheduled report after atomically claiming its key."""
    report_date = scheduled_for.astimezone(IST).strftime("%Y%m%d")
    job_key = f"YARD_HEATMAP_{report_date}_SHIFT_{shift.upper()}"
    store = SubmissionStore(config.state_db_path)
    if not store.claim_scheduled(job_key, report_date, shift.upper()):
        LOG.warning("Yard Heatmap scheduled job not started; key is already terminal or uncertain: %s", job_key)
        return {"ok": False, "skipped": True, "job_key": job_key}
    cleanup_untracked_reports(config, store)
    try:
        store.update(job_key, "GENERATING", detail="snapshot_read_started")
        path, snapshot, validation = generate_pdf_only(engine, config, output_path=_report_output_path(config, scheduled_for))
        store.update(
            job_key, "GENERATED", detail="pdf_validated",
            source_version=str(snapshot.meta.get("source_version") or ""),
            source_fetched_at=_clean(snapshot.source.get("fetched_at") or snapshot.source.get("imported_at")),
            pdf_path=str(path), pdf_bytes=path.stat().st_size,
        )
    except Exception as exc:
        LOG.exception("Scheduled Yard Heatmap PDF generation failed for %s", job_key)
        store.update(job_key, "FAILED", detail="pdf_generation_failed", last_error=str(exc)[:2000])
        return {"ok": False, "job_key": job_key, "error": str(exc)}

    store.update(job_key, "SUBMITTING", detail="gateway_upload_started", pdf_path=str(path), pdf_bytes=path.stat().st_size)
    result = submit_to_gateway(config, path, build_whatsapp_caption(snapshot, shift.upper()), job_key)
    store.update(
        job_key, result.state, detail=result.detail,
        gateway_message_id=result.message_id, gateway_status=result.gateway_status,
        gateway_response=result.response_text[:4000], last_error=result.error[:2000],
    )
    if result.state == "QUEUED":
        LOG.info("Yard Heatmap Gateway accepted %s as QUEUED (message_id=%s); this is not delivery confirmation.", job_key, result.message_id or "unknown")
        return {"ok": True, "job_key": job_key, "pdf": str(path), "validation": validation, "gateway": result.__dict__}
    LOG.error("Yard Heatmap Gateway did not queue %s: %s", job_key, result.error)
    return {"ok": False, "job_key": job_key, "pdf": str(path), "validation": validation, "gateway": result.__dict__}


def _next_shift_after(now: datetime) -> tuple[str, datetime]:
    local = now.astimezone(IST)
    for shift, hour, minute in SHIFT_TIMES:
        candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate > local:
            return shift, candidate
    shift, hour, minute = SHIFT_TIMES[0]
    tomorrow = (local + timedelta(days=1)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    return shift, tomorrow


def _scheduler_worker(engine: Any, config: ReportConfig, stop_event: threading.Event) -> None:
    LOG.info("Yard Heatmap scheduler running for 05:45, 13:45 and 21:45 IST; no startup send will occur.")
    while not stop_event.is_set():
        shift, scheduled_for = _next_shift_after(_now_ist())
        wait_seconds = max(0.0, (scheduled_for - _now_ist()).total_seconds())
        LOG.info("Next Yard Heatmap report: shift %s at %s IST", shift, scheduled_for.strftime("%d-%m-%Y %H:%M"))
        if stop_event.wait(wait_seconds):
            return
        try:
            run_scheduled_shift(engine, config, shift, scheduled_for)
        except Exception:
            # run_scheduled_shift already protects the application and records
            # errors.  This last guard keeps a single broken shift from killing
            # the daemon that is needed for later shifts.
            LOG.exception("Unexpected Yard Heatmap scheduler error")


_SCHEDULER_LOCK = threading.Lock()
_SCHEDULERS: dict[str, tuple[threading.Thread, threading.Event]] = {}


def start_yard_heatmap_scheduler(engine: Any, app_root: str | os.PathLike[str] | None = None) -> bool:
    """Start one non-blocking IST scheduler for this configured state database.

    Returns ``False`` when reporting is explicitly disabled.  It never sends a
    report during application startup; it only waits for the next future shift.
    """
    config = ReportConfig.from_environment(app_root)
    if not config.whatsapp_enabled:
        LOG.info("Yard Heatmap WhatsApp scheduler is disabled by YARD_HEATMAP_WHATSAPP_ENABLED.")
        return False
    state_key = str(config.state_db_path)
    with _SCHEDULER_LOCK:
        existing = _SCHEDULERS.get(state_key)
        if existing and existing[0].is_alive():
            return True
        try:
            SubmissionStore(config.state_db_path).ensure_schema()
        except Exception:
            LOG.exception("Yard Heatmap scheduler cannot initialize its persistent ledger")
            return False
        stop_event = threading.Event()
        thread = threading.Thread(
            target=_scheduler_worker,
            args=(engine, config, stop_event),
            daemon=True,
            name="yard-heatmap-whatsapp-scheduler",
        )
        thread.start()
        _SCHEDULERS[state_key] = (thread, stop_event)
    return True


def stop_yard_heatmap_scheduler(app_root: str | os.PathLike[str] | None = None) -> bool:
    """Process-local stop helper for controlled tests or service shutdown."""
    config = ReportConfig.from_environment(app_root)
    with _SCHEDULER_LOCK:
        item = _SCHEDULERS.get(str(config.state_db_path))
        if not item:
            return False
        item[1].set()
        return True


def _synthetic_snapshot() -> DashboardSnapshot:
    bins: list[dict[str, Any]] = []
    details: dict[str, list[dict[str, Any]]] = {}
    for idx, bay in enumerate(ALLOWED_BAYS, start=1):
        code = f"{bay}{30 + idx:02d}A"
        weight = float(idx * 12)
        bins.append({
            "bin": code, "bay": bay, "count": idx + 1, "weight": weight,
            "fg_weight": weight if idx % 4 == 1 else weight * 0.25,
            "wip_weight": weight if idx % 4 == 2 else weight * 0.25,
            "blank_weight": weight if idx % 4 == 3 else 0.0,
            "max_age_days": None if idx == 6 else float(idx * 5),
            "customers": ["Customer A", "Customer B"] if idx % 2 == 0 else ["Customer A"],
            "customer_count": 2 if idx % 2 == 0 else 1,
            "mixed": idx % 2 == 0,
        })
        details[code] = [{
            "material_key": f"SYN-{idx}", "batch": f"PL-SYN-{idx:03d}", "pk_mat_batch": f"PL-SYN-{idx:03d}",
            "material_number": f"P_SYN_{idx}", "item_type": "Plate", "qty": weight, "pieces": idx + 1,
            "bin_code": code, "bin_family": bay, "slocation": "YARD", "material_status": "Finished Status",
            "category": "FG", "special_category": "", "customer": "Customer A", "customer_city": "Raigarh",
            "so_no": f"600500{idx:04d}", "so_item": str(idx), "fi_status": "Released", "sbu_status": "Released",
            "dispatch_mode": "Truck", "grade": "IS 2062", "length": 12000, "width": 2500, "thickness": 25,
            "source_entry_at": "2026-10-22T05:45:00+05:30", "status_started_at": "2026-10-22T05:45:00+05:30",
            "source_row_no": idx, "age_days": idx * 5.0, "reserved": 0, "allowed_primary_bin": 1, "is_ayrd": 0,
        }]
    payload = {
        "meta": {"source_version": 999, "source_rows": len(bins), "allowed_bays": list(ALLOWED_BAYS)},
        "stock": {"normal": {"weight": sum(_as_float(b["weight"]) for b in bins)}, "fg": {"weight": 36}, "wip": {"weight": 24}},
        "aging": {"thresholds": {"fg": {"watch": 8, "aging": 16, "critical": 21}}},
        "mixed_lots": {"bins": 3}, "bins": bins,
    }
    now = _now_ist()
    return DashboardSnapshot(payload, {"source_version": 999, "built_at": now.isoformat()}, {"source_version": 999, "fetched_at": now.isoformat()}, details, now)


def _standalone_engine() -> Any:
    if create_engine is None:
        raise ReportError("SQLAlchemy and psycopg are required for standalone PostgreSQL reporting.")
    database_url = _clean(os.getenv("DATABASE_URL"))
    if database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+psycopg://", 1)
    if not database_url.startswith("postgresql+psycopg://"):
        raise ReportError("Set PostgreSQL DATABASE_URL before using this reporter standalone.")
    return create_engine(database_url, pool_pre_ping=True, future=True)


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Jindal Yard Heatmap WhatsApp report")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--pdf-only", action="store_true", help="Generate and validate a PDF only; never send WhatsApp.")
    action.add_argument("--send-test", action="store_true", help="Generate one explicit test PDF and submit it once to the configured approved group.")
    action.add_argument("--history", action="store_true", help="Print recent scheduled submission ledger entries.")
    action.add_argument("--self-test", action="store_true", help="Generate and validate a synthetic clickable PDF without PostgreSQL or WhatsApp.")
    parser.add_argument("--output", help="Optional exact output PDF path for --pdf-only or --self-test.")
    args = parser.parse_args(argv)
    config = ReportConfig.from_environment()
    if args.history:
        _print_json(SubmissionStore(config.state_db_path).recent())
        return 0
    if args.self_test:
        output = Path(args.output).resolve() if args.output else (config.report_dir / "Yard_Heatmap_SYNTHETIC_TEST.pdf")
        snapshot = _synthetic_snapshot()
        validation = YardHeatmapPDF(snapshot, config).generate(output)
        print(f"Synthetic clickable PDF generated: {output}")
        _print_json(validation)
        return 0
    engine = _standalone_engine()
    try:
        if args.pdf_only:
            output = Path(args.output).resolve() if args.output else None
            path, _snapshot, validation = generate_pdf_only(engine, config, output_path=output)
            print(f"PDF generated without WhatsApp submission: {path}")
            _print_json(validation)
            return 0
        path, snapshot, validation = generate_pdf_only(engine, config)
        test_key = f"YARD_HEATMAP_TEST_{_now_ist().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
        result = submit_to_gateway(config, path, build_whatsapp_caption(snapshot, "TEST"), test_key)
        print(f"Test PDF: {path}")
        print("Gateway outcome: " + result.state + (" (queued; not delivery confirmation)" if result.state == "QUEUED" else ""))
        _print_json({"validation": validation, "idempotency_key": test_key, "gateway": result.__dict__})
        return 0 if result.state == "QUEUED" else 2
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
