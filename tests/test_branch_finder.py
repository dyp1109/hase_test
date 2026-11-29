import json
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from branch_finder.database import DEFAULT_DB, currency_catalog, connect, prepare_database
from branch_finder.intent import extract_intent
from branch_finder.models import QueryIntent
from branch_finder.retrieval import retrieve, validate
from branch_finder.service import answer


def intent(**kwargs):
    return QueryIntent(**{
        "route": "structured", "location": None,
        "services": [], "deposit_currency": None, "withdrawal_currency": None,
        "document_question": None, "clarification": None, **kwargs,
    })


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "branches.sqlite"
    shutil.copyfile(DEFAULT_DB, path)
    return path


def test_reference_query(database):
    query = intent(location="Central & Western", services=["cash_deposit"])
    result = retrieve(query, database)
    with connect(database) as db:
        expected = [r[0] for r in db.execute("SELECT location_id FROM branch_service_summary WHERE instr(lower(search_text_en), lower('Central & Western')) > 0 AND cash_deposit_machine='Y' ORDER BY location_id")]
    assert result.total == len(expected) == 17
    assert {r["location_id"] for r in result.rows} == set(expected)
    assert [r["distance_m"] for r in result.rows] == sorted(r["distance_m"] for r in result.rows)
    assert validate(result, query, database)


def test_combined_services_currency_and_citations(database):
    query = intent(location="Central & Western", services=["cash_deposit", "counter"], deposit_currency="HKD")
    result = answer(query, database)
    assert result["status"] == "complete"
    assert result["validation"] == "passed"
    for row in result["rows"]:
        assert row["counter_service"] == row["cash_deposit_machine"] == "Y"
        assert "HKD" in row["cash_deposit_currency"].replace(" ", "").split(",")
        assert row["citation"] == f"sql:{result['metadata']['sha256']}:{row['location_id']}"


@pytest.mark.parametrize("location", ["sheung shui", "100 San Fung Avenue", "New Territories East", "North"])
def test_location_search_across_fields(database, location):
    result = answer(intent(location=location), database)
    with connect(database) as db:
        expected = [r[0] for r in db.execute(
            "SELECT location_id FROM branch_service_summary WHERE "
            "instr(lower(coalesce(site_address_en, '')), lower(?)) > 0 OR "
            "instr(lower(coalesce(site_name_en, '')), lower(?)) > 0 OR "
            "instr(lower(coalesce(district_name, '')), lower(?)) > 0 OR "
            "instr(lower(coalesce(sub_district_name, '')), lower(?)) > 0 "
            "ORDER BY location_id", [location] * 4)]
    assert expected
    if result["origin"]:
        with connect(database) as db:
            from branch_finder.places import distance_m
            origin = result["origin"]
            distances = {row[0]: distance_m(origin["latitude"], origin["longitude"], float(row[1]), float(row[2]))
                         for row in db.execute("SELECT id, lat, lng FROM locations")}
        included = set(expected) | {key for key, value in distances.items() if value <= 500}
        ordered = sorted(included, key=lambda key: (distances[key], key))
        assert result["total"] == len(included)
        assert [row["location_id"] for row in result["rows"]] == ordered[:20]
    else:
        assert result["total"] == len(expected)
        assert [r["location_id"] for r in result["rows"]] == expected[:20]
    assert result["validation"] == "passed"


def test_location_search_with_null_address_and_service_filter(database):
    with sqlite3.connect(database) as db:
        db.execute("UPDATE locations SET site_address_en=NULL, site_name_en=?, cash_deposit='Y' WHERE id=1",
                   ("Unique Locality Branch",))
        db.execute("UPDATE locations SET site_name_en=?, cash_deposit='N' WHERE id=2",
                   ("Unique Locality ATM",))
    result = answer(intent(location="unique locality", services=["cash_deposit"]), database)
    assert [row["location_id"] for row in result["rows"]] == [1]
    assert result["validation"] == "passed"


def test_literal_filters_and_injection(database):
    assert retrieve(intent(location="Central"), database).total > 0
    assert retrieve(intent(location="Kennedy Town Branch"), database).total == 1
    malicious = "' OR 1=1; DROP TABLE locations; --"
    result = retrieve(intent(location=malicious), database)
    assert result.total == 0
    assert malicious not in result.sql
    assert result.match_mode == "words"
    assert "drop" in result.params and "table" in result.params
    with connect(database) as db:
        assert db.execute("SELECT count(*) FROM locations").fetchone()[0] == 316


def test_service_semantics(database):
    with sqlite3.connect(database) as db:
        for location_id, atm, cheque, cash in [(1, "Y*", "5:30pm", ""), (2, "YFCM", "N", "N"), (3, "", "", "Y")]:
            db.execute("UPDATE locations SET auto_teller=?, cheque_deposit=?, cash_deposit=? WHERE id=?", (atm, cheque, cash, location_id))
    assert retrieve(intent(location="Kennedy Town Branch", services=["atm"]), database).total == 1
    assert retrieve(intent(location="Kennedy Town Branch", services=["cheque_deposit"]), database).total == 1
    assert retrieve(intent(location="Kennedy Town Branch", services=["cash_deposit"]), database).total == 0
    result = retrieve(intent(services=["atm"]), database)
    assert all(r["atm_type_code"] in ("Y", "Y*", "YFCM") for r in result.rows)


def test_currency_exact_tokens(database):
    with sqlite3.connect(database) as db:
        db.execute("UPDATE locations SET cash_deposit_currency='XHKD, USD' WHERE id=1")
    assert retrieve(intent(location="Kennedy Town Branch", deposit_currency="HKD"), database).total == 0
    assert retrieve(intent(location="Kennedy Town Branch", deposit_currency="USD"), database).total == 1


def test_validation_rejects_tampering(database):
    query = intent(location="Central & Western", services=["cash_deposit"])
    result = retrieve(query, database)
    result.rows[0]["site_address_en"] = "Invented address"
    assert not validate(result, query, database)
    result = retrieve(query, database)
    result.metadata["sha256"] = "fake"
    assert not validate(result, query, database)
    result = retrieve(query, database)
    result.rows = []
    assert not validate(result, query, database)


def test_document_and_hybrid_without_document_database(database, monkeypatch):
    monkeypatch.setenv("DOCUMENT_DB_PATH", str(database.parent / "missing-documents.sqlite"))
    result = answer(intent(route="unstructured", document_question="What are the fees?"), database)
    assert result["status"] == "insufficient_evidence"
    assert result["documents"]["status"] == "unavailable"
    assert result["evidence"] == []
    assert result["sql"] is None
    result = answer(intent(route="hybrid", location="Central & Western", services=["cash_deposit"], document_question="What are the limits?"), database)
    assert result["status"] == "partial"
    assert result["total"] == 17
    assert result["documents"]["chunks"] == []
    assert "limits" in result["message"]


def test_clarification_empty_matches_and_invalid_filters(database):
    assert answer(intent(clarification="Which district?"), database)["status"] == "clarification_required"
    assert answer(intent(location="no-such-place-xyz"), database)["status"] == "no_matches"
    for query in [intent(deposit_currency="FAKE"), intent(location=""), intent(location="  "), intent(location="&_-!")]:
        with pytest.raises(ValueError):
            retrieve(query, database)


def test_fixed_limit_and_read_only(database):
    first = retrieve(intent(), database)
    assert first.total == 316 and len(first.rows) == 20
    assert not hasattr(first, "page")
    with pytest.raises(TypeError):
        retrieve(intent(), database, page=2)
    with connect(database) as db, pytest.raises(sqlite3.OperationalError):
        db.execute("DELETE FROM locations")


def test_setup_upgrades_legacy_view(database):
    with sqlite3.connect(database) as db:
        db.execute("DROP VIEW branch_service_summary")
        db.execute("CREATE VIEW branch_service_summary AS SELECT id AS location_id FROM locations")
        before = db.execute("SELECT count(*) FROM locations").fetchone()[0]
    assert prepare_database(database)
    assert not prepare_database(database)
    with connect(database) as db:
        text = db.execute("SELECT search_text_en FROM branch_service_summary WHERE location_id=1").fetchone()[0]
        assert "Kennedy Town Branch" in text
        assert db.execute("SELECT count(*) FROM locations").fetchone()[0] == before


def test_setup_after_rebuild(database):
    with sqlite3.connect(database) as db:
        db.execute("DROP VIEW branch_service_summary")
    assert prepare_database(database)
    assert not prepare_database(database)
    assert retrieve(intent(), database).total == 316


def test_mocked_model_schema_and_failure(database, monkeypatch):
    log = Mock()
    monkeypatch.setattr("branch_finder.intent.log_event", log)
    timer = Mock(side_effect=[10.0, 10.125, 20.0, 20.25])
    monkeypatch.setattr("branch_finder.intent.perf_counter", timer)
    client = Mock()
    parsed = intent(location="Wanchai", services=["account_opening", "counter"])
    client.responses.parse.return_value = SimpleNamespace(
        output_parsed=parsed,
        usage=SimpleNamespace(input_tokens=100, output_tokens=25, total_tokens=125),
    )
    assert extract_intent("Staffed branches in Wan Chai for account opening", currency_catalog(database), client) == parsed
    assert client.responses.parse.call_args.kwargs["text_format"] is QueryIntent
    assert log.call_args.args == ("ai_decision",)
    assert log.call_args.kwargs["duration_ms"] == 125.0
    assert log.call_args.kwargs["input_tokens"] == 100
    assert log.call_args.kwargs["output_tokens"] == 25
    assert log.call_args.kwargs["total_tokens"] == 125
    client.responses.parse.return_value = SimpleNamespace(output_parsed=None)
    with pytest.raises(ValueError, match="usable intent"):
        extract_intent("Question", currency_catalog(database), client)
    assert log.call_args.kwargs["input_tokens"] is None
    assert log.call_args.kwargs["output_tokens"] is None
    assert log.call_args.kwargs["total_tokens"] is None
    assert log.call_args.kwargs["duration_ms"] == 250.0
    with pytest.raises(ValueError, match="Enter a question"):
        extract_intent(" ", currency_catalog(database), client)


def test_streamlit_smoke(monkeypatch):
    from streamlit.testing.v1 import AppTest
    from branch_finder.models import ConversationDecision
    monkeypatch.setattr("branch_finder.conversation.interpret_turn", lambda *_: ConversationDecision(
        action="search", new_search=True, intent=intent(location="Central & Western", services=["cash_deposit"]),
        changed_fields=[], all_locations=False, clarification=None))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=15).run()
    assert not app.exception
    app.chat_input[0].set_value("Cash deposit machines in Central & Western").run()
    assert not app.exception
    assert not app.error
    assert len(app.dataframe[0].value) == 17
    table = app.dataframe[0].value
    assert list(table.columns).index("Google Maps") == list(table.columns).index("Address") + 1
    for address, link in zip(table["Address"], table["Google Maps"]):
        assert parse_qs(urlsplit(link).query) == {"api": ["1"], "query": [f"Hang Seng Bank {address}"]}


def test_ui_maps_links_encode_addresses_and_skip_missing_addresses(database):
    from streamlit.testing.v1 import AppTest
    from branch_finder.conversation import ConversationState

    addresses = ["142 Johnston Road", "Shop #2, A&B / 香港道?", None, "", " \t "]
    with sqlite3.connect(database) as db:
        for location_id, address in enumerate(addresses, 1):
            db.execute("UPDATE locations SET site_name_en=?, site_address_en=? WHERE id=?",
                       (f"Maps Fixture {location_id}", address, location_id))
    result = answer(intent(location="Maps Fixture"), database)
    original_result = json.dumps(result, ensure_ascii=False)
    state = ConversationState(messages=[dict(id="maps-links", role="assistant", content=result["message"],
                                            status=result["status"], result=result)])
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=15).run()
    app.session_state["conversation"] = state
    app.run()
    assert not app.exception
    table = app.dataframe[0].value
    assert table["Google Maps"][:2].tolist() == [
        "https://www.google.com/maps/search/?api=1&query=Hang+Seng+Bank+142+Johnston+Road",
        "https://www.google.com/maps/search/?api=1&query=Hang+Seng+Bank+Shop+%232%2C+A%26B+%2F+%E9%A6%99%E6%B8%AF%E9%81%93%3F",
    ]
    assert table["Google Maps"][2:].isna().all()
    for address, link in zip(addresses[:2], table["Google Maps"][:2]):
        assert parse_qs(urlsplit(link).query) == {"api": ["1"], "query": [f"Hang Seng Bank {address}"]}
    config = json.loads(app.dataframe[0].proto.columns)
    assert config["Google Maps"]["type_config"] == {
        "type": "link", "display_text": "Open in Google Maps",
    }
    assert json.dumps(result, ensure_ascii=False) == original_result


@pytest.mark.parametrize("conversational", [False, True])
def test_sdk_parses_structured_response(database, conversational):
    import httpx
    from openai import OpenAI

    parsed = intent(location="Central & Western", services=["cash_deposit"])
    if conversational:
        from branch_finder.models import ConversationDecision
        parsed = ConversationDecision(action="search", new_search=True, intent=parsed, changed_fields=[],
                                      all_locations=False, clarification=None)
    def transport(request):
        import json
        payload = json.loads(request.content)
        assert payload["text"]["format"]["type"] == "json_schema"
        assert payload["text"]["format"]["strict"] is True
        assert payload["text"]["format"]["schema"]["additionalProperties"] is False
        return httpx.Response(200, json={
            "id": "resp_test", "object": "response", "created_at": 1,
            "status": "completed", "model": "gpt-4o-mini",
            "output": [{"id": "msg_test", "type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": parsed.model_dump_json(), "annotations": []}]}],
            "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
        })
    with OpenAI(api_key="test-key", http_client=httpx.Client(transport=httpx.MockTransport(transport))) as client:
        if conversational:
            from branch_finder.intent import interpret_turn
            assert interpret_turn("Cash deposit machines in Central & Western", currency_catalog(database), {}, client) == parsed
        else:
            assert extract_intent("Cash deposit machines in Central & Western", currency_catalog(database), client) == parsed


def test_validation_failure_withholds_results(database, monkeypatch):
    monkeypatch.setattr("branch_finder.service.validate", lambda *_: False)
    result = answer(intent(location="Central & Western"), database)
    assert result["status"] == "validation_failed"
    assert result["rows"] == result["evidence"] == []


@pytest.mark.parametrize("base_url", [None, "https://custom.example/v1"])
def test_configurable_endpoint(database, monkeypatch, base_url):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    if base_url is None:
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("OPENAI_BASE_URL", base_url)
    constructor = Mock()
    parsed = intent(location="Wanchai")
    constructor.return_value.responses.parse.return_value = SimpleNamespace(output_parsed=parsed)
    monkeypatch.setattr("branch_finder.intent.OpenAI", constructor)
    assert extract_intent("Locations in Wanchai", currency_catalog(database)) == parsed
    constructor.assert_called_once_with(base_url=base_url, timeout=30, max_retries=1)


def test_phrase_preferred_over_words(database):
    with sqlite3.connect(database) as db:
        db.execute("UPDATE locations SET site_name_en='Amber Quartz Branch', site_address_en=NULL WHERE id=1")
        db.execute("UPDATE locations SET site_name_en='Quartz Branch', site_address_en='Amber Road' WHERE id=2")
    query = intent(location="Amber Quartz")
    first = answer(query, database)
    assert first["match_mode"] == "phrase"
    assert [row["location_id"] for row in first["rows"]] == [1]
    assert "Matched using" not in first["message"]
    assert validate(retrieve(query, database), query, database)


@pytest.mark.parametrize("filters", [
    {"services": ["cash_deposit", "counter"]},
    {"deposit_currency": "USD"},
    {"withdrawal_currency": "HKD"},
    {"services": ["cash_deposit", "counter"], "deposit_currency": "USD", "withdrawal_currency": "HKD"},
])
def test_fallback_after_complete_query_failure_keeps_filters(database, filters):
    with sqlite3.connect(database) as db:
        db.execute("UPDATE locations SET site_name_en='Amber Quartz Branch', site_address_en=NULL, "
                   "cash_deposit='N', counter='N', cash_deposit_currency='RMB', cash_withdrawal_currency='RMB' WHERE id=1")
        db.execute("UPDATE locations SET site_name_en='Quartz Branch', site_address_en='Amber Road', "
                   "cash_deposit='Y', counter='Y', cash_deposit_currency='USD', cash_withdrawal_currency='HKD' WHERE id=2")
        db.execute("UPDATE locations SET site_name_en='Amber Branch', site_address_en=NULL, "
                   "cash_deposit='Y', counter='Y', cash_deposit_currency='USD', cash_withdrawal_currency='HKD' WHERE id=3")
    query = intent(location="Amber Quartz", **filters)
    result = answer(query, database)
    assert result["match_mode"] == "words" and result["validation"] == "passed"
    assert [row["location_id"] for row in result["rows"]] == [2]
    assert "Matched using all location words." in result["message"]


def test_fallback_tokens_punctuation_numbers_repetition_and_unknown_place(database):
    with sqlite3.connect(database) as db:
        db.execute("UPDATE locations SET site_name_en='Quartz Branch', site_address_en='42 Amber Road' WHERE id=1")
    query = intent(location="AMBER_quartz, 42 & amber!")
    result = retrieve(query, database)
    assert result.match_mode == "words"
    assert result.params == ["amber", "quartz", "42", 20]
    assert [row["location_id"] for row in result.rows] == [1]
    assert validate(result, query, database)
    missing = answer(intent(location="Imaginary"), database)
    assert missing["status"] == "no_matches" and missing["match_mode"] == "words"
    assert "Matched using" not in missing["message"]


def test_fallback_unicode_alphanumeric_tokens(database):
    with sqlite3.connect(database) as db:
        db.execute("UPDATE locations SET site_name_en='étage Branch', site_address_en='42 Road' WHERE id=1")
    query = intent(location="ÉTAGE_42 étage")
    result = retrieve(query, database)
    assert result.params == ["étage", "42", 20]
    assert [row["location_id"] for row in result.rows] == [1]
    assert validate(result, query, database)


def test_fallback_limit_and_validation_of_query_selection(database):
    with sqlite3.connect(database) as db:
        db.execute("UPDATE locations SET site_name_en='Quartz Branch', site_address_en='Amber Road' WHERE id <= 25")
    query = intent(location="Amber Quartz")
    first = retrieve(query, database)
    assert first.match_mode == "words"
    assert first.total == 25
    assert [row["location_id"] for row in first.rows] == list(range(1, 21))
    assert validate(first, query, database)
    for field, value in [("match_mode", "phrase"), ("sql", "SELECT 1"), ("params", ["amber", 20])]:
        changed = retrieve(query, database)
        setattr(changed, field, value)
        assert not validate(changed, query, database)
    with sqlite3.connect(database) as db:
        db.execute("UPDATE locations SET site_name_en='Amber Quartz Branch' WHERE id=26")
    assert not validate(first, query, database)


@pytest.mark.parametrize("old_field", ["district", "branch_name", "address"])
def test_legacy_location_fields_rejected(old_field):
    with pytest.raises(ValueError):
        intent(**{old_field: "Central"})


def test_single_query_prompt_only_receives_currency_catalog(database):
    client = Mock()
    parsed = intent(location="Wan Chai")
    client.responses.parse.return_value = SimpleNamespace(output_parsed=parsed)
    available = {**currency_catalog(database), "districts": ["DISTRICT_SENTINEL"], "regions": ["REGION_SENTINEL"]}
    assert extract_intent("Branches in Wan Chai", available, client).location == "Wan Chai"
    prompt = client.responses.parse.call_args.kwargs["input"][0]["content"]
    assert "Currencies:" in prompt and "HKD" in prompt
    assert "DISTRICT_SENTINEL" not in prompt and "REGION_SENTINEL" not in prompt
    assert "Location aliases:" not in prompt


@pytest.mark.parametrize("filters", [{}, {"deposit_currency": "HKD"},
                                    {"deposit_currency": "HKD", "withdrawal_currency": "USD"}])
def test_retrieval_reads_only_needed_catalog_and_one_alias_snapshot(database, monkeypatch, filters):
    from branch_finder import locations

    statements, config_reads = [], []
    original_read = Path.read_bytes

    def read_bytes(path):
        if path == locations.ALIAS_PATH:
            config_reads.append(path)
        return original_read(path)

    def record(event, **fields):
        if event == "sql_query":
            statements.append(fields["sql"])

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    monkeypatch.setattr("branch_finder.database.log_event", record)
    query = intent(location="Wan Chai", **filters)
    result = retrieve(query, database)
    assert result.origin and result.intent.location == "Wanchai"
    assert query.location == "Wan Chai"
    assert len(config_reads) == 1
    assert sum("CurrencyType/Currency" in sql for sql in statements) == bool(filters)
    assert not any("DistrictGroup/SubDistrict" in sql or "SELECT DISTINCT district_name" in sql for sql in statements)
    assert not any("SELECT count(*) FROM branch_service_summary" in sql for sql in statements)
    assert sum(sql.startswith("SELECT location_id FROM branch_service_summary") for sql in statements) == 1
    statements.clear()
    assert validate(result, query, database)
    assert len(config_reads) == 2
    assert sum("CurrencyType/Currency" in sql for sql in statements) == bool(filters)


def test_validation_rechecks_currency_catalog(database):
    query = intent(location="Wanchai", deposit_currency="HKD")
    result = retrieve(query, database)
    with sqlite3.connect(database) as db:
        db.execute("DELETE FROM lookup_entries WHERE category='CurrencyType/Currency' AND code='HKD'")
    with pytest.raises(ValueError, match="Currency not recognized"):
        validate(result, query, database)


def test_ui_uses_sql_atm_labels_with_unknown_code_fallback(database):
    from streamlit.testing.v1 import AppTest
    from branch_finder.conversation import ConversationState

    codes = ["Y", "Y*", "YFCM", "N", "XATM", ""]
    with sqlite3.connect(database) as db:
        for location_id, code in enumerate(codes, 1):
            db.execute("UPDATE locations SET site_name_en=?, site_address_en='Other Road', auto_teller=? WHERE id=?",
                       (f"ATM Fixture {location_id}", code, location_id))
    result = answer(intent(location="ATM Fixture"), database)
    assert [row["atm_type_code"] for row in result["rows"]] == codes
    # Request the ATM column in this renderer fixture, including unknown/blank codes.
    result["intent"]["services"] = ["atm"]
    state = ConversationState(messages=[dict(id="atm-labels", role="assistant", content=result["message"],
                                            status=result["status"], result=result)])
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=15).run()
    app.session_state["conversation"] = state
    app.run()
    assert not app.exception
    assert app.dataframe[0].value["ATM type"].tolist() == [
        "ATM", "ATM with RMB", "ATM with foreign currency", "Not available", "XATM", "Unspecified"]
