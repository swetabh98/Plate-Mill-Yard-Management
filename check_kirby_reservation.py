import sqlite3
import json
from collections import defaultdict

DB = r"instance\dispatch_state.sqlite3"
TARGET_SO = "6005014496"

con = sqlite3.connect(DB)
con.row_factory = sqlite3.Row

rows = con.execute("""
    SELECT
        s.id,
        s.do_key,
        s.status AS suggestion_status,
        p.id AS plan_id,
        p.loading_date,
        p.version,
        p.status AS plan_status,
        p.original_filename,
        s.snapshot_json
    FROM dispatch_suggested_orders s
    JOIN dispatch_plans p
      ON p.id = s.plan_id
    WHERE p.status = 'FROZEN'
      AND s.status IN ('FROZEN','RESTORED','CREATED')
    ORDER BY p.loading_date DESC, s.id DESC
""").fetchall()

print("=" * 110)
print("KIRBY FROZEN-PLAN RESERVATION AUDIT")
print("SO:", TARGET_SO)
print("=" * 110)

occurrences = []
identity_map = defaultdict(list)

for r in rows:
    try:
        lot = json.loads(r["snapshot_json"] or "{}")
    except Exception:
        continue

    for item in lot.get("items", []):
        so = str(item.get("SO_No") or item.get("so_no") or "").strip()

        if so != TARGET_SO:
            continue

        batch = str(
            item.get("plate_id")
            or item.get("item_id")
            or item.get("Batch")
            or ""
        ).strip()

        so_item = str(
            item.get("SO_ITEM")
            or item.get("so_item")
            or ""
        ).strip()

        bin_code = str(item.get("bin") or "").strip()

        try:
            weight = float(item.get("weight") or 0)
        except Exception:
            weight = 0.0

        identity = (
            batch.upper(),
            so,
            so_item,
            bin_code.upper(),
            round(weight, 3),
        )

        rec = {
            "batch": batch,
            "so_item": so_item,
            "bin": bin_code,
            "weight": weight,
            "plan_id": r["plan_id"],
            "version": r["version"],
            "date": r["loading_date"],
            "suggestion_id": r["id"],
            "suggestion_status": r["suggestion_status"],
            "do_key": r["do_key"],
            "file": r["original_filename"],
        }

        occurrences.append(rec)
        identity_map[identity].append(rec)

print()
print("ALL HISTORICAL OCCURRENCES")
print("-" * 110)

historical_weight = 0.0

for x in occurrences:
    historical_weight += x["weight"]

    print(
        f"DATE={x['date']} | "
        f"PLAN={x['plan_id']} V{x['version']} | "
        f"SUG={x['suggestion_id']} | "
        f"STATUS={x['suggestion_status']} | "
        f"BATCH={x['batch']} | "
        f"ITEM={x['so_item']} | "
        f"BIN={x['bin']} | "
        f"WT={x['weight']:.3f}"
    )

print()
print("=" * 110)
print("RAW HISTORICAL OCCURRENCES :", len(occurrences))
print("RAW HISTORICAL WEIGHT      :", round(historical_weight, 3), "T")
print("=" * 110)

print()
print("UNIQUE MATERIAL IDENTITIES RESERVED BY THE CURRENT LOGIC")
print("-" * 110)

unique_weight = 0.0

for identity, refs in sorted(
    identity_map.items(),
    key=lambda kv: (kv[0][0], kv[0][2], kv[0][3], kv[0][4])
):
    batch, so, so_item, bin_code, weight = identity
    unique_weight += weight

    dates = sorted(set(str(x["date"]) for x in refs))
    plans = sorted(set(str(x["plan_id"]) for x in refs))

    print(
        f"BATCH={batch} | "
        f"ITEM={so_item} | "
        f"BIN={bin_code} | "
        f"WT={weight:.3f} | "
        f"SEEN_IN={len(refs)} frozen suggestions | "
        f"DATES={','.join(dates)} | "
        f"PLANS={','.join(plans)}"
    )

print()
print("=" * 110)
print("UNIQUE RESERVED IDENTITIES :", len(identity_map))
print("UNIQUE RESERVED WEIGHT     :", round(unique_weight, 3), "T")
print("=" * 110)

con.close()