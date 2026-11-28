from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Service = Literal[
    "account_opening", "counter", "cash_deposit", "cheque_deposit", "atm",
    "passbook_update", "wealth_management", "securities", "safe_deposit_box",
]


class QueryIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    route: Literal["structured", "unstructured", "hybrid"]
    location: str | None
    services: list[Service]
    deposit_currency: str | None
    withdrawal_currency: str | None
    document_question: str | None
    clarification: str | None
    document_search_terms: list[str] = Field(default_factory=list)


class DocumentChunk(BaseModel):
    evidence_id: str
    text: str
    filename: str
    passage_key: str = ""
    section_title: str = ""
    source_pages: list[int] = Field(default_factory=list)
    artifact_sha256: str = ""
    report_sha256: str = ""
    source_sha256: str = ""
    text_sha256: str = ""
    score: float = 0


class ConversationDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["answer", "search", "clarify", "help"]
    new_search: bool
    intent: QueryIntent | None
    changed_fields: list[Literal[
        "location", "services", "deposit_currency", "withdrawal_currency",
    ]]
    all_locations: bool
    clarification: str | None
    answer: str | None = None
    evidence_labels: list[str] = Field(default_factory=list)


class DocumentResult(BaseModel):
    status: Literal["retrieved", "unavailable", "no_approved_passages", "no_matches", "budget_exceeded"]
    chunks: list[DocumentChunk] = Field(default_factory=list)
    message: str = ""
    search_terms: list[str] = Field(default_factory=list)
    queries: list[str] = Field(default_factory=list)
    query_sql: str | None = None
    skipped_oversized: int = 0


class AnswerClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str
    evidence_ids: list[str]
    presentation: Literal["paragraph", "bullet"] = "paragraph"


class GeneratedAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claims: list[AnswerClaim]
    unanswered_parts: list[str]


class EvidenceQuote(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence_id: str
    quote: str


class GroundingCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim_index: int
    supported: bool
    reason: str
    quotes: list[EvidenceQuote]


class GroundingResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    checks: list[GroundingCheck]
    coverage_complete: bool
    coverage_reason: str
