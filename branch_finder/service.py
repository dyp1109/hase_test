from pathlib import Path

from branch_finder.database import DEFAULT_DB
from branch_finder.documents import PlaceholderDocumentRetriever
from branch_finder.models import QueryIntent
from branch_finder.retrieval import evidence_id, retrieve, validate
from branch_finder.logging_utils import log_event


def answer(intent: QueryIntent, path: Path = DEFAULT_DB, page: int = 1) -> dict:
    log_event("retrieval_route", route=intent.route, page=page,
              handlers={"structured": ["retrieve", "validate"],
                        "hybrid": ["PlaceholderDocumentRetriever.retrieve", "retrieve", "validate"],
                        "unstructured": ["PlaceholderDocumentRetriever.retrieve"]}[intent.route])
    result = {"intent": intent.model_dump(), "rows": [], "evidence": [], "sql": None,
              "validation": "not_applicable", "total": 0, "documents": None}
    if intent.clarification:
        return {**result, "status": "clarification_required", "message": intent.clarification}
    if intent.route in ("unstructured", "hybrid"):
        document = PlaceholderDocumentRetriever().retrieve(intent.document_question or "")
        result["documents"] = document.model_dump()
    if intent.route == "unstructured":
        return {**result, "status": "documents_not_loaded",
                "message": "No PDF or Word documents are loaded. This question cannot yet be answered from document evidence."}
    sql_result = retrieve(intent, path, page)
    if not validate(sql_result, intent, path):
        return {**result, "status": "validation_failed", "validation": "failed",
                "message": "Evidence validation failed. Results have been withheld; retry the query."}
    evidence = [{"id": evidence_id(sql_result.metadata, row["location_id"]), "row": row} for row in sql_result.rows]
    display = [{**row, "citation": entry["id"]} for row, entry in zip(sql_result.rows, evidence)]
    result.update(rows=display, evidence=evidence, total=sql_result.total, validation="passed",
                  sql={"statement": sql_result.sql, "parameters": sql_result.params},
                  metadata=sql_result.metadata, page=page)
    message = (f"Found {sql_result.total} matching locations." if sql_result.total else
               "No locations match these filters in this snapshot.")
    if intent.route == "hybrid":
        message += " No PDF or Word documents are loaded; the document portion remains unanswered: " + (intent.document_question or "policy or guidance requested")
        status = "partial"
    else:
        status = "complete" if sql_result.total else "no_matches"
    return {**result, "status": status, "message": message}
