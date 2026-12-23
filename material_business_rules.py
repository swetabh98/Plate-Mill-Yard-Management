from __future__ import annotations

"""Shared material business rules used by Material Status and Vehicle Sequencing.

The rules in this module intentionally mirror the latest Material Status behaviour:
- blank ``Material_Status`` -> BLANK
- exactly ``Finished Status`` (case/whitespace normalised) -> FG
- any other non-blank ``Material_Status`` -> WIP

Special stock (defective material, mix plates and end cuts) is identified separately
and must never be treated as loadable FG by Vehicle Sequencing.
"""

import re
from typing import Any

FG_STATUSES = {"finished status"}

SPECIAL_CATEGORY_LABELS = {
    "P_MIX": "Mix Plates",
    "END_CUT": "End Cut",
    "DEFECTIVE": "Defective",
    "PLATE_DEFECTIVE": "Plate Defective",
    "COIL_DEFECTIVE": "Coil Defective",
}


def normalize_text(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).strip().split())


def normalize_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", normalize_text(value).lower())


def clean_code(value: Any) -> str:
    return normalize_text(value).upper()


def classify_material_status(material_status: Any) -> str:
    """Return exactly one of ``FG``, ``WIP`` or ``BLANK``."""
    status = normalize_text(material_status)
    if not status:
        return "BLANK"
    if status.lower() in FG_STATUSES:
        return "FG"
    return "WIP"


def detect_special_category(pk_mat_batch: Any, material_number: Any) -> str:
    """Mirror the latest Material Status special-material detection logic."""
    pk = clean_code(pk_mat_batch)
    mat_no = clean_code(material_number)

    if mat_no == "P_MIX" or mat_no.startswith("P_MIX"):
        return "P_MIX"

    if (
        mat_no == "P_ENDCUT"
        or mat_no.startswith("P_ENDCUT")
        or mat_no == "P_ENDUCT"
        or mat_no.startswith("P_ENDUCT")
    ):
        return "END_CUT"

    combined = f"{pk} {mat_no}"

    plate_def_tokens = (
        "P_DEF",
        "P_DEFCT",
        "P_DEFECT",
        "P_SCRAP-DEF",
        "P_SCRAP_DEF",
        "P SCRAP DEF",
    )
    coil_def_tokens = (
        "C_DEF",
        "C_DEFCT",
        "C_DEFECT",
        "C_SCRAP-DEF",
        "C_SCRAP_DEF",
        "C SCRAP DEF",
    )

    if any(token in combined for token in coil_def_tokens):
        return "COIL_DEFECTIVE"
    if any(token in combined for token in plate_def_tokens):
        return "PLATE_DEFECTIVE"
    if "_DEF" in combined or "-DEF" in combined or "DEFECT" in combined or "DEFCT" in combined:
        return "DEFECTIVE"
    return ""


def special_label(special_category: Any) -> str:
    key = clean_code(special_category)
    return SPECIAL_CATEGORY_LABELS.get(key, normalize_text(special_category))


def is_excluded_for_vehicle_loading(pk_mat_batch: Any, material_number: Any) -> tuple[bool, str, str]:
    """Return ``(excluded, category, human_reason)`` for sequencing decisions."""
    category = detect_special_category(pk_mat_batch, material_number)
    if not category:
        return False, "", ""
    return True, category, special_label(category)
