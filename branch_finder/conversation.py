"""Conversation orchestration with transactional search state, independent of UI."""
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
import sqlite3
from uuid import uuid4

from openai import OpenAIError

from branch_finder.database import DEFAULT_DB, catalog
from branch_finder.intent import interpret_turn
from branch_finder.models import ConversationDecision, QueryIntent
from branch_finder.retrieval import build_filters, location_details
from branch_finder.service import answer
from branch_finder.logging_utils import log_event, trace_turn

HELP = ("I can find branches and self-service locations by district, address, service, or currency. "
        "Refine a search or ask about a displayed branch's published hours and facilities. "
        "Which location would you like to search? Policy documents are not loaded yet.")
TOPIC_FIELDS = {
    "address": ["site_address_en", "sub_district_name"],
    "hours": ["branch_hours_weekdays", "branch_hours_saturday", "branch_hours_sunday", "self_service_hours_en", "service_hour_remark_en"],
    "services": ["personal_accounts_opening", "counter_service", "cash_deposit_machine", "cheque_deposit_status_or_cutoff", "atm_type_name", "passbook_update_machine", "wealth_management", "securities_service", "safe_deposit_box_service"],
    "currencies": ["cash_deposit_currency", "cash_withdrawal_currency"],
    "remarks": ["notification_en", "remark_en", "service_hour_remark_en"],
}


@dataclass
class ConversationState:
    messages: list[dict] = field(default_factory=list)
    active: QueryIntent | None = None
    pending: QueryIntent | None = None
    active_all: bool = False
    pending_all: bool = False
    latest_result: dict | None = None
    latest_result_message: str | None = None
    selected: dict | None = None
    retry_question: str | None = None


def references(state: ConversationState) -> list[dict]:
    result = state.latest_result or {}
    return [{"reference_id": row["citation"], "ordinal": index, "name": row["site_name_en"],
             "location_id": row["location_id"], "snapshot": result["metadata"]["sha256"]}
            for index, row in enumerate(result.get("rows", []), 1)]


def context(state: ConversationState) -> dict:
    return {
        "recent_messages": [{"role": m["role"], "content": m["content"][:4000]} for m in state.messages[-8:]],
        "active_intent": state.active.model_dump() if state.active else None,
        "pending_intent": state.pending.model_dump() if state.pending else None,
        "active_all_locations": state.active_all, "pending_all_locations": state.pending_all,
        "branches": references(state), "selected_branch": state.selected,
    }


def _intent(state, decision):
    if decision.intent is None:
        raise ValueError("The model did not provide search filters. Rephrase your request.")
    base = state.pending if state.pending is not None else state.active
    if decision.new_search or base is None:
        effective = decision.intent.model_copy(deep=True)
    else:
        fields = set(decision.changed_fields)
        values = base.model_dump()
        if any(getattr(decision.intent, name) is not None
               for name in fields & {"district", "address", "branch_name"}):
            values.update(district=None, address=None, branch_name=None)
        for name in fields:
            values[name] = getattr(decision.intent, name)
        effective = QueryIntent.model_validate(values)
    effective.clarification = None
    return effective, decision.all_locations


def filter_summary(intent):
    parts = [f"{label}: {getattr(intent, name)}" for name, label in
             [("district", "District"), ("branch_name", "Branch"), ("address", "Address"),
              ("deposit_currency", "Deposit currency"), ("withdrawal_currency", "Withdrawal currency")]
             if getattr(intent, name)]
    if intent.services:
        parts.append("Services: " + ", ".join(s.replace("_", " ") for s in intent.services))
    return "; ".join(parts) or "All locations"


def _reply(content, status, **extra):
    return {"id": uuid4().hex, "role": "assistant", "content": content, "status": status, **extra}


def _search(state, decision, path):
    intent, allow_all = _intent(state, decision)
    log_event("effective_intent", intent=intent.model_dump(), all_locations=allow_all)
    if intent.route != "unstructured":
        build_filters(intent, catalog(path))
    clarification = decision.clarification or (decision.intent.clarification if decision.intent else None)
    if intent.route != "unstructured" and not any([intent.district, intent.branch_name, intent.address]) and not allow_all:
        clarification = "Which district, address, or branch would you like to search? You can also ask for all locations."
    if decision.action == "clarify" or clarification:
        log_event("controller_route", handler="clarification", reason=clarification)
        state.pending, state.pending_all = intent, allow_all
        return _reply(clarification or "Could you clarify the location or service you mean?", "clarification_required")
    result = answer(intent, path)
    if result["validation"] == "failed":
        raise ValueError(result["message"])
    state.pending, state.pending_all = None, False
    if intent.route != "unstructured":
        state.active, state.active_all = intent, allow_all
        state.latest_result = deepcopy(result)
        state.selected = None
    content = result["message"]
    if intent.route != "unstructured":
        content = filter_summary(intent) + "\n\n" + content
    reply = _reply(content, result["status"], result=result)
    if intent.route != "unstructured":
        state.latest_result_message = reply["id"]
    return reply


def _details(state, decision, path):
    ref = next((r for r in references(state) if r["reference_id"] == decision.reference_id), None)
    if ref is None and state.selected and state.selected["reference_id"] == decision.reference_id:
        ref = state.selected
    if ref is None:
        return _reply("Which displayed branch do you mean? Use its name or its number in the latest table.", "clarification_required")
    try:
        details = location_details(ref["location_id"], ref["snapshot"], path)
    except ValueError as exc:
        return _reply(str(exc), "clarification_required")
    row = details["row"]
    fields = list(dict.fromkeys(f for topic in (decision.detail_topics or ["address", "hours"]) for f in TOPIC_FIELDS[topic]))
    for name in ["notification_en", "remark_en"]:
        if name not in fields:
            fields.append(name)
    facts = {name: row[name] for name in fields}
    state.selected = deepcopy(ref)
    return _reply(f"Published details for {row['site_name_en']}.", "complete", details=details, facts=facts)


def _page(state, path):
    previous = state.latest_result
    if state.active is None or not previous:
        return _reply("Start a branch search before asking for more results. Which location?", "clarification_required")
    if previous["page"] * 20 >= previous["total"]:
        return _reply("There are no more matching locations in this search.", "complete")
    result = answer(state.active, path, previous["page"] + 1)
    if result["validation"] == "failed":
        raise ValueError(result["message"])
    if result.get("metadata") != previous.get("metadata"):
        return _reply("The snapshot changed. Refresh your search before continuing to another page.", "clarification_required")
    reply = _reply(filter_summary(state.active) + f"\n\nPage {result['page']}. " + result["message"], result["status"], result=result)
    state.latest_result = deepcopy(result)
    state.latest_result_message = reply["id"]
    return reply


@trace_turn
def submit(state: ConversationState, question: str | None = None, path: Path = DEFAULT_DB,
           interpreter=None, retry: bool = False, more: bool = False) -> dict:
    """Append one turn. Commit retrieval context only after successful processing."""
    if retry:
        question = state.retry_question
        if question is None:
            return _reply("There is no failed request to retry.", "complete")
    elif more:
        question = "Show more"
    if not question or not question.strip() or len(question) > 4000:
        reply = _reply("Enter a question within 4,000 characters.", "error")
        state.messages.append(reply)
        return reply
    if not retry:
        state.messages.append({"id": uuid4().hex, "role": "user", "content": question})
    working = deepcopy(state)
    working.retry_question = None
    try:
        if more or question.strip().lower().rstrip(".!?") in {"show more", "next page", "more results"}:
            log_event("controller_route", action="page", handler="_page", model_called=False)
            reply = _page(working, path)
        else:
            decision = (interpreter or interpret_turn)(question, catalog(path), context(working))
            decision = ConversationDecision.model_validate(decision)
            log_event("controller_route", action=decision.action,
                      handler={"help": "HELP", "page": "_page", "details": "_details",
                               "clarify": "clarification" if decision.intent is None else "_search"}.get(decision.action, "_search"),
                      decision=decision.model_dump(), model_called=True)
            if decision.action == "help":
                reply = _reply(HELP, "complete")
            elif decision.action == "page":
                reply = _page(working, path)
            elif decision.action == "details":
                reply = _details(working, decision, path)
            elif decision.action == "clarify" and decision.intent is None:
                reply = _reply(decision.clarification or "Which branch or location do you mean?", "clarification_required")
            else:
                reply = _search(working, decision, path)
            reply["decision"] = decision.model_dump()
        working.messages.append(deepcopy(reply))
        state.__dict__.update(working.__dict__)
        return reply
    except OpenAIError:
        message = "The model request failed. Check your API configuration and connectivity, then retry."
    except (sqlite3.Error, OSError):
        message = "Database retrieval failed. Check the database and run scripts/setup_branch_finder.py, then retry."
    except ValueError as exc:
        message = str(exc)
    reply = _reply(message, "error")
    log_event("turn_error", message=message)
    state.messages.append(reply)
    state.retry_question = question
    return reply
