from copy import deepcopy
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from openai import OpenAIError

from branch_finder.conversation import ConversationState, context, submit
from branch_finder.database import DEFAULT_DB
from branch_finder.documents import SEARCH_SQL, SQLiteDocumentRetriever, document_connection, fts_query, prepare_terms
from branch_finder.grounding import generate_grounded_answer
from branch_finder.models import (AnswerClaim, ConversationDecision, EvidenceQuote, GeneratedAnswer,
                                 GroundingCheck, GroundingResult, QueryIntent)
from branch_finder.service import answer
from scripts.build_document_db import SCHEMA

IDENTITY = "Hong Kong residents must provide a valid HKID. Mobile account opening requires age 18 or above."
ADDRESS = "For electronic address-proof printouts of items 1-6, sign the printout to declare it a true copy. Item 7 is outside this note's stated range."


def query(**kwargs):
    return QueryIntent(**(dict(route="unstructured", location=None, services=[], deposit_currency=None,
                             withdrawal_currency=None, document_question="What identification is required?",
                             document_search_terms=["identification", "HKID"], clarification=None) | kwargs))


def decision(**kwargs):
    return ConversationDecision(**(dict(action="search", new_search=True, intent=query(), changed_fields=[],
                                       all_locations=False, clarification=None) | kwargs))


def add_passage(db, key, title, text, status="approved", pages=None):
    data = dict(passage_key=key, document_id="test-document", section_id=key, section_title=title,
                heading_path_json=json.dumps([title]), text=text, source_block_ids_json='["b1"]',
                source_note_ids_json='["n1"]', source_pages_json=json.dumps(pages or [1]),
                note_links_json="[]", review_issues_json="[]", review_required=0, review_status=status)
    cursor = db.execute(f"INSERT INTO retrieval_passages ({', '.join(data)}) VALUES ({', '.join('?' for _ in data)})", list(data.values()))
    db.execute("INSERT INTO passages_fts(rowid,section_title,text) VALUES(?,?,?)", (cursor.lastrowid, title, text))


@pytest.fixture
def documents(tmp_path):
    path = tmp_path / "documents.sqlite"
    with sqlite3.connect(path) as db:
        for sql in SCHEMA:
            db.execute(sql)
        db.execute("PRAGMA user_version=1")
        db.execute("INSERT INTO source_imports VALUES(?,?,?,?,?,?,?,?,?)",
                   ("test-document", "test.sections.json", "test.pdf", "a" * 64, "b" * 64, "c" * 64, "{}", "{}", "2026-11-28"))
        add_passage(db, "identity", "Identification proof", IDENTITY)
        add_passage(db, "address", "Residential address proof", ADDRESS, pages=[2, 3])
        add_passage(db, "pending", "Cash deposit limits", "Cash deposits have a fictional test-only limit.", "pending")
        add_passage(db, "excluded", "Excluded fees", "A fictional test-only fee applies.", "excluded")
    return path


@pytest.fixture
def branches(tmp_path):
    path = tmp_path / "branches.sqlite"
    shutil.copyfile(DEFAULT_DB, path)
    return path


def model_client(claims=None, checks=None, *, complete=True, gaps=None):
    claims = claims if claims is not None else [AnswerClaim(text="Hong Kong residents must provide a valid HKID.", evidence_ids=["D1"])]
    checks = checks if checks is not None else [GroundingCheck(claim_index=0, supported=True, reason="Explicit identity requirement",
        quotes=[EvidenceQuote(evidence_id="D1", quote="Hong Kong residents must provide a valid HKID.")])]
    client = Mock()
    client.responses.parse.side_effect = [SimpleNamespace(output_parsed=GeneratedAnswer(claims=claims, unanswered_parts=gaps or []), status="completed"),
                                          SimpleNamespace(output_parsed=GroundingResult(checks=checks, coverage_complete=complete, coverage_reason="Missing evidence" if not complete else ""), status="completed")]
    return client


def evidence():
    return [{"label": "D1", "kind": "document", "text": IDENTITY}]


def test_generation_and_verification_log_usage_and_duration(monkeypatch):
    log = Mock()
    monkeypatch.setattr("branch_finder.grounding.log_event", log)
    monkeypatch.setattr("branch_finder.grounding.perf_counter",
                        Mock(side_effect=[10.0, 10.125, 20.0, 20.25]))
    client = model_client()
    responses = list(client.responses.parse.side_effect)
    responses[0].usage = SimpleNamespace(input_tokens=100, output_tokens=25, total_tokens=125)
    client.responses.parse.side_effect = responses
    generate_grounded_answer("What identification is required?", evidence(), client)
    generation, verification = log.call_args_list[:2]
    assert generation.args == ("ai_answer_generation",)
    assert verification.args == ("ai_answer_verification",)
    assert generation.kwargs["duration_ms"] == 125.0
    assert verification.kwargs["duration_ms"] == 250.0
    assert generation.kwargs["input_tokens"] == 100
    assert generation.kwargs["output_tokens"] == 25
    assert generation.kwargs["total_tokens"] == 125
    assert generation.kwargs["output"] == responses[0].output_parsed.model_dump(mode="json")
    assert verification.kwargs["output"] == responses[1].output_parsed.model_dump(mode="json")
    for field in ("input_tokens", "output_tokens", "total_tokens"):
        assert verification.kwargs[field] is None


def test_retriever_approval_citations_fallback_and_read_only(documents):
    retriever = SQLiteDocumentRetriever(documents)
    assert retriever.readiness() == {"available": True, "approved": 2, "pending": 1, "excluded": 1}
    result = retriever.retrieve("What identification is required?", ["identifi"])
    assert result.status == "retrieved" and result.chunks[0].passage_key == "identity"
    chunk = result.chunks[0]
    assert chunk.filename == "test.pdf" and chunk.source_pages == [1]
    assert chunk.text_sha256 == hashlib.sha256(IDENTITY.encode()).hexdigest()
    assert retriever.validate(result.chunks)
    assert retriever.retrieve("cash deposit limits", ["cash deposit"]).status == "no_matches"
    assert retriever.retrieve("fees", ["fee"]).status == "no_matches"
    fallback = retriever.retrieve("opening eligibility", ["opening eligibility"])
    assert fallback.status == "retrieved" and len(fallback.queries) == 2
    with document_connection(documents) as db, pytest.raises(sqlite3.OperationalError):
        db.execute("UPDATE retrieval_passages SET review_status='approved'")


def test_fts_terms_are_literal_and_bounded(documents):
    assert len(prepare_terms("question", [str(i) for i in range(30)])) == 8
    assert fts_query(["HKID", "address proof", 'a" OR "b']) == '"HKID"* OR "address proof" OR "a"" OR ""b"'
    retriever = SQLiteDocumentRetriever(documents)
    for dangerous in ['" OR 1=1; DROP TABLE source_imports; --', "NEAR(foo bar)", "-column:*"]:
        assert retriever.retrieve(dangerous, [dangerous]).status in {"retrieved", "no_matches"}
    with sqlite3.connect(documents) as db:
        assert db.execute("SELECT count(*) FROM source_imports").fetchone()[0] == 1


def test_budget_skips_complete_oversized_passages_without_truncation(documents):
    with sqlite3.connect(documents) as db:
        add_passage(db, "large", "Budget testing", "budgetword " * 1000)
        add_passage(db, "small", "Budget testing", "budgetword complete condition")
    result = SQLiteDocumentRetriever(documents, limit=1, character_budget=100).retrieve("budgetword")
    assert result.status == "retrieved" and result.chunks[0].passage_key == "small"
    assert result.chunks[0].text == "budgetword complete condition"
    assert SQLiteDocumentRetriever(documents, character_budget=5).retrieve("budgetword").status == "budget_exceeded"


@pytest.mark.parametrize("terms", [["cursorword"], ["cursorword nonexistentphrase"]])
def test_document_cursor_preserves_first_row_and_stops_at_limit(documents, monkeypatch, terms):
    with sqlite3.connect(documents) as db:
        for key in ["cursor-a", "cursor-b", "cursor-c"]:
            add_passage(db, key, "Cursor example", "cursorword complete qualification")
    returned_rows = []

    class SearchCursor:
        def __init__(self, cursor):
            self.cursor = cursor

        def fetchone(self):
            row = self.cursor.fetchone()
            if row is not None:
                returned_rows.append(row["passage_key"])
            return row

        def __iter__(self):
            return self

        def __next__(self):
            row = self.fetchone()
            if row is None:
                raise StopIteration
            return row

        def fetchall(self):
            raise AssertionError("Search must stop consuming rows once its passage limit is reached")

    @contextmanager
    def connection(path):
        with document_connection(path) as db:
            def execute(sql, params=()):
                cursor = db.execute(sql, params)
                return SearchCursor(cursor) if sql == SEARCH_SQL else cursor
            yield SimpleNamespace(execute=execute)

    monkeypatch.setattr("branch_finder.documents.document_connection", connection)
    result = SQLiteDocumentRetriever(documents, limit=2).retrieve("Cursor example", terms)
    assert result.status == "retrieved"
    assert [chunk.passage_key for chunk in result.chunks] == ["cursor-a", "cursor-b"]
    assert returned_rows == ["cursor-a", "cursor-b"]
    assert len(result.queries) == (1 if terms == ["cursorword"] else 2)


def test_no_approved_and_missing_database_skip_model_calls(documents, tmp_path):
    with sqlite3.connect(documents) as db:
        db.execute("UPDATE retrieval_passages SET review_status='pending'")
    client = Mock(side_effect=AssertionError("Must not call model"))
    result = answer(query(), document_path=documents, client=client)
    assert result["status"] == "insufficient_evidence" and result["documents"]["status"] == "no_approved_passages"
    client.responses.parse.assert_not_called()
    missing = tmp_path / "missing.sqlite"
    assert not SQLiteDocumentRetriever(missing).readiness()["available"]
    assert answer(query(), document_path=missing, client=client)["documents"]["status"] == "unavailable"
    assert not missing.exists()


@pytest.mark.parametrize("change", ["approval", "text", "artifact", "report", "source", "filename", "pages", "title"])
def test_evidence_snapshot_rechecks(documents, change):
    retriever = SQLiteDocumentRetriever(documents)
    chunks = retriever.retrieve("HKID").chunks
    with sqlite3.connect(documents) as db:
        if change == "approval":
            db.execute("UPDATE retrieval_passages SET review_status='pending' WHERE passage_key='identity'")
        elif change == "text":
            db.execute("UPDATE retrieval_passages SET text='changed' WHERE passage_key='identity'")
        elif change == "filename":
            db.execute("UPDATE source_imports SET filename='changed.pdf'")
        elif change == "pages":
            db.execute("UPDATE retrieval_passages SET source_pages_json='[9]' WHERE passage_key='identity'")
        elif change == "title":
            db.execute("UPDATE retrieval_passages SET section_title='changed' WHERE passage_key='identity'")
        else:
            db.execute(f"UPDATE source_imports SET {change}_sha256='changed'")
    assert not retriever.validate(chunks)


def test_document_grounded_answer_has_citations(documents):
    client = model_client()
    result = answer(query(), document_path=documents, client=client)
    assert result["status"] == "complete" and result["document_validation"] == "complete"
    assert "HKID. [D1]" in result["message"]
    assert result["rows"] == [] and result["sql"] is None
    assert result["evidence_sources"][0]["filename"] == "test.pdf"
    assert result["evidence_sources"][0]["source_sha256"] == "a" * 64
    assert client.responses.parse.call_count == 2
    assert client.responses.parse.call_args_list[0].kwargs["text_format"] is GeneratedAnswer
    assert client.responses.parse.call_args_list[1].kwargs["text_format"] is GroundingResult


@pytest.mark.parametrize("case", ["unknown_citation", "fabricated_quote", "empty_quotes", "omitted_condition", "inline_citation"])
def test_unsupported_claims_are_withheld(case):
    label = "D99" if case == "unknown_citation" else "D1"
    text = "All electronic copies are accepted." if case == "omitted_condition" else "HKID is required."
    if case == "inline_citation":
        text += " [S99]"
    claims = [AnswerClaim(text=text, evidence_ids=[label])]
    quote = "Not present in source" if case == "fabricated_quote" else "Hong Kong residents must provide a valid HKID."
    checks = [GroundingCheck(claim_index=0, supported=case != "omitted_condition", reason="Scope must be preserved",
                             quotes=[] if case == "empty_quotes" else [EvidenceQuote(evidence_id=label, quote=quote)])]
    result = generate_grounded_answer("What is required?", evidence(), model_client(claims, checks))
    assert result["status"] == "insufficient_evidence" and not result["supported_claims"]
    assert text not in result["message"]


def test_partial_answer_and_coverage_gap_are_explicit():
    result = generate_grounded_answer("What identification and fees are required?", evidence(), model_client(complete=False))
    assert result["status"] == "partial"
    assert "HKID" in result["message"] and "insufficient" in result["message"]
    assert result["unanswered_parts"]


def test_every_claim_needs_exactly_one_check():
    with pytest.raises(ValueError, match="every claim"):
        generate_grounded_answer("HKID?", evidence(), model_client(checks=[]))


def test_verified_paragraph_and_bullets_keep_citations_and_reject_bad_bullet():
    texts = ["Hong Kong residents must provide a valid HKID.",
             "Mobile account opening requires age 18 or above."]
    claims = [AnswerClaim(text=texts[0], evidence_ids=["D1"]),
              AnswerClaim(text=texts[1], evidence_ids=["D1"], presentation="bullet"),
              AnswerClaim(text="Approval is guaranteed.", evidence_ids=["D1"], presentation="bullet"),
              AnswerClaim(text=texts[0], evidence_ids=["D1"], presentation="bullet")]
    checks = [GroundingCheck(claim_index=i, supported=i != 2, reason="Evidence scope",
                            quotes=[EvidenceQuote(evidence_id="D1", quote=texts[0 if i != 1 else 1])])
              for i in range(4)]
    result = generate_grounded_answer("What is required?", evidence(), model_client(claims, checks))
    assert result["message"].startswith(texts[0] + " [D1]\n\n- " + texts[1] + " [D1]\n- ")
    assert "Approval is guaranteed" not in result["message"]
    assert result["status"] == "partial"
    assert claims[0].presentation == "paragraph"


def test_explicit_detail_request_reaches_both_calls_without_truncating_answer(documents):
    text = "Hong Kong residents must provide a valid HKID. " * 30
    claim = AnswerClaim(text=text.strip(), evidence_ids=["D1"])
    check = GroundingCheck(claim_index=0, supported=True, reason="Supported",
                           quotes=[EvidenceQuote(evidence_id="D1", quote="Hong Kong residents must provide a valid HKID.")])
    client = model_client([claim], [check])
    request = "Explain the identification requirements in detail."
    result = answer(query(), document_path=documents, client=client, question=request)
    assert text.strip() in result["message"]
    for call in client.responses.parse.call_args_list:
        payload = json.loads(call.kwargs["input"][1]["content"])
        assert payload["answer_request"] == request
        assert payload["question"] == query().document_question
    assert client.responses.parse.call_count == 2


def test_hybrid_keeps_validated_sql_and_document_sources(branches, documents):
    result = answer(query(route="hybrid", location="Central & Western", services=["account_opening"]),
                    branches, document_path=documents, client=model_client())
    assert result["status"] == "complete" and result["total"] > 0
    assert result["validation"] == "passed" and result["grounding"]["status"] == "complete"
    assert any(s["label"] == "S0" for s in result["evidence_sources"])
    assert any(s["label"] == "D1" for s in result["evidence_sources"])
    empty = answer(query(route="hybrid", location="no-such-place"), branches, document_path=documents, client=model_client())
    assert empty["status"] == "partial" and empty["total"] == 0 and "HKID" in empty["message"]


def test_hybrid_unsupported_document_claim_retains_sql(branches, documents):
    check = GroundingCheck(claim_index=0, supported=False, reason="Not supported", quotes=[])
    result = answer(query(route="hybrid", location="Central & Western"), branches,
                    document_path=documents, client=model_client(checks=[check]))
    assert result["status"] == "partial" and result["rows"]
    assert result["validation"] == "passed" and result["grounding"]["status"] == "insufficient_evidence"
    assert "HKID" not in result["message"]


def test_revocation_during_generation_withholds_response(documents):
    client = model_client()
    replies = iter(client.responses.parse.side_effect)

    def revoke(**kwargs):
        if kwargs["text_format"] is GroundingResult:
            with sqlite3.connect(documents) as db:
                db.execute("UPDATE retrieval_passages SET review_status='pending' WHERE passage_key='identity'")
        return next(replies)

    client.responses.parse.side_effect = revoke
    with pytest.raises(ValueError, match="no longer approved"):
        answer(query(), document_path=documents, client=client)


def test_hybrid_branch_snapshot_change_during_generation_withholds_response(branches, documents):
    client = model_client()
    replies = iter(client.responses.parse.side_effect)

    def change_snapshot(**kwargs):
        if kwargs["text_format"] is GroundingResult:
            with sqlite3.connect(branches) as db:
                db.execute("UPDATE source_metadata SET sha256='changed-snapshot'")
        return next(replies)

    client.responses.parse.side_effect = change_snapshot
    with pytest.raises(ValueError, match="Branch evidence changed"):
        answer(query(route="hybrid", location="Central & Western"), branches,
               document_path=documents, client=client)


@pytest.mark.parametrize("route", ["unstructured", "hybrid"])
def test_full_router_generation_and_verification_pipeline(branches, documents, route):
    client = model_client()
    routing = decision(intent=query(route=route, location="Central" if route == "hybrid" else None))
    client.responses.parse.side_effect = [SimpleNamespace(output_parsed=routing, status="completed"),
                                        *client.responses.parse.side_effect]
    reply = submit(ConversationState(), "What identification do I need to open an account?", branches,
                   document_path=documents, client=client)
    assert reply["status"] == "complete" and "[D1]" in reply["content"]
    assert [c.kwargs["text_format"] for c in client.responses.parse.call_args_list] == [
        ConversationDecision, GeneratedAnswer, GroundingResult]
    if route == "hybrid":
        assert reply["result"]["rows"] and reply["result"]["validation"] == "passed"


def test_document_followups_do_not_inherit_branch_filters(branches, documents):
    state = ConversationState()
    sql = query(route="structured", document_question=None, document_search_terms=[], location=None)
    submit(state, "All branches", branches, interpreter=lambda *_: decision(intent=sql, all_locations=True))
    saved = deepcopy(state.active)
    saved_result = deepcopy(state.latest_result)
    reply = submit(state, "What identification is required?", branches, document_path=documents, client=model_client(),
                   interpreter=lambda *_: decision(new_search=False, intent=query(location="wrong inherited location")))
    assert reply["status"] == "complete" and reply["result"]["intent"]["location"] is None
    assert state.active == saved and state.latest_result == saved_result
    assert context(state)["last_document_question"] == "What identification is required?"


def test_hybrid_route_switch_to_branch_search_is_sql_only(branches, documents):
    state = ConversationState()
    hybrid = query(route="hybrid", location=None)
    reply = submit(state, "All branches and required ID", branches, document_path=documents, client=model_client(),
                   interpreter=lambda *_: decision(intent=hybrid, all_locations=True))
    assert reply["status"] == "complete"
    client = Mock()
    reply = submit(state, "What about Wanchai?", branches, document_path=documents, client=client,
                   interpreter=lambda *_: decision(new_search=False, intent=query(route="structured", location="Wanchai",
                       document_question=None, document_search_terms=[]), changed_fields=["location"]))
    assert reply["result"]["intent"]["route"] == "structured"
    client.responses.parse.assert_not_called()


def test_document_route_works_without_branch_db_and_model_failure_retries(documents, tmp_path):
    missing = tmp_path / "missing-branches.sqlite"
    state = ConversationState()
    interpreter = Mock(return_value=decision())
    fail_client = Mock()
    fail_client.responses.parse.side_effect = OpenAIError("failure")
    reply = submit(state, "What ID is required?", missing, interpreter=interpreter, document_path=documents, client=fail_client)
    assert reply["status"] == "error" and state.last_document_question is None and state.retry_question
    assert interpreter.call_args.args[1]["currencies"] == []
    reply = submit(state, path=missing, retry=True, interpreter=interpreter, document_path=documents, client=model_client())
    assert reply["status"] == "complete" and state.retry_question is None
    assert not missing.exists()


def test_ui_document_and_hybrid_sources(monkeypatch, documents):
    from streamlit.testing.v1 import AppTest
    monkeypatch.setenv("DOCUMENT_DB_PATH", str(documents))
    monkeypatch.setattr("branch_finder.conversation.interpret_turn", lambda *_: decision())
    client = model_client()
    monkeypatch.setattr("branch_finder.grounding.OpenAI", lambda **_: client)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=15).run()
    app.chat_input[0].set_value("What identification is required?").run()
    assert not app.exception and not app.error
    assert any(e.label == "Answer sources" for e in app.expander)
    assert any("test.pdf" in m.value for m in app.markdown)
    assert any("[D1]" in m.value for m in app.markdown)


@pytest.mark.parametrize("pdf_state", ["available", "missing", "changed"])
def test_ui_pdf_downloads_and_repeated_messages(monkeypatch, documents, tmp_path, pdf_state):
    from streamlit.testing.v1 import AppTest
    raw = b"%PDF-1.4\noriginal evidence"
    with sqlite3.connect(documents) as db:
        db.execute("UPDATE source_imports SET source_sha256=?", (hashlib.sha256(raw).hexdigest(),))
    if pdf_state != "missing":
        (tmp_path / "test.pdf").write_bytes(raw if pdf_state == "available" else b"changed evidence")
    monkeypatch.setattr("branch_finder.attachments.SOURCE_PDF_DIR", tmp_path)
    monkeypatch.setenv("DOCUMENT_DB_PATH", str(documents))
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr("branch_finder.conversation.interpret_turn", lambda *_: decision())
    client = model_client()
    client.responses.parse.side_effect = list(client.responses.parse.side_effect) * 2
    monkeypatch.setattr("branch_finder.grounding.OpenAI", lambda **_: client)
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=15).run()
    for question in ["What identification is required?", "What identification should I bring?"]:
        app.chat_input[0].set_value(question).run()
        assert not app.exception and not app.error
    downloads = app.get("download_button")
    if pdf_state == "available":
        assert len(downloads) == 2
        assert all(button.proto.label == "Download test.pdf" for button in downloads)
        assert len({button.proto.id for button in downloads}) == 2
    else:
        assert not downloads
        assert sum(c.value == "Source PDF unavailable" for c in app.caption) == 2
    assert any("HKID" in m.value for m in app.markdown)


def test_live_pending_corpus_never_calls_model():
    # Read-only readiness check of the real database; do not change review statuses.
    retriever = SQLiteDocumentRetriever()
    ready = retriever.readiness()
    if not ready["available"] or ready["approved"]:
        pytest.skip("Real corpus is missing or has already been reviewed")
    client = Mock()
    assert answer(query(), document_retriever=retriever, client=client)["status"] == "insufficient_evidence"
    client.responses.parse.assert_not_called()
