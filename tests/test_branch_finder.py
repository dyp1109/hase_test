import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from branch_finder.database import DEFAULT_DB, catalog, connect, prepare_database
from branch_finder.intent import extract_intent
from branch_finder.models import QueryIntent
from branch_finder.retrieval import retrieve, validate
from branch_finder.service import answer


def intent(**kwargs):
    return QueryIntent(**{
        "route": "structured", "district": None, "branch_name": None, "address": None,
        "services": [], "deposit_currency": None, "withdrawal_currency": None,
        "document_question": None, "clarification": None, **kwargs,
    })


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "branches.sqlite"
    shutil.copyfile(DEFAULT_DB, path)
    return path


def test_reference_query(database):
    query = intent(district="Central & Western", services=["cash_deposit"])
    result = retrieve(query, database)
    with connect(database) as db:
        expected = [r[0] for r in db.execute("SELECT location_id FROM branch_service_summary WHERE sub_district_name='Central & Western' AND cash_deposit_machine='Y' ORDER BY location_id")]
    assert result.total == len(expected) == 17
    assert [r["location_id"] for r in result.rows] == expected
    assert validate(result, query, database)


def test_combined_services_currency_and_citations(database):
    query = intent(district="Central & Western", services=["cash_deposit", "counter"], deposit_currency="HKD")
    result = answer(query, database)
    assert result["status"] == "complete"
    assert result["validation"] == "passed"
    for row in result["rows"]:
        assert row["counter_service"] == row["cash_deposit_machine"] == "Y"
        assert "HKD" in row["cash_deposit_currency"].replace(" ", "").split(",")
        assert row["citation"] == f"sql:{result['metadata']['sha256']}:{row['location_id']}"


def test_literal_filters_and_injection(database):
    assert retrieve(intent(address="Central"), database).total > 0
    assert retrieve(intent(branch_name="Kennedy Town Branch"), database).total == 1
    malicious = "' OR 1=1; DROP TABLE locations; --"
    result = retrieve(intent(address=malicious), database)
    assert result.total == 0
    assert malicious not in result.sql
    assert malicious in result.params
    with connect(database) as db:
        assert db.execute("SELECT count(*) FROM locations").fetchone()[0] == 316


def test_service_semantics(database):
    with sqlite3.connect(database) as db:
        for location_id, atm, cheque, cash in [(1, "Y*", "5:30pm", ""), (2, "YFCM", "N", "N"), (3, "", "", "Y")]:
            db.execute("UPDATE locations SET auto_teller=?, cheque_deposit=?, cash_deposit=? WHERE id=?", (atm, cheque, cash, location_id))
    assert retrieve(intent(branch_name="Kennedy Town Branch", services=["atm"]), database).total == 1
    assert retrieve(intent(branch_name="Kennedy Town Branch", services=["cheque_deposit"]), database).total == 1
    assert retrieve(intent(branch_name="Kennedy Town Branch", services=["cash_deposit"]), database).total == 0
    result = retrieve(intent(services=["atm"]), database)
    assert all(r["atm_type_code"] in ("Y", "Y*", "YFCM") for r in result.rows)


def test_currency_exact_tokens(database):
    with sqlite3.connect(database) as db:
        db.execute("UPDATE locations SET cash_deposit_currency='XHKD, USD' WHERE id=1")
    assert retrieve(intent(branch_name="Kennedy Town Branch", deposit_currency="HKD"), database).total == 0
    assert retrieve(intent(branch_name="Kennedy Town Branch", deposit_currency="USD"), database).total == 1


def test_validation_rejects_tampering(database):
    query = intent(district="Central & Western", services=["cash_deposit"])
    result = retrieve(query, database)
    result.rows[0]["site_address_en"] = "Invented address"
    assert not validate(result, query, database)
    result = retrieve(query, database)
    result.metadata["sha256"] = "fake"
    assert not validate(result, query, database)
    result = retrieve(query, database)
    result.rows = []
    assert not validate(result, query, database)


def test_document_and_hybrid_placeholders(database):
    result = answer(intent(route="unstructured", document_question="What are the fees?"), database)
    assert result["status"] == "documents_not_loaded"
    assert result["evidence"] == []
    assert result["sql"] is None
    result = answer(intent(route="hybrid", district="Central & Western", services=["cash_deposit"], document_question="What are the limits?"), database)
    assert result["status"] == "partial"
    assert result["total"] == 17
    assert result["documents"]["chunks"] == []
    assert "limits" in result["message"]


def test_clarification_empty_matches_and_invalid_filters(database):
    assert answer(intent(clarification="Which district?"), database)["status"] == "clarification_required"
    assert answer(intent(address="no-such-place-xyz"), database)["status"] == "no_matches"
    for query in [intent(district="Imaginary"), intent(deposit_currency="FAKE"), intent(address="")]:
        with pytest.raises(ValueError):
            retrieve(query, database)


def test_pagination_and_read_only(database):
    first, second = retrieve(intent(), database), retrieve(intent(), database, page=2)
    assert first.total == second.total == 316
    assert len(first.rows) == len(second.rows) == 20
    assert {r["location_id"] for r in first.rows}.isdisjoint(r["location_id"] for r in second.rows)
    with connect(database) as db, pytest.raises(sqlite3.OperationalError):
        db.execute("DELETE FROM locations")


def test_setup_after_rebuild(database):
    with sqlite3.connect(database) as db:
        db.execute("DROP VIEW branch_service_summary")
    assert prepare_database(database)
    assert not prepare_database(database)
    assert retrieve(intent(), database).total == 316


def test_mocked_model_schema_and_failure(database):
    client = Mock()
    parsed = intent(district="Wanchai", services=["account_opening", "counter"])
    client.responses.parse.return_value = SimpleNamespace(output_parsed=parsed)
    assert extract_intent("Staffed branches in Wan Chai for account opening", catalog(database), client) == parsed
    assert client.responses.parse.call_args.kwargs["text_format"] is QueryIntent
    client.responses.parse.return_value = SimpleNamespace(output_parsed=None)
    with pytest.raises(ValueError, match="usable intent"):
        extract_intent("Question", catalog(database), client)
    with pytest.raises(ValueError, match="Enter a question"):
        extract_intent(" ", catalog(database), client)


def test_streamlit_smoke(monkeypatch):
    from streamlit.testing.v1 import AppTest
    from branch_finder.models import ConversationDecision
    monkeypatch.setattr("branch_finder.conversation.interpret_turn", lambda *_: ConversationDecision(
        action="search", new_search=True, intent=intent(district="Central & Western", services=["cash_deposit"]),
        changed_fields=[], all_locations=False, clarification=None, reference_id=None, detail_topics=[]))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=15).run()
    assert not app.exception
    app.chat_input[0].set_value("Cash deposit machines in Central & Western").run()
    assert not app.exception
    assert not app.error
    assert len(app.dataframe[0].value) == 17


@pytest.mark.parametrize("conversational", [False, True])
def test_sdk_parses_structured_response(database, conversational):
    import httpx
    from openai import OpenAI

    parsed = intent(district="Central & Western", services=["cash_deposit"])
    if conversational:
        from branch_finder.models import ConversationDecision
        parsed = ConversationDecision(action="search", new_search=True, intent=parsed, changed_fields=[],
                                      all_locations=False, clarification=None, reference_id=None, detail_topics=[])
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
            assert interpret_turn("Cash deposit machines in Central & Western", catalog(database), {}, client) == parsed
        else:
            assert extract_intent("Cash deposit machines in Central & Western", catalog(database), client) == parsed


def test_validation_failure_withholds_results(database, monkeypatch):
    monkeypatch.setattr("branch_finder.service.validate", lambda *_: False)
    result = answer(intent(district="Central & Western"), database)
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
    parsed = intent(district="Wanchai")
    constructor.return_value.responses.parse.return_value = SimpleNamespace(output_parsed=parsed)
    monkeypatch.setattr("branch_finder.intent.OpenAI", constructor)
    assert extract_intent("Locations in Wanchai", catalog(database)) == parsed
    constructor.assert_called_once_with(base_url=base_url, timeout=30, max_retries=1)
