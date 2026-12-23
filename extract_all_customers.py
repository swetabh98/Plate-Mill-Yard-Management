import io
import requests
import pandas as pd
from datetime import datetime


# ============================================================
# CONFIGURATION
# ============================================================

GOOGLE_SHEET_CSV_URL = (
    "https://docs.google.com/spreadsheets/d/e/"
    "2PACX-1vSTxQ6lvGiCCcl-qUuAI6QK6fc0wdp43bDmx75n9PMuEUi0WP29YdVW9Q2f36C1rpcerazhb4X2VSgl/"
    "pub?output=csv"
)

OUTPUT_FILE = "All_Customers_Master.xlsx"


# ============================================================
# HELPER FUNCTIONS
# ============================================================

def clean_text(value):
    """Convert a cell value to clean text."""
    if pd.isna(value):
        return ""

    value = str(value).strip()

    # Excel/pandas sometimes converts IDs such as 12345 to 12345.0
    if value.endswith(".0"):
        try:
            return str(int(float(value)))
        except (ValueError, TypeError):
            pass

    return value


def find_column(df, possible_names):
    """
    Find a column using several possible heading names.
    Comparison ignores spaces, underscores and capitalization.
    """

    def normalize(name):
        return (
            str(name)
            .strip()
            .lower()
            .replace("_", "")
            .replace(" ", "")
            .replace("-", "")
        )

    actual_columns = {
        normalize(column): column
        for column in df.columns
    }

    for candidate in possible_names:
        normalized = normalize(candidate)

        if normalized in actual_columns:
            return actual_columns[normalized]

    return None


# ============================================================
# DOWNLOAD GOOGLE SHEET
# ============================================================

def download_sheet():

    print("Downloading Google Sheet...")

    response = requests.get(
        GOOGLE_SHEET_CSV_URL,
        timeout=(10, 60)
    )

    response.raise_for_status()

    df = pd.read_csv(
        io.StringIO(response.text),
        dtype=str,
        keep_default_na=False
    )

    print(f"Rows downloaded : {len(df):,}")
    print(f"Columns found    : {len(df.columns):,}")

    return df


# ============================================================
# BUILD CUSTOMER MASTER
# ============================================================

def build_customer_master(df):

    # --------------------------------------------------------
    # Detect columns
    # --------------------------------------------------------

    sold_to_id_col = find_column(
        df,
        [
            "Sold to party",
            "Sold-to Party",
            "Sold To Party",
            "Sold_to_party",
            "Sold to Party Code",
            "Sold-to Party Code",
        ],
    )

    sold_to_name_col = find_column(
        df,
        [
            "Sold to party Name",
            "Sold-to Party Name",
            "Sold To Party Name",
            "Sold_to_party_Name",
            "CustomerName",
            "Customer Name",
        ],
    )

    ship_to_id_col = find_column(
        df,
        [
            "Ship to party",
            "Ship-to Party",
            "Ship To Party",
            "Ship_to_party",
            "Ship to Party Code",
            "Ship-to Party Code",
        ],
    )

    ship_to_name_col = find_column(
        df,
        [
            "Ship to party Name",
            "Ship-to Party Name",
            "Ship To Party Name",
            "Ship_to_party_Name",
        ],
    )

    ship_to_city_col = find_column(
        df,
        [
            "Ship to party City",
            "Ship-to Party City",
            "Ship To Party City",
            "Ship_to_party_City",
            "Customer City",
            "City",
        ],
    )

    sold_to_city_col = find_column(
        df,
        [
            "Sold to party City",
            "Sold-to Party City",
            "Sold To Party City",
            "Sold_to_party_City",
        ],
    )

    print("\nDetected columns")
    print("-" * 60)
    print("Sold-to ID   :", sold_to_id_col)
    print("Sold-to Name :", sold_to_name_col)
    print("Sold-to City :", sold_to_city_col)
    print("Ship-to ID   :", ship_to_id_col)
    print("Ship-to Name :", ship_to_name_col)
    print("Ship-to City :", ship_to_city_col)

    if not sold_to_id_col and not sold_to_name_col:
        raise RuntimeError(
            "Could not find Sold-to customer columns in Google Sheet."
        )

    # --------------------------------------------------------
    # Build records
    # --------------------------------------------------------

    records = []

    for _, row in df.iterrows():

        record = {
            "Sold-to Party ID": (
                clean_text(row[sold_to_id_col])
                if sold_to_id_col else ""
            ),

            "Sold-to Customer Name": (
                clean_text(row[sold_to_name_col])
                if sold_to_name_col else ""
            ),

            "Sold-to City": (
                clean_text(row[sold_to_city_col])
                if sold_to_city_col else ""
            ),

            "Ship-to Party ID": (
                clean_text(row[ship_to_id_col])
                if ship_to_id_col else ""
            ),

            "Ship-to Customer Name": (
                clean_text(row[ship_to_name_col])
                if ship_to_name_col else ""
            ),

            "Ship-to City": (
                clean_text(row[ship_to_city_col])
                if ship_to_city_col else ""
            ),
        }

        # Ignore completely blank customer rows
        if not any(record.values()):
            continue

        records.append(record)

    customer_df = pd.DataFrame(records)

    # --------------------------------------------------------
    # Remove exact duplicate customer/destination combinations
    # --------------------------------------------------------

    customer_df = customer_df.drop_duplicates(
        subset=[
            "Sold-to Party ID",
            "Sold-to Customer Name",
            "Ship-to Party ID",
            "Ship-to Customer Name",
            "Ship-to City",
        ],
        keep="first",
    )

    customer_df = customer_df.sort_values(
        by=[
            "Sold-to Customer Name",
            "Ship-to Customer Name",
            "Ship-to City",
        ],
        na_position="last",
    ).reset_index(drop=True)

    return customer_df


# ============================================================
# BUILD UNIQUE SOLD-TO CUSTOMER LIST
# ============================================================

def build_unique_sold_to(customer_df):

    sold_to = customer_df[
        [
            "Sold-to Party ID",
            "Sold-to Customer Name",
            "Sold-to City",
        ]
    ].copy()

    sold_to = sold_to[
        (sold_to["Sold-to Party ID"] != "")
        | (sold_to["Sold-to Customer Name"] != "")
    ]

    sold_to = sold_to.drop_duplicates(
        subset=[
            "Sold-to Party ID",
            "Sold-to Customer Name",
        ]
    )

    sold_to = sold_to.sort_values(
        "Sold-to Customer Name"
    ).reset_index(drop=True)

    return sold_to


# ============================================================
# BUILD UNIQUE SHIP-TO LIST
# ============================================================

def build_unique_ship_to(customer_df):

    ship_to = customer_df[
        [
            "Sold-to Party ID",
            "Sold-to Customer Name",
            "Ship-to Party ID",
            "Ship-to Customer Name",
            "Ship-to City",
        ]
    ].copy()

    ship_to = ship_to[
        (ship_to["Ship-to Party ID"] != "")
        | (ship_to["Ship-to Customer Name"] != "")
    ]

    ship_to = ship_to.drop_duplicates(
        subset=[
            "Sold-to Party ID",
            "Ship-to Party ID",
            "Ship-to Customer Name",
            "Ship-to City",
        ]
    )

    ship_to = ship_to.sort_values(
        by=[
            "Sold-to Customer Name",
            "Ship-to Customer Name",
            "Ship-to City",
        ]
    ).reset_index(drop=True)

    return ship_to


# ============================================================
# EXPORT TO EXCEL
# ============================================================

def export_excel(customer_df, sold_to_df, ship_to_df):

    with pd.ExcelWriter(
        OUTPUT_FILE,
        engine="openpyxl"
    ) as writer:

        customer_df.to_excel(
            writer,
            sheet_name="Customer Master",
            index=False
        )

        sold_to_df.to_excel(
            writer,
            sheet_name="Unique Sold-To",
            index=False
        )

        ship_to_df.to_excel(
            writer,
            sheet_name="Unique Ship-To",
            index=False
        )

        # Summary
        summary = pd.DataFrame(
            {
                "Metric": [
                    "Unique Sold-to Customers",
                    "Unique Ship-to Destinations",
                    "Customer + Destination Combinations",
                    "Generated At",
                ],
                "Value": [
                    len(sold_to_df),
                    len(ship_to_df),
                    len(customer_df),
                    datetime.now().strftime(
                        "%d-%m-%Y %H:%M:%S"
                    ),
                ],
            }
        )

        summary.to_excel(
            writer,
            sheet_name="Summary",
            index=False
        )

    print("\nExcel generated successfully:")
    print(OUTPUT_FILE)


# ============================================================
# MAIN
# ============================================================

def main():

    df = download_sheet()

    customer_df = build_customer_master(df)

    sold_to_df = build_unique_sold_to(customer_df)

    ship_to_df = build_unique_ship_to(customer_df)

    print("\n" + "=" * 60)
    print("CUSTOMER SUMMARY")
    print("=" * 60)

    print(
        f"Unique Sold-to Customers       : {len(sold_to_df):,}"
    )

    print(
        f"Unique Ship-to Destinations    : {len(ship_to_df):,}"
    )

    print(
        f"Customer/Destination Combos    : {len(customer_df):,}"
    )

    export_excel(
        customer_df,
        sold_to_df,
        ship_to_df
    )


if __name__ == "__main__":
    main()