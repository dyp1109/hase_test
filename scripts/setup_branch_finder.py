"""Create the curated view when missing, without rebuilding source data."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from branch_finder.database import prepare_database

if __name__ == "__main__":
    print("Created service view." if prepare_database() else "Service view already exists.")
