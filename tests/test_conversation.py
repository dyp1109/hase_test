from copy import deepcopy
from pathlib import Path
import shutil
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from openai import OpenAIError

from branch_finder.conversation import ConversationState, context, submit
from branch_finder.database import DEFAULT_DB, currency_catalog
from branch_finder.intent import interpret_turn
from branch_finder.models import ConversationDecision, QueryIntent


def query(**kwargs):
    return QueryIntent(**(dict(route="structured", location=None,
                             services=[], deposit_currency=None, withdrawal_currency=None,
                             document_question=None, clarification=None) | kwargs))


def decision(**kwargs):
    return ConversationDecision(**(dict(action="search", new_search=True, intent=query(),
                                       changed_fields=[], all_locations=False, clarification=None,
                                       answer=None, evidence_labels=[]) | kwargs))


def run(state, db, question="Find branches", **kwargs):
    return submit(state, question, db, interpreter=lambda *_: decision(**kwargs))


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "branches.sqlite"
    shutil.copyfile(DEFAULT_DB, path)
    return path


def test_followup_filters_and_location_replacement(db):
    state = ConversationState()
    run(state, db, intent=query(location="Central & Western", services=["cash_deposit"], deposit_currency="HKD"))
    run(state, db, "Only staffed branches", new_search=False, intent=query(services=["cash_deposit", "counter"]), changed_fields=["services"])
    assert state.active.services == ["cash_deposit", "counter"]
    assert state.active.deposit_currency == "HKD"
    reply = run(state, db, "What about Wanchai?", new_search=False, intent=query(location="Wanchai"), changed_fields=["location"])
    assert state.active.location == "Wanchai"
    assert state.active.services == ["cash_deposit", "counter"]
    assert "Deposit currency: HKD" in reply["content"]
    run(state, db, "Remove currency restriction", new_search=False, intent=query(), changed_fields=["deposit_currency"])
    assert state.active.deposit_currency is None
    run(state, db, "New search for branches in Eastern", intent=query(location="Eastern"))
    assert state.active.services == []
    assert state.active.location == "Eastern"


def test_missing_location_and_pending_completion(db):
    state = ConversationState()
    result = run(state, db, "Find cash deposit machines", intent=query(services=["cash_deposit"]))
    assert result["status"] == "clarification_required"
    assert state.active is None and state.latest_result is None
    assert state.pending.services == ["cash_deposit"]
    result = run(state, db, "Central & Western", new_search=False, intent=query(location="Central & Western"), changed_fields=["location"])
    assert result["result"]["total"] == 17
    assert state.pending is None
    assert state.active.services == ["cash_deposit"]


def test_removing_location_requires_clarification(db):
    state = ConversationState()
    run(state, db, intent=query(location="Central & Western", services=["cash_deposit"]))
    previous = deepcopy(state.active)
    reply = run(state, db, "Remove location restriction", new_search=False,
                intent=query(location=None), changed_fields=["location"])
    assert reply["status"] == "clarification_required"
    assert state.pending.location is None
    assert state.pending.services == ["cash_deposit"]
    assert state.active == previous
    reply = run(state, db, "All locations", new_search=False,
                intent=query(location=None), changed_fields=["location"], all_locations=True)
    assert reply["result"]["match_mode"] == "all_locations"
    assert state.active.location is None and state.active_all
    assert state.active.services == ["cash_deposit"]


def test_abandon_clarification_and_explicit_all(db):
    state = ConversationState()
    run(state, db, intent=query(services=["cash_deposit"]))
    reply = run(state, db, "Instead all locations", all_locations=True)
    assert state.pending is None
    assert reply["result"]["total"] == 316
    assert state.active.services == []
    run(state, db, "Only staffed", new_search=False, intent=query(services=["counter"]), changed_fields=["services"], all_locations=True)
    assert state.active_all


def test_direct_answer_preserves_results_and_rejects_unknown_citations(db):
    state = ConversationState()
    first = run(state, db, intent=query(location="Central & Western", services=["cash_deposit"]))
    original = deepcopy(first)
    row = context(state)["saved_evidence"][1]["facts"]
    result = run(state, db, "First one's hours?", action="answer", intent=None,
                 answer=f"Published hours: {row['branch_hours_weekdays']} [S1]", evidence_labels=["S1"])
    assert result["result"]["answer_mode"] == "context_direct"
    assert result["result"]["verification"] == "not_performed"
    assert state.latest_result == first["result"] and state.messages[1] == original
    invalid = run(state, db, action="answer", intent=None, answer="Hours [S99]", evidence_labels=["S99"])
    assert invalid["status"] == "error" and state.latest_result == first["result"]


def test_search_followup_detects_changed_snapshot(db):
    state = ConversationState()
    run(state, db, intent=query(location="Wanchai"))
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE source_metadata SET sha256='new-snapshot'")
    reply = run(state, db, new_search=False, intent=query(services=["cash_deposit"]), changed_fields=["services"])
    assert reply["status"] == "clarification_required"
    assert "snapshot changed" in reply["content"]


def test_next_page_is_clarification_without_repeating_search(db):
    state = ConversationState()
    first = run(state, db, all_locations=True)
    frozen = deepcopy(first)
    interpreter = Mock(return_value=decision(action="clarify", intent=None,
                        clarification="Only the first 20 matches are shown. Please narrow your filters."))
    reply = submit(state, "Show more", db, interpreter=interpreter)
    assert reply["status"] == "clarification_required"
    assert state.messages[1] == frozen and state.latest_result == first["result"]
    interpreter.assert_called_once()


def test_document_hybrid_and_no_matches_preserve_context(db, monkeypatch):
    monkeypatch.setenv("DOCUMENT_DB_PATH", str(db.parent / "missing-documents.sqlite"))
    state = ConversationState()
    run(state, db, intent=query(location="Central & Western", services=["cash_deposit"]))
    saved = deepcopy(state.active)
    reply = run(state, db, "What are the fees?", new_search=False,
                intent=query(route="unstructured", document_question="What are the fees?"),
                changed_fields=[])
    assert reply["status"] == "insufficient_evidence"
    assert state.active == saved
    reply = run(state, db, "And deposit limits?", new_search=False,
                intent=query(route="hybrid", document_question="What are the limits?"),
                changed_fields=[])
    assert reply["status"] == "partial" and reply["result"]["total"] == 17
    reply = run(state, db, intent=query(location="no-such-place"))
    assert reply["status"] == "no_matches"
    assert state.latest_result["rows"] == []


def test_errors_retry_and_state_rollback(db, monkeypatch):
    state = ConversationState()
    run(state, db, intent=query(location="Central & Western"))
    saved = deepcopy(state.active)
    result = submit(state, "What about Wanchai?", db, interpreter=Mock(side_effect=OpenAIError("failure")))
    assert result["status"] == "error"
    assert state.active == saved
    user_count = sum(m["role"] == "user" for m in state.messages)
    submit(state, path=db, retry=True, interpreter=lambda *_: decision(new_search=False, intent=query(location="Wanchai"), changed_fields=["location"]))
    assert state.active.location == "Wanchai"
    assert sum(m["role"] == "user" for m in state.messages) == user_count
    assert state.retry_question is None
    saved = deepcopy(state.active)
    monkeypatch.setattr("branch_finder.service.validate", lambda *_: False)
    result = run(state, db, intent=query(location="Eastern"))
    assert result["status"] == "error"
    assert state.active == saved
    assert "result" not in result


def test_context_is_bounded_and_schema_passed(db):
    state = ConversationState()
    state.messages = [{"role": "user", "content": "x" * 5000} for _ in range(20)]
    supplied = context(state)
    assert len(supplied["recent_messages"]) == 8
    assert len(supplied["recent_messages"][0]["content"]) == 4000
    client = Mock()
    client.responses.parse.return_value = SimpleNamespace(output_parsed=decision(action="help", intent=None))
    interpret_turn("Hello", currency_catalog(db), supplied, client)
    assert client.responses.parse.call_args.kwargs["text_format"] is ConversationDecision
    assert "Conversation context" in client.responses.parse.call_args.kwargs["input"][0]["content"]


def test_chat_ui_clarification_followups_and_reset(monkeypatch):
    from streamlit.testing.v1 import AppTest
    def interpret(question, available, ctx):
        if question == "Find cash deposit machines":
            return decision(intent=query(services=["cash_deposit"]))
        if question == "Central & Western":
            return decision(new_search=False, intent=query(location="Central & Western"), changed_fields=["location"])
        if question == "Only staffed branches":
            return decision(new_search=False, intent=query(services=["cash_deposit", "counter"]), changed_fields=["services"])
        return decision(action="answer", intent=None, answer="Published hours are available in the first result. [S1]", evidence_labels=["S1"])
    mocked = Mock(side_effect=interpret)
    monkeypatch.setattr("branch_finder.conversation.interpret_turn", mocked)
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=15).run()
    app.chat_input[0].set_value("Find cash deposit machines").run()
    assert not app.exception and not app.dataframe
    app.chat_input[0].set_value("Central & Western").run()
    assert len(app.dataframe[0].value) == 17
    app.run()
    assert mocked.call_count == 2
    app.chat_input[0].set_value("Only staffed branches").run()
    assert len(app.dataframe) == 2
    assert len(app.dataframe[0].value) == 17
    app.chat_input[0].set_value("First one's hours").run()
    assert not app.table
    assert "context_direct" in app.session_state["conversation"].messages[-1]["result"]["answer_mode"]
    assert not app.exception
    app.button[0].click().run()
    assert not app.session_state["conversation"].messages
    assert not app.dataframe


def test_ui_fixed_limit_and_retry(monkeypatch):
    from streamlit.testing.v1 import AppTest
    mocked = Mock(side_effect=[OpenAIError("failed"), decision(all_locations=True)])
    monkeypatch.setattr("branch_finder.conversation.interpret_turn", mocked)
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=15).run()
    app.chat_input[0].set_value("All locations").run()
    assert app.error
    next(button for button in app.button if button.label == "Retry last request").click().run()
    assert len(app.dataframe) == 1
    assert not any(button.label == "Show more" for button in app.button)
    assert len(app.dataframe[0].value) == 20
    assert mocked.call_count == 2
    assert sum(m["role"] == "user" for m in app.session_state["conversation"].messages) == 1
    assert not app.exception


def test_explicit_all_clears_location_and_specific_followup_replaces_all(db):
    state = ConversationState()
    run(state, db, intent=query(location="Central", services=["cash_deposit"]))
    reply = run(state, db, "All locations", new_search=False, intent=query(),
                changed_fields=["location"], all_locations=True)
    assert reply["result"]["match_mode"] == "all_locations"
    assert state.active.location is None and state.active_all
    run(state, db, "What about Wan Chai?", new_search=False, intent=query(location="Wan Chai"),
        changed_fields=["location"])
    assert state.active.location == "Wanchai" and not state.active_all
    assert state.active.services == ["cash_deposit"]


def test_fallback_chat_limit_and_location_followup(db):
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE locations SET site_name_en='Quartz Branch', site_address_en='Amber Road', "
                           "cash_deposit='Y' WHERE id <= 25")
    state = ConversationState()
    first = run(state, db, intent=query(location="Amber Quartz", services=["cash_deposit"]))
    original = deepcopy(first)
    assert first["result"]["match_mode"] == "words"
    assert first["result"]["total"] == 25 and len(first["result"]["rows"]) == 20
    assert state.messages[1] == original
    changed = run(state, db, "What about Wanchai?", new_search=False,
                  intent=query(location="Wanchai"), changed_fields=["location"])
    assert changed["result"]["match_mode"] == "phrase"
    assert state.active.location == "Wanchai" and state.active.services == ["cash_deposit"]


def test_chat_ui_shows_fallback_mode_and_message(monkeypatch):
    from streamlit.testing.v1 import AppTest
    monkeypatch.setattr("branch_finder.conversation.interpret_turn", lambda *_:
                        decision(intent=query(location="NT Sheung Shui")))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=15).run()
    app.chat_input[0].set_value("Locations in NT Sheung Shui").run()
    assert not app.exception and app.dataframe
    reply = app.session_state["conversation"].messages[-1]
    assert reply["result"]["match_mode"] == "words"
    assert reply["result"]["validation"] == "passed"
    assert "Location: New Territories Sheung Shui" in reply["content"]
    assert "Matched using all location words." in reply["content"]
