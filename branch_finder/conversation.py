"""Conversation orchestration with transactional search state, independent of UI."""
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
import sqlite3
from uuid import uuid4

from openai import OpenAIError

from branch_finder.database import DEFAULT_DB, currency_catalog
from branch_finder.intent import interpret_turn
from branch_finder.models import ConversationDecision, QueryIntent
from branch_finder.service import answer
from branch_finder.logging_utils import log_event, trace_turn
from branch_finder.locations import normalize_intent
from branch_finder.saved_evidence import saved_evidence, direct_result

HELP = ("I can find branches and self-service locations by district, address, service, or currency. "
        "Place searches also include locations within 500 m, sorted by straight-line distance. "
        "Refine a search or ask about a displayed branch's published hours and facilities. "
        "I can also answer banking procedure and document questions using reviewed evidence, "
        "or combine that guidance with a branch search.")


@dataclass
class ConversationState:
    messages: list[dict] = field(default_factory=list)
    active: QueryIntent | None = None
    pending: QueryIntent | None = None
    active_all: bool = False
    pending_all: bool = False
    latest_result: dict | None = None
    last_document_result: dict | None = None
    available_catalog: dict | None = None
    retry_question: str | None = None
    last_document_question: str | None = None


def context(state: ConversationState) -> dict:
    return {
        "recent_messages": [{"role": m["role"], "content": m["content"][:4000]} for m in state.messages[-8:]],
        "active_intent": state.active.model_dump() if state.active else None,
        "pending_intent": state.pending.model_dump() if state.pending else None,
        "active_all_locations": state.active_all, "pending_all_locations": state.pending_all,
        "saved_evidence": saved_evidence(state),
        "last_document_question": state.last_document_question,
    }


def _intent(state, decision):
    if decision.intent is None:
        raise ValueError("The model did not provide search filters. Rephrase your request.")
    base = state.pending if state.pending is not None and state.pending.route != "unstructured" else state.active
    if decision.intent.route == "unstructured" or decision.new_search or base is None:
        effective = decision.intent.model_copy(deep=True)
    else:
        fields = set(decision.changed_fields)
        values = base.model_dump()
        for name in fields:
            values[name] = getattr(decision.intent, name)
        effective = QueryIntent.model_validate(values)
    effective.route = decision.intent.route
    # Document questions/terms are rewritten per turn, not inherited from stale filters.
    if effective.route in {"unstructured", "hybrid"}:
        effective.document_question = decision.intent.document_question
        effective.document_search_terms = list(decision.intent.document_search_terms)
    if effective.route == "unstructured":
        effective.location = None
        effective.services = []
        effective.deposit_currency = effective.withdrawal_currency = None
    elif effective.route == "structured":
        effective.document_question = None
        effective.document_search_terms = []
    if decision.all_locations:
        effective.location = None
    effective.clarification = None
    return effective, decision.all_locations


def filter_summary(intent):
    parts = [f"{label}: {getattr(intent, name)}" for name, label in
             [("location", "Location"),
              ("deposit_currency", "Deposit currency"), ("withdrawal_currency", "Withdrawal currency")]
             if getattr(intent, name)]
    if intent.services:
        parts.append("Services: " + ", ".join(s.replace("_", " ") for s in intent.services))
    return "; ".join(parts) or "All locations"


def _reply(content, status, **extra):
    return {"id": uuid4().hex, "role": "assistant", "content": content, "status": status, **extra}


def _search(state, decision, path, *, document_path=None, document_retriever=None, client=None, question=None):
    intent, allow_all = _intent(state, decision)
    clarification = decision.clarification or decision.intent.clarification
    if intent.route != "unstructured" and intent.location is None and not allow_all:
        clarification = "Which district, address, or branch would you like to search? You can also ask for all locations."
    if decision.action == "clarify" or clarification:
        intent = normalize_intent(intent)
        log_event("effective_intent", intent=intent.model_dump(), all_locations=allow_all)
        log_event("controller_route", handler="clarification", reason=clarification)
        state.pending, state.pending_all = intent, allow_all
        return _reply(clarification or "Could you clarify the location or service you mean?", "clarification_required")
    result = answer(intent, path, document_path=document_path, document_retriever=document_retriever,
                    client=client, question=question)
    if result["validation"] == "failed":
        raise ValueError(result["message"])
    intent = QueryIntent.model_validate(result["intent"])
    log_event("effective_intent", intent=intent.model_dump(), all_locations=allow_all)
    previous = state.latest_result
    if (intent.route != "unstructured" and previous and not decision.new_search and state.active
            and intent.location == state.active.location
            and (result.get("metadata") != previous.get("metadata")
                 or result.get("place_metadata") != previous.get("place_metadata"))):
        return _reply("The branch or place snapshot changed. Start a new search before refining these results.", "clarification_required")
    state.pending, state.pending_all = None, False
    if intent.route in {"unstructured", "hybrid"}:
        state.last_document_question = intent.document_question or question
    if intent.route != "unstructured":
        state.active, state.active_all = intent, allow_all
        state.latest_result = deepcopy(result)
    content = result["message"]
    if intent.route != "unstructured":
        content = filter_summary(intent) + "\n\n" + content
    if result.get("evidence_sources") and (result.get("documents") or {}).get("chunks"):
        state.last_document_result = deepcopy(result)
    return _reply(content, result["status"], result=result)


@trace_turn
def submit(state: ConversationState, question: str | None = None, path: Path = DEFAULT_DB,
           interpreter=None, retry: bool = False, *, document_path=None,
           document_retriever=None, client=None) -> dict:
    """Append one turn. Commit retrieval context only after successful processing."""
    if retry:
        question = state.retry_question
        if question is None:
            return _reply("There is no failed request to retry.", "complete")
    if not question or not question.strip() or len(question) > 4000:
        reply = _reply("Enter a question within 4,000 characters.", "error")
        state.messages.append(reply)
        return reply
    if not retry:
        state.messages.append({"id": uuid4().hex, "role": "user", "content": question})
    working = deepcopy(state)
    working.retry_question = None
    try:
        if working.available_catalog is None:
            if saved_evidence(working):
                working.available_catalog = {"currencies": []}
            else:
                try:
                    working.available_catalog = currency_catalog(path)
                except (sqlite3.Error, OSError):
                    working.available_catalog = {"currencies": []}
                    log_event("branch_catalog_unavailable", path=str(path))
        available = working.available_catalog
        if interpreter is not None:
            decision = interpreter(question, available, context(working))
        elif client is not None:
            decision = interpret_turn(question, available, context(working), client=client)
        else:
            decision = interpret_turn(question, available, context(working))
        decision = ConversationDecision.model_validate(decision)
        log_event("controller_route", action=decision.action,
                  handler={"help": "HELP", "answer": "direct_result",
                           "clarify": "clarification" if decision.intent is None else "_search"}.get(decision.action, "_search"),
                  decision=decision.model_dump(), model_called=True)
        if decision.action == "help":
            reply = _reply(HELP, "complete")
        elif decision.action == "answer":
            result = direct_result(working, decision)
            reply = _reply(result["message"], result["status"], result=result)
            log_event("context_direct_answer", answer_mode="context_direct", verification="not_performed",
                      evidence_labels=result["answer_citations"])
        elif decision.action == "clarify" and decision.intent is None:
            reply = _reply(decision.clarification or "Which branch or location do you mean?", "clarification_required")
        else:
            reply = _search(working, decision, path, document_path=document_path,
                            document_retriever=document_retriever, client=client, question=question)
        reply["decision"] = decision.model_dump()
        working.messages.append(deepcopy(reply))
        state.__dict__.update(working.__dict__)
        return reply
    except OpenAIError:
        message = "The model request failed. Check your API configuration and connectivity, then retry."
    except (sqlite3.Error, OSError):
        message = "Branch database retrieval failed. Check the database and run scripts/setup_branch_finder.py, then retry."
    except ValueError as exc:
        message = str(exc)
    reply = _reply(message, "error")
    log_event("turn_error", message=message)
    state.messages.append(reply)
    state.retry_question = question
    return reply
