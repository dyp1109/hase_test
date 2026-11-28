from pathlib import Path
import json

from branch_finder.database import DEFAULT_DB
from branch_finder.documents import SQLiteDocumentRetriever
from branch_finder.grounding import generate_grounded_answer
from branch_finder.models import QueryIntent
from branch_finder.retrieval import evidence_id, retrieve, validate
from branch_finder.logging_utils import log_event


def _branch_answer(intent: QueryIntent, path: Path) -> dict:
    log_event("retrieval_route", route=intent.route,
              handlers={"structured": ["retrieve", "validate"],
                        "hybrid": ["SQLiteDocumentRetriever.retrieve", "retrieve", "validate", "generate_grounded_answer"]}[intent.route])
    result = {"intent": intent.model_dump(), "rows": [], "evidence": [], "sql": None,
              "validation": "not_applicable", "total": 0, "documents": None}
    sql_result = retrieve(intent, path)
    if not validate(sql_result, intent, path):
        return {**result, "status": "validation_failed", "validation": "failed",
                "message": "Evidence validation failed. Results have been withheld; retry the query."}
    evidence = [{"id": evidence_id(sql_result.metadata, row["location_id"]), "row": row} for row in sql_result.rows]
    display = [{**row, "citation": entry["id"]} for row, entry in zip(sql_result.rows, evidence)]
    result.update(intent=sql_result.intent.model_dump(), rows=display, evidence=evidence, total=sql_result.total, validation="passed",
                  sql={"statement": sql_result.sql, "parameters": sql_result.params,
                       "text_statement": sql_result.text_sql, "text_parameters": sql_result.text_params},
                  metadata=sql_result.metadata, displayed_count=len(display), match_mode=sql_result.match_mode,
                  origin=sql_result.origin, place_metadata=sql_result.place_metadata, radius_m=sql_result.radius_m)
    message = (f"Found {sql_result.total} matching locations." if sql_result.total else
               "No locations match these filters in this snapshot.")
    if sql_result.total > len(display):
        message += f" Showing {len(display)} of {sql_result.total} matching locations. Narrow your location or service filters to see other matches."
    if sql_result.match_mode == "words" and sql_result.total:
        message += " Matched using all location words."
    if sql_result.origin:
        origin = sql_result.origin
        message += (f" Search origin: {origin['place']} ({origin['latitude']}, {origin['longitude']})."
                    f" Nearby radius: {sql_result.radius_m} m (straight-line distance)."
                    " Direct text matches are included even beyond this radius. Results are sorted by distance.")
    status = "complete" if sql_result.total else "no_matches"
    return {**result, "status": status, "message": message}


def answer(intent: QueryIntent, path: Path = DEFAULT_DB, *, document_path=None,
           document_retriever=None, client=None, question=None) -> dict:
    if intent.clarification:
        return {"intent": intent.model_dump(), "rows": [], "evidence": [], "total": 0,
                "validation": "not_applicable", "documents": None, "sql": None,
                "status": "clarification_required", "message": intent.clarification}
    if intent.route == "structured":
        return _branch_answer(intent, path)
    if intent.route == "hybrid":
        result = _branch_answer(intent, path)
        if result["validation"] == "failed":
            return result
    else:
        log_event("retrieval_route", route=intent.route, handlers=["SQLiteDocumentRetriever.retrieve", "generate_grounded_answer"])
        result = {"intent": intent.model_dump(), "rows": [], "evidence": [], "sql": None,
                  "validation": "not_applicable", "total": 0, "documents": None, "message": ""}
    retriever = document_retriever if document_retriever is not None else SQLiteDocumentRetriever(document_path)
    document_question = intent.document_question or question or ""
    if not document_question.strip():
        raise ValueError("The model did not provide a standalone document question. Rephrase the request.")
    documents = retriever.retrieve(document_question, intent.document_search_terms)
    result["documents"] = documents.model_dump(mode="json")
    result["document_validation"] = "not_applicable"
    if documents.status != "retrieved" or not documents.chunks:
        result["message"] = "\n\n".join(filter(None, [result["message"], documents.message or "Document evidence is insufficient."]))
        if intent.route == "hybrid":
            result["message"] += "\n\nUnanswered document question: " + document_question
        result["status"] = "partial" if intent.route == "hybrid" else "insufficient_evidence"
        return result
    if not retriever.validate(documents.chunks):
        raise ValueError("Document evidence changed or is no longer approved. Retry the request.")
    evidence = []
    sources = []
    for i, chunk in enumerate(documents.chunks, 1):
        label = f"D{i}"
        evidence.append({"label": label, "kind": "document", "text": chunk.text,
                         "filename": chunk.filename, "section": chunk.section_title, "source_pages": chunk.source_pages})
        sources.append({"label": label, "kind": "document", "evidence_id": chunk.evidence_id,
                        "filename": chunk.filename, "section": chunk.section_title, "source_pages": chunk.source_pages,
                        "passage_key": chunk.passage_key, "artifact_sha256": chunk.artifact_sha256,
                        "report_sha256": chunk.report_sha256, "text_sha256": chunk.text_sha256,
                        "source_sha256": chunk.source_sha256})
    if intent.route == "hybrid":
        summary = {"total_matches": result["total"], "filters": result["intent"],
                   "snapshot": result["metadata"]["sha256"], "displayed_count": len(result["rows"])}
        evidence.append({"label": "S0", "kind": "sql", "text": json.dumps(summary, ensure_ascii=False)})
        sources.append({"label": "S0", "kind": "sql", "evidence_id": "sql-summary:" + result["metadata"]["sha256"], "summary": summary})
        for i, item in enumerate(result["evidence"], 1):
            label = f"S{i}"
            evidence.append({"label": label, "kind": "sql", "text": json.dumps(item["row"], ensure_ascii=False)})
            sources.append({"label": label, "kind": "sql", "evidence_id": item["id"],
                            "location": item["row"]["site_name_en"]})
    grounded = generate_grounded_answer(document_question, evidence, client, answer_request=question)
    if not retriever.validate(documents.chunks):
        raise ValueError("Document evidence changed or is no longer approved. Retry the request.")
    if intent.route == "hybrid":
        refreshed = _branch_answer(intent, path)
        snapshot_fields = ("evidence", "total", "metadata", "place_metadata", "origin", "radius_m", "sql")
        if refreshed["validation"] != "passed" or any(refreshed.get(k) != result.get(k) for k in snapshot_fields):
            raise ValueError("Branch evidence changed while preparing the answer. Retry the request.")
    result["grounding"] = grounded
    result["evidence_sources"] = sources
    result["document_validation"] = grounded["status"]
    result["message"] = "\n\n".join(filter(None, [result["message"], grounded["message"]]))
    if intent.route == "unstructured":
        result["status"] = grounded["status"]
        result["validation"] = "passed" if grounded["supported_claims"] else "not_applicable"
    else:
        result["status"] = "complete" if grounded["status"] == "complete" and result["total"] else "partial"
    return result
