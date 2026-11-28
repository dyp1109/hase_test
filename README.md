# Hang Seng Branch Finder

An English Streamlit chatbot for finding branches and answering banking questions
from published branch data and reviewed documents.

## Architecture and pipeline

- **Prepare data:** import branch XML and place coordinates into `data/branches.sqlite`.
  Extract PDFs into sections with a vision-language model (VLM), then import those
  sections into the separate `data/documents.sqlite` index for human review.
- **Interpret:** send the question, conversation context, and saved evidence to the
  model, which returns a validated decision to search, answer directly, clarify, or help.
- **Retrieve:** run parameterized branch SQL, search approved document passages with
  SQLite FTS5, or combine both routes.
- **Validate and respond:** build branch replies from validated rows. Generate and
  verify cited claims for new document answers.
- **Keep context:** the conversation controller saves filters and evidence for
  follow-ups; Streamlit renders replies, branch tables, citations, and source PDFs.

## Key design decisions

- **Streamlit:** provides a chat interface and session state with minimal frontend code.
- **SQLite and FTS5:** keep structured data and document search local, with no separate
  database or embedding service. Lexical search is simple but can miss semantic matches.
- **OpenAI SDK and Pydantic:** use the Responses API and typed schemas for routing,
  generated claims, and verification. Application code builds SQL from validated filters.
- **Section-based passages:** preserve tables, footnotes, and conditions together;
  only passages approved after human review can support retrieved document answers.
- **Local aliases and coordinates:** normalize place wording and include branches
  within 500 metres without an external geocoder. Text matches remain included;
  results show at most 20 locations and the full match count.

## Intent routing

| Route | Questions | Evidence |
| --- | --- | --- |
| **Structured** | Branch locations, facilities, currencies, and published hours | Branch SQL |
| **Unstructured** | Documents, policies, fees, limits, eligibility, and procedures | Approved document passages |
| **Hybrid** | A branch search together with policy or procedure guidance | Both sources |

The model extracts branch filters and, for document retrieval, a standalone question
and search terms. Follow-ups merge explicitly changed branch filters with the active
search; document questions are rewritten separately. Branch searches need a location
unless the user asks for all locations. Ambiguous requests prompt clarification.

If saved evidence already answers a follow-up, the interpretation call can return
a cited answer directly without new retrieval.

## Groundedness and validation

- **Branch results:** connections are read-only. Validation retrieves the data again
  and compares rows, filters, counts, ordering, distances, and snapshot metadata.
  Tables and branch summaries are built from those rows, with SQL evidence citations.
- **New document answers:** the generator proposes claims with evidence labels.
  A separate model call checks support and question coverage. Local checks require
  valid labels, one check per claim, and exact supporting quotes. Document approval
  and versions are checked before and after generation; hybrid branch evidence is
  also rechecked afterward.
- **Insufficient evidence:** if the document index is unavailable or no approved
  passage matches and fits the evidence budget, the app responds without generation.
  Unsupported claims
  are withheld; supported claims may appear with a partial-answer notice. Hybrid
  replies retain validated branch results when the document portion cannot be answered.
- **Changed evidence:** results are withheld and the user is asked to retry or start
  a fresh search.
- **Direct answers from saved evidence:** Python checks citation labels, but performs
  no separate semantic verification or freshness check on this path.

Groundedness means consistency with the available evidence. Model verification can
still make mistakes. Published facilities and hours are snapshot information;
blank fields mean unspecified, and live availability is not supported.

## Run locally

Use Python 3.11 or newer from the repository root. Setup needs
`data/branches.sqlite`, `data/hk_places_coord.csv`, and `config/location_aliases.json`.
If the place CSV is missing, generate it from `data/HK/HK.txt` with
`python3 scripts/extract_hk_places_coord.py`.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python scripts/setup_branch_finder.py

export OPENAI_API_KEY='your-api-key'
export OPENAI_MODEL='gpt-4o-mini'
# Optional: a compatible Responses API endpoint, including its /v1 prefix.
# export OPENAI_BASE_URL='https://your-endpoint.example/v1'
# Optional: a different reviewed-document database.
# export DOCUMENT_DB_PATH='/absolute/path/to/documents.sqlite'

streamlit run app.py
```

The app does not automatically load `.env`; export variables in your shell.
[.env.example](.env.example) lists the configuration variables.
The endpoint must support the Responses API and structured JSON-schema output.
Branch search works without a document index. To rebuild branch data from the
local XML snapshot, run both commands before launching:

```sh
python scripts/build_branch_db.py
python scripts/setup_branch_finder.py
```

### Enable document answers

If section artifacts and companion reports already exist in `data/vlm_parsed`,
import them with `python scripts/build_document_db.py`. Otherwise, put PDFs in
`data/unstructured_doc` and extract them first:

```sh
python -m pip install -r requirements-vlm.txt
python scripts/parse_pdfs_vlm.py --model 'your-pdf-capable-model'
python scripts/build_document_db.py
```

Extraction uses the same API key and endpoint; the chosen model must support native
PDF input. For a custom document database, pass `--db PATH` to the importer and set
`DOCUMENT_DB_PATH` to the same path.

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

### Example queries

- **Structured:** “Find staffed branches in Wan Chai offering account opening.”
- **Nearby search:** “Find branches near Sheung Shui.”
- **Unstructured:** “What documents do I need to open an account?”
- **Hybrid:** “Find account-opening branches in Central and tell me what identification I need.”
- **Follow-up:** “What are the first one's published hours?”
