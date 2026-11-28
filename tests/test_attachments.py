import hashlib

import pytest

from branch_finder.attachments import source_attachments


def result_for(filename, digest):
    return {
        "grounding": {"supported_claims": [{"evidence_ids": ["D1", "D3", "S0"]}]},
        "evidence_sources": [
            {"kind": "document", "label": "D1", "filename": filename,
             "source_sha256": digest, "source_pages": [2]},
            {"kind": "document", "label": "D2", "filename": "uncited.pdf",
             "source_sha256": digest, "source_pages": [1]},
            {"kind": "document", "label": "D3", "filename": filename,
             "source_sha256": digest, "source_pages": [3, 2]},
            {"kind": "sql", "label": "S0"},
        ],
    }


def test_only_cited_pdfs_are_grouped_with_pages_and_original_bytes(tmp_path):
    raw = b"%PDF-1.4\nsource document"
    (tmp_path / "source.pdf").write_bytes(raw)
    result = result_for("source.pdf", hashlib.sha256(raw).hexdigest())
    attachments = source_attachments(result, tmp_path)
    assert len(attachments) == 1
    assert attachments[0].data == raw
    assert attachments[0].filename == "source.pdf"
    assert attachments[0].labels == ["D1", "D3"]
    assert attachments[0].pages == [2, 3]
    result["grounding"]["supported_claims"] = []
    assert source_attachments(result, tmp_path) == []


@pytest.mark.parametrize("case", ["missing", "changed", "no_hash"])
def test_unavailable_pdf_preserves_citation_metadata(tmp_path, case):
    raw = b"%PDF-1.4\noriginal"
    digest = hashlib.sha256(raw).hexdigest() if case != "no_hash" else ""
    if case != "missing":
        (tmp_path / "source.pdf").write_bytes(raw if case == "no_hash" else b"changed")
    attachments = source_attachments(result_for("source.pdf", digest), tmp_path)
    assert len(attachments) == 1 and attachments[0].data is None
    assert attachments[0].labels == ["D1", "D3"]


@pytest.mark.parametrize("case", ["relative", "absolute", "symlink", "backslash", "non_pdf"])
def test_attachment_paths_cannot_escape_pdf_directory(tmp_path, case):
    root = tmp_path / "pdfs"
    root.mkdir()
    raw = b"%PDF-1.4\nprivate file"
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(raw)
    if case == "symlink":
        (root / "link.pdf").symlink_to(outside)
        filename = "link.pdf"
    elif case == "absolute":
        filename = str(outside)
    elif case == "relative":
        filename = "../outside.pdf"
    elif case == "backslash":
        filename = "..\\outside.pdf"
    else:
        filename = "source.txt"
        (root / filename).write_bytes(raw)
    attachments = source_attachments(result_for(filename, hashlib.sha256(raw).hexdigest()), root)
    assert attachments[0].data is None


def test_structured_answers_have_no_pdf_attachments(tmp_path):
    assert source_attachments({"evidence_sources": [{"kind": "sql", "label": "S1"}]}, tmp_path) == []
