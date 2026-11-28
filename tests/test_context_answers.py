from copy import deepcopy
import hashlib
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from branch_finder.attachments import source_attachments
from branch_finder.conversation import ConversationState, context, submit
from branch_finder.models import ConversationDecision, QueryIntent
from branch_finder.retrieval import retrieve
from branch_finder.service import answer


def decision(**updates):
    values = dict(action="answer", new_search=False, intent=None, changed_fields=[],
                  all_locations=False, clarification=None, answer="Weekday hours are 9–5. [S1]",
                  evidence_labels=["S1"])
    values.update(updates)
    return ConversationDecision(**values)


def state_with_evidence():
    intent = QueryIntent(route="structured", location="Example", services=[],
                         deposit_currency=None, withdrawal_currency=None,
                         document_question=None, clarification=None)
    rows = [dict(site_name_en="Example Branch", branch_hours_weekdays="9–5",
                 notification_en="Appointments required", citation="sql:snapshot:7", location_id=7)]
    result = dict(validation="passed", rows=rows, total=26, intent=intent.model_dump(),
                  metadata=dict(sha256="snapshot", imported_at_utc="2026-11-28", source_url="https://example.com"))
    return ConversationState(active=intent, latest_result=result)


def prohibit_retrieval(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("Direct answer must not read SQLite or run generation/verification")
    monkeypatch.setattr("sqlite3.connect", fail)
    monkeypatch.setattr("branch_finder.conversation.currency_catalog", fail)
    monkeypatch.setattr("branch_finder.conversation.answer", fail)
    monkeypatch.setattr("branch_finder.service.generate_grounded_answer", fail)


def test_one_ai_call_without_any_database_reads(monkeypatch):
    state = state_with_evidence()
    before = deepcopy(state.latest_result)
    prohibit_retrieval(monkeypatch)
    client = Mock()
    client.responses.parse.return_value = SimpleNamespace(output_parsed=decision())
    reply = submit(state, "What are the first one's hours?", client=client)
    client.responses.parse.assert_called_once()
    assert reply["status"] == "complete" and reply["content"] == "Weekday hours are 9–5. [S1]"
    assert reply["result"]["verification"] == "not_performed"
    assert reply["result"]["validation"] == "not_performed" and "grounding" not in reply["result"]
    assert state.latest_result == before and state.active.location == "Example"
    payload = client.responses.parse.call_args.kwargs["input"][0]["content"]
    supplied = json.loads(payload.split("\nConversation context: ")[1])
    assert supplied["saved_evidence"][1]["ordinal"] == 1
    assert supplied["saved_evidence"][1]["facts"]["branch_hours_weekdays"] == "9–5"
    assert "Appointments required" in payload and '"displayed_count": 1' in payload
    assert '"total_matches": 26' in payload
    assert "reference_id" not in payload and "selected_branch" not in payload


@pytest.mark.parametrize("updates", [
    {"answer": " "}, {"evidence_labels": []}, {"evidence_labels": ["S99"]},
    {"answer": "Hours [S99]", "evidence_labels": ["S1"]},
])
def test_invalid_direct_answer_is_retryable_without_losing_context(monkeypatch, updates):
    state = state_with_evidence()
    before = deepcopy(state.latest_result)
    prohibit_retrieval(monkeypatch)
    reply = submit(state, "Hours?", interpreter=lambda *_: decision(**updates))
    assert reply["status"] == "error" and state.retry_question == "Hours?"
    assert state.latest_result == before
    retry = submit(state, retry=True, interpreter=lambda *_: decision())
    assert retry["status"] == "complete" and state.retry_question is None
    assert sum(message["role"] == "user" for message in state.messages) == 1


def test_missing_information_uses_normal_search(monkeypatch):
    state = state_with_evidence()
    new_intent = state.active.model_copy(update={"location": "Wanchai"})
    result = dict(rows=[], total=0, validation="passed", status="no_matches", message="No matches",
                  metadata=state.latest_result["metadata"], intent=new_intent.model_dump())
    search = Mock(return_value=result)
    monkeypatch.setattr("branch_finder.conversation.answer", search)
    reply = submit(state, "What about Wanchai?", interpreter=lambda *_:
                   decision(action="search", new_search=True, intent=new_intent,
                            answer=None, evidence_labels=[]))
    search.assert_called_once()
    assert search.call_args.args[0].location == "Wanchai"
    assert reply["status"] == "no_matches" and state.active.location == "Wanchai"


def test_document_citations_keep_multiple_pdf_downloads(monkeypatch, tmp_path):
    state = state_with_evidence()
    chunks, sources = [], []
    for i, filename in enumerate(["one.pdf", "two.pdf"], 1):
        data = b"%PDF-1.4 " + filename.encode()
        (tmp_path / filename).write_bytes(data)
        identity = "doc:" + filename
        chunks.append(dict(evidence_id=identity, text=f"Document rule {i}"))
        sources.append(dict(kind="document", label=f"D{i}", evidence_id=identity,
                            filename=filename, section="Requirements", source_pages=[i],
                            source_sha256=hashlib.sha256(data).hexdigest()))
    state.last_document_result = dict(documents=dict(chunks=chunks), evidence_sources=sources)
    prohibit_retrieval(monkeypatch)
    client = Mock()
    client.responses.parse.return_value = SimpleNamespace(output_parsed=decision(
        answer="Rules from both documents. [D1] [D2]", evidence_labels=["D1", "D2"]))
    reply = submit(state, "Explain those rules", client=client)
    assert reply["status"] == "complete"
    attachments = source_attachments(reply["result"], tmp_path)
    assert [item.filename for item in attachments] == ["one.pdf", "two.pdf"]
    assert all(item.data for item in attachments)
    assert "grounding" not in reply["result"]
    client.responses.parse.assert_called_once()


def test_context_is_detached_and_direct_labels_do_not_replace_saved_sources():
    state = state_with_evidence()
    payload = context(state)
    payload["saved_evidence"][1]["facts"]["site_name_en"] = "Changed"
    assert state.latest_result["rows"][0]["site_name_en"] == "Example Branch"


@pytest.mark.parametrize("action", ["details", "page"])
def test_removed_actions_are_rejected(action):
    with pytest.raises(ValueError):
        decision(action=action)


def test_no_pagination_parameters_or_button():
    assert "more" not in inspect.signature(submit).parameters
    assert "page" not in inspect.signature(retrieve).parameters
    assert "page" not in inspect.signature(answer).parameters
    assert 'st.button("Show more"' not in (Path(__file__).resolve().parents[1] / "app.py").read_text()
