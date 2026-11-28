#!/usr/bin/env python3
"""Build reviewed, searchable SQLite passages from VLM sections artifacts."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import html
import json
from pathlib import Path
import re
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INPUT = ROOT / "data/vlm_parsed"
DEFAULT_DB = ROOT / "data/documents.sqlite"
SCHEMA_VERSION = 1
BOILERPLATE = {"public", "memberhsbcgroup", "hangsengbank", "恒生銀行hangsengbank"}
CONTENT_KINDS = {"paragraph", "list", "procedure", "table"}

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS source_imports (
        document_id TEXT PRIMARY KEY,
        source_key TEXT COLLATE NOCASE UNIQUE NOT NULL,
        filename TEXT NOT NULL,
        source_sha256 TEXT NOT NULL,
        artifact_sha256 TEXT NOT NULL,
        report_sha256 TEXT NOT NULL,
        source_json TEXT NOT NULL,
        report_json TEXT NOT NULL,
        imported_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS retrieval_passages (
        id INTEGER PRIMARY KEY,
        passage_key TEXT UNIQUE NOT NULL,
        document_id TEXT NOT NULL REFERENCES source_imports(document_id) ON DELETE CASCADE,
        section_id TEXT NOT NULL,
        section_title TEXT NOT NULL,
        heading_path_json TEXT NOT NULL,
        text TEXT NOT NULL,
        source_block_ids_json TEXT NOT NULL,
        source_note_ids_json TEXT NOT NULL,
        source_pages_json TEXT NOT NULL,
        note_links_json TEXT NOT NULL,
        review_issues_json TEXT NOT NULL,
        review_required INTEGER NOT NULL CHECK (review_required IN (0, 1)),
        review_status TEXT NOT NULL CHECK (review_status IN ('pending', 'approved', 'excluded')))""",
    "CREATE INDEX IF NOT EXISTS passage_document_idx ON retrieval_passages(document_id)",
    "CREATE INDEX IF NOT EXISTS passage_review_idx ON retrieval_passages(review_status)",
    """CREATE VIRTUAL TABLE IF NOT EXISTS passages_fts USING fts5(
        section_title, text, content='retrieval_passages', content_rowid='id')""",
]


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique_records(records, name):
    require(isinstance(records, list), f"{name} must be a list")
    require(all(isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"] for r in records),
            f"Every {name} record needs an ID")
    require(len({r["id"] for r in records}) == len(records), f"Duplicate {name} IDs")
    return {r["id"]: r for r in records}


def validate_table(table):
    require(isinstance(table, dict), "Table block must contain table cells")
    rows, cols = table.get("rows"), table.get("columns")
    require(type(rows) is int and type(cols) is int and rows > 0 and cols > 0, "Invalid table dimensions")
    require(isinstance(table.get("header_rows"), list) and all(type(r) is int and 0 <= r < rows for r in table["header_rows"]),
            "Invalid table header rows")
    covered = set()
    for cell in table.get("cells", []):
        coordinates = [cell.get(k) for k in ("row", "column", "row_span", "column_span")]
        require(all(type(v) is int for v in coordinates), "Invalid cell coordinates")
        r, c, rs, cs = coordinates
        require(r >= 0 and c >= 0 and rs >= 1 and cs >= 1 and r + rs <= rows and c + cs <= cols,
                "Cell extends outside table")
        require(isinstance(cell.get("text"), str), "Cell text must be a string, including empty cells")
        for row in range(r, r + rs):
            for col in range(c, c + cs):
                require((row, col) not in covered, "Overlapping table cells")
                covered.add((row, col))
    require(len(covered) == rows * cols, "Missing table cells; preserve blank cells explicitly")


def validate_artifact(artifact, report, source_key):
    require(isinstance(artifact, dict) and isinstance(report, dict), "Expected JSON objects")
    sha = report.get("source_sha256", "")
    filename = report.get("source_filename", "")
    require(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha), "Report needs a source SHA-256")
    require(isinstance(filename, str) and Path(filename).name == filename and filename.lower().endswith(".pdf"),
            "Report needs an original PDF filename")
    require(source_key == Path(filename).stem + ".sections.json", "Sections filename does not match original PDF")
    require(artifact.get("document_id") == Path(filename).stem + "-" + sha[:12],
            "Document ID and report source hash do not match")
    page_count = report.get("page_count")
    require(type(page_count) is int and page_count > 0, "Report needs a positive page count")
    sections = unique_records(artifact.get("sections"), "section")
    blocks = unique_records(artifact.get("blocks"), "block")
    owners = {}
    for section in sections.values():
        require(isinstance(section.get("title"), str) and isinstance(section.get("path"), list) and
                all(isinstance(p, str) for p in section["path"]), "Invalid section heading path")
        ancestors = section.get("ancestor_ids")
        require(isinstance(ancestors, list) and len(set(ancestors)) == len(ancestors), "Invalid section ancestry")
        for i, sid in enumerate(ancestors):
            require(sid in sections and sid != section["id"], "Unknown or cyclic section ancestor")
            require(sections[sid].get("ancestor_ids") == ancestors[:i], "Inconsistent ancestor chain")
        ids = section.get("block_ids")
        require(isinstance(ids, list) and len(set(ids)) == len(ids), "Duplicate or invalid section block references")
        for bid in ids:
            require(bid in blocks and bid not in owners, "Unknown block or block assigned to multiple sections")
            owners[bid] = section["id"]
        require(isinstance(section.get("pages"), list) and
                all(type(p) is int and 1 <= p <= page_count for p in section["pages"]), "Invalid section pages")
    for block in blocks.values():
        require(block.get("section_id") == owners.get(block["id"]) and block.get("section_id") in sections,
                "Block ownership does not match its section")
        require(type(block.get("page")) is int and 1 <= block["page"] <= page_count and
                block["page"] in sections[block["section_id"]]["pages"], "Invalid block page")
        require(type(block.get("order")) is int and block["order"] >= 0, "Invalid reading order")
        require(isinstance(block.get("text"), str), "Invalid block text")
        require(block.get("kind") in CONTENT_KINDS | {"heading", "note", "remark"}, "Unknown block kind")
        if block["kind"] == "table":
            validate_table(block.get("table"))
        else:
            require(block.get("table") is None, "Non-table block contains a table")
    require(len({(b["page"], b["order"]) for b in blocks.values()}) == len(blocks), "Duplicate reading-order positions")
    positions = {b["id"]: (b["page"], b["order"]) for b in blocks.values()}
    grouped = set()
    for group in artifact.get("table_groups", []):
        ids = group.get("block_ids", [])
        require(len(ids) >= 2 and len(set(ids)) == len(ids), "Invalid table group members")
        require(all(bid in blocks and blocks[bid]["kind"] == "table" and bid not in grouped for bid in ids),
                "Unknown table group member or table grouped twice")
        require(group.get("header_source_id") == ids[0], "Table-group header source must be its first fragment")
        require([positions[i] for i in ids] == sorted(positions[i] for i in ids), "Table group is out of source order")
        require(len({blocks[i]["section_id"] for i in ids}) == 1, "Table group crosses unrelated sections")
        require(len({blocks[i]["table"]["columns"] for i in ids}) == 1, "Table-group columns do not match")
        grouped.update(ids)
    valid_ids = set(blocks) | set(sections)
    for link in artifact.get("note_links", []):
        require(link.get("note_id") in blocks and blocks[link["note_id"]]["kind"] in {"note", "remark"}, "Unknown note ID")
        require(link.get("target_id") in valid_ids, "Unknown note target")
        require(link.get("status") in {"linked", "unresolved"}, "Unknown note-link status")
        require(link.get("scope") in {"section", "sentence", "block", "table", "cell"}, "Unknown note-link scope")
        require(isinstance(link.get("source_pages"), list) and link["source_pages"] and
                all(type(p) is int and 1 <= p <= page_count for p in link["source_pages"]), "Invalid note-link pages")
        if link["status"] != "linked":
            continue
        require(blocks[link["note_id"]]["page"] in link["source_pages"], "Note link omits note source page")
        if link["scope"] == "section":
            require(link["target_id"] in sections, "Section link does not target a section")
        else:
            require(link["target_id"] in blocks, "Block/cell link does not target a block")
            target = blocks[link["target_id"]]
            require(target["page"] in link["source_pages"], "Note link omits target source page")
            if link["scope"] in {"table", "cell"}:
                require(target["kind"] == "table", "Table/cell link does not target a table")
            if link["scope"] == "cell":
                require(any(c["row"] == link.get("row") and c["column"] == link.get("column") for c in target["table"]["cells"]),
                        "Unknown linked table cell")
            if link["scope"] == "sentence":
                quote = link.get("sentence_quote")
                require(isinstance(quote, str) and quote and target["text"].count(quote) == 1,
                        "Sentence link needs a unique verbatim quote")
    for pending in artifact.get("unresolved_notes", []):
        require(pending.get("note_id") in blocks, "Unknown unresolved note")
    for category in ("assembly_issues", "verification_findings", "extraction_uncertainties"):
        for issue in report.get(category, []):
            bid = issue.get("block_id")
            require(bid in valid_ids or (isinstance(bid, str) and re.fullmatch(r"page-[1-9][0-9]*", bid)),
                    "Review report refers to an unknown block")
    return sections, blocks


def load_source(path):
    require(path.name.endswith(".sections.json") and path.is_file(), f"Not a sections artifact: {path}")
    report_path = path.with_name(path.name.removesuffix(".sections.json") + ".report.json")
    require(report_path.is_file(), f"Missing companion report: {report_path}")
    raw, report_raw = path.read_bytes(), report_path.read_bytes()
    artifact, report = json.loads(raw), json.loads(report_raw)
    sections, blocks = validate_artifact(artifact, report, path.name)
    original = ROOT / "data/unstructured_doc" / report["source_filename"]
    if original.is_file():
        require(digest(original.read_bytes()) == report["source_sha256"],
                "Original PDF changed since extraction; regenerate the sections artifact")
    return {"document_id": artifact["document_id"], "source_key": path.name,
            "filename": report["source_filename"], "source_sha256": report["source_sha256"],
            "artifact_sha256": digest(raw), "report_sha256": digest(report_raw),
            "artifact": artifact, "report": report, "sections": sections, "blocks": blocks}


def boilerplate(block):
    return re.sub(r"\s", "", block["text"]).casefold() in BOILERPLATE


def refs_for(block, links, labels, row=None, col=None):
    selected = []
    for link in links:
        if link["target_id"] != block["id"]:
            continue
        if row is None and link["scope"] in {"block", "table"}:
            selected.append(labels[link["note_id"]])
        elif row is not None and link["scope"] == "cell" and link["row"] == row and link["column"] == col:
            selected.append(labels[link["note_id"]])
    return "".join(f" [{label}]" for label in dict.fromkeys(selected))


def block_text(block, links, labels):
    text = block["text"]
    for link in links:
        if link["target_id"] == block["id"] and link["scope"] == "sentence":
            quote = link["sentence_quote"]
            text = text.replace(quote, quote + f" [{labels[link['note_id']]}]", 1)
    return text + refs_for(block, links, labels)


def header_signature(table):
    return [(c["row"], c["column"], c["row_span"], c["column_span"], c["text"])
            for c in sorted(table["cells"], key=lambda c: (c["row"], c["column"])) if c["row"] in table["header_rows"]]


def render_tables(parts, links, labels):
    """Render accepted continuation groups together; preserve original coordinates."""
    rows = []
    issues = []
    first = parts[0]
    signature = header_signature(first["table"])
    for i, block in enumerate(parts):
        table = block["table"]
        skip = set()
        if i and table["header_rows"]:
            if signature and header_signature(table) == signature:
                # A header with its own note link needs to remain visible.
                annotated_header = any(l["scope"] == "cell" and l["target_id"] == block["id"] and
                                       l["row"] in table["header_rows"] for l in links)
                header_rows = set(table["header_rows"])
                safe_spans = all(set(range(c["row"], c["row"] + c["row_span"])).issubset(header_rows)
                                 for c in table["cells"] if c["row"] in header_rows)
                if not annotated_header and safe_spans:
                    skip.update(table["header_rows"])
                elif not safe_spans:
                    issues.append({"kind": "continuation_header_spans_body", "block_id": block["id"],
                                   "explanation": "Header spans into data rows; retained to preserve original cell relationships"})
            else:
                issues.append({"kind": "conflicting_continuation_headers", "block_id": block["id"],
                               "explanation": "Continuation header differs; retained without inferred correction"})
        for row in range(table["rows"]):
            if row not in skip:
                cells = sorted([c for c in table["cells"] if c["row"] == row], key=lambda c: c["column"])
                rows.append((block, row, cells))
    simple = (first["table"]["header_rows"] == [0] and
              all(c["row_span"] == c["column_span"] == 1 for b in parts for c in b["table"]["cells"]))
    lines = []
    if simple:
        for block, row, cells in rows:
            values = [(c["text"] + refs_for(block, links, labels, row, c["column"])).replace("|", "\\|").replace("\n", "<br>")
                      for c in cells]
            lines.append("| " + " | ".join(values) + " |")
        lines.insert(1, "| " + " | ".join(["---"] * first["table"]["columns"]) + " |")
    else:
        lines.append("<table>")
        for block, row, cells in rows:
            lines.append("<tr>")
            for cell in cells:
                tag = "th" if row in block["table"]["header_rows"] else "td"
                text = html.escape(cell["text"] + refs_for(block, links, labels, row, cell["column"])).replace("\n", "<br>")
                lines.append(f'<{tag} rowspan="{cell["row_span"]}" colspan="{cell["column_span"]}">{text}</{tag}>')
            lines.append("</tr>")
        lines.append("</table>")
    return "\n".join(lines), issues


def scope_text(link, blocks, sections):
    target = blocks.get(link["target_id"])
    if link["scope"] == "section":
        return "Section: " + " > ".join(sections[link["target_id"]]["path"])
    prefix = f"PDF page {target['page']}"
    if link["scope"] == "sentence":
        return prefix + "; sentence: " + link["sentence_quote"]
    if link["scope"] == "cell":
        return prefix + f"; table cell row {link['row']}, column {link['column']} (zero-based)"
    return prefix + "; " + link["scope"]


def relevant_issues(source, section, content_ids, note_ids, pages):
    sections = source["sections"]
    relevant_sections = {section["id"], *section["ancestor_ids"]}
    relevant_ids = set(content_ids) | set(note_ids) | relevant_sections
    issues = []
    for sid in sections:
        if sid not in relevant_sections:
            continue
        if sections[sid].get("review_required"):
            issues.append({"kind": "source_section_review_required", "section_id": sid,
                           "explanation": "The extraction marked this section or its inherited context for review"})
    for category in ("assembly_issues", "verification_findings", "extraction_uncertainties"):
        for issue in source["report"].get(category, []):
            if issue.get("block_id") in relevant_ids or issue.get("block_id") in {f"page-{p}" for p in pages}:
                issues.append({"category": category, **issue})
    for link in source["artifact"].get("note_links", []):
        if link["status"] == "unresolved" and link["target_id"] in relevant_ids and not boilerplate(source["blocks"][link["note_id"]]):
            issues.append({"kind": "unresolved_note_link", **link})
    for n in source["artifact"].get("unresolved_notes", []):
        b = source["blocks"][n["note_id"]]
        # Notes in a descendant Remarks section can affect the parent passage.
        if not boilerplate(b) and (b["section_id"] in relevant_sections or section["id"] in sections[b["section_id"]]["ancestor_ids"]):
            issues.append({"kind": "unresolved_note", **n})
    for bid in relevant_ids & set(source["blocks"]):
        b = source["blocks"][bid]
        if b.get("uncertainties"):
            issues.append({"kind": "block_uncertainty", "block_id": bid, "issues": b["uncertainties"]})
    return issues


def make_passages(source):
    artifact, sections, blocks = source["artifact"], source["sections"], source["blocks"]
    groups = {g["block_ids"][0]: g for g in artifact.get("table_groups", [])}
    continuation_ids = {bid for g in groups.values() for bid in g["block_ids"][1:]}
    passages = []
    for section in sections.values():
        own = sorted([blocks[i] for i in section["block_ids"] if blocks[i]["kind"] in CONTENT_KINDS and not boilerplate(blocks[i])],
                     key=lambda b: (b["page"], b["order"]))
        if not own:
            continue
        context = []
        for sid in section["ancestor_ids"]:
            parent = sections[sid]
            # Only introduction blocks before the first child heading are inherited.
            children = [s for s in sections.values() if s["ancestor_ids"] and s["ancestor_ids"][-1] == sid]
            starts = [(blocks[s["heading_id"]]["page"], blocks[s["heading_id"]]["order"])
                      for s in children if s.get("heading_id") in blocks]
            first_child = min(starts) if starts else (float("inf"), 0)
            context.extend(blocks[i] for i in parent["block_ids"] if blocks[i]["kind"] in {"paragraph", "list"} and
                           not boilerplate(blocks[i]) and (blocks[i]["page"], blocks[i]["order"]) < first_child)
        content = sorted({b["id"]: b for b in context + own}.values(), key=lambda b: (b["page"], b["order"]))
        content_ids = {b["id"] for b in content}
        section_scope = {section["id"], *section["ancestor_ids"]}
        accepted = [l for l in artifact.get("note_links", []) if l["status"] == "linked" and
                    (l["target_id"] in content_ids or (l["scope"] == "section" and l["target_id"] in section_scope)) and
                    not boilerplate(blocks[l["note_id"]])]
        unique = {}
        for link in accepted:
            key = tuple(link.get(k) for k in ("note_id", "target_id", "scope", "sentence_quote", "row", "column"))
            unique.setdefault(key, link)
        accepted = list(unique.values())
        note_ids = sorted({l["note_id"] for l in accepted}, key=lambda i: (blocks[i]["page"], blocks[i]["order"]))
        labels = {nid: f"N{i + 1}" for i, nid in enumerate(note_ids)}
        text = ["Section: " + " > ".join(section["path"]), ""]
        assembly_issues = []
        if context:
            text += ["Document context:", *[block_text(b, accepted, labels) for b in context], "", "Section content:"]
        for b in own:
            if b["id"] in continuation_ids:
                continue
            text.extend([f"Source: PDF page {b['page']}", block_text(b, accepted, labels)])
            if b["kind"] == "table":
                parts = [blocks[i] for i in groups[b["id"]]["block_ids"]] if b["id"] in groups else [b]
                # Keep captions and provenance for every continued part.
                for part in parts[1:]:
                    text.append(f"Continued table: PDF page {part['page']}")
                    if part["text"] or refs_for(part, accepted, labels):
                        text.append(block_text(part, accepted, labels))
                table_text, findings = render_tables(parts, accepted, labels)
                text.append(table_text)
                assembly_issues.extend(findings)
            text.append("")
        if note_ids:
            text += ["Applicable notes and conditions:", ""]
        for nid in note_ids:
            note = blocks[nid]
            scopes = list(dict.fromkeys(scope_text(l, blocks, sections) for l in accepted if l["note_id"] == nid))
            text += [f"[{labels[nid]}] {note['text']}", "Applies to: " + "; ".join(scopes),
                     f"Note source: PDF page {note['page']}", ""]
        provenance_ids = {b["id"] for b in content}
        for sid in section_scope:
            if sections[sid].get("heading_id"):
                provenance_ids.add(sections[sid]["heading_id"])
        ordered_ids = sorted(provenance_ids, key=lambda i: (blocks[i]["page"], blocks[i]["order"]))
        pages = sorted({blocks[i]["page"] for i in ordered_ids + note_ids})
        issues = relevant_issues(source, section, ordered_ids, note_ids, pages) + assembly_issues
        key = digest((artifact["document_id"] + "\0" + section["id"]).encode())
        passages.append({"passage_key": key, "document_id": artifact["document_id"], "section_id": section["id"],
                         "section_title": section["title"], "heading_path_json": dump(section["path"]),
                         "text": "\n".join(text).strip(), "source_block_ids_json": dump(ordered_ids),
                         "source_note_ids_json": dump(note_ids), "source_pages_json": dump(pages),
                         "note_links_json": dump(accepted), "review_issues_json": dump(issues),
                         "review_required": int(bool(issues)), "review_status": "pending"})
    return passages


def build(paths, destination):
    require(destination.resolve() != (ROOT / "data/branches.sqlite").resolve(), "Use a separate document database, not branches.sqlite")
    sources = [load_source(p.resolve()) for p in paths]
    require(sources, "No sections artifacts found")
    require(len({s["source_key"].casefold() for s in sources}) == len(sources), "Duplicate source filenames")
    require(len({s["document_id"] for s in sources}) == len(sources), "Duplicate document IDs")
    prepared = [(s, make_passages(s)) for s in sources]
    destination.parent.mkdir(parents=True, exist_ok=True)
    summaries = []
    with closing(sqlite3.connect(destination)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        allowed = {"source_imports", "retrieval_passages", "passages_fts", "passages_fts_data", "passages_fts_idx",
                   "passages_fts_docsize", "passages_fts_config"}
        require(not (tables - allowed), "Destination contains unrelated tables; choose a dedicated document database")
        require(version in (0, SCHEMA_VERSION), "Unsupported document database schema version")
        db.execute("BEGIN IMMEDIATE")
        for statement in SCHEMA:
            db.execute(statement)
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        for source, passages in prepared:
            old = db.execute("SELECT * FROM source_imports WHERE source_key = ?", (source["source_key"],)).fetchone()
            unchanged = old is not None and old["artifact_sha256"] == source["artifact_sha256"] and old["report_sha256"] == source["report_sha256"]
            if not unchanged:
                if old:
                    for row in db.execute("SELECT id, section_title, text FROM retrieval_passages WHERE document_id = ?", (old["document_id"],)).fetchall():
                        db.execute("INSERT INTO passages_fts(passages_fts, rowid, section_title, text) VALUES('delete', ?, ?, ?)", tuple(row))
                    db.execute("DELETE FROM source_imports WHERE document_id = ?", (old["document_id"],))
                db.execute("""INSERT INTO source_imports VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                           (source["document_id"], source["source_key"], source["filename"], source["source_sha256"],
                            source["artifact_sha256"], source["report_sha256"], dump(source["artifact"]), dump(source["report"]),
                            datetime.now(timezone.utc).isoformat()))
                for passage in passages:
                    columns = list(passage)
                    cursor = db.execute(f"INSERT INTO retrieval_passages ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                                        [passage[c] for c in columns])
                    db.execute("INSERT INTO passages_fts(rowid, section_title, text) VALUES (?, ?, ?)",
                               (cursor.lastrowid, passage["section_title"], passage["text"]))
            rows = db.execute("SELECT id, section_title, source_pages_json, length(text) AS characters, review_required, review_status FROM retrieval_passages WHERE document_id = ? ORDER BY id",
                              (source["document_id"],)).fetchall()
            summaries.append({"source": source["filename"], "unchanged": unchanged, "passages": [dict(r) for r in rows]})
        require(not db.execute("PRAGMA foreign_key_check").fetchall(), "Document database foreign-key check failed")
        # rank=1 checks that external-content FTS records agree with source rows.
        db.execute("INSERT INTO passages_fts(passages_fts, rank) VALUES('integrity-check', 1)")
    return summaries


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", nargs="*", type=Path, help="Default: data/vlm_parsed/*.sections.json")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = parser.parse_args(argv)
    paths = sorted(args.sources or DEFAULT_INPUT.glob("*.sections.json"))
    try:
        summaries = build(paths, args.db)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as error:
        print(f"Import failed: {error}", file=sys.stderr)
        return 1
    for summary in summaries:
        rows = summary["passages"]
        flagged = sum(r["review_required"] for r in rows)
        print(f"{summary['source']}: {len(rows)} passages; {flagged} require review; "
              f"{'unchanged' if summary['unchanged'] else 'imported as pending'}")
        for row in rows:
            print(f"  [{row['id']}] {row['section_title']} | pages {row['source_pages_json']} | "
                  f"{row['characters']} characters | {row['review_status']}")
    print(f"Database: {args.db}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
