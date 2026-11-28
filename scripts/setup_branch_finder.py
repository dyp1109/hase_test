"""Upgrade the curated view and import place coordinates without rebuilding branches."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from branch_finder.database import prepare_database

if __name__ == "__main__":
    print("Updated service view or place coordinates." if prepare_database() else "Service view and place coordinates are up to date.")
