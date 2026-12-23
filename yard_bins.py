# yard_bins.py
from __future__ import annotations
import re
import json
from flask import abort
from yard_utils import as_str

BAY_CODES = ["EF", "AC", "DE", "CD", "CTL", "BWP"]
COIL_ALLOWED_BAYS = {"EF", "AC"}
PLATE_ALLOWED_BAYS = {"EF", "AC", "DE", "CD", "CTL", "BWP"}

BIN_OK = re.compile(r"^(?P<bay>EF|AC|DE|CD)(?P<col>\d{2})(?P<row>[A-G])$", re.I)
BIN_WITH_STATUS = re.compile(
    r"^(?P<bay>EF|AC|DE|CD)(?P<col>\d{2})(?P<code>[A-Z]{2})(?P<row>[A-G])$", re.I
)
BIN_COIL_FLAG = re.compile(r"^(?P<bay>EF|AC|DE|CD)(?P<col>\d{2})C(?P<row>[A-G])$", re.I)
BWP_BIN_OK = re.compile(r"^(?P<section>BWP[GH])(?P<col>\d{2})(?P<face>F)(?P<row>[A-G])$", re.I)
BWP_BIN_WITH_SUFFIX = re.compile(r"^(?P<section>BWP[GH])(?P<col>\d{2})(?P<face>F)(?P<row>[A-G])(?P<suffix>[A-Z]{0,6})$", re.I)
CTL_BIN_OK = re.compile(r"^CTL(?P<sub>DE|CD)(?P<col>\d+)(?P<row>[A-G])$", re.I)
CTL_BIN_WITH_STATUS = re.compile(
    r"^CTL(?P<sub>DE|CD)(?P<col>\d+)(?P<code>[A-Z]{1,4})(?P<row>[A-G])$", re.I
)

ROW_ORDER = list("GFEDCBA")
ROW_SET = set(ROW_ORDER)

def canon_bay(bay: str) -> str:
    return as_str(bay).upper()

def bin_prefix(bin_name: str) -> str:
    s = (bin_name or "").upper()
    m = re.match(r"^(EF|AC|DE|CD)\d{2}[A-G]$", s)
    if m:
        return m.group(1)
    if BWP_BIN_WITH_SUFFIX.match(s) or BWP_BIN_OK.match(s):
        return "BWP"
    if re.match(r"^CTL(?:DE|CD)\d+[A-G]$", s):
        return "CTL"
    return ""

def canon_bin(bin_code: str) -> str:
    s = as_str(bin_code).upper().replace(" ", "")
    m = CTL_BIN_WITH_STATUS.match(s)
    if m: return f"CTL{m.group('sub').upper()}{m.group('col')}{m.group('row').upper()}"
    m = CTL_BIN_OK.match(s)
    if m: return f"CTL{m.group('sub').upper()}{m.group('col')}{m.group('row').upper()}"
    m = BWP_BIN_WITH_SUFFIX.match(s)
    if m:
        suffix = m.group('suffix') or ''
        return f"{m.group('section').upper()}{m.group('col')}{m.group('face').upper()}{m.group('row').upper()}{suffix.upper()}"
    m = BWP_BIN_OK.match(s)
    if m: return f"{m.group('section').upper()}{m.group('col')}{m.group('face').upper()}{m.group('row').upper()}"
    m = BIN_WITH_STATUS.match(s)
    if m: return f"{m.group('bay').upper()}{m.group('col')}{m.group('row').upper()}"
    m = BIN_COIL_FLAG.match(s)
    if m: return f"{m.group('bay').upper()}{m.group('col')}{m.group('row').upper()}"
    m = BIN_OK.match(s)
    if m: return f"{m.group('bay').upper()}{m.group('col')}{m.group('row').upper()}"
    m2 = re.match(r"^(EF|AC|DE|CD)[\s-]?(\d{2})[\s-]?([A-G])$", s, flags=re.I)
    if m2: return f"{m2.group(1).upper()}{m2.group(2)}{m2.group(3).upper()}"
    m3 = re.match(r"^CTL[\s-]?(DE|CD)[\s-]?(\d+)[A-Z]{0,4}([A-G])$", s, flags=re.I)
    if m3: return f"CTL{m3.group(1).upper()}{m3.group(2)}{m3.group(3).upper()}"
    return s

def normalize_bin(raw_bin: str, product_type: str) -> str | None:
    b = as_str(raw_bin).upper().replace(" ", "")
    t = as_str(product_type).lower()
    if b.startswith("CTL"):
        m = CTL_BIN_WITH_STATUS.match(b)
        if m: return f"CTL{m.group('sub').upper()}{m.group('col')}{m.group('row').upper()}"
        m = CTL_BIN_OK.match(b)
        if m: return f"CTL{m.group('sub').upper()}{m.group('col')}{m.group('row').upper()}"
        m3 = re.match(r"^CTL[\s-]?(DE|CD)[\s-]?(\d+)[A-Z]{0,4}([A-G])$", b, flags=re.I)
        if m3: return f"CTL{m3.group(1).upper()}{m3.group(2)}{m3.group(3).upper()}"
        return None
    if BWP_BIN_WITH_SUFFIX.match(b) or BWP_BIN_OK.match(b): return canon_bin(b)
    if ("coil" in t) and ("ctl" not in t):
        m = BIN_COIL_FLAG.match(b)
        if m: return f"{m.group('bay').upper()}{m.group('col')}{m.group('row').upper()}"
    m = BIN_WITH_STATUS.match(b)
    if m: return f"{m.group('bay').upper()}{m.group('col')}{m.group('row').upper()}"
    m = BIN_OK.match(b)
    if m: return f"{m.group('bay').upper()}{m.group('col')}{m.group('row').upper()}"
    m2 = re.match(r"^(EF|AC|DE|CD)[\s-]?(\d{2})[\s-]?([A-G])$", b, flags=re.I)
    if m2: return f"{m2.group(1).upper()}{m2.group(2)}{m2.group(3).upper()}"
    return None

def looks_like_coil_from_id(pid: str) -> bool:
    p = as_str(pid).upper()
    return p.startswith("C") or p.startswith("COIL")

def guess_type_from_pdtype(pdtype, raw_bin=None, plate_id=None):
    s = as_str(pdtype).lower()
    if "coil" in s and "ctl" not in s: return "Coil"
    if BIN_COIL_FLAG.match(as_str(raw_bin).upper()): return "Coil"
    if looks_like_coil_from_id(plate_id): return "Coil"
    return "Plate"

def runtime_fix_type(row: dict) -> dict:
    t_raw = as_str(row.get("type"))
    pid = row.get("plate_id")
    try:
        raw = (json.loads(row.get("raw_json") or "{}") if isinstance(row.get("raw_json"), (str, bytes)) else (row.get("raw_json") or {}))
    except Exception:
        raw = {}
    raw_bin_txt = as_str(raw.get("Batch Storage Bin") or raw.get("batch storage bin") or raw.get("BinNo"))
    says_coil = ("coil" in t_raw.lower() and "ctl" not in t_raw.lower())
    id_is_coil = looks_like_coil_from_id(pid)
    excel_coil = BIN_COIL_FLAG.match(raw_bin_txt.upper()) is not None
    inferred = "Coil" if (says_coil or id_is_coil or excel_coil) else "Plate"
    if row.get("bin"): row["bin"] = canon_bin(row["bin"])
    pref = bin_prefix(row.get("bin") or "")
    if inferred == "Coil" and pref in {"DE", "CD"}: row["type"] = "Plate"
    else: row["type"] = inferred
    return row

def validate_bin_for_type(bin_name: str, item_type: str):
    bin_name = canon_bin((bin_name or "").strip().upper())
    item_type = (item_type or "Plate").strip()
    pref = bin_prefix(bin_name)
    if item_type == "Coil" and pref not in COIL_ALLOWED_BAYS: abort(400, "Coils are allowed only in EF / AC bays.")
    if item_type == "Plate" and pref not in PLATE_ALLOWED_BAYS: abort(400, "Invalid bay for plates.")