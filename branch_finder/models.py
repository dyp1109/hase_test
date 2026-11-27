from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Service = Literal[
    "account_opening", "counter", "cash_deposit", "cheque_deposit", "atm",
    "passbook_update", "wealth_management", "securities", "safe_deposit_box",
]


class QueryIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    route: Literal["structured", "unstructured", "hybrid"]
    district: str | None
    branch_name: str | None
    address: str | None
    services: list[Service]
    deposit_currency: str | None
    withdrawal_currency: str | None
    document_question: str | None
    clarification: str | None


class DocumentChunk(BaseModel):
    evidence_id: str
    text: str
    filename: str
    page_or_section: str


class ConversationDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["search", "clarify", "details", "page", "help"]
    new_search: bool
    intent: QueryIntent | None
    changed_fields: list[Literal[
        "route", "district", "branch_name", "address", "services",
        "deposit_currency", "withdrawal_currency", "document_question",
    ]]
    all_locations: bool
    clarification: str | None
    reference_id: str | None
    detail_topics: list[Literal["address", "hours", "services", "currencies", "remarks"]]


class DocumentResult(BaseModel):
    status: Literal["documents_not_loaded", "retrieved"]
    chunks: list[DocumentChunk] = Field(default_factory=list)
