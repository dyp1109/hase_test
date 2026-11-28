import copy
import json
from pathlib import Path
import sqlite3

import pytest

from scripts import build_document_db as builder


def table(values, headers):
    return {"rows": len(values), "columns": len(values[0]), "header_rows": headers,
            "cells": [{"row": r, "column": c, "row_span": 1, "column_span": 1, "text": value}
                      for r, row in enumerate(values) for c, value in enumerate(row)]}


def block(bid, sid, page, order, kind, text="", grid=None):
    return {"id": bid, "section_id": sid, "page": page, "order": order, "kind": kind,
            "text": text, "table": grid, "uncertainties": []}


def section(sid, title, ancestors, ids, pages, heading):
    return {"id": sid, "title": title, "path": ancestors + [title], "ancestor_ids": ancestors,
            "block_ids": ids, "pages": pages, "heading_id": heading, "review_required": False}


def fixture_data():
    blocks = [block("h1", "s1", 1, 0, "heading", "Document requirements"),
              block("intro", "s1", 1, 1, "paragraph", "Bring original documents and your phone."),
              block("parent-table", "s1", 1, 2, "table", "Parent table", table([["Only parent"], ["Do not inherit this table"]], [0])),
              block("h2", "s2", 2, 0, "heading", "Address proof"),
              block("t1", "s2", 2, 1, "table", "", table([["", "Document", "Electronic (a)"], ["1", "Utility bill", "✔"]], [0])),
              block("t2", "s2", 3, 0, "table", "", table([["7", "Other proof", ""]], [])),
              block("h3", "s3", 3, 1, "heading", "Remarks"),
              block("n1", "s3", 3, 2, "remark", "a) Electronic printouts for items 1-6 must be signed."),
              block("footer", "s3", 3, 3, "remark", "Member HSBC Group"),
              block("h4", "s4", 4, 0, "heading", "Other requirements"),
              block("p4", "s4", 4, 1, "paragraph", "Describe your employment."),
              block("n2", "s4", 4, 2, "note", "a) Employment condition.")]
    for bid in ("n1", "n2"):
        next(b for b in blocks if b["id"] == bid)["note_marker"] = "a)"
    sections = [section("s1", "Document requirements", [], ["h1", "intro", "parent-table"], [1], "h1"),
                section("s2", "Address proof", ["s1"], ["h2", "t1", "t2"], [2, 3], "h2"),
                section("s3", "Remarks", ["s1", "s2"], ["h3", "n1", "footer"], [3], "h3"),
                section("s4", "Other requirements", [], ["h4", "p4", "n2"], [4], "h4")]
    sections[1]["path"] = ["Document requirements", "Address proof"]
    sections[2]["path"] = ["Document requirements", "Address proof", "Remarks"]
    links = [{"note_id": "n1", "target_id": "t1", "scope": "cell", "status": "linked", "row": row,
              "column": 2, "source_pages": [2, 3], "sentence_quote": None} for row in [0, 1]]
    links += [{"note_id": "n2", "target_id": "p4", "scope": "block", "status": "linked", "source_pages": [4]},
              {"note_id": "footer", "target_id": "s1", "scope": "section", "status": "unresolved", "source_pages": [1, 3]}]
    artifact = {"document_id": "bank-" + "a" * 12, "sections": sections, "blocks": blocks,
                "table_groups": [{"block_ids": ["t1", "t2"], "header_source_id": "t1"}],
                "note_links": links, "unresolved_notes": [{"note_id": "footer", "text": "Member HSBC Group"}]}
    report = {"source_filename": "bank.pdf", "source_sha256": "a" * 64, "page_count": 4,
              "verification_findings": [], "assembly_issues": [], "extraction_uncertainties": []}
    return artifact, report


def write_source(folder, artifact, report, stem="bank"):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (stem + ".sections.json")
    path.write_text(json.dumps(artifact, ensure_ascii=False), encoding="utf-8")
    path.with_name(stem + ".report.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.fixture
def source(tmp_path):
    artifact, report = fixture_data()
    return write_source(tmp_path / "source", artifact, report)


def rows(database):
    with sqlite3.connect(database) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute("SELECT * FROM retrieval_passages ORDER BY id")]


def test_assembly_joins_tables_adds_note_once_and_preserves_context(source):
    loaded = builder.load_source(source)
    before = copy.deepcopy(loaded["artifact"])
    passages = builder.make_passages(loaded)
    address = next(p for p in passages if p["section_id"] == "s2")
    assert len(passages) == 3  # Notes-only section is supporting material.
    assert "Bring original documents and your phone." in address["text"]
    assert "Do not inherit this table" not in address["text"]
    assert address["text"].count("Electronic printouts for items 1-6 must be signed.") == 1
    assert "✔ [N1]" in address["text"]
    assert "| 7 | Other proof |  |" in address["text"]
    assert address["text"].count("| --- | --- | --- |") == 1
    assert "Member HSBC Group" not in address["text"]
    assert json.loads(address["source_note_ids_json"]) == ["n1"]
    assert len(json.loads(address["note_links_json"])) == 2
    assert json.loads(address["source_pages_json"]) == [1, 2, 3]
    assert {"t1", "t2", "intro"}.issubset(json.loads(address["source_block_ids_json"]))
    other = next(p for p in passages if p["section_id"] == "s4")
    assert json.loads(other["source_note_ids_json"]) == ["n2"]
    assert "Employment condition" in other["text"]
    assert loaded["artifact"] == before


def test_build_search_approval_and_unchanged_review_status(source, tmp_path):
    database = tmp_path / "documents.sqlite"
    summary = builder.build([source], database)
    assert not summary[0]["unchanged"]
    assert all(p["review_status"] == "pending" for p in rows(database))
    with sqlite3.connect(database) as db:
        approved_search = """SELECT p.id FROM passages_fts JOIN retrieval_passages p ON p.id=passages_fts.rowid
            WHERE passages_fts MATCH ? AND p.review_status='approved'"""
        assert not db.execute(approved_search, ("utility",)).fetchall()
        db.execute("UPDATE retrieval_passages SET review_status='approved' WHERE section_id='s2'")
        assert len(db.execute(approved_search, ("utility",)).fetchall()) == 1
        assert len(db.execute(approved_search, ("signed",)).fetchall()) == 1
    ids = [p["id"] for p in rows(database)]
    assert builder.build([source], database)[0]["unchanged"]
    assert [p["id"] for p in rows(database)] == ids
    assert next(p for p in rows(database) if p["section_id"] == "s2")["review_status"] == "approved"


def test_changed_artifact_replaces_fts_and_resets_review(source, tmp_path):
    database = tmp_path / "documents.sqlite"
    builder.build([source], database)
    with sqlite3.connect(database) as db:
        db.execute("UPDATE retrieval_passages SET review_status='approved'")
    artifact = json.loads(source.read_text())
    next(b for b in artifact["blocks"] if b["id"] == "t1")["table"]["cells"][4]["text"] = "Replacement document"
    source.write_text(json.dumps(artifact))
    assert not builder.build([source], database)[0]["unchanged"]
    assert all(p["review_status"] == "pending" for p in rows(database))
    with sqlite3.connect(database) as db:
        assert not db.execute("SELECT rowid FROM passages_fts WHERE passages_fts MATCH 'utility'").fetchall()
        assert len(db.execute("SELECT rowid FROM passages_fts WHERE passages_fts MATCH 'replacement'").fetchall()) == 1
        assert db.execute("SELECT count(*) FROM source_imports").fetchone()[0] == 1


def test_report_change_resets_approval_and_maps_findings(source, tmp_path):
    database = tmp_path / "documents.sqlite"
    builder.build([source], database)
    with sqlite3.connect(database) as db:
        db.execute("UPDATE retrieval_passages SET review_status='approved'")
    report_path = source.with_name("bank.report.json")
    report = json.loads(report_path.read_text())
    report["verification_findings"] = [{"block_id": "n1", "kind": "note_scope", "explanation": "Review attachment"}]
    report_path.write_text(json.dumps(report))
    builder.build([source], database)
    address = next(p for p in rows(database) if p["section_id"] == "s2")
    assert address["review_status"] == "pending" and address["review_required"] == 1
    assert "Review attachment" in address["review_issues_json"]


def test_new_source_version_cascades_and_omitted_documents_are_retained(source, tmp_path):
    database = tmp_path / "documents.sqlite"
    builder.build([source], database)
    artifact, report = fixture_data()
    artifact["document_id"] = "other-" + "a" * 12
    report["source_filename"] = "other.pdf"
    other = write_source(tmp_path / "other", artifact, report, "other")
    builder.build([other], database)
    artifact, report = fixture_data()
    artifact["document_id"] = "bank-" + "b" * 12
    report["source_sha256"] = "b" * 64
    write_source(source.parent, artifact, report)
    builder.build([source], database)
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT count(*) FROM source_imports").fetchone()[0] == 2
        assert not db.execute("SELECT 1 FROM retrieval_passages WHERE document_id=?", ("bank-" + "a" * 12,)).fetchall()
        assert db.execute("SELECT count(*) FROM retrieval_passages").fetchone()[0] == 6
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("change,match", [
    (lambda a, r: a["blocks"].append(copy.deepcopy(a["blocks"][0])), "Duplicate block"),
    (lambda a, r: a["sections"][0]["block_ids"].append("unknown"), "Unknown block"),
    (lambda a, r: a["note_links"][0].update(note_id="unknown"), "Unknown note"),
    (lambda a, r: a["note_links"][0].update(row=99), "Unknown linked table cell"),
    (lambda a, r: a["sections"][0].update(ancestor_ids=["s2"]), "ancestor"),
    (lambda a, r: a["blocks"][4]["table"]["cells"].pop(), "Missing table cells"),
    (lambda a, r: a["table_groups"][0].update(block_ids=["t1", "intro"]), "Unknown table group"),
    (lambda a, r: r.update(source_sha256="b" * 64), "source hash"),
])
def test_invalid_artifacts_do_not_modify_database(source, tmp_path, change, match):
    database = tmp_path / "documents.sqlite"
    builder.build([source], database)
    before = rows(database)
    artifact, report = fixture_data()
    change(artifact, report)
    write_source(source.parent, artifact, report)
    with pytest.raises(ValueError, match=match):
        builder.build([source], database)
    assert rows(database) == before


def test_missing_report_duplicates_and_unrelated_db_are_rejected(source, tmp_path):
    with pytest.raises(ValueError, match="Duplicate source"):
        builder.build([source, source], tmp_path / "duplicate.sqlite")
    database = tmp_path / "other.sqlite"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE unrelated(value TEXT)")
    with pytest.raises(ValueError, match="unrelated tables"):
        builder.build([source], database)
    source.with_name("bank.report.json").unlink()
    with pytest.raises(ValueError, match="Missing companion report"):
        builder.build([source], tmp_path / "missing.sqlite")


def test_transaction_rolls_back_all_sources_on_late_failure(source, tmp_path):
    database = tmp_path / "documents.sqlite"
    builder.build([source], database)
    before = rows(database)
    artifact = json.loads(source.read_text())
    artifact["blocks"][1]["text"] += " Changed."
    source.write_text(json.dumps(artifact))
    other_artifact, report = fixture_data()
    other_artifact["document_id"] = "other-" + "a" * 12
    report["source_filename"] = "other.pdf"
    other = write_source(tmp_path / "other", other_artifact, report, "other")
    with sqlite3.connect(database) as db:
        db.execute("""CREATE TRIGGER simulated_failure BEFORE INSERT ON source_imports
            WHEN NEW.source_key='other.sections.json' BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
        builder.build([source, other], database)
    assert rows(database) == before
    with sqlite3.connect(database) as db:
        assert not db.execute("SELECT rowid FROM passages_fts WHERE passages_fts MATCH 'changed'").fetchall()


def test_merged_cells_and_conflicting_headers_are_preserved(source):
    loaded = builder.load_source(source)
    first = loaded["blocks"]["t1"]["table"]
    first["cells"][0]["column_span"] = 2
    first["cells"] = [c for c in first["cells"] if not (c["row"] == 0 and c["column"] == 1)]
    builder.validate_table(first)
    second = loaded["blocks"]["t2"]["table"]
    second["header_rows"] = [0]  # Its header does not match the first part.
    address = next(p for p in builder.make_passages(loaded) if p["section_id"] == "s2")
    assert '<th rowspan="1" colspan="2">' in address["text"]
    assert "Other proof" in address["text"]
    assert "conflicting_continuation_headers" in address["review_issues_json"]
    assert address["review_required"]


def test_cli_builds_database_and_returns_nonzero_for_bad_input(source, tmp_path, capsys):
    assert builder.main([str(source), "--db", str(tmp_path / "db.sqlite")]) == 0
    assert "3 passages" in capsys.readouterr().out
    assert builder.main([str(tmp_path / "missing.sections.json"), "--db", str(tmp_path / "bad.sqlite")]) == 1
    assert "Import failed" in capsys.readouterr().err


def test_downloaded_checklist_regression(tmp_path):
    path = builder.DEFAULT_INPUT / "account_opening_document_checklist.sections.json"
    if not path.exists():
        pytest.skip("Downloaded checklist artifact is not available")
    database = tmp_path / "checklist.sqlite"
    builder.build([path], database)
    passage = next(p for p in rows(database) if p["section_title"].startswith("II."))
    source = builder.load_source(path)
    note = next(b for b in source["blocks"].values() if b["id"].endswith("-p3-b2"))
    assert passage["text"].count(note["text"]) == 1
    assert "item 1-6" in passage["text"]
    assert "| 15 |" in passage["text"]
    assert note["id"] in json.loads(passage["source_note_ids_json"])
    assert passage["review_status"] == "pending" and passage["review_required"] == 1
