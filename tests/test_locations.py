import json

import pytest

from branch_finder import locations
from branch_finder.database import connect, district_names
from branch_finder.conversation import ConversationState, submit
from branch_finder.models import ConversationDecision, QueryIntent
from branch_finder.retrieval import retrieve, validate


def query(**fields):
    return QueryIntent(**{"route": "structured", "location": None, "services": [], "deposit_currency": None,
                          "withdrawal_currency": None, "document_question": None,
                          "clarification": None, **fields})


@pytest.mark.parametrize("alias, canonical", [
    ("NT", "New Territories"), ("n.t.", "New Territories"),
    ("NT East", "New Territories East"), ("NT West", "New Territories West"),
    ("HKI", "Hong Kong Island"), ("KLN", "Kowloon"),
    ("Wan Chai", "Wanchai"), ("Sha Tin", "Shatin"),
    ("Central and Western", "Central & Western"), ("SSP", "Sham Shui Po"),
    ("WTS", "Wong Tai Sin"), ("YTM", "Yau Tsim Mong"),
    ("Islands District", "Outlying Islands"), ("North District", "North"),
    ("  wAn   ChAi District  ", "Wanchai"),
])
def test_alias_search_matches_canonical(alias, canonical):
    assert locations.normalize_location(alias) == canonical
    result = retrieve(query(location=alias))
    expected = retrieve(query(location=canonical))
    assert result.total > 0
    assert result.rows == expected.rows
    assert result.total == expected.total
    assert result.text_params[0] == canonical
    assert validate(result, query(location=alias))


def test_alias_config_covers_database_names():
    config = locations.load_aliases()
    assert set(config["sub_districts"]) == set(district_names())
    with connect() as db:
        regions = {r[0] for r in db.execute(
            "SELECT DISTINCT district_name FROM branch_service_summary WHERE district_name IS NOT NULL")}
    assert set(config["regions"]) == regions | {"New Territories", "Kowloon"}


def test_alias_boundaries_and_multiple_locations():
    assert locations.normalize_location("100 Wan Chai Road, NT") == "100 Wanchai Road, New Territories"
    for text in ["NTUC", "CENTRE", "Shatinville", "HK", "ST"]:
        assert locations.normalize_location(text) == text
    assert locations.normalize_location(None) is None


@pytest.mark.parametrize("alias, canonical", [("Wan Chai", "Wanchai"), ("NT", "New Territories")])
def test_location_aliases_and_combined_filters(alias, canonical):
    aliased = query(location=alias, services=["cash_deposit"])
    expected = retrieve(query(location=canonical, services=["cash_deposit"]))
    result = retrieve(aliased)
    assert result.total > 0
    assert result.rows == expected.rows
    assert result.total == expected.total
    assert validate(result, aliased)


def test_config_edits_are_loaded_on_next_search(tmp_path, monkeypatch):
    config = locations.load_aliases()
    config["sub_districts"]["Wanchai"].append("Custom Place")
    path = tmp_path / "aliases.json"
    path.write_text(json.dumps(config))
    monkeypatch.setattr(locations, "ALIAS_PATH", path)
    assert locations.normalize_location("Custom Place") == "Wanchai"
    config["sub_districts"]["Wanchai"].remove("Custom Place")
    path.write_text(json.dumps(config))
    assert locations.normalize_location("Custom Place") == "Custom Place"


def test_normalization_preserves_original_intent():
    original = query(location="NT")
    normalized = locations.normalize_intent(original)
    assert normalized.location == "New Territories"
    assert original.location == "NT"


def test_chat_normalizes_alias_and_keeps_it_for_followups():
    state = ConversationState()
    def interpret(question, available, context):
        return ConversationDecision(
            action="search", new_search=not state.messages[:-1],
            intent=query(location="NT") if state.active is None else query(services=["cash_deposit"]),
            changed_fields=["location"] if state.active is None else ["services"],
            all_locations=False, clarification=None)
    first = submit(state, "Locations in NT", interpreter=interpret)
    assert first["status"] == "complete"
    assert state.active.location == "New Territories"
    assert "New Territories" in first["content"]
    second = submit(state, "Only cash deposit machines", interpreter=interpret)
    assert second["status"] == "complete"
    assert state.active.location == "New Territories"
    assert state.active.services == ["cash_deposit"]
    assert second["result"]["validation"] == "passed"


def test_aliases_normalized_before_word_fallback():
    query_intent = query(location="NT Sheung Shui")
    result = retrieve(query_intent)
    assert result.match_mode == "words" and result.total > 0
    assert result.params[:-1] == ["new", "territories", "sheung", "shui"]
    assert validate(result, query_intent)
