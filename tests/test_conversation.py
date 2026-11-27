from copy import deepcopy
from pathlib import Path
import shutil
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from openai import OpenAIError

from branch_finder.conversation import ConversationState, context, references, submit
from branch_finder.database import DEFAULT_DB, catalog
from branch_finder.intent import interpret_turn
from branch_finder.models import ConversationDecision, QueryIntent


def query(**kwargs):
    return QueryIntent(**(dict(route="structured", district=None, branch_name=None, address=None,
                             services=[], deposit_currency=None, withdrawal_currency=None,
                             document_question=None, clarification=None) | kwargs))


def decision(**kwargs):
    return ConversationDecision(**(dict(action="search", new_search=True, intent=query(),
                                       changed_fields=[], all_locations=False, clarification=None,
                                       reference_id=None, detail_topics=[]) | kwargs))


def run(state, db, question="Find branches", **kwargs):
    return submit(state, question, db, interpreter=lambda *_: decision(**kwargs))


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "branches.sqlite"
    shutil.copyfile(DEFAULT_DB, path)
    return path


def test_followup_filters_and_location_replacement(db):
    state = ConversationState()
    run(state, db, intent=query(district="Central & Western", address="Central", services=["cash_deposit"], deposit_currency="HKD"))
    run(state, db, "Only staffed branches", new_search=False, intent=query(services=["cash_deposit", "counter"]), changed_fields=["services"])
    assert state.active.services == ["cash_deposit", "counter"]
    assert state.active.deposit_currency == "HKD"
    reply = run(state, db, "What about Wanchai?", new_search=False, intent=query(district="Wanchai"), changed_fields=["district"])
    assert state.active.district == "Wanchai"
    assert state.active.address is None
    assert state.active.services == ["cash_deposit", "counter"]
    assert "Deposit currency: HKD" in reply["content"]
    run(state, db, "Remove currency restriction", new_search=False, intent=query(), changed_fields=["deposit_currency"])
    assert state.active.deposit_currency is None
    run(state, db, "New search for branches in Eastern", intent=query(district="Eastern"))
    assert state.active.services == []
    assert state.active.district == "Eastern"


def test_missing_location_and_pending_completion(db):
    state = ConversationState()
    result = run(state, db, "Find cash deposit machines", intent=query(services=["cash_deposit"]))
    assert result["status"] == "clarification_required"
    assert state.active is None and state.latest_result is None
    assert state.pending.services == ["cash_deposit"]
    result = run(state, db, "Central & Western", new_search=False, intent=query(district="Central & Western"), changed_fields=["district"])
    assert result["result"]["total"] == 17
    assert state.pending is None
    assert state.active.services == ["cash_deposit"]


def test_removing_address_preserves_district(db):
    state = ConversationState()
    run(state, db, intent=query(district="Central & Western", address="Central"))
    run(state, db, "Remove address restriction", new_search=False,
        intent=query(address=None), changed_fields=["address"])
    assert state.active.district == "Central & Western"
    assert state.active.address is None


def test_abandon_clarification_and_explicit_all(db):
    state = ConversationState()
    run(state, db, intent=query(services=["cash_deposit"]))
    reply = run(state, db, "Instead all locations", all_locations=True)
    assert state.pending is None
    assert reply["result"]["total"] == 316
    assert state.active.services == []
    run(state, db, "Only staffed", new_search=False, intent=query(services=["counter"]), changed_fields=["services"], all_locations=True)
    assert state.active_all


def test_branch_details_selection_and_invalid_reference(db):
    state = ConversationState()
    first = run(state, db, intent=query(district="Central & Western", services=["cash_deposit"]))
    original = deepcopy(first)
    reference = references(state)[0]
    result = run(state, db, "What are the first one's hours?", action="details", intent=None,
                 reference_id=reference["reference_id"], detail_topics=["hours"])
    assert result["details"]["validation"] == "passed"
    assert result["details"]["row"]["location_id"] == reference["location_id"]
    assert "self_service_hours_en" in result["facts"]
    assert "notification_en" in result["facts"]
    assert state.selected == reference
    assert state.messages[1] == original
    result = run(state, db, "What currencies does that branch support?", action="details", intent=None,
                 reference_id=reference["reference_id"], detail_topics=["currencies"])
    assert "cash_deposit_currency" in result["facts"]
    result = run(state, db, action="details", intent=None, reference_id="fabricated")
    assert result["status"] == "clarification_required"
    assert "facts" not in result
    run(state, db, intent=query(district="Wanchai"))
    assert state.selected is None


def test_stale_snapshot_details_and_pages(db):
    state = ConversationState()
    run(state, db, all_locations=True)
    ref = references(state)[0]
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE source_metadata SET sha256='new-snapshot'")
    reply = run(state, db, action="details", intent=None, reference_id=ref["reference_id"])
    assert reply["status"] == "clarification_required"
    assert "snapshot changed" in reply["content"]
    assert "details" not in reply
    reply = submit(state, "Show more", db)
    assert reply["status"] == "clarification_required"
    assert state.latest_result["page"] == 1


def test_pagination_without_model_and_immutable_history(db):
    state = ConversationState()
    first = run(state, db, all_locations=True)
    frozen = deepcopy(first)
    interpreter = Mock(side_effect=AssertionError("Pagination must not invoke the model"))
    second = submit(state, "Show more", db, interpreter=interpreter)
    assert second["result"]["page"] == 2
    assert state.messages[1] == frozen
    assert references(state)[0]["ordinal"] == 1
    assert first["result"]["rows"][0]["location_id"] != second["result"]["rows"][0]["location_id"]
    submit(state, "next page", db, interpreter=interpreter)
    assert state.latest_result["page"] == 3
    interpreter.assert_not_called()


def test_document_hybrid_and_no_matches_preserve_context(db):
    state = ConversationState()
    run(state, db, intent=query(district="Central & Western", services=["cash_deposit"]))
    saved = deepcopy(state.active)
    reply = run(state, db, "What are the fees?", new_search=False,
                intent=query(route="unstructured", document_question="What are the fees?"),
                changed_fields=["route", "document_question"])
    assert reply["status"] == "documents_not_loaded"
    assert state.active == saved
    reply = run(state, db, "And deposit limits?", new_search=False,
                intent=query(route="hybrid", document_question="What are the limits?"),
                changed_fields=["route", "document_question"])
    assert reply["status"] == "partial" and reply["result"]["total"] == 17
    reply = run(state, db, intent=query(address="no-such-place"))
    assert reply["status"] == "no_matches"
    assert references(state) == []


def test_errors_retry_and_state_rollback(db, monkeypatch):
    state = ConversationState()
    run(state, db, intent=query(district="Central & Western"))
    saved = deepcopy(state.active)
    result = submit(state, "What about Wanchai?", db, interpreter=Mock(side_effect=OpenAIError("failure")))
    assert result["status"] == "error"
    assert state.active == saved
    user_count = sum(m["role"] == "user" for m in state.messages)
    submit(state, path=db, retry=True, interpreter=lambda *_: decision(new_search=False, intent=query(district="Wanchai"), changed_fields=["district"]))
    assert state.active.district == "Wanchai"
    assert sum(m["role"] == "user" for m in state.messages) == user_count
    assert state.retry_question is None
    saved = deepcopy(state.active)
    monkeypatch.setattr("branch_finder.service.validate", lambda *_: False)
    result = run(state, db, intent=query(district="Eastern"))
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
    interpret_turn("Hello", catalog(db), supplied, client)
    assert client.responses.parse.call_args.kwargs["text_format"] is ConversationDecision
    assert "Conversation context" in client.responses.parse.call_args.kwargs["input"][0]["content"]


def test_chat_ui_clarification_followups_and_reset(monkeypatch):
    from streamlit.testing.v1 import AppTest
    def interpret(question, available, ctx):
        if question == "Find cash deposit machines":
            return decision(intent=query(services=["cash_deposit"]))
        if question == "Central & Western":
            return decision(new_search=False, intent=query(district="Central & Western"), changed_fields=["district"])
        if question == "Only staffed branches":
            return decision(new_search=False, intent=query(services=["cash_deposit", "counter"]), changed_fields=["services"])
        return decision(action="details", intent=None, reference_id=ctx["branches"][0]["reference_id"], detail_topics=["hours"])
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
    assert app.table
    assert not app.exception
    app.button[0].click().run()
    assert not app.session_state["conversation"].messages
    assert not app.dataframe


def test_ui_more_and_retry(monkeypatch):
    from streamlit.testing.v1 import AppTest
    mocked = Mock(side_effect=[OpenAIError("failed"), decision(all_locations=True)])
    monkeypatch.setattr("branch_finder.conversation.interpret_turn", mocked)
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=15).run()
    app.chat_input[0].set_value("All locations").run()
    assert app.error
    next(button for button in app.button if button.label == "Retry last request").click().run()
    assert len(app.dataframe) == 1
    next(button for button in app.button if button.label == "Show more").click().run()
    assert len(app.dataframe) == 2
    assert mocked.call_count == 2
    assert sum(m["role"] == "user" for m in app.session_state["conversation"].messages) == 2
    assert not app.exception
