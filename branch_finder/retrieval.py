from dataclasses import dataclass
from pathlib import Path

from branch_finder.database import DEFAULT_DB, catalog, connect
from branch_finder.models import QueryIntent

SERVICE_PREDICATES = {
    "account_opening": "personal_accounts_opening = 'Y'",
    "counter": "counter_service = 'Y'",
    "cash_deposit": "cash_deposit_machine = 'Y'",
    "cheque_deposit": "cheque_deposit_status_or_cutoff <> '' AND cheque_deposit_status_or_cutoff <> 'N'",
    "atm": "atm_type_code IN ('Y', 'Y*', 'YFCM')",
    "passbook_update": "passbook_update_machine = 'Y'",
    "wealth_management": "wealth_management = 'Y'",
    "securities": "securities_service = 'Y'",
    "safe_deposit_box": "safe_deposit_box_service = 'Y'",
}

# Fixed projections are both the displayed facts and the evidence payload.
COLUMNS = """location_id, site_name_en, site_address_en, sub_district_name,
outlet_type_name, personal_accounts_opening, counter_service, cash_deposit_machine,
cheque_deposit_status_or_cutoff, atm_type_code, atm_type_name, passbook_update_machine,
wealth_management, securities_service, safe_deposit_box_service,
cash_deposit_currency, cash_withdrawal_currency, branch_hours_weekdays,
branch_hours_saturday, branch_hours_sunday, self_service_hours_en,
service_hour_remark_en, notification_en, remark_en"""


@dataclass
class SQLResult:
    rows: list[dict]
    total: int
    sql: str
    params: list
    metadata: dict
    page: int


def build_filters(intent: QueryIntent, available: dict) -> tuple[str, list]:
    if intent.district and intent.district not in available["districts"]:
        raise ValueError("District not recognized. Choose a district from the catalog.")
    clauses, params = [], []
    for field, column in [("district", "sub_district_name"), ("branch_name", "site_name_en"), ("address", "site_address_en")]:
        value = getattr(intent, field)
        if value is not None:
            if not value.strip():
                raise ValueError("Location filters cannot be blank.")
            if field == "district":
                clauses.append(f"{column} = ? COLLATE NOCASE")
            else:
                clauses.append(f"instr(lower({column}), lower(?)) > 0")
            params.append(value)
    for service in dict.fromkeys(intent.services):
        clauses.append("(" + SERVICE_PREDICATES[service] + ")")
    for field, column in [("deposit_currency", "cash_deposit_currency"), ("withdrawal_currency", "cash_withdrawal_currency")]:
        value = getattr(intent, field)
        if value is not None:
            if value not in available["currencies"]:
                raise ValueError("Currency not recognized. Use a published currency from the catalog.")
            clauses.append(f"instr(',' || replace({column}, ' ', '') || ',', ',' || ? || ',') > 0")
            params.append(value)
    return " AND ".join(clauses) or "1=1", params


def retrieve(intent: QueryIntent, path: Path = DEFAULT_DB, page: int = 1) -> SQLResult:
    if page < 1:
        raise ValueError("Page must be positive.")
    where, params = build_filters(intent, catalog(path))
    sql = f"SELECT {COLUMNS} FROM branch_service_summary WHERE {where} ORDER BY location_id LIMIT ? OFFSET ?"
    with connect(path) as db:
        metadata = dict(db.execute("SELECT * FROM source_metadata").fetchone())
        total = db.execute(f"SELECT count(*) FROM branch_service_summary WHERE {where}", params).fetchone()[0]
        rows = [dict(r) for r in db.execute(sql, [*params, 20, (page - 1) * 20])]
    return SQLResult(rows, total, sql, [*params, 20, (page - 1) * 20], metadata, page)


def evidence_id(metadata: dict, location_id: int) -> str:
    return f"sql:{metadata['sha256']}:{location_id}"


def validate(result: SQLResult, intent: QueryIntent, path: Path = DEFAULT_DB) -> bool:
    """Recheck the complete fact payload, requested filters, and snapshot provenance."""
    where, params = build_filters(intent, catalog(path))
    with connect(path) as db:
        metadata = dict(db.execute("SELECT * FROM source_metadata").fetchone())
        if metadata != result.metadata:
            return False
        total = db.execute(f"SELECT count(*) FROM branch_service_summary WHERE {where}", params).fetchone()[0]
        expected = [dict(r) for r in db.execute(
            f"SELECT {COLUMNS} FROM branch_service_summary WHERE {where} ORDER BY location_id LIMIT ? OFFSET ?",
            [*params, 20, (result.page - 1) * 20],
        )]
    return total == result.total and expected == result.rows


def location_details(location_id: int, snapshot: str, path: Path = DEFAULT_DB) -> dict:
    """Read and independently recheck a referenced branch within its snapshot."""
    sql = f"SELECT {COLUMNS} FROM branch_service_summary WHERE location_id = ?"
    with connect(path) as db:
        metadata = dict(db.execute("SELECT * FROM source_metadata").fetchone())
        if metadata["sha256"] != snapshot:
            raise ValueError("The snapshot changed. Refresh your search before asking about an earlier branch.")
        source = db.execute(sql, [location_id]).fetchone()
        if source is None:
            raise ValueError("That branch is no longer in the snapshot. Refresh your search.")
        row = dict(source)
    with connect(path) as db:
        checked = db.execute(sql, [location_id]).fetchone()
        checked_metadata = dict(db.execute("SELECT * FROM source_metadata").fetchone())
    if checked is None or dict(checked) != row or checked_metadata != metadata:
        raise ValueError("Branch evidence changed during validation. Refresh your search.")
    return {"row": row, "metadata": metadata, "citation": evidence_id(metadata, location_id),
            "sql": {"statement": sql, "parameters": [location_id]}, "validation": "passed"}
