import base64
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

pymupdf = pytest.importorskip("pymupdf")

from scripts import parse_pdfs_vlm as parser


def block(page=1, order=0, kind="paragraph", text="Deposit fee (1).", **kwargs):
    return parser.Block(page=page, order=order, kind=kind, text=text,
                        heading_level=None, table=None, note_marker=None,
                        note_refs=[], continued=False, uncertainties=[], **kwargs)


def amended(**kwargs):
    data = block().model_dump()
    data.update(kwargs)
    return parser.Block.model_validate(data)


def grid(rows=2, headers=None):
    return parser.Table(rows=rows, columns=2, header_rows=[0] if headers is None else headers,
                        cells=[parser.Cell(row=r, column=c, row_span=1, column_span=1,
                                           text=[["Document", "Required"], ["HKID", "✔"]][r][c])
                               for r in range(rows) for c in range(2)])


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "bank.pdf"
    with pymupdf.open() as pdf:
        for n in range(1, 6):
            page = pdf.new_page()
            page.insert_text((50, 50), f"Original page {n}")
        pdf.save(path)
    return path


def response(value, status="completed"):
    return SimpleNamespace(output_parsed=value, status=status, usage=None)


def client():
    return Mock(base_url="https://example.test/v1/")


def request_data(kwargs):
    content = kwargs["input"][1]["content"]
    prompt = content[1]["text"]
    start = prompt.index('{"page_map"')
    return json.JSONDecoder().raw_decode(prompt[start:])[0]


def extracted(core):
    return parser.Extraction(pages=[parser.ExtractedPage(page=p, status="content", explanation="",
                                                       blocks=[block(page=p)]) for p in core])


def test_native_pdf_slice_keeps_original_page_order(source):
    payload = parser.encoded_slice(source, [5, 2])
    with pymupdf.open(stream=base64.b64decode(payload.split(",", 1)[1]), filetype="pdf") as pdf:
        assert len(pdf) == 2
        assert "Original page 2" in pdf[0].get_text()
        assert "Original page 5" in pdf[1].get_text()


def test_extraction_batches_have_at_most_three_pages(source, tmp_path):
    api = client()
    api.responses.parse.side_effect = lambda **kw: response(extracted(request_data(kw)["core_pages"]))
    runner = parser.Runner(source, tmp_path / "out", api, "vlm")
    pages = runner.extract(5)
    assert [p.page for p in pages] == [1, 2, 3, 4, 5]
    assert [request_data(c.kwargs)["core_pages"] for c in api.responses.parse.call_args_list] == [[1, 2], [3, 4], [5]]
    for call in api.responses.parse.call_args_list:
        data = request_data(call.kwargs)
        assert len(data["page_map"]) <= 3
        assert len(data["page_map"]) < 5
        payload = call.kwargs["input"][1]["content"][0]["file_data"]
        with pymupdf.open(stream=base64.b64decode(payload.split(",", 1)[1]), filetype="pdf") as pdf:
            assert len(pdf) == len(data["page_map"])


def test_truncation_retries_then_splits_core_batch(source, tmp_path):
    api = client()

    def reply(**kw):
        core = request_data(kw)["core_pages"]
        return response(None, "incomplete") if len(core) == 2 else response(extracted(core))

    api.responses.parse.side_effect = reply
    runner = parser.Runner(source, tmp_path / "out", api, "vlm")
    assert len(runner.extract(2)) == 2
    assert api.responses.parse.call_count == 4


def test_invalid_single_page_fails_and_transport_errors_do_not_split(source, tmp_path):
    api = client()
    api.responses.parse.return_value = response(extracted([2]))
    runner = parser.Runner(source, tmp_path / "out", api, "vlm")
    with pytest.raises(ValueError, match="Extraction failed"):
        runner.extract(1)
    assert api.responses.parse.call_count == 2
    api.responses.parse.reset_mock()
    api.responses.parse.side_effect = RuntimeError("endpoint unavailable")
    with pytest.raises(RuntimeError, match="endpoint unavailable"):
        runner.extract(2)
    assert api.responses.parse.call_count == 1


def test_cache_force_and_corrupt_cache(source, tmp_path):
    api = client()
    api.responses.parse.return_value = response(extracted([1]))
    parser.Runner(source, tmp_path, api, "vlm").extract(1)
    second = parser.Runner(source, tmp_path, api, "vlm")
    second.extract(1)
    assert second.calls[0]["cached"]
    assert api.responses.parse.call_count == 1
    cache = next((tmp_path / ".cache/bank").glob("*.json"))
    cache.write_text("broken")
    parser.Runner(source, tmp_path, api, "vlm").extract(1)
    assert api.responses.parse.call_count == 2
    parser.Runner(source, tmp_path, api, "vlm", force=True).extract(1)
    assert api.responses.parse.call_count == 3
    parser.Runner(source, tmp_path, api, "another-model").extract(1)
    assert api.responses.parse.call_count == 4


def test_request_cap_and_grid_validation(source, tmp_path):
    api = client()
    with pytest.raises(ValueError, match="four source pages"):
        parser.Runner(source, tmp_path, api, "vlm").request("x", [1, 2, 3, 4, 5], "", {}, parser.Links)
    api.responses.parse.assert_not_called()
    data = grid().model_dump()
    assert data["cells"][-1]["text"] == "✔"
    data["cells"].pop()
    with pytest.raises(ValidationError, match="every table cell"):
        parser.Table.model_validate(data)
    data = grid().model_dump()
    data["cells"][0]["column_span"] = 2
    with pytest.raises(ValidationError, match="Overlapping"):
        parser.Table.model_validate(data)


def test_35_page_pdf_is_never_sent_whole(tmp_path):
    source = tmp_path / "tariff.pdf"
    with pymupdf.open() as pdf:
        for p in range(35):
            pdf.new_page().insert_text((50, 50), f"Page {p + 1}")
        pdf.save(source)
    api = client()
    api.responses.parse.side_effect = lambda **kw: response(extracted(request_data(kw)["core_pages"]))
    runner = parser.Runner(source, tmp_path / "out", api, "vlm")
    assert len(runner.extract(35)) == 35
    assert api.responses.parse.call_count == 18
    assert max(len(request_data(c.kwargs)["page_map"]) for c in api.responses.parse.call_args_list) == 3


def page_records(blocks):
    return [parser.ExtractedPage(page=p, status="content", explanation="", blocks=[b for b in blocks if b.page == p])
            for p in sorted({b.page for b in blocks})]


def test_sections_continue_across_batches_and_table_headers_are_inherited():
    records = [amended(kind="heading", text="A. Deposits", heading_level=1),
               amended(kind="table", order=1, text="Requirements", table=grid()),
               amended(page=2, kind="table", text="", continued=True, table=grid(headers=[]))]
    blocks = parser.flatten(page_records(records), "doc")
    runner = Mock()
    runner.request.return_value = parser.TableDecision(previous_id=blocks[1]["id"], current_id=blocks[2]["id"],
                                                      status="continuation", inherit_headers=True, explanation="Same continued table")
    sections, groups, issues = parser.assemble(runner, blocks)
    assert len(sections) == 1
    assert sections[0]["pages"] == [1, 2]
    assert not issues
    assert groups[0]["block_ids"] == [blocks[1]["id"], blocks[2]["id"]]
    text = parser.render_table(blocks[2], [], (blocks[1], []))
    assert text.count("<table>") == text.count("</table>") == 1
    assert "Headers inherited" in text
    assert "✔" in text


def test_ambiguous_headings_are_flagged_without_inventing_titles():
    blocks = parser.flatten(page_records([amended(kind="heading", text="Ambiguous title")]), "doc")
    runner = Mock()
    runner.request.return_value = parser.HeadingDecision(heading_id=blocks[0]["id"], parent_heading_id=None,
                                                        status="unresolved", explanation="Unclear hierarchy")
    sections, _, issues = parser.assemble(runner, blocks)
    parser.mark_review(blocks, sections, issues, [], [], [])
    assert sections[0]["title"] == "Ambiguous title"
    assert sections[0]["review_required"]


def link(note, target, **kwargs):
    values = {"note_id": note["id"], "target_id": target["id"], "scope": "sentence",
              "sentence_quote": target["text"], "row": None, "column": None,
              "status": "linked", "evidence": "Explicit printed marker", "source_pages": [target["page"], note["page"]]}
    values.update(kwargs)
    return parser.NoteLink(**values)


def test_link_validation_rejects_invented_sentences_pages_and_cells():
    target = {**block(page=1).model_dump(), "id": "target"}
    note = {**block(page=5).model_dump(), "id": "note"}
    good = parser.Links(links=[link(note, target)])
    parser.validate_links(good, [target], [note], "section", [1, 5])
    for changes in [{"sentence_quote": "Invented"}, {"source_pages": [1]}, {"target_id": "unknown"},
                    {"scope": "cell", "row": 0, "column": 0}]:
        with pytest.raises(ValueError):
            parser.validate_links(parser.Links(links=[link(note, target, **changes)]), [target], [note], "section", [1, 5])
    repeated = {**target, "text": "Repeat. Repeat."}
    with pytest.raises(ValueError, match="unique verbatim"):
        parser.validate_links(parser.Links(links=[link(note, repeated, sentence_quote="Repeat.")]),
                              [repeated], [note], "section", [1, 5])


def test_unresolved_notes_and_distant_repeated_markers():
    records = [amended(kind="heading", heading_level=1, text="A. Deposits"),
               amended(order=1, note_refs=["(1)"]),
               amended(page=5, kind="note", text="(1) Deposit waiver", note_marker="(1)"),
               amended(page=6, kind="heading", heading_level=1, text="B. Cards"),
               amended(page=6, order=1, kind="note", text="(1) Card condition", note_marker="(1)")]
    blocks = parser.flatten(page_records(records), "doc")
    sections, _, _ = parser.assemble(Mock(), blocks)
    targets = [blocks[1]]
    notes = [blocks[2], blocks[4]]
    candidates = parser.notes_for(targets, notes, sections[0], sections)
    assert len({n["id"] for n in candidates}) == 2
    runner = Mock()
    runner.request.return_value = parser.Links(links=[link(blocks[2], blocks[1])])
    _, links, unresolved = parser.link_notes(runner, blocks, sections)
    assert links[0]["note_id"] == blocks[2]["id"]
    assert unresolved[0]["note_id"] == blocks[4]["id"]
    assert max(len(call.args[1]) for call in runner.request.call_args_list) <= 4
    parser.mark_review(blocks, sections, [], [], links, unresolved)
    markdown = parser.render_markdown(Path("bank.pdf"), blocks, sections, links, unresolved, [])
    assert "Deposit fee (1).[^" in markdown
    assert "Notes requiring review" in markdown
    assert "Card condition" in markdown
    assert "PDF page 5" in markdown


def test_marker_without_definition_and_page_discrepancy_flag_section():
    blocks = parser.flatten(page_records([amended(note_refs=["(9)"])]), "doc")
    sections, _, _ = parser.assemble(Mock(), blocks)
    issues = parser.missing_note_references(blocks, [])
    assert issues[0]["kind"] == "unresolved_note_reference"
    parser.mark_review(blocks, sections, [], [{"block_id": "page-1"}], [], [])
    assert sections[0]["review_required"]


def test_section_conditions_are_inherited_and_definitions_are_section_local():
    records = [amended(kind="heading", heading_level=1, text="A. Accounts"),
               amended(order=1, kind="note", note_marker="(1)", text="(1) Conditions apply"),
               amended(page=2, kind="heading", heading_level=2, text="Fees"),
               amended(page=2, order=1, note_refs=["(1)"])]
    blocks = parser.flatten(page_records(records), "doc")
    sections, _, _ = parser.assemble(Mock(), blocks)
    condition = link(blocks[1], blocks[3], scope="section", target_id=sections[0]["id"], sentence_quote=None).model_dump()
    assert not parser.missing_note_references(blocks, [condition])
    markdown = parser.render_markdown(Path("bank.pdf"), blocks, sections, [condition], [], [])
    assert markdown.count("Applicable section conditions:") == 2
    assert sections[0]["id"] + "-" + blocks[1]["id"] in markdown
    assert sections[1]["id"] + "-" + blocks[1]["id"] in markdown


def test_verification_keeps_each_relationships_evidence_pages_together():
    records = [amended(page=p, text=f"Page {p}") for p in range(1, 7)]
    blocks = parser.flatten(page_records(records), "doc")
    parser.assemble(Mock(), blocks)
    section_id = blocks[0]["section_id"]
    links = [link(blocks[2], blocks[0], scope="section", target_id=section_id, source_pages=[1, 3]),
             link(blocks[4], blocks[3], scope="section", target_id=section_id, source_pages=[4, 5])]
    links = [l.model_dump() for l in links]
    runner = Mock()

    def reply(stage, pages, instruction, payload, schema, validate):
        assert len(pages) <= 4
        result = parser.Verification(checked_pages=payload["core_pages"], discrepancies=[])
        validate(result)
        return result

    runner.request.side_effect = reply
    parser.verify(runner, blocks, links, 6, [])
    first_page_calls = [c for c in runner.request.call_args_list if c.args[3]["core_pages"] == [1, 2]]
    assert any({4, 5}.issubset(c.args[1]) and links[1] in c.args[3]["links"] for c in first_page_calls)


def test_full_pipeline_bounded_calls_footnotes_and_outputs(source, tmp_path):
    original = source.read_bytes()
    api = client()

    def reply(**kw):
        data = request_data(kw)
        schema = kw["text_format"]
        if schema is parser.Extraction:
            pages = []
            for p in data["core_pages"]:
                if p == 1:
                    values = [amended(kind="heading", heading_level=1, text="A. Deposits")]
                elif p == 4:
                    values = [amended(page=p, kind="note", text="(1) Waived for same account", note_marker="(1)")]
                else:
                    values = [amended(page=p, note_refs=["(1)"] if p == 2 else [], text="Deposit fee (1)." if p == 2 else "Other service")]
                pages.append(parser.ExtractedPage(page=p, status="content", explanation="", blocks=values))
            return response(parser.Extraction(pages=pages))
        if schema is parser.Links:
            target = next((b for b in data["targets"] if b["page"] == 2), None)
            return response(parser.Links(links=[link(data["notes"][0], target)] if target else []))
        if schema is parser.Verification:
            return response(parser.Verification(checked_pages=data["core_pages"], discrepancies=[]))
        raise AssertionError(schema)

    api.responses.parse.side_effect = reply
    output = tmp_path / "output"
    report = parser.convert(source, output, api, "vlm")
    assert report["accounted_pages"] == [1, 2, 3, 4, 5]
    assert not report["unresolved_notes"]
    assert not report["review_required"]
    assert source.read_bytes() == original
    assert {p.name for p in output.iterdir() if p.is_file()} == {
        "bank.md", "bank.extraction.json", "bank.sections.json", "bank.report.json"}
    assert "Waived for same account" in (output / "bank.md").read_text()
    for call in api.responses.parse.call_args_list:
        assert len(request_data(call.kwargs)["page_map"]) <= 4
    count = api.responses.parse.call_count
    parser.convert(source, output, api, "vlm")
    assert api.responses.parse.call_count == count


def test_publication_failure_restores_previous_document(tmp_path, monkeypatch):
    (tmp_path / "bank.md").write_text("previous")
    replace = parser.os.replace

    def fail(source, target):
        if Path(source).name == "bank.report.json":
            raise OSError("disk failure")
        replace(source, target)

    monkeypatch.setattr(parser.os, "replace", fail)
    with pytest.raises(OSError, match="disk failure"):
        parser.publish(tmp_path, {"bank.md": "new", "bank.report.json": "{}"})
    assert (tmp_path / "bank.md").read_text() == "previous"
    assert not (tmp_path / "bank.report.json").exists()


def test_unreadable_pages_are_reported_and_markdown_is_flagged(source, tmp_path):
    api = client()

    def reply(**kw):
        data = request_data(kw)
        if kw["text_format"] is parser.Extraction:
            return response(parser.Extraction(pages=[parser.ExtractedPage(
                page=p, status="unreadable" if p == 1 else "blank", explanation="No readable content", blocks=[])
                for p in data["core_pages"]]))
        return response(parser.Verification(checked_pages=data["core_pages"], discrepancies=[]))

    api.responses.parse.side_effect = reply
    output = tmp_path / "out"
    report = parser.convert(source, output, api, "vlm")
    assert report["review_required"] and report["unreadable_pages"] == [1]
    assert report["accounted_pages"] == [1, 2, 3, 4, 5]
    assert "Unreadable PDF pages: 1" in (output / "bank.md").read_text()


def test_cli_missing_credentials_and_failure_keep_old_outputs(source, tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(SystemExit) as error:
        parser.main([str(source), "--model", "vlm"])
    assert error.value.code == 2
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(parser, "OpenAI", Mock(return_value=client()))
    monkeypatch.setattr(parser, "convert", Mock(side_effect=RuntimeError("conversion failed")))
    output = tmp_path / "output"
    output.mkdir()
    (output / "bank.md").write_text("old")
    assert parser.main([str(source), "--model", "vlm", "--output-dir", str(output)]) == 1
    assert (output / "bank.md").read_text() == "old"
    assert json.loads((output / "bank.failure.json").read_text())["error_type"] == "RuntimeError"
