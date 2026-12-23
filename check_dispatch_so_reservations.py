from __future__ import annotations

import json
import sqlite3
from collections import defaultdict

import app
import dispatch
import dispatch_suggestions_citywise as core


TARGET_SOS = {
    "6005021195",
    "6005018305",
    "6005014412",
}


def clean(value):
    return str(value or "").strip()


def as_float(value):
    try:
        return float(value or 0)
    except Exception:
        return 0.0


def norm_so(value):
    try:
        return core._norm_so_no(value)
    except Exception:
        return clean(value)


def batch_id(item):
    return clean(
        item.get("plate_id")
        or item.get("item_id")
        or item.get("Batch")
        or item.get("batch")
    )


def so_item(item):
    return clean(
        item.get("SO_ITEM")
        or item.get("so_item")
    )


def bin_code(item):
    return clean(
        item.get("bin")
        or item.get("Batch Storage Bin")
        or item.get("batch_storage_bin")
    )


def material_identity(item):
    try:
        return core.quick_material_identity(item)
    except Exception:
        return ""


# ------------------------------------------------------------
# DATABASE
# ------------------------------------------------------------

db = dispatch._created_db_path(app.app)

print("=" * 150)
print("DISPATCH SO RESERVATION AUDIT")
print("=" * 150)
print("DATABASE:", db)
print("TARGET SOs:", ", ".join(sorted(TARGET_SOS)))
print("=" * 150)

con = sqlite3.connect(db)
con.row_factory = sqlite3.Row


# ------------------------------------------------------------
# ACTIVE CREATED DOs
# ------------------------------------------------------------

created_rows = con.execute(
    """
    SELECT
        do_key,
        display_do_id,
        created_at,
        vehicle_number,
        loading_date,
        plan_id,
        plan_version,
        COALESCE(is_restored, 0) AS is_restored,
        restored_at,
        snapshot_json
    FROM dispatch_created_orders
    ORDER BY created_at DESC
    """
).fetchall()


active_created = []
restored_created = []

for row in created_rows:

    try:
        lot = json.loads(row["snapshot_json"] or "{}")
    except Exception:
        continue

    items = lot.get("items") or []

    for item in items:

        so = norm_so(
            item.get("SO_No")
            or item.get("so_no")
        )

        if so not in TARGET_SOS:
            continue

        rec = {
            "so": so,
            "batch": batch_id(item),
            "so_item": so_item(item),
            "bin": bin_code(item),
            "weight": as_float(item.get("weight")),
            "identity": material_identity(item),
            "do_key": clean(row["do_key"]),
            "display_do_id": clean(row["display_do_id"]),
            "vehicle": clean(row["vehicle_number"]),
            "created_at": clean(row["created_at"]),
            "loading_date": clean(row["loading_date"]),
            "plan_id": row["plan_id"],
            "plan_version": row["plan_version"],
            "is_restored": int(row["is_restored"] or 0),
            "restored_at": clean(row["restored_at"]),
        }

        if rec["is_restored"]:
            restored_created.append(rec)
        else:
            active_created.append(rec)


active_by_identity = defaultdict(list)

for rec in active_created:
    ident = clean(rec["identity"]).upper()
    if ident:
        active_by_identity[ident].append(rec)


# ------------------------------------------------------------
# SHOW ACTIVE CREATED DO RESERVATIONS
# ------------------------------------------------------------

print()
print("=" * 150)
print("1. ACTIVE CREATED DO MATERIAL")
print("=" * 150)

for so in sorted(TARGET_SOS):

    rows = [x for x in active_created if x["so"] == so]

    print()
    print("SO:", so)
    print("-" * 150)

    if not rows:
        print("NO ACTIVE CREATED DO MATERIAL FOUND")
        continue

    total = 0.0

    for x in rows:

        total += x["weight"]

        print(
            f"DO={x['display_do_id'] or x['do_key']} | "
            f"VEHICLE={x['vehicle']} | "
            f"CREATED={x['created_at']} | "
            f"BATCH={x['batch']} | "
            f"ITEM={x['so_item']} | "
            f"BIN={x['bin']} | "
            f"WT={x['weight']:.3f} T"
        )

    print("-" * 150)
    print(
        f"ACTIVE CREATED DO TOTAL: "
        f"{len(rows)} rows | {total:.3f} T"
    )


# ------------------------------------------------------------
# SHOW RESTORED DO HISTORY
# ------------------------------------------------------------

print()
print("=" * 150)
print("2. RESTORED CREATED DO HISTORY - SHOULD NOT RESERVE")
print("=" * 150)

for so in sorted(TARGET_SOS):

    rows = [x for x in restored_created if x["so"] == so]

    print()
    print("SO:", so)

    if not rows:
        print("No restored DO material.")
        continue

    for x in rows:
        print(
            f"RESTORED | "
            f"DO={x['display_do_id'] or x['do_key']} | "
            f"VEHICLE={x['vehicle']} | "
            f"BATCH={x['batch']} | "
            f"ITEM={x['so_item']} | "
            f"BIN={x['bin']} | "
            f"WT={x['weight']:.3f} T | "
            f"RESTORED_AT={x['restored_at']}"
        )


# ------------------------------------------------------------
# CURRENT RESERVATION SET USED BY APPLICATION
# ------------------------------------------------------------

try:
    reserved_set = dispatch._quick_so_reserved_batch_ids(db)
except Exception as exc:
    print()
    print("ERROR GETTING CURRENT RESERVATION SET:")
    print(repr(exc))
    reserved_set = set()


print()
print("=" * 150)
print("3. APPLICATION RESERVATION SET")
print("=" * 150)
print("TOTAL RESERVATION IDENTITIES:", len(reserved_set))


# ------------------------------------------------------------
# FETCH LIVE GOOGLE SHEET USING APPLICATION
# ------------------------------------------------------------

print()
print("=" * 150)
print("4. FETCHING CURRENT LIVE GOOGLE SHEET")
print("=" * 150)

try:
    live_rows = core._fetch_google_sheet_rows()
except TypeError:
    live_rows = core._fetch_google_sheet_rows(force_refresh=True)

print("LIVE ROWS LOADED:", len(live_rows))


# ------------------------------------------------------------
# CONVERT LIVE ROWS USING SAME APPLICATION PROBE
# ------------------------------------------------------------

live_target_rows = []

for index, row in enumerate(live_rows):

    try:
        probe = core._row_to_quick_probe(row, index)
    except Exception as exc:
        print(
            "PROBE ERROR:",
            index,
            repr(exc)
        )
        continue

    so = norm_so(
        probe.get("SO_No")
        or probe.get("so_no")
    )

    if so not in TARGET_SOS:
        continue

    probe = dict(probe)
    probe["_audit_so"] = so
    probe["_audit_identity"] = material_identity(probe)

    live_target_rows.append(probe)


# ------------------------------------------------------------
# CLASSIFY EVERY LIVE ROW USING APPLICATION LOGIC
# ------------------------------------------------------------

print()
print("=" * 150)
print("5. LIVE GOOGLE SHEET - BATCH BY BATCH")
print("=" * 150)

summary = {}

for so in sorted(TARGET_SOS):

    rows = [
        x for x in live_target_rows
        if x["_audit_so"] == so
    ]

    live_total = 0.0
    fg_total = 0.0
    eligible_total = 0.0
    reserved_total = 0.0
    excluded_total = 0.0

    live_count = len(rows)
    fg_count = 0
    eligible_count = 0
    reserved_count = 0
    excluded_count = 0

    print()
    print("#" * 150)
    print("SO:", so)
    print("#" * 150)

    if not rows:
        print("NO LIVE GOOGLE SHEET ROWS FOUND FOR THIS SO")
        summary[so] = {}
        continue

    for probe in rows:

        weight = as_float(probe.get("weight"))
        status = clean(probe.get("status")).upper()
        batch = batch_id(probe)
        item = so_item(probe)
        bincode = bin_code(probe)
        ident = clean(probe.get("_audit_identity")).upper()

        live_total += weight

        if status == "FG":
            fg_total += weight
            fg_count += 1

        try:
            eligible, reason = core._quick_material_classification(
                probe,
                reserved_set,
            )
        except Exception as exc:
            eligible = False
            reason = f"CLASSIFICATION ERROR: {exc!r}"

        try:
            is_reserved = core._quick_reserved(
                probe,
                reserved_set,
            )
        except Exception:
            is_reserved = (
                ("I:" + ident) in reserved_set
                if ident
                else False
            )

        if eligible:
            state = "AVAILABLE"
            eligible_total += weight
            eligible_count += 1

        elif is_reserved:
            state = "CREATED-DO RESERVED"
            reserved_total += weight
            reserved_count += 1

        else:
            state = "EXCLUDED"
            excluded_total += weight
            excluded_count += 1

        print(
            f"{state:20} | "
            f"STATUS={status:4} | "
            f"BATCH={batch:15} | "
            f"ITEM={item:6} | "
            f"BIN={bincode:10} | "
            f"WT={weight:8.3f} T | "
            f"REASON={reason or '-'}"
        )

        if is_reserved and ident:

            matches = active_by_identity.get(ident, [])

            if matches:
                for match in matches:
                    print(
                        " " * 23
                        + ">>> RESERVED BY "
                        + f"DO={match['display_do_id'] or match['do_key']} | "
                        + f"VEHICLE={match['vehicle']} | "
                        + f"CREATED={match['created_at']} | "
                        + f"DO_BATCH={match['batch']} | "
                        + f"DO_ITEM={match['so_item']} | "
                        + f"DO_BIN={match['bin']} | "
                        + f"DO_WT={match['weight']:.3f} T"
                    )
            else:
                print(
                    " " * 23
                    + ">>> WARNING: identity is reserved but no matching "
                      "active Created DO was found in the diagnostic map."
                )

    summary[so] = {
        "live_rows": live_count,
        "live_weight": live_total,
        "fg_rows": fg_count,
        "fg_weight": fg_total,
        "eligible_rows": eligible_count,
        "eligible_weight": eligible_total,
        "reserved_rows": reserved_count,
        "reserved_weight": reserved_total,
        "excluded_rows": excluded_count,
        "excluded_weight": excluded_total,
    }

    print()
    print("-" * 150)
    print(
        f"LIVE ALL      : {live_count:3} rows | "
        f"{live_total:10.3f} T"
    )
    print(
        f"LIVE FG       : {fg_count:3} rows | "
        f"{fg_total:10.3f} T"
    )
    print(
        f"CREATED DO    : {reserved_count:3} rows | "
        f"{reserved_total:10.3f} T"
    )
    print(
        f"OTHER EXCLUDE : {excluded_count:3} rows | "
        f"{excluded_total:10.3f} T"
    )
    print(
        f"AVAILABLE     : {eligible_count:3} rows | "
        f"{eligible_total:10.3f} T"
    )
    print("-" * 150)


# ------------------------------------------------------------
# FINAL SUMMARY
# ------------------------------------------------------------

print()
print()
print("=" * 150)
print("FINAL SUMMARY")
print("=" * 150)

for so in sorted(TARGET_SOS):

    s = summary.get(so) or {}

    if not s:
        print(f"SO {so}: NO LIVE ROWS")
        continue

    print(
        f"SO {so} | "
        f"Live={s['live_weight']:.3f} T | "
        f"FG={s['fg_weight']:.3f} T | "
        f"CreatedDO={s['reserved_weight']:.3f} T | "
        f"OtherExcluded={s['excluded_weight']:.3f} T | "
        f"AVAILABLE={s['eligible_weight']:.3f} T"
    )


print()
print("=" * 150)
print("ACTIVE CREATED DO RECORD SUMMARY")
print("=" * 150)

for so in sorted(TARGET_SOS):

    rows = [x for x in active_created if x["so"] == so]

    do_groups = defaultdict(lambda: {
        "weight": 0.0,
        "count": 0,
        "vehicle": "",
        "created_at": "",
    })

    for x in rows:

        key = x["display_do_id"] or x["do_key"]

        do_groups[key]["weight"] += x["weight"]
        do_groups[key]["count"] += 1
        do_groups[key]["vehicle"] = x["vehicle"]
        do_groups[key]["created_at"] = x["created_at"]

    print()
    print("SO:", so)

    if not do_groups:
        print("  NO ACTIVE CREATED DO")
        continue

    for do_no, data in do_groups.items():

        print(
            f"  DO={do_no} | "
            f"VEHICLE={data['vehicle']} | "
            f"CREATED={data['created_at']} | "
            f"BATCHES={data['count']} | "
            f"WEIGHT={data['weight']:.3f} T"
        )


con.close()

print()
print("=" * 150)
print("AUDIT COMPLETE - DATABASE WAS NOT MODIFIED")
print("=" * 150)