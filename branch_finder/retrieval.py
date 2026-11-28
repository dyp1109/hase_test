from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from branch_finder.database import DEFAULT_DB, currency_codes, connect
from branch_finder.models import QueryIntent
from branch_finder.locations import load_normalization, normalize_intent, location_words
from branch_finder.places import RADIUS_M, distance_m, place_metadata, resolve_place, valid_coordinates
from branch_finder.logging_utils import log_event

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
service_hour_remark_en, notification_en, remark_en, latitude, longitude"""


MatchMode = Literal["phrase", "words", "all_locations"]


@dataclass
class SQLResult:
    rows: list[dict]
    total: int
    sql: str
    params: list
    metadata: dict
    match_mode: MatchMode
    intent: QueryIntent
    origin: dict | None = None
    place_metadata: dict | None = None
    radius_m: int = RADIUS_M
    text_sql: str | None = None
    text_params: list | None = None


def _build_filters(intent: QueryIntent, currencies: list[str], match_mode: MatchMode = "phrase") -> tuple[str, list]:
    clauses, params = [], []
    if intent.location is not None:
        words = location_words(intent.location)
        if not words:
            raise ValueError("Enter a location containing letters or numbers.")
        terms = words if match_mode == "words" else [intent.location]
        for term in terms:
            clauses.append("instr(lower(search_text_en), lower(?)) > 0")
            params.append(term)
    for service in dict.fromkeys(intent.services):
        clauses.append("(" + SERVICE_PREDICATES[service] + ")")
    for field, column in [("deposit_currency", "cash_deposit_currency"), ("withdrawal_currency", "cash_withdrawal_currency")]:
        value = getattr(intent, field)
        if value is not None:
            if value not in currencies:
                raise ValueError("Currency not recognized. Use a published currency from the catalog.")
            clauses.append(f"instr(',' || replace({column}, ' ', '') || ',', ',' || ? || ',') > 0")
            params.append(value)
    return " AND ".join(clauses) or "1=1", params


def _select_query(db, intent: QueryIntent, currencies: list[str], *, include_ids: bool):
    """Choose matching before limiting rows; proximity needs IDs rather than counts."""
    def matches(where, params):
        projection = "location_id" if include_ids else "count(*)"
        order = " ORDER BY location_id" if include_ids else ""
        cursor = db.execute(f"SELECT {projection} FROM branch_service_summary WHERE {where}{order}", params)
        return {row[0] for row in cursor} if include_ids else cursor.fetchone()[0]

    mode: MatchMode = "all_locations" if intent.location is None else "phrase"
    where, params = _build_filters(intent, currencies, mode)
    selected = matches(where, params)
    if mode == "phrase" and not selected:
        mode = "words"
        where, params = _build_filters(intent, currencies, mode)
        selected = matches(where, params)
    return where, params, selected, mode


def retrieve(intent: QueryIntent, path: Path = DEFAULT_DB) -> SQLResult:
    snapshot = load_normalization()
    intent = normalize_intent(intent, snapshot=snapshot)
    with connect(path) as db:
        currencies = currency_codes(db) if intent.deposit_currency is not None or intent.withdrawal_currency is not None else []
        metadata = dict(db.execute("SELECT * FROM source_metadata").fetchone())
        places_snapshot = place_metadata(db, snapshot=snapshot)
        origin = resolve_place(db, intent.location, places_snapshot, snapshot=snapshot)
        where, params, selected, mode = _select_query(db, intent, currencies, include_ids=bool(origin))
        text_sql = f"SELECT location_id FROM branch_service_summary WHERE {where} ORDER BY location_id"
        if origin:
            text_ids = selected
            eligible_where, eligible_params = _build_filters(intent.model_copy(update={"location": None}), currencies)
            sql = f"SELECT {COLUMNS} FROM branch_service_summary WHERE {eligible_where} ORDER BY location_id"
            rows = []
            for source in db.execute(sql, eligible_params):
                row = dict(source)
                coordinates = valid_coordinates(row["latitude"], row["longitude"])
                distance = distance_m(origin["latitude"], origin["longitude"], *coordinates) if coordinates else None
                text = row["location_id"] in text_ids
                nearby = distance is not None and distance <= RADIUS_M
                if text or nearby:
                    rows.append({**row, "distance_m": distance,
                                 "match_reason": "both" if text and nearby else "text" if text else "nearby"})
            rows.sort(key=lambda row: (row["distance_m"] if row["distance_m"] is not None else float("inf"), row["location_id"]))
            total = len(rows)
            rows = rows[:20]
            query_params = eligible_params
        else:
            total = selected
            sql = f"SELECT {COLUMNS} FROM branch_service_summary WHERE {where} ORDER BY location_id LIMIT ?"
            query_params = [*params, 20]
            rows = [{**dict(r), "distance_m": None, "match_reason": "text"} for r in db.execute(sql, query_params)]
    log_event("geographic_filter", origin=origin, radius_m=RADIUS_M, total=total, displayed_count=len(rows),
              text_match_mode=mode, text_sql=text_sql, text_parameters=params)
    return SQLResult(rows=rows, total=total, sql=sql, params=query_params, metadata=metadata,
                     match_mode=mode, intent=intent, origin=origin, place_metadata=places_snapshot,
                     radius_m=RADIUS_M, text_sql=text_sql, text_params=params)


def evidence_id(metadata: dict, location_id: int) -> str:
    return f"sql:{metadata['sha256']}:{location_id}"


def validate(result: SQLResult, intent: QueryIntent, path: Path = DEFAULT_DB) -> bool:
    """Recheck facts, query selection, requested filters, and snapshot provenance."""
    # Re-read both snapshots and recompute membership/distances before rendering.
    expected = retrieve(intent, path)
    return expected == result
