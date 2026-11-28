import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from branch_finder.logging_utils import log_event

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "branches.sqlite"


@contextmanager
def connect(path: Path = DEFAULT_DB):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.set_trace_callback(lambda sql: log_event("sql_query", database=str(path.resolve()), sql=sql))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only = ON")
    try:
        yield db
    finally:
        db.close()


def prepare_database(path: Path = DEFAULT_DB) -> bool:
    """Explicit setup: upgrade the view and import searchable place coordinates."""
    from branch_finder.places import import_places
    with connect(path) as db:
        present = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='branch_service_summary'"
        ).fetchone()
        current = present and any(row[1] == "search_text_en" for row in db.execute(
                "PRAGMA table_info(branch_service_summary)"))
    if not current:
        script = (ROOT / "scripts" / "branch_service_summary.sql").read_text()
        with closing(sqlite3.connect(path)) as db:
            with db:
                db.executescript(script)
    places_changed = import_places(path)
    return bool(not current or places_changed)


def currency_codes(db) -> list[str]:
    return [r[0] for r in db.execute(
        "SELECT code FROM lookup_entries WHERE category='CurrencyType/Currency' AND code IS NOT NULL"
    )]


def currency_catalog(path: Path = DEFAULT_DB) -> dict:
    with connect(path) as db:
        return {"currencies": currency_codes(db)}


def district_names(path: Path = DEFAULT_DB) -> list[str]:
    with connect(path) as db:
        return [r[0] for r in db.execute(
            "SELECT name_en FROM lookup_entries WHERE category='DistrictGroup/SubDistrict' AND name_en IS NOT NULL"
        )]
