# yard_actions.py
from flask import request, jsonify, redirect, abort
from yard_utils import as_str, normalize_fi_rel_text, normalize_space, utc_now_iso_z
from yard_bins import canon_bin, validate_bin_for_type

def register_action_routes(app, helpers):
    engine = helpers['engine']
    _exec = helpers['_exec']
    log_tx = helpers['log_tx']

    @app.post("/assign")
    def assign():
        f = request.form
        validate_bin_for_type(f["bin"], f.get("type", "Plate"))

        def _g(k, d=""): return f[k] if k in f else d

        now = utc_now_iso_z()
        with engine.begin() as con:
            _exec(
                con,
                """INSERT INTO plates
                  (bin,plate_id,type,length,width,thickness,pieces,weight,grade,customer,status,urgency,dispatch_mode,
                   FI_Rel_text,SBU_RelStatus,CustomerCity,Material_Status,
                   added_at,created_at,raw_json)
                  VALUES (:bin,:plate_id,:type,:length,:width,:thickness,:pieces,:weight,:grade,:customer,:status,:urgency,:dispatch_mode,
                          :FI_Rel_text,:SBU_RelStatus,:CustomerCity,:Material_Status,
                          :added_at,:created_at,:raw_json)""",
                {
                    "bin": canon_bin(f["bin"]),
                    "plate_id": _g("plate_id"),
                    "type": _g("type", "Plate"),
                    "length": _g("length"),
                    "width": _g("width"),
                    "thickness": _g("thickness"),
                    "pieces": _g("pieces"),
                    "weight": _g("weight"),
                    "grade": _g("grade"),
                    "customer": _g("customer"),
                    "status": _g("status"),
                    "urgency": _g("urgency"),
                    "dispatch_mode": _g("dispatch_mode"),
                    "FI_Rel_text": normalize_fi_rel_text(_g("FI_Rel_text")),
                    "SBU_RelStatus": normalize_space(_g("SBU_RelStatus")),
                    "CustomerCity": normalize_space(_g("CustomerCity")),
                    "Material_Status": normalize_space(_g("Material_Status")),
                    "added_at": now,
                    "created_at": now,
                    "raw_json": None,
                },
            )

        after = {
            "plate_id": _g("plate_id"), "type": _g("type", "Plate"), "length": _g("length"), "width": _g("width"),
            "thickness": _g("thickness"), "pieces": _g("pieces"), "weight": _g("weight"), "grade": _g("grade"),
            "customer": _g("customer"), "status": _g("status"), "urgency": _g("urgency"), "dispatch_mode": _g("dispatch_mode"),
            "FI_Rel_text": normalize_fi_rel_text(_g("FI_Rel_text")), "SBU_RelStatus": normalize_space(_g("SBU_RelStatus")),
            "CustomerCity": normalize_space(_g("CustomerCity")), "bin": canon_bin(f["bin"]),
            "added_at": now, "created_at": now,
        }

        log_tx(
            item_type=after["type"], item_id=after["plate_id"], action="added", source_bin=None, dest_bin=after["bin"],
            before=None, after=after, status=after.get("status"), customer=after.get("customer"), urgency=after.get("urgency"),
        )

        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"ok": True})
        return redirect("/")

    @app.post("/edit")
    def edit_item():
        pid = (request.form.get("plate_id") or "").strip()
        if not pid: abort(400, "plate_id is required")

        allowed = [
            "type", "customer", "grade", "length", "width", "thickness",
            "pieces", "weight", "status", "bin", "urgency", "dispatch_mode",
            "FI_Rel_text", "SBU_RelStatus", "CustomerCity",
        ]

        with engine.begin() as con:
            before_row = _exec(con, """
                SELECT id, * FROM plates WHERE plate_id=:pid
                ORDER BY COALESCE(updated_at,added_at,created_at) DESC, id DESC LIMIT 1
            """, {"pid": pid}).mappings().first()
            if not before_row: abort(404, "Item not found")

            before = dict(before_row)
            fields = {}

            for k in allowed:
                if k in request.form:
                    v = request.form.get(k)
                    v = as_str(v) if isinstance(v, str) else v
                    fields[k] = (None if (isinstance(v, str) and v == "") else v)

            if not fields: abort(400, "No editable fields provided")

            if "FI_Rel_text" in fields: fields["FI_Rel_text"] = normalize_fi_rel_text(fields.get("FI_Rel_text"))
            if "SBU_RelStatus" in fields: fields["SBU_RelStatus"] = normalize_space(fields.get("SBU_RelStatus"))
            if "CustomerCity" in fields: fields["CustomerCity"] = normalize_space(fields.get("CustomerCity"))
            if "customer" in fields: fields["customer"] = normalize_space(fields.get("customer"))

            if "bin" in fields and fields["bin"]:
                new_bin = canon_bin(fields["bin"])
                validate_bin_for_type(new_bin, fields.get("type") or before.get("type") or "Plate")
                fields["bin"] = new_bin

            fields["updated_at"] = utc_now_iso_z()

            set_clause = ", ".join([f"{k}=:{k}" for k in fields.keys()])
            params = dict(fields)
            params["rid"] = before_row["id"]

            _exec(con, f"UPDATE plates SET {set_clause} WHERE id=:rid", params)
            after = _exec(con, "SELECT * FROM plates WHERE id=:rid", {"rid": before_row["id"]}).mappings().first()

        log_tx(
            item_type=(after["type"] if after else before.get("type")), item_id=(after["plate_id"] if after else pid),
            action="edited", source_bin=before.get("bin"), dest_bin=(after.get("bin") if after else None),
            before=before, after=dict(after) if after else None, status=(after.get("status") if after else before.get("status")),
            customer=(after.get("customer") if after else before.get("customer")), urgency=(after.get("urgency") if after else before.get("urgency")),
        )

        if request.headers.get("X-Requested-With") == "fetch": return jsonify({"ok": True})
        return redirect("/")

    @app.post("/move")
    def move_plate():
        p = request.get_json(silent=True) if request.is_json else request.form
        pid = (p.get("plate_id") or "").strip()
        new_bin = canon_bin((p.get("new_bin") or "").strip().upper())
        if not pid or not new_bin: abort(400, "plate_id and new_bin are required")

        with engine.begin() as con:
            row = _exec(con, """
                SELECT id, * FROM plates WHERE plate_id=:pid
                ORDER BY COALESCE(updated_at,added_at,created_at) DESC, id DESC LIMIT 1
            """, {"pid": pid}).mappings().first()
            if not row: abort(404, "Item not found.")

            row = dict(row)
            old_bin = canon_bin(row.get("bin") or "")
            item_type = (row.get("type") or "Plate").strip()

            if new_bin == old_bin:
                if request.headers.get("X-Requested-With") == "fetch" or request.is_json:
                    return jsonify({"ok": True, "moved": False, "bin": old_bin})
                return redirect("/")

            validate_bin_for_type(new_bin, item_type)
            _exec(con, "UPDATE plates SET bin=:b, updated_at=:u WHERE id=:rid", {"b": new_bin, "u": utc_now_iso_z(), "rid": row["id"]})

        after = dict(row)
        after["bin"] = new_bin
        after["updated_at"] = utc_now_iso_z()

        log_tx(
            item_type=row.get("type") or "Plate", item_id=row.get("plate_id") or pid, action="moved",
            source_bin=old_bin, dest_bin=new_bin, before=row, after=after,
            status=after.get("status"), customer=after.get("customer"), urgency=after.get("urgency"),
        )

        if request.headers.get("X-Requested-With") == "fetch" or request.is_json:
            return jsonify({"ok": True, "moved": True, "bin": new_bin})
        return redirect("/")

    @app.post("/unassign")
    def unassign():
        pid = (request.form.get("plate_id") or "").strip()
        if not pid: abort(400, "plate_id is required")

        with engine.begin() as con:
            before_row = _exec(con, """
                SELECT id, * FROM plates WHERE plate_id=:pid
                ORDER BY COALESCE(updated_at,added_at,created_at) DESC, id DESC LIMIT 1
            """, {"pid": pid}).mappings().first()

            if before_row:
                _exec(con, "DELETE FROM plates WHERE id=:rid", {"rid": before_row["id"]})
                before = dict(before_row)
                log_tx(
                    item_type=before.get("type") or "Plate", item_id=before.get("plate_id") or pid, action="removed",
                    source_bin=before.get("bin"), dest_bin=None, before=before, after=None,
                    status=before.get("status"), customer=before.get("customer"), urgency=before.get("urgency"),
                )

        if request.headers.get("X-Requested-With") == "fetch": return jsonify({"ok": True})
        return redirect("/")