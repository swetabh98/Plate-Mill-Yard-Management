
import os
import json

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

DO_NUMBER = "QDO-277"

database_url = os.environ.get("DATABASE_URL")

if not database_url:
    raise SystemExit(
        "DATABASE_URL is not configured. "
        "Use the same database environment as your running Yard Management application."
    )

from sqlalchemy import create_engine, text

engine = create_engine(
    database_url,
    pool_pre_ping=True,
    connect_args={"connect_timeout": 10},
)

print("=" * 65)
print("WHATSAPP GATEWAY DIAGNOSTICS")
print("DO:", DO_NUMBER)
print("Database: PostgreSQL")
print("=" * 65)

with engine.connect() as con:
    columns = con.execute(
        text("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'dispatch_created_orders'
            ORDER BY ordinal_position
        """)
    ).scalars().all()

    if not columns:
        raise SystemExit(
            "dispatch_created_orders table not found in the current schema."
        )

    print("\nAvailable columns:")
    print(", ".join(columns))

    wanted = [
        "display_do_id",
        "do_key",
        "vehicle_number",
        "created_at",
        "whatsapp_status",
        "whatsapp_sent_at",
        "whatsapp_attempts",
        "whatsapp_last_error",
        "whatsapp_response",
        "attachment_filename",
    ]

    selected = [name for name in wanted if name in columns]

    if not selected:
        raise SystemExit("No expected DO columns found.")

    if "display_do_id" in columns:
        lookup = "display_do_id"
    elif "do_key" in columns:
        lookup = "do_key"
    else:
        raise SystemExit("No supported DO identifier column found.")

    sql = text(
        "SELECT " + ", ".join('"' + name + '"' for name in selected)
        + ' FROM dispatch_created_orders WHERE "'
        + lookup + '" = :do_number'
    )

    rows = con.execute(
        sql, {"do_number": DO_NUMBER}
    ).mappings().all()

    if not rows:
        print("\nDO not found using:", lookup)
    else:
        for row in rows:
            print("\n--- DATABASE RECORD ---")

            for key, value in row.items():
                print("\n" + key + ":")

                if key == "whatsapp_response" and value:
                    try:
                        obj = (
                            json.loads(value)
                            if isinstance(value, str)
                            else value
                        )
                        print(json.dumps(obj, indent=2, default=str))
                    except Exception:
                        print(value)
                else:
                    print(value)

engine.dispose()

print("\nDiagnostic completed. No database changes made.")
