"""Import and resolve CSV place names. Runtime resolution is read-only."""
import csv
import hashlib
import io
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from branch_finder.locations import NormalizationSnapshot, load_normalization, location_words
from branch_finder.logging_utils import log_event

DEFAULT_PLACES = Path(__file__).resolve().parents[1] / "data" / "hk_places_coord.csv"
RADIUS_M = 500


def valid_coordinates(latitude, longitude):
    try:
        lat, lon = float(latitude), float(longitude)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


def distance_m(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(math.radians, (lat1, lon1, lat2, lon2))
    a = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6_371_000 * math.asin(math.sqrt(min(1.0, max(0.0, a))))


def import_places(path: Path, source: Path = DEFAULT_PLACES) -> bool:
    raw = source.read_bytes()
    snapshot = load_normalization()
    digest, config_hash = hashlib.sha256(raw).hexdigest(), snapshot.sha256
    records = []
    ids = set()
    for order, row in enumerate(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))), 1):
        coordinates = valid_coordinates(row["latitude"], row["longitude"])
        place_id = int(row["geoname_id"])
        if not coordinates or not row["place"].strip() or place_id in ids:
            raise ValueError(f"Invalid or duplicate place at CSV row {order + 1}.")
        ids.add(place_id)
        records.append((place_id, row["place"], snapshot.place_name(row["place"]),
                        *coordinates, order, row["feature_class"], row["feature_code"], row["admin1_code"]))
    if not records:
        raise ValueError("Place CSV contains no records.")
    with closing(sqlite3.connect(path)) as db:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS places (geoname_id INTEGER PRIMARY KEY, place TEXT NOT NULL, normalized_name TEXT NOT NULL, latitude REAL NOT NULL, longitude REAL NOT NULL, csv_order INTEGER NOT NULL UNIQUE, feature_class TEXT, feature_code TEXT, admin1_code TEXT)")
            db.execute("CREATE INDEX IF NOT EXISTS places_name_idx ON places(normalized_name)")
            db.execute("CREATE TABLE IF NOT EXISTS place_import_metadata (id INTEGER PRIMARY KEY CHECK(id=1), sha256 TEXT NOT NULL, normalization_hash TEXT NOT NULL, imported_at_utc TEXT NOT NULL, row_count INTEGER NOT NULL)")
            previous = db.execute("SELECT sha256, normalization_hash FROM place_import_metadata WHERE id=1").fetchone()
            if previous == (digest, config_hash):
                return False
            db.execute("DELETE FROM places")
            db.executemany("INSERT INTO places VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", records)
            db.execute("INSERT OR REPLACE INTO place_import_metadata VALUES (1, ?, ?, ?, ?)",
                       (digest, config_hash, datetime.now(timezone.utc).isoformat(), len(records)))
    log_event("places_imported", row_count=len(records), sha256=digest)
    return True


def place_metadata(db, *, snapshot: NormalizationSnapshot | None = None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='place_import_metadata'").fetchone():
        return None
    row = db.execute("SELECT * FROM place_import_metadata WHERE id=1").fetchone()
    if row is None:
        return None
    snapshot = snapshot if snapshot is not None else load_normalization()
    return {**dict(row), "active_normalization_hash": snapshot.sha256}


def resolve_place(db, location, metadata, *, snapshot: NormalizationSnapshot):
    """Resolve an already alias-normalized location using the operation's snapshot."""
    if location is None or metadata is None:
        return None
    name = " ".join(location.casefold().split())
    words = location_words(name)
    if not words:
        raise ValueError("Enter a location containing letters or numbers.")
    # Config edits take effect immediately even before the next explicit import.
    if metadata["normalization_hash"] != metadata["active_normalization_hash"]:
        records = [{**dict(row), "normalized_name": snapshot.place_name(row["place"])}
                   for row in db.execute("SELECT * FROM places ORDER BY csv_order")]
        candidates = [row for row in records if row["normalized_name"] == name]
        mode = "exact"
        if not candidates:
            mode = "words"
            candidates = [row for row in records if all(word in row["normalized_name"] for word in words)]
    else:
        candidates = [dict(row) for row in db.execute("SELECT * FROM places WHERE normalized_name = ? ORDER BY csv_order", [name])]
        mode = "exact"
        if not candidates:
            mode = "words"
            where = " AND ".join("instr(normalized_name, ?) > 0" for _ in words)
            candidates = [dict(row) for row in db.execute(f"SELECT * FROM places WHERE {where} ORDER BY csv_order", words)]
    origin = {**candidates[0], "match_method": mode} if candidates else None
    log_event("place_resolved", location=location, match_method=mode if origin else "none",
              candidates=[{"geoname_id": row["geoname_id"], "place": row["place"],
                           "latitude": row["latitude"], "longitude": row["longitude"]} for row in candidates],
              origin=origin)
    return origin
