# yard_utils.py
from __future__ import annotations
import os
import re
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None

SHEET_LOCAL_TZ_NAME = os.getenv("SHEET_LOCAL_TZ", "Asia/Kolkata")
SHEET_LOCAL_TZ = (
    ZoneInfo(SHEET_LOCAL_TZ_NAME)
    if ZoneInfo
    else timezone(timedelta(hours=5, minutes=30))
)

_ISO_FMT_Z = "%Y-%m-%dT%H:%M:%SZ"

def utc_now_iso_z() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).strftime(_ISO_FMT_Z)

def utc_today_str() -> str:
    return datetime.now(timezone.utc).date().isoformat()

def _try_parse_with_formats(s: str):
    s = (s or "").strip()
    if not s or s.lower() == "null":
        return None

    s2 = s.replace("\\", "/").replace("|", " ").replace(",", " ").strip()

    fmts = [
        "%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%d.%m.%Y",
        "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
        "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d-%m-%Y",
        "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
        "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y/%m/%d",
        "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y",
    ]
    for f in fmts:
        try:
            return datetime.strptime(s2, f)
        except Exception:
            pass
    try:
        return datetime.fromisoformat(s2.replace("Z", "+00:00"))
    except Exception:
        return None

def to_iso_utc_z(val) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        dtv = val if val.tzinfo else val.replace(tzinfo=SHEET_LOCAL_TZ)
        return dtv.astimezone(timezone.utc).replace(microsecond=0).strftime(_ISO_FMT_Z)
    s = str(val).strip()
    if not s:
        return None
    dtp = _try_parse_with_formats(s)
    if not dtp:
        return None
    if dtp.tzinfo is None:
        dtp = dtp.replace(tzinfo=SHEET_LOCAL_TZ)
    return dtp.astimezone(timezone.utc).replace(microsecond=0).strftime(_ISO_FMT_Z)

def pick_event_time(before: dict | None, after: dict | None, default_iso: str) -> str:
    before = before or {}
    after = after or {}
    for blob in (after, before):
        for k in ("added_at", "created_at", "Created On", "createdOn"):
            if blob.get(k):
                iso = to_iso_utc_z(blob.get(k))
                if iso:
                    return iso
        if blob.get("event_time"):
            iso = to_iso_utc_z(blob.get("event_time"))
            if iso:
                return iso
    return to_iso_utc_z(default_iso) or utc_now_iso_z()

def as_str(v) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    try:
        import math
        if isinstance(v, float) and math.isnan(v):
            return ""
    except Exception:
        pass
    return str(v).strip()

def none_if_blank(v):
    s = as_str(v)
    return s if s else None

def normalize_space(v):
    s = as_str(v)
    if not s:
        return None
    return re.sub(r"\s+", " ", s).strip()

def normalize_fi_rel_text(v):
    s = normalize_space(v)
    if not s:
        return None
    m = re.search(r"\bFI\s*RELEASED\b", s, flags=re.IGNORECASE)
    if not m:
        return s
    vmatch = re.search(r"\((\d+)\)", s) or re.search(
        r"\bFI\s*RELEASED\s*(\d+)\b", s, flags=re.IGNORECASE
    )
    if vmatch:
        return f"FI Released ({vmatch.group(1)})"
    return "FI Released"

def to_float(v):
    try:
        s = as_str(v).replace(",", "")
        return float(s) if s else None
    except Exception:
        return None

def to_int(v):
    try:
        s = as_str(v).replace(",", "")
        return int(float(s)) if s else None
    except Exception:
        return None