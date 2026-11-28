import csv
import json
import math
import shutil
import sqlite3
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest

from branch_finder import locations
from branch_finder.conversation import ConversationState, submit
from branch_finder.database import DEFAULT_DB, connect
from branch_finder.models import ConversationDecision, QueryIntent
from branch_finder.places import import_places, place_metadata, resolve_place
from branch_finder.retrieval import retrieve, validate
from branch_finder.service import answer


def query(**fields):
    return QueryIntent(**dict(route="structured", location="Zenith Harbor", services=[],
                              deposit_currency=None, withdrawal_currency=None,
                              document_question=None, clarification=None, **fields))


def intent(**fields):
    values = query().model_dump()
    values.update(fields)
    return QueryIntent(**values)


def write_places(path, records):
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=["geoname_id", "place", "latitude", "longitude",
                                                 "feature_class", "feature_code", "admin1_code",
                                                 "ascii_name", "alternate_names"])
        writer.writeheader()
        for place_id, name, lat, lon in records:
            writer.writerow(dict(geoname_id=place_id, place=name, latitude=lat, longitude=lon,
                                 feature_class="P", feature_code="PPL", admin1_code="00",
                                 ascii_name="Not A Match", alternate_names="Hidden Alias"))


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "branches.sqlite"
    shutil.copyfile(DEFAULT_DB, path)
    source = tmp_path / "places.csv"
    write_places(source, [(2, "Zenith Harbor", 0, 0), (1, "Zenith Harbor", 10, 10),
                          (3, "Upper Zenith Harbor", 20, 20)])
    import_places(path, source)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE locations SET lat='40', lng='40', cash_deposit='N', counter='N'")
    return path, source


def resolve(path, name):
    snapshot = locations.load_normalization()
    with connect(path) as db:
        return resolve_place(db, snapshot.normalize(name), place_metadata(db, snapshot=snapshot), snapshot=snapshot)


def turn(state, path, new_search=True, changed_fields=None, **fields):
    decision = ConversationDecision(action="search", new_search=new_search, intent=intent(**fields),
                                    changed_fields=changed_fields or [], all_locations=False,
                                    clarification=None)
    return submit(state, "Find branches", path, interpreter=lambda *_: decision)


def test_import_idempotence_refresh_and_rollback(database):
    path, source = database
    with connect(path) as db:
        before = place_metadata(db)
        assert db.execute("SELECT count(*) FROM places").fetchone()[0] == 3
        assert db.execute("SELECT typeof(latitude) FROM places LIMIT 1").fetchone()[0] == "real"
    assert not import_places(path, source)
    write_places(source, [(9, "New Place", 22, 114)])
    assert import_places(path, source)
    with connect(path) as db:
        refreshed = place_metadata(db)
        assert before["sha256"] != refreshed["sha256"]
    for records in [[(9, "Bad Place", "nan", 114)], [(9, "One", 22, 114), (9, "Two", 22, 114)], []]:
        write_places(source, records)
        with pytest.raises(ValueError):
            import_places(path, source)
        with connect(path) as db:
            assert place_metadata(db) == refreshed
            assert db.execute("SELECT place FROM places").fetchone()[0] == "New Place"
            assert db.execute("SELECT count(*) FROM locations").fetchone()[0] == 316


def test_exact_then_all_word_matching_and_csv_order(database):
    path, _ = database
    exact = resolve(path, "  ZENITH   Harbor  ")
    assert exact["geoname_id"] == 2 and exact["match_method"] == "exact"
    words = resolve(path, "Harbor Zenith")
    assert words["geoname_id"] == 2 and words["match_method"] == "words"
    assert resolve(path, "Zenith Unknown") is None
    assert resolve(path, "Zenith Harbr") is None
    assert resolve(path, "Hidden Alias") is None
    assert resolve(path, "Not A Match") is None


def test_normalization_changes_apply_without_runtime_writes(database, tmp_path, monkeypatch):
    path, source = database
    config = locations.load_aliases()
    config["custom"] = {"Zenith Harbor": ["My Spot"]}
    alias_path = tmp_path / "aliases.json"
    alias_path.write_text(json.dumps(config))
    monkeypatch.setattr(locations, "ALIAS_PATH", alias_path)
    assert resolve(path, "My Spot")["geoname_id"] == 2
    assert import_places(path, source)
    assert not import_places(path, source)


def test_radius_union_filters_and_invalid_coordinates(database):
    path, _ = database
    # Equator: latitude delta gives an independently specified metric distance.
    with sqlite3.connect(path) as db:
        for location_id, metres in [(1, 499), (2, 500), (3, 501), (4, 1000), (5, 200)]:
            db.execute("UPDATE locations SET site_name_en=?, site_address_en='Other Road', lat=?, lng='0', "
                       "cash_deposit='Y', counter='Y', cash_deposit_currency='HKD', cash_withdrawal_currency='USD' WHERE id=?",
                       ("Zenith Harbor Branch" if location_id == 4 else "Other Branch", str(math.degrees(metres / 6_371_000)), location_id))
        db.execute("UPDATE locations SET cash_deposit='N' WHERE id=5")
        db.execute("UPDATE locations SET site_name_en='Zenith Harbor Branch', lat='invalid', lng='0', "
                   "cash_deposit='Y', counter='Y', cash_deposit_currency='HKD', cash_withdrawal_currency='USD' WHERE id=6")
    result = retrieve(intent(services=["cash_deposit", "counter"], deposit_currency="HKD", withdrawal_currency="USD"), path)
    assert [row["location_id"] for row in result.rows] == [1, 2, 4, 6]
    assert [row["match_reason"] for row in result.rows] == ["nearby", "nearby", "text", "text"]
    assert result.rows[-1]["distance_m"] is None
    assert validate(result, intent(services=["cash_deposit", "counter"], deposit_currency="HKD", withdrawal_currency="USD"), path)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE locations SET site_name_en='Zenith Harbor Branch' WHERE id=1")
    result = retrieve(intent(services=["cash_deposit"]), path)
    assert result.rows[0]["match_reason"] == "both"
    assert len({row["location_id"] for row in result.rows}) == result.total


def test_distance_limit_followups_and_snapshot_changes(database):
    path, source = database
    with sqlite3.connect(path) as db:
        for location_id in range(1, 26):
            db.execute("UPDATE locations SET lat=?, lng='0', cash_deposit='Y' WHERE id=?",
                       (str(math.degrees((26 - location_id) / 6_371_000)), location_id))
    state = ConversationState()
    first = turn(state, path)
    saved = deepcopy(first)
    assert first["result"]["total"] == 25
    assert [row["location_id"] for row in first["result"]["rows"]] == list(range(25, 5, -1))
    assert len(first["result"]["rows"]) == 20
    assert "Showing 20 of 25" in first["content"]
    assert state.messages[1] == saved
    filtered = turn(state, path, new_search=False, changed_fields=["services"], services=["cash_deposit"])
    assert filtered["result"]["origin"] == first["result"]["origin"]
    write_places(source, [(4, "Zenith Harbor", 1, 1)])
    import_places(path, source)
    assert turn(state, path, new_search=False, changed_fields=["services"])["status"] == "clarification_required"
    refreshed = turn(state, path)
    assert refreshed["result"]["origin"]["geoname_id"] == 4
    changed = turn(state, path, new_search=False, changed_fields=["location"], location="Unknown Place")
    assert changed["result"]["origin"] is None


@pytest.mark.parametrize("field", ["distance", "origin", "order", "membership", "radius", "place_snapshot"])
def test_validation_rejects_geographic_tampering(database, field):
    path, _ = database
    with sqlite3.connect(path) as db:
        db.execute("UPDATE locations SET lat='0', lng='0' WHERE id<=2")
    result = retrieve(intent(), path)
    if field == "distance":
        result.rows[0]["distance_m"] += 1
    elif field == "origin":
        result.origin["latitude"] += 1
    elif field == "order":
        result.rows.reverse()
    elif field == "membership":
        result.rows.pop()
    elif field == "radius":
        result.radius_m = 1000
    else:
        result.place_metadata["sha256"] = "altered"
    assert not validate(result, intent(), path)


def test_real_sheung_shui_and_ui(monkeypatch):
    from streamlit.testing.v1 import AppTest
    result = answer(intent(location="Sheung Shui"))
    branch = next(row for row in result["rows"] if row["site_name_en"] == "San Fung Avenue Branch")
    assert result["origin"]["geoname_id"] == 6954473
    assert branch["distance_m"] == pytest.approx(387, abs=1)
    assert branch["match_reason"] == "nearby"
    assert "Nearby radius: 500 m" in result["message"]
    decision = ConversationDecision(action="search", new_search=True, intent=intent(location="Sheung Shui"),
                                    changed_fields=[], all_locations=False, clarification=None)
    monkeypatch.setattr("branch_finder.conversation.interpret_turn", lambda *_: decision)
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=15).run()
    app.chat_input[0].set_value("Find branches near Sheung Shui").run()
    assert not app.exception
    assert "Distance (m)" in app.dataframe[0].value.columns
    assert "Match reason" in app.dataframe[0].value.columns


def test_place_import_and_alias_refresh_scan_read_config_once(database, tmp_path, monkeypatch):
    path, source = database
    config = locations.load_aliases()
    config["custom"] = {"Zenith Harbor": ["My Spot"]}
    alias_path = tmp_path / "aliases.json"
    alias_path.write_text(json.dumps(config))
    monkeypatch.setattr(locations, "ALIAS_PATH", alias_path)
    original_read = Path.read_bytes
    config_reads = []

    def read_bytes(file):
        if file == alias_path:
            config_reads.append(file)
        return original_read(file)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    result = retrieve(intent(location="My Spot"), path)
    assert result.origin["geoname_id"] == 2
    assert result.place_metadata["normalization_hash"] != result.place_metadata["active_normalization_hash"]
    assert len(config_reads) == 1
    config_reads.clear()
    assert import_places(path, source)
    assert len(config_reads) == 1
    with connect(path) as db:
        stored_hash = db.execute("SELECT normalization_hash FROM place_import_metadata").fetchone()[0]
    assert stored_hash == result.place_metadata["active_normalization_hash"]
    config_reads.clear()
    assert not import_places(path, source)
    assert len(config_reads) == 1
