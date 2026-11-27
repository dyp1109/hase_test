from typing import Protocol

from branch_finder.models import DocumentResult


class DocumentRetriever(Protocol):
    def retrieve(self, question: str) -> DocumentResult: ...


class PlaceholderDocumentRetriever:
    def retrieve(self, question: str) -> DocumentResult:
        return DocumentResult(status="documents_not_loaded")
