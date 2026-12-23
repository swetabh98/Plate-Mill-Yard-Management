import sqlite3
import os

DB_PATH = "yard_logic/yard_data.db"

def reset_plates_table():
    """
    This function connects to the database and deletes all rows from the 'plates' table.
    """
    if not os.path.exists(DB_PATH):
        print(f"Error: Database file not found at '{DB_PATH}'")
        return

    try:
        # Connect to the database
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()

        # Execute the delete command
        print("Connecting to database...")
        cur.execute("DELETE FROM plates")
        
        # Commit the changes to the database
        conn.commit()
        print("Successfully deleted all data from the 'plates' table. ✨")

    except sqlite3.Error as e:
        print(f"Database error: {e}")
    finally:
        # Close the connection
        if conn:
            conn.close()
            print("Database connection closed.")

if __name__ == "__main__":
    # Ask for confirmation before deleting
    confirm = input("Are you sure you want to delete ALL data from the 'plates' table? This cannot be undone. (yes/no): ")
    if confirm.lower() == 'yes':
        reset_plates_table()
    else:
        print("Database reset cancelled.")
