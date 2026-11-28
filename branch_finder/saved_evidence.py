"""Reuse server-held evidence without database reads or generation calls."""
from copy import deepcopy
import re


def saved_evidence(state):
    evidence = []
    result = state.latest_result or {}
    if result.get("validation") == "passed" and result.get("metadata"):
        summary = {"total_matches": result["total"], "displayed_count": len(result["rows"]),
                   "filters": result["intent"], "snapshot": result["metadata"]["sha256"],
                   "origin": result.get("origin"), "radius_m": result.get("radius_m")}
        evidence.append({"label": "S0", "kind": "sql", "facts": summary,
                         "source": {"label": "S0", "kind": "sql", "summary": summary,
                                    "evidence_id": "sql-summary:" + result["metadata"]["sha256"]}})
        for ordinal, row in enumerate(result["rows"], 1):
            label = f"S{ordinal}"
            evidence.append({"label": label, "kind": "sql", "ordinal": ordinal, "facts": row,
                             "source": {"label": label, "kind": "sql", "evidence_id": row["citation"],
                                        "location": row["site_name_en"]}})
    document_result = state.last_document_result or {}
    sources = {source["evidence_id"]: source for source in document_result.get("evidence_sources", [])
               if source["kind"] == "document"}
    for ordinal, chunk in enumerate((document_result.get("documents") or {}).get("chunks", []), 1):
        source = sources.get(chunk["evidence_id"])
        if source:
            label = f"D{ordinal}"
            evidence.append({"label": label, "kind": "document", "text": chunk["text"],
                             "source": {**source, "label": label}})
    return deepcopy(evidence)


def direct_result(state, decision):
    text = (decision.answer or "").strip()
    by_label = {item["label"]: item for item in saved_evidence(state)}
    labels = list(dict.fromkeys(decision.evidence_labels))
    inline = set(re.findall(r"\[([A-Za-z][A-Za-z0-9]*)\]", text))
    if not text or not labels or not set(labels).issubset(by_label) or not inline.issubset(labels):
        raise ValueError("The direct answer has missing or invalid evidence citations. Retry the request.")
    missing = [label for label in labels if label not in inline]
    if missing:
        text += " " + " ".join(f"[{label}]" for label in missing)
    result = {"rows": [], "total": 0, "sql": None, "validation": "not_performed",
              "answer_mode": "context_direct", "verification": "not_performed",
              "answer_citations": labels, "evidence_sources": [by_label[label]["source"] for label in labels],
              "message": text, "status": "complete"}
    if any(by_label[label]["kind"] == "sql" for label in labels):
        result["metadata"] = deepcopy(state.latest_result["metadata"])
    return result
