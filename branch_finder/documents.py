"""Read-only document search and approval/version checks."""
from contextlib import closing, contextmanager
import hashlib
import json
from itertools import chain
import os
from pathlib import Path
import re
import sqlite3

from branch_finder.logging_utils import log_event
from branch_finder.models import DocumentChunk, DocumentResult

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DOCUMENT_DB = ROOT / "data/documents.sqlite"
STOP_WORDS = frozenset("a an and are as at bank banking be can do does for from hang how i in is it me my of on or please seng should that the their this to use want what when where which with would you your need tell about".split())
SEARCH_SQL = """SELECT p.passage_key, p.section_title, p.text, p.source_pages_json,
    s.filename, s.artifact_sha256, s.report_sha256, s.source_sha256, bm25(passages_fts) AS score
    FROM passages_fts
    JOIN retrieval_passages p ON p.id = passages_fts.rowid
    JOIN source_imports s ON s.document_id = p.document_id
    WHERE passages_fts MATCH ? AND p.review_status = 'approved'
    ORDER BY score, p.passage_key"""


def document_db_path(path=None):
    return Path(path) if path is not None else Path(os.getenv("DOCUMENT_DB_PATH") or DEFAULT_DOCUMENT_DB)


@contextmanager
def document_connection(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only = ON")
        yield db


def words(text):
    return [w for w in re.findall(r"[^\W_]+", text.casefold(), flags=re.UNICODE)
            if len(w) >= 2 and w not in STOP_WORDS]


def prepare_terms(question, supplied):
    candidates = supplied if supplied else words(question)
    result = []
    for term in candidates:
        clean = " ".join(term.split())[:160]
        if clean and clean.casefold() not in {t.casefold() for t in result}:
            result.append(clean)
        if len(result) == 8:
            break
    return result


def fts_query(terms):
    clauses = []
    for term in terms:
        quoted = '"' + term.replace('"', '""') + '"'
        if term.isalpha() and len(term) >= 4:
            quoted += "*"
        clauses.append(quoted)
    return " OR ".join(clauses)


class SQLiteDocumentRetriever:
    def __init__(self, path=None, limit=5, character_budget=32_000):
        self.path = document_db_path(path)
        self.limit = limit
        self.character_budget = character_budget

    def readiness(self):
        try:
            with document_connection(self.path) as db:
                if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                    raise ValueError("Unsupported document schema")
                counts = dict(db.execute("SELECT review_status, count(*) FROM retrieval_passages GROUP BY review_status").fetchall())
                return {"available": True, "approved": counts.get("approved", 0),
                        "pending": counts.get("pending", 0), "excluded": counts.get("excluded", 0)}
        except (sqlite3.Error, OSError, ValueError):
            return {"available": False, "approved": 0, "pending": 0, "excluded": 0}

    def retrieve(self, question, search_terms=None):
        terms = prepare_terms(question, search_terms)
        result = DocumentResult(status="no_matches", search_terms=terms, query_sql=SEARCH_SQL)
        try:
            with document_connection(self.path) as db:
                if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                    raise ValueError("Unsupported document schema")
                approved = db.execute("SELECT 1 FROM retrieval_passages WHERE review_status='approved' LIMIT 1").fetchone()
                if not approved:
                    result.status = "no_approved_passages"
                    result.message = "No reviewed document evidence is available. Review and approve relevant passages before using document answers."
                    return result
                if not terms:
                    result.message = "No useful document search terms were available. Ask a more specific question."
                    return result
                first_query = fts_query(terms)
                result.queries.append(first_query)
                cursor = db.execute(SEARCH_SQL, (first_query,))
                first_row = cursor.fetchone()
                if first_row is None:
                    fallback = list(dict.fromkeys(w for term in terms for w in words(term)))[:32]
                    fallback_query = fts_query(fallback)
                    if fallback_query and fallback_query != first_query:
                        result.queries.append(fallback_query)
                        cursor = db.execute(SEARCH_SQL, (fallback_query,))
                        first_row = cursor.fetchone()
                used = 0
                matched = first_row is not None
                for row in chain([first_row] if matched else [], cursor):
                    if len(row["text"]) + used > self.character_budget:
                        result.skipped_oversized += 1
                        continue
                    pages = json.loads(row["source_pages_json"])
                    if not isinstance(pages, list) or not pages or not all(type(p) is int and p > 0 for p in pages):
                        raise ValueError("Invalid evidence page references")
                    identity = ":".join([row["passage_key"], row["artifact_sha256"], row["report_sha256"]])
                    result.chunks.append(DocumentChunk(evidence_id="doc:" + identity,
                        text=row["text"], filename=row["filename"],
                        passage_key=row["passage_key"], section_title=row["section_title"], source_pages=pages,
                        artifact_sha256=row["artifact_sha256"], report_sha256=row["report_sha256"],
                        source_sha256=row["source_sha256"],
                        text_sha256=hashlib.sha256(row["text"].encode()).hexdigest(), score=row["score"]))
                    used += len(row["text"])
                    if len(result.chunks) >= self.limit:
                        break
                if result.chunks:
                    result.status = "retrieved"
                    result.message = f"Retrieved {len(result.chunks)} reviewed document passages."
                elif matched:
                    result.status = "budget_exceeded"
                    result.message = "Matching passages exceed the evidence budget. Prepare smaller self-contained passages before answering."
                else:
                    result.message = "No reviewed passages matched this question. The document evidence is insufficient."
        except (sqlite3.Error, OSError, ValueError):
            result.status = "unavailable"
            result.chunks = []
            result.message = "Document database unavailable or invalid. Check DOCUMENT_DB_PATH and run scripts/build_document_db.py."
        finally:
            log_event("document_retrieval", database=str(self.path), status=result.status,
                      terms=terms, queries=result.queries, passage_ids=[c.passage_key for c in result.chunks])
        return result

    def validate(self, chunks):
        try:
            with document_connection(self.path) as db:
                for chunk in chunks:
                    row = db.execute("""SELECT p.text, p.section_title, p.source_pages_json,
                        s.filename, s.artifact_sha256, s.report_sha256, s.source_sha256
                        FROM retrieval_passages p JOIN source_imports s ON s.document_id=p.document_id
                        WHERE p.passage_key=? AND p.review_status='approved'""", (chunk.passage_key,)).fetchone()
                    if row is None or row["artifact_sha256"] != chunk.artifact_sha256 or row["report_sha256"] != chunk.report_sha256:
                        return False
                    if row["source_sha256"] != chunk.source_sha256:
                        return False
                    if hashlib.sha256(row["text"].encode()).hexdigest() != chunk.text_sha256:
                        return False
                    if (row["filename"] != chunk.filename or row["section_title"] != chunk.section_title
                            or json.loads(row["source_pages_json"]) != chunk.source_pages):
                        return False
            return True
        except (sqlite3.Error, OSError, ValueError):
            return False
