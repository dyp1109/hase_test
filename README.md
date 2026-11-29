# Hang Seng Branch Finder

An English Knowledge Management chatbot built around Hang Seng banking information.
It combines structured branch records in SQLite with unstructured guidance PDFs.
Natural-language questions are routed to SQL retrieval, document retrieval, or both.
Retrieval-based answers use validated SQL rows and cited document passages.

The demo uses local snapshots of public information to illustrate an internal KM
workflow. It includes **316 locations and four PDFs** covering account-opening
documents, ATM cards, foreign-currency ATMs, and cash/cheque deposit machines.
**Hybrid retrieval** means combining SQL results and document passages to answer
one question.

## Quick start

Use Python 3.11 or newer and run these commands from the repository root.

The repository includes prepared `data/branches.sqlite` and
`data/documents.sqlite`. The branch database already has the search view and place
coordinates, and the document database contains reviewed passages. No database
build or `setup_branch_finder.py` step is needed to launch the app.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt

export OPENAI_API_KEY='your-api-key'
export OPENAI_MODEL='gpt-4o-mini'
# Optional: set this only when using a custom compatible endpoint.
# export OPENAI_BASE_URL='https://your-endpoint.example/v1'
# Optional: a different reviewed-document database.
# export DOCUMENT_DB_PATH='/absolute/path/to/documents.sqlite'

streamlit run app.py
```

Open **http://localhost:8501** after Streamlit starts. Submitting questions requires
an API key, including when using the prepared databases. If `OPENAI_BASE_URL` is
unset, the app uses `https://api.openai.com/v1`. A custom endpoint must support the
Responses API and structured JSON-schema output.

The app does not automatically load `.env`; export variables in your shell.
[.env.example](.env.example) lists the configuration variables.

## Example queries and screenshots

- **Structured:** “Find staffed branches in Wan Chai offering account opening.”
- **Nearby search:** “Find branches near Sheung Shui.”
- **Unstructured:** “What documents do I need to open an account?”
- **Hybrid:** “Find account-opening branches in Central and tell me what identification I need.”
- **Follow-up:** After a branch search, ask “What are the first one's published hours?”

### Demo

https://github.com/user-attachments/assets/38c35c81-087a-4577-ab6c-a0c31e9eaa0f

### Unstructured retrieval

Document answers include citations and source PDFs for checking the guidance.

![Unstructured data retrieval](assets/Unstructured_data.png)

### Hybrid retrieval

A hybrid reply combines a branch results table with cited banking guidance.

![Hybrid data retrieval](assets/Hybrid.png)

## Data sources

Published Hang Seng information is kept as local snapshots, so evidence can be
checked against a fixed copy.

- **Structured data:** the public
  [Branch addresses](https://www.hangseng.com/en-hk/contact/branch-addresses/)
  directory supplies location names, addresses, facilities, currencies, hours,
  machines, and map coordinates, imported into `data/branches.sqlite`.
- **Unstructured data:** official guidance PDFs are stored in
  `data/unstructured_doc` and indexed in `data/documents.sqlite`:
  - [Account opening](https://www.hangseng.com/en-hk/personal/banking/account-opening/)
    for identification requirements and document checklists.
  - [ATM cards](https://www.hangseng.com/en-hk/personal/banking-services/self-service-banking/atmcard/)
    for ATM-card and self-service guidance.
  - [Foreign-currency ATMs](https://www.hangseng.com/en-hk/personal/banking-services/self-service-banking/foreign-currency-atm/)
    for foreign-currency withdrawal guidance.
  - [Cash/cheque deposit machines](https://www.hangseng.com/en-hk/personal/banking-services/self-service-banking/quick-cash-cheque-deposit-machine/)
    for deposit procedures and related guidance.

## Architecture and pipeline

Streamlit provides the chat interface. The Python application (`branch_finder`)
manages conversation context, calls the model through the OpenAI SDK, and retrieves
evidence from the two local SQLite databases. Pydantic schemas define the model's
routing decisions and generated claims.

For requests that need new evidence, the pipeline is:

```mermaid
flowchart TD
    Q["Question + conversation context"] --> R["LLM intent routing"]
    R -->|Structured| S["Parameterized branch SQL"]
    R -->|Unstructured| D["Approved document passages via FTS5"]
    R -->|Hybrid| H["Branch SQL + document retrieval"]
    S --> V["SQL result validation"]
    D --> G["Claim generation + verification"]
    H --> V
    H --> G
    V --> A["Streamlit reply, branch table and citations"]
    G --> A
```

1. **Interpret:** send the question, recent messages, active filters, and saved
   evidence to the model. It chooses a search, an answer from saved evidence,
   clarification, or help.
2. **Retrieve:** for a search, application code builds parameterized branch SQL
   from typed filters and/or searches approved document sections with FTS5.
3. **Validate and respond:** branch results are checked against the database.
   New document answers pass through claim generation and verification before
   supported claims are returned.
4. **Keep context:** Streamlit displays the reply, branch table, citations, and
   source PDFs. The controller saves filters and evidence for the next turn.

Offline preparation imports branch records and place coordinates, and extracts
PDFs into sections for indexing and review. The commands are in
[Build the databases from source](#build-the-databases-from-source).

## Intent routing

| Route | Questions | Evidence |
| --- | --- | --- |
| **Structured** | Branch locations, facilities, currencies, and published hours | Branch SQL |
| **Unstructured** | Documents, policies, fees, limits, eligibility, and procedures | Approved document passages |
| **Hybrid** | A branch search together with policy or procedure guidance | Both sources |

The model extracts branch filters and, for document retrieval, a standalone question
and search terms. Application code builds SQL from the validated filters. Follow-up
searches merge explicitly changed branch filters with the active search; document
questions are rewritten separately. Branch searches need a location unless the user
asks for all locations. Ambiguous requests prompt clarification.

If saved evidence already answers a follow-up, the interpretation call can return
a cited answer directly without new retrieval.

## Groundedness and validation

**Branch search.** Python retrieves the data again and compares the rows, filters,
counts, ordering, distances, and snapshot metadata. The reply and table are built
from the validated SQL results. Results that fail validation are withheld.

**New document answers.** Two model calls write the answer, then check it. The first
writes separate claims, each citing a document passage (`D1`) or, for hybrid queries,
a branch row (`S1`). The second assesses whether the cited evidence supports each
claim and supplies word-for-word supporting quotes. Python keeps a claim only when
the verifier accepts it, its citations are valid, and the quotes appear exactly in
the stored evidence. Before and after the calls, Python confirms the passages are
still approved and unchanged; hybrid branch evidence is also rechecked afterward.

**Insufficient evidence.** Failed claims are dropped. If only some pass, the reply
says the answer is partial. If no approved passages are available or no claims pass,
the app reports insufficient evidence. Hybrid replies retain validated branch
results when the document portion cannot be answered.

## Key design decisions

- **Streamlit:** provides a chat interface and session state with minimal frontend code.
- **SQLite and FTS5:** keep branch records and document search local, with no separate
  database or embedding service. Keyword search suits this small corpus because
  terms such as document names, fees, limits, and machine types appear in the text.
  An embedding index can be added if broader semantic matching is needed.
- **OpenAI SDK and Pydantic:** provide direct Responses API calls with typed schemas
  for routing, generated claims, and verification. Application code builds SQL from
  validated filters.
- **Section-based passages:** keep each section's text, tables, and notes together.
  A section must be reviewed against its source PDF before approval; only approved
  sections are retrieved. The small corpus makes manual review practical. For a
  larger corpus, review could focus on uncertain extractions, with automated checks
  and sampled audits for stable text.
- **Local aliases and coordinates:** resolve place names using
  `config/location_aliases.json` and `data/hk_places_coord.csv`, without an external
  geocoding API. Place searches include branches within 500 metres of the resolved
  coordinate together with direct text matches, sorted by straight-line distance.
  Results show at most 20 locations and the full match count. An external geocoder
  can be added for places or addresses missing from the offline data.

## Build the databases from source

Use this path to prepare the databases from the local source snapshots. The branch
sources are `data/hang_seng_branch_list.xml` and `data/HK/HK.txt`; place wording
aliases come from `config/location_aliases.json`. Document sources are the official
guidance PDFs in `data/unstructured_doc`.

Use the environment and API configuration from [Quick start](#quick-start), then
follow the preparation steps below before launching the app.

### Branch records and place coordinates

`build_branch_db.py` imports the XML into the branch database.
`extract_hk_places_coord.py` turns `data/HK/HK.txt` into the place CSV, and
`setup_branch_finder.py` loads the coordinates and aliases and adds the search view.
The branch build replaces the existing database, so run the setup script after
every rebuild:

```sh
python scripts/build_branch_db.py
python scripts/extract_hk_places_coord.py
python scripts/setup_branch_finder.py
```

### Document extraction and indexing

**Strongly recommended: reuse the included** `data/vlm_parsed` **data.** These section
artifacts and companion reports are already extracted from the source PDFs. Build
`data/documents.sqlite` and its FTS5 keyword index directly from them, with no LLM
API calls:

```sh
python scripts/build_document_db.py
```

Only run PDF extraction when adding or changing source PDFs, or when you need new
extractions. PyMuPDF prepares PDF page batches, and a vision-language model (VLM)
extracts sections of text, tables, and notes with page references into
`data/vlm_parsed`. `parse_pdfs_vlm.py` makes many LLM API calls across page batches and
extraction stages, which can incur substantial API costs depending on the PDFs
and model. Reusing the included parsed data avoids this extraction cost.

To extract PDFs into `data/vlm_parsed` and then import the results:

```sh
python -m pip install -r requirements-vlm.txt
python scripts/parse_pdfs_vlm.py --model 'your-pdf-capable-model'
python scripts/build_document_db.py
```

Extraction uses the same API key and endpoint; the chosen model must support native
PDF input. Successful cached extraction stages are reused; add `--force` to the
parser command to rerun them and incur new API costs. For a custom document database, pass
`--db PATH` to the importer and set `DOCUMENT_DB_PATH` to the same path.

New passages start **pending**. Inspect a passage and compare its text, tables,
notes, and page references with the original PDF before approving its actual key:

```sql
-- Run in: sqlite3 data/documents.sqlite
SELECT p.passage_key, s.filename, p.section_title, p.source_pages_json, p.text
FROM retrieval_passages AS p
JOIN source_imports AS s ON s.document_id = p.document_id
WHERE p.review_status = 'pending';

UPDATE retrieval_passages SET review_status = 'approved'
WHERE passage_key = '<reviewed-passage-key>';
```

Without approved passages, document questions report insufficient evidence.
Branch search works without a document index. After reviewing and approving the
document passages, launch the app:

```sh
streamlit run app.py
```
