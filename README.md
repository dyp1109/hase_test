# Hang Seng branch and service data

## Branch Finder demo

An English Streamlit chatbot routes natural-language questions to SQLite,
document retrieval, or both. SQLite retrieval works now. PDF/Word retrieval is
an explicit placeholder: document-only questions report missing documents;
hybrid questions return SQL-backed facts and identify the unanswered policy part.

### Setup and launch

Use Python 3.11 or newer from the repository root:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python scripts/setup_branch_finder.py
export OPENAI_API_KEY='your-api-key'
export OPENAI_MODEL='gpt-4o-mini'
# Optional: point at your own compatible API endpoint.
# export OPENAI_BASE_URL='https://your-endpoint.example/v1'
streamlit run app.py
```

The setup script creates `branch_service_summary` only when missing. Run it
again after rebuilding the database, because a rebuild removes the view.
`.env.example` documents configuration; the application does not automatically
load `.env` files. Do not commit API keys.

To use your own endpoint, export `OPENAI_BASE_URL` with the API base URL,
including any required path prefix (for example, `/v1`). Do not append
`/responses`; the SDK adds that resource path. If unset, the SDK uses
`https://api.openai.com/v1`. Your endpoint must support the Responses API
and structured JSON-schema output used by this app. Set `OPENAI_MODEL` to a
model name supported by your endpoint.

Example questions:

- “Locations in Central & Western offering cash deposit machines.”
- “Staffed branches in Wan Chai offering account opening.”
- “Cash deposit machines supporting HKD in Central.”
- “What documents do I need to open an account?”
- “Where can I deposit HKD in Central & Western, and what are the deposit limits?”

The first question returns 17 locations in the current snapshot. Results include
self-service locations; explicitly ask for counter service to require staffed
facilities. District, branch-name, address, service, and currency filters are
combined with AND. “Central” alone is address text, not the entire Central &
Western district. Nearest-location ranking, live status, and open-now calculations
are outside this version; published hours are displayed separately.

### Conversations and follow-ups

Use the chat input to continue a conversation:

1. “Find cash deposit machines.” → the assistant asks for a location.
2. “Central & Western.” → finds the 17 matching locations.
3. “Only staffed branches.” → adds counter service while keeping cash deposit.
4. “What about Wanchai?” → replaces the location and keeps the service filters.
5. “What are the first one's hours?” → shows cited branch and self-service hours.
6. “What currencies does that branch support?” → uses the selected branch.

Searches need a district, address, or branch name unless you explicitly ask for
all locations. Explicit filter removals clear that filter; independent requests
start fresh searches. Each reply states the effective filters. Ambiguous branch
references prompt clarification instead of guessing. Numbers refer to the latest
displayed result page, and a selected branch remains available for detail follow-ups.

**Show more** and “next page” append another result page without a model call.
Earlier tables remain unchanged. **Retry last request** retries a failed turn
without duplicating its user message or discarding usable search context.
**New chat** clears messages, search filters, pending clarification, branch selection,
and pagination. History exists only in the current Streamlit session.

The controller in `branch_finder/conversation.py` owns conversation state and
coordinates contextual interpretation, clarification, retrieval, validation,
and replies. The UI only submits events and renders stored messages; normal
Streamlit reruns do not repeat model requests.

### Evidence and design

The model extracts a validated `ConversationDecision`, including a `QueryIntent`
and the fields changed by a follow-up. Application code merges those explicit
changes with the active search or pending draft and builds
parameterized SQL. Model-generated SQL is never executed. Query connections are
read-only. Each page contains up to 20 locations and a total match count.
Before rendering, validation rechecks the entire result page, filter conditions,
count, and snapshot metadata against SQLite. Tables and summaries are generated
from those validated rows, rather than free-form model claims.

Citations use `sql:<snapshot SHA-256>:<location_id>`. Expand “Retrieval details
and evidence” to inspect routing, filters, SQL parameters, evidence, and
validation. The import timestamp is not the source publication date. Missing
flags mean unspecified, not unavailable; notifications and remarks qualify
published facilities and hours. Groundedness here means consistency with this
snapshot, not proof of current availability or perfect interpretation of intent.

Branch detail questions resolve references against server-held result IDs and
re-read the location using parameterized SQL. Details are independently checked
against SQLite before rendering, and old references require a refreshed search
when the snapshot changes. Detail replies include notifications and remarks.

`branch_finder/documents.py` defines the future document retriever contract:
chunks contain an evidence ID, text, filename, and page/section reference.
No sample policies, embeddings, parser, upload facility, or document index are
included. Completing document/hybrid retrieval will also require document
citation validation and answer synthesis before replacing the placeholder.
This demo therefore does not yet fulfill the original document-hosting requirement.

Questions, the district/currency catalog, the latest eight messages (up to 4,000
characters each), active/pending filters, and compact branch references including
names and identifiers are sent to the configured API for contextual interpretation.
Full SQL evidence remains local. Replies are templates built from validated facts,
not API-generated answers. The chatbot uses
`responses.parse(..., text_format=ConversationDecision)`; the original single-query
`extract_intent` helper remains available with `QueryIntent`.

### Local diagnostic logs

Turn traces and executed read-only SQL statements are logged automatically to
`logs/branch_finder.jsonl`, one JSON object per line. `ai_decision` entries contain
the question, model, and parsed decision; raw API completions are not logged.
`controller_route` records the chosen action and handler, `effective_intent`
records filters after merging conversation context, and `retrieval_route` shows
SQL, document, or hybrid routing. `turn_started`, `turn_finished`, and `turn_error`
mark the lifecycle. Every event has a `turn_id` to group a single submission and
a `stack` listing project files, line numbers, and calling functions. SQL from
sidebar rendering or standalone helpers has a null turn ID.
`sql_query` entries contain the database path and actual SQL with bound
values expanded by SQLite. This includes catalog queries and validation rechecks,
so a single question can produce several SQL entries. Pagination produces SQL
entries without an AI decision entry. Existing logs retain older raw-response
entries; the new format applies to subsequent requests.

Watch the log while chatting with `tail -f logs/branch_finder.jsonl`. Logs rotate
at 5 MB with three backups and are excluded from Git. They contain question text,
model responses, and query values; API keys and request headers are not logged.

### Tests

```sh
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

Tests use temporary database copies and mocked model calls, including a Streamlit
interaction tests; no API key is needed. Tests cover clarification, inherited and
removed filters, branch references, snapshot changes, pagination, retries, and
chat reset. For a live smoke test, launch with credentials, run the conversation
above, then ask a policy-only and hybrid question. Inspect effective filters and
validation in each reply's evidence panel. Live model interpretation still needs
verification with your configured endpoint and model.

Official branch locator data downloaded from:

https://www.hangseng.com/content/wpb/hase/en_hk/configuration/json/banking/branch_list/_jcr_content/upload/file.json

The URL ends in `.json`, but the payload is XML. The public
[branch locator](https://www.hangseng.com/en-hk/contact/branch-addresses/)
loads this resource. This is a website resource, not a documented open API;
an open reuse licence has not been verified.

## Files

- `data/hang_seng_branch_list.xml`: original downloaded source.
- `data/branches.sqlite`: SQLite database built from that snapshot.
- `scripts/build_branch_db.py`: repeatable import using Python 3's standard library.

## Rebuild

```sh
python3 scripts/build_branch_db.py
```

To refresh the source first:

```sh
curl --fail --location --output data/hang_seng_branch_list.xml 'https://www.hangseng.com/content/wpb/hase/en_hk/configuration/json/banking/branch_list/_jcr_content/upload/file.json'
python3 scripts/build_branch_db.py
```

## Database

See [DATA_DICTIONARY.md](DATA_DICTIONARY.md) for descriptions of every column,
service code interpretation, and fields whose meanings are unclear.

- `locations`: one row per source location, with all scalar source fields as
  snake_case TEXT columns and the original location XML. This includes
  self-service locations as well as staffed branches.
- `machines`: individual machines linked to their location.
- `lookup_entries`: service, outlet, district, currency, accessibility,
  function, machine, and network definitions; nested source data is preserved
  in `raw_json`.
- `field_mapping`: original XML names mapped to SQL column names.
- `source_metadata`: source URL, snapshot SHA-256, import time, and row count.

`id` identifies rows within this snapshot. Source `site_code` is preserved but
is not a primary key: many self-service records have blank codes. IDs may change
when rebuilding from a newer snapshot.

Values are preserved rather than coerced to booleans. For example,
`cheque_deposit` may contain a cut-off time; `auto_teller` has values such as
`Y*` and `YFCM`. Empty values remain empty strings and must not automatically
be treated as evidence that a service is unavailable. Consult source dictionaries
and the locator's interpretation for service codes.

Branch hours and self-service hours differ. Currency and availability fields
describe published facilities, not live machine status, available safe deposit
boxes, account-opening requirements, or service fees.

## Example queries

Create the curated service view with readable lookup labels and preview 10 rows:

```sh
sqlite3 -header -column data/branches.sqlite < scripts/branch_service_summary.sql
```

The resulting `branch_service_summary` view includes locations, services,
currencies, separate branch/self-service hours, decoded accessibility, and
remarks. Source codes are retained. Reapply this script after rebuilding the
database, since rebuilding replaces it.

```sh
sqlite3 -header -column data/branches.sqlite "SELECT site_code, site_name_en, counter, cash_deposit, cheque_deposit, service_hour_sat, amb_service_hour_en FROM locations WHERE site_code = '296';"
```

Find locations offering personal account opening and Saturday service:

```sql
SELECT site_name_en, site_address_en, service_hour_sat
FROM locations
WHERE personal_accounts_opening = 'Y'
  AND service_hour_sat <> '';
```

Find cash deposit facilities explicitly listing HKD:

```sql
SELECT site_name_en, site_address_en, cash_deposit_currency,
       amb_service_hour_en
FROM locations
WHERE cash_deposit = 'Y'
  AND instr(',' || replace(cash_deposit_currency, ' ', '') || ',', ',HKD,') > 0;
```

Inspect service definitions:

```sql
SELECT code, name_en, raw_json
FROM lookup_entries
WHERE category = 'ServiceTypeForBranchAndAtm/Service';
```
