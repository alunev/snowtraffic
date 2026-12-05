"""Shared by both pollers."""
import sqlite3


def roll_back_hot_journal(db_path):
    """Open the database read-write and read from it, which makes SQLite roll back a hot
    journal a killed run left behind. The API's read-only connections cannot, and fail
    until someone does, so each poller does this first on every run, before it fetches
    anything: a run whose fetch fails clears the journal too. Never raises."""
    try:
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as e:
        print(f"ERROR opening the database: {e}")
