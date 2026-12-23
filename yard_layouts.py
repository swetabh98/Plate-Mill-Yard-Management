# yard_layouts.py
import os
import json
from flask import jsonify, render_template, redirect, url_for
from material_business_rules import detect_special_category as _detect_special_category

def register_layout_routes(app, helpers):
    canon_bin = helpers['canon_bin']
    canon_bay = helpers['canon_bay']
    get_active_bin_entries = helpers['get_active_bin_entries']
    
    BIN_OK = helpers['BIN_OK']
    BWP_BIN_WITH_SUFFIX = helpers['BWP_BIN_WITH_SUFFIX']
    BWP_BIN_OK = helpers['BWP_BIN_OK']
    CTL_BIN_OK = helpers['CTL_BIN_OK']

    # 3D-only material exclusion. The shared active-bin cache is used by many
    # other modules, so this route must never mutate or globally filter it.
    _3D_SPECIAL_CATEGORIES = {
        "DEFECTIVE",
        "PLATE_DEFECTIVE",
        "COIL_DEFECTIVE",
        "P_MIX",
        "END_CUT",
    }
    _3D_SPECIAL_ALIASES = {
        "P_DEF": "PLATE_DEFECTIVE",
        "PLATE_DEF": "PLATE_DEFECTIVE",
        "C_DEF": "COIL_DEFECTIVE",
        "COIL_DEF": "COIL_DEFECTIVE",
        "MIX": "P_MIX",
        "MIX_PLATE": "P_MIX",
        "MIX_PLATES": "P_MIX",
        "ENDCUT": "END_CUT",
        "END_CUTS": "END_CUT",
    }

    def _canonical_3d_special_category(value) -> str:
        raw = str(value or "").strip().upper().replace("-", "_").replace(" ", "_")
        while "__" in raw:
            raw = raw.replace("__", "_")
        raw = _3D_SPECIAL_ALIASES.get(raw, raw)
        return raw if raw in _3D_SPECIAL_CATEGORIES else ""

    def _raw_payload_for_3d(item: dict) -> dict:
        raw = item.get("raw_json_expanded")
        if isinstance(raw, dict):
            return raw
        raw = item.get("raw_json")
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else {}
            except Exception:
                return {}
        return {}

    def _first_3d_value(item: dict, raw: dict, *keys):
        for src in (item, raw):
            for key in keys:
                value = src.get(key)
                if value is not None and str(value).strip() != "":
                    return value
        return ""

    def _item_3d_special_category(item: dict) -> str:
        # Prefer an already-computed canonical category when present. Otherwise
        # reuse the same shared detector used by Material Status.
        existing = _first_3d_value(
            item,
            {},
            "special_category", "Special_Category", "SPECIAL_CATEGORY",
        )
        existing = _canonical_3d_special_category(existing)
        if existing:
            return existing

        raw = _raw_payload_for_3d(item)
        pk_mat_batch = _first_3d_value(
            item, raw,
            "pk_mat_batch", "PK_Mat_batch", "PK Mat Batch", "PK_MAT_BATCH",
        )
        material_number = _first_3d_value(
            item, raw,
            "material_number", "Material Number", "Material_Number",
            "MATERIAL_NUMBER", "Material", "material",
        )
        return _canonical_3d_special_category(
            _detect_special_category(pk_mat_batch, material_number)
        )

    def _filter_3d_assigned_bins(active_bins) -> dict:
        """Return a 3D-only copy with special material removed.

        The outer mapping, lists and retained item dictionaries are copied so
        the shared get_active_bin_entries() cache is never mutated by the 3D
        route. Normal item data is otherwise preserved unchanged.
        """
        filtered: dict = {}
        for bin_code, items in (active_bins or {}).items():
            clean_items = []
            for item in (items if isinstance(items, list) else []):
                if not isinstance(item, dict):
                    clean_items.append(item)
                    continue
                special_category = _item_3d_special_category(item)
                if special_category:
                    continue
                clean_items.append(dict(item))
            filtered[bin_code] = clean_items
        return filtered

    # 1. Resolve Path & Load JSON
    def _resolve_layout_path(raw_path: str) -> str:
        candidates = []
        p = (raw_path or "").strip()
        if p: candidates.append(p)
        candidates.extend([
            "yard_logic/full_yard_layout.json",
            "/mnt/data/full_yard_layout.json"
        ])
        try:
            here = os.path.dirname(os.path.abspath(__file__))
            candidates.append(os.path.join(here, "yard_logic", "full_yard_layout.json"))
            candidates.append(os.path.join(here, "full_yard_layout.json"))
        except Exception:
            pass

        for c in candidates:
            try:
                if c and os.path.exists(c):
                    return c
            except Exception:
                pass
        return p or "yard_logic/full_yard_layout.json"

    LAYOUT_PATH = _resolve_layout_path(os.getenv("YARD_LAYOUT_PATH", "yard_logic/full_yard_layout.json"))
    with open(LAYOUT_PATH, "r", encoding="utf-8") as f:
        FULL_LAYOUT_RAW = json.load(f)

    # 2. Layout Generators
    def layout_for_index() -> dict:
        labels = FULL_LAYOUT_RAW.get("labels") or []
        zones = []
        for z in FULL_LAYOUT_RAW.get("zones", []):
            left = z.get("left", z.get("x_pos"))
            top = z.get("top", z.get("y_pos"))
            width = z.get("width")
            height = z.get("height")
            if left is None or top is None or width is None or height is None:
                continue

            bin_code = canon_bin(z.get("bin") or z.get("bin_id") or z.get("id") or "")
            classes = z.get("classes") or z.get("classList") or []
            if isinstance(classes, str): classes = classes.split()
            cls = [c for c in classes if c]
            if "zone" not in cls: cls.insert(0, "zone")

            zones.append({
                "bin": bin_code,
                "text": z.get("zone") or z.get("text") or z.get("name") or "",
                "inventory_status": z.get("inventory_status", "Empty"),
                "top": int(top), "left": int(left), "width": int(width), "height": int(height),
                "classes": cls,
            })
        return {"canvas": {"width": 3600, "height": 2000}, "labels": labels, "zones": zones}

    def layout_for_3d() -> dict:
        out = {"zones": [], "labels": FULL_LAYOUT_RAW.get("labels") or []}
        for z in FULL_LAYOUT_RAW.get("zones", []):
            x = z.get("x_pos", z.get("left"))
            y = z.get("y_pos", z.get("top"))
            w = z.get("width")
            h = z.get("height")
            if x is None or y is None or w is None or h is None: continue

            out["zones"].append({
                "bin": canon_bin(z.get("bin") or ""),
                "zone": z.get("zone") or z.get("text") or z.get("name") or "",
                "inventory_status": z.get("inventory_status", "Empty"),
                "row": z.get("row") or "",
                "bay": canon_bay(z.get("bay") or ""),
                "x_pos": int(x), "y_pos": int(y), "width": int(w), "height": int(h),
            })
        return out

    _tools_layout_cache = {"zones": None, "anchors": None}

    def _enrich_layout_bins_for_tools() -> list[dict]:
        cached = _tools_layout_cache.get("zones")
        if cached is not None:
            return cached
        out = []
        for z in (layout_for_3d().get("zones") or []):
            b = canon_bin(z.get("bin") or "")
            m = BIN_OK.match(b)
            m_bwp = None if m else (BWP_BIN_WITH_SUFFIX.match(b) or BWP_BIN_OK.match(b))
            m_ctl = None if (m or m_bwp) else CTL_BIN_OK.match(b)
            if not m and not m_bwp and not m_ctl: continue

            if m: bay, row = m.group("bay").upper(), m.group("row").upper()
            elif m_bwp: bay, row = "BWP", m_bwp.group("row").upper()
            else: bay, row = "CTL", m_ctl.group("row").upper()

            x, y, w, h = int(z["x_pos"]), int(z["y_pos"]), int(z["width"]), int(z["height"])
            allows = "Plate/Coil" if bay == "AC" else "Plate"

            out.append({
                "bin": b, "zone": z.get("zone") or "", "row": row, "bay": bay,
                "x_pos": x, "y_pos": y, "width": w, "height": h,
                "excluded": False, "type": "FG" if allows else "Other",
                "allows": allows, "cx": x + (w / 2.0), "cy": y + (h / 2.0),
            })
        _tools_layout_cache["zones"] = out
        return out

    def _anchors_from_zones(zs: list[dict]) -> dict:
        if zs is _tools_layout_cache.get("zones") and _tools_layout_cache.get("anchors") is not None:
            return _tools_layout_cache["anchors"]
        rail, truck = [], []
        for z in zs:
            name = (z.get("zone") or "").lower()
            if "track" in name or "rake" in name: rail.append({"cx": z["cx"], "cy": z["cy"]})
            if "truck" in name or "loading" in name: truck.append({"cx": z["cx"], "cy": z["cy"]})
        result = {"rail": rail, "truck": truck}
        if zs is _tools_layout_cache.get("zones"):
            _tools_layout_cache["anchors"] = result
        return result

    # 3. Routes
    @app.get("/api/layout")
    def api_layout():
        return jsonify(layout_for_index())

    @app.get("/3d")
    def yard_3d_view():
        return render_template(
            "yard_3d_view.html",
            assigned_bins=_filter_3d_assigned_bins(get_active_bin_entries()),
            layout=layout_for_3d(),
            layout_json=layout_for_index(),
        )

    @app.get("/3d-layout")
    def three_d_layout_page():
        return redirect(url_for("yard_3d_view"))

    # Return generators so app.py can still use them elsewhere
    return layout_for_index, layout_for_3d, _enrich_layout_bins_for_tools, _anchors_from_zones