"""Resolve cited PDF attachments to the original, version-matched source files."""
from dataclasses import dataclass
import hashlib
from pathlib import Path

SOURCE_PDF_DIR = Path(__file__).resolve().parents[1] / "data/unstructured_doc"


@dataclass
class PDFAttachment:
    filename: str
    source_sha256: str
    labels: list[str]
    pages: list[int]
    data: bytes | None = None


def source_attachments(result: dict, directory: Path | None = None) -> list[PDFAttachment]:
    """Group accepted citations by PDF and load only safe, hash-matching files."""
    cited = {label for claim in result.get("grounding", {}).get("supported_claims", [])
             for label in claim["evidence_ids"]}
    if result.get("answer_mode") == "context_direct":
        cited.update(result.get("answer_citations", []))
    grouped = {}
    for source in result.get("evidence_sources", []):
        if source["kind"] != "document" or source["label"] not in cited:
            continue
        identity = (source["filename"], source.get("source_sha256", ""))
        attachment = grouped.setdefault(identity, PDFAttachment(*identity, labels=[], pages=[]))
        if source["label"] not in attachment.labels:
            attachment.labels.append(source["label"])
        attachment.pages = sorted(set(attachment.pages) | set(source["source_pages"]))

    root = Path(directory if directory is not None else SOURCE_PDF_DIR).resolve()
    for attachment in grouped.values():
        filename = attachment.filename
        if (Path(filename).name != filename or "\\" in filename
                or Path(filename).suffix.casefold() != ".pdf" or not attachment.source_sha256):
            continue
        try:
            path = (root / filename).resolve(strict=True)
            if not path.is_relative_to(root):
                continue
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() == attachment.source_sha256:
                attachment.data = raw
        except (OSError, RuntimeError):
            # The answer and citation remain available even when its PDF is not.
            continue
    return list(grouped.values())
