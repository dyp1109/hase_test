# Database field guide

Descriptions refer to the downloaded Hang Seng snapshot. Source service
dictionaries and the locator JavaScript support the service labels below.
Where the source does not establish a meaning, it is marked unclear.

## General conventions

- `en` = English; `zh` = Traditional Chinese; `cn` = Simplified Chinese.
- Location source fields are stored as TEXT, including coordinates and flags.
- For service flags, `Y` indicates published availability and `N` indicates
  the source marks it unavailable. Empty strings mean unspecified; do not
  automatically interpret them as `N`.
- Hours, notifications, and remarks must be considered together. Published
  availability does not establish live status or customer eligibility.

## places

Imported from `data/hk_places_coord.csv` by `scripts/setup_branch_finder.py`.
These are search-origin points, separate from the Hang Seng branch snapshot.

| Column | Meaning |
| --- | --- |
| `geoname_id` | Unique CSV source ID and primary key. |
| `place` | Original CSV place name; only this name is used for place matching. |
| `normalized_name` | Name after configured aliases, case folding, and whitespace normalization; indexed for exact lookup. |
| `latitude`, `longitude` | Numeric REAL coordinates, validated for finite values and geographic range. |
| `csv_order` | Original row order; the first row wins when multiple names match. |
| `feature_class`, `feature_code`, `admin1_code` | Source feature classification and administrative code, retained for inspection. |

`place_import_metadata` contains a single row with `id=1`, CSV `sha256`,
`normalization_hash`, `imported_at_utc`, and `row_count`. Import and active
normalization hashes are included in retrieval evidence to detect changed data.

Branch results additionally carry computed `distance_m` and `match_reason`
(`text`, `nearby`, or `both`). These are derived at retrieval time, not stored
source facts. Distances use Haversine with a 6,371,000-metre Earth radius.

## locations

One record per location, including self-service sites, not just staffed branches.

### Identity and geography

| Column(s) | Description and use |
|---|---|
| `id` | Generated SQLite row identifier. Used to join machines; only stable within this snapshot. |
| `site_code` | Source location code. Often blank for self-service sites; not a unique database key. |
| `site_name_en`, `site_name_zh`, `site_name_cn` | Location name in each language. Useful for search and display. |
| `site_address_en`, `site_address_zh`, `site_address_cn` | Address in each language. |
| `lat`, `lng` | Latitude and longitude. Cast to numbers for distance calculations; validate missing values first. |
| `district` | Source regional grouping code, e.g. Hong Kong Island or Kowloon West. Not necessarily an administrative district. Resolve through district definitions. |
| `sub_district` | More local district code, e.g. Central & Western. Resolve through subdistrict definitions. |
| `outlet_type` | Source outlet category. `BR`: Branch; `MB`: Mobile Branch; `MTR`: MTR Station Office; `PNP`: Prestige & Preferred Banking Centre; `SCC`: Prestige Private Centre & Branch with Prestige Private Counters. `Others` is nonspecific; empty values are unspecified. |

### Services and facilities

| Column | Description and use |
|---|---|
| `personal_accounts_opening` | Personal account opening or enquiry availability. Does not specify required documents or eligibility. |
| `counter` | Staffed counter service availability. |
| `wealth_management` | Wealth management service availability; exact advisory scope is unspecified. |
| `securities` | Securities service availability; exact transactions supported are unspecified. |
| `safe_box` | Safe deposit box facility/service availability; does not establish vacant boxes. |
| `cash_deposit` | Cash deposit machine availability. |
| `cheque_deposit` | Cheque deposit machine availability and published cut-off time. Values include `N`, empty strings, and times such as `5:30pm`; not a boolean. Date-specific exceptions require additional evidence. |
| `auto_teller` | ATM availability/type. Locator interprets `Y` as ATM, `Y*` as ATM with RMB, and `YFCM` as ATM with foreign currency. `N` and blanks also occur. Use currency fields for specific currencies. |
| `coput` | Passbook update machine availability. |
| `esc` | eTicketing for counter services availability. Does not establish account-opening appointment availability. |
| `soc` | Social Caring Counter availability. Eligibility and operating rules need additional guidance. |
| `vnatm` | Voice navigation ATM availability. |
| `disable` | Legacy field used by the locator for barrier-free access availability. It does not mean the location is disabled or closed. Prefer detailed accessibility fields for specific needs. |
| `cash_deposit_currency` | Published supported cash deposit currencies, potentially comma-separated. Does not specify note denominations or deposit limits. |
| `cash_withdrawal_currency` | Published supported cash withdrawal currencies, potentially comma-separated. Does not establish live cash inventory. |
| `function` | Comma-separated self-service function codes. `CWD`: cash withdrawal; `CDP`: cash deposit; `CQD`: cheque deposit; `FCW`: foreign currency withdrawal; `CPT`: passbook update; `MCW`: mobile cash withdrawal. |
| `network` | Listed card/banking networks, e.g. VISA/PLUS, MASTERCARD/CIRRUS, UNIONPAY, HSBC, HangSeng. Exact transaction eligibility and charges are unspecified. |
| `barrier_free_access_branch` | Comma-separated branch accessibility codes. Resolve through `BarrierFreeAccessType/BarrierFreeAccess`. |
| `barrier_free_access_atm` | Comma-separated ATM accessibility codes. Resolve through the same dictionary. |
| `da_atm_new` | Unclear. Source technical flag containing `Y` or empty values; its exact definition is not established. Do not use for customer-facing claims. |
| `da_atm_replace` | Unclear. Source technical flag containing `Y` or empty values; its exact definition is not established. |
| `service_provided` | Unclear. All 316 records are empty in this snapshot, so it provides no usable evidence. |

### Hours and qualifications

| Column(s) | Description and use |
|---|---|
| `service_hour_weekdays` | Published weekday branch service hours as free text. |
| `service_hour_sat` | Published Saturday branch service hours as free text. |
| `service_hour_sun` | Published Sunday branch service hours as free text. Empty does not independently prove closure. |
| `amb_service_hour_en`, `amb_service_hour_zh`, `amb_service_hour_cn` | Self-service banking hours in each language. Separate from staffed branch hours. |
| `service_hour_remark_en`, `service_hour_remark_zh`, `service_hour_remark_cn` | Service-hour qualifications and descriptions of the services associated with those hours. |
| `notification_en`, `notification_zh`, `notification_cn` | Location notifications in each language. Read before presenting availability or hours; currentness depends on the snapshot. |
| `remark_en`, `remark_zh`, `remark_cn` | Additional location-specific remarks in each language. Preserve exceptions in answers. |
| `raw_xml` | Original XML for the entire location, including nested machine data. Useful for traceability and debugging. |

## machines

| Column | Description |
|---|---|
| `id` | Generated machine row identifier. |
| `location_id` | Foreign key to `locations.id`. |
| `terminal_id` | Published source terminal identifier; do not assume globally unique. |
| `machine_type` | Source machine code. Dictionary includes `ATM`: automated teller machine; `CDM`: cash deposit machine; `CQM`: cheque deposit machine; `COPUT`: passbook update machine; `MFA`: multifunction machine; `FCM`: foreign currency machine. |
| `raw_json` | Original machine fields represented as JSON. |

## lookup_entries

| Column | Description |
|---|---|
| `id` | Generated lookup row identifier. |
| `category` | XML section/element path, identifying the dictionary and record type. |
| `code` | Source code for dictionary records. For leaf-only records this may instead contain the literal field value; it is not universally a lookup key. |
| `name_en`, `name_zh`, `name_cn` | Extracted human-readable label in each language, if available. |
| `raw_json` | Full original entry represented as JSON, including remarks, display flags, and nested definitions when present. |

The importer also preserves individual leaf elements, so many lookup rows have
no name. For ordinary code-to-label queries, choose complete record categories:

- `ServiceTypeForBranchAndAtm/Service`
- `OutletTypeForBranchAndAtm/Outlet`
- `DistrictGroup/District` and `DistrictGroup/SubDistrict`
- `CurrencyType/Currency`
- `BarrierFreeAccessType/BarrierFreeAccess`
- `FunctionType/Function`
- `MachineType/Machine`

Codes are scoped to their category. Do not join on `code` alone.

## field_mapping

| Column | Description |
|---|---|
| `xml_field` | Original scalar location field name, e.g. `CashDeposit`. |
| `sql_column` | Corresponding SQLite column, e.g. `cash_deposit`. |

## source_metadata

| Column | Description |
|---|---|
| `source_url` | Official website resource URL used for the snapshot. |
| `source_file` | Local source filename. |
| `sha256` | SHA-256 hash of the imported XML bytes; identifies the snapshot. |
| `imported_at_utc` | Database import timestamp in UTC. This is not the source publication or download time. |
| `location_count` | Number of imported location records. |

## Most useful fields for the assistant

The `branch_service_summary` view exposes `search_text_en`, a computed
concatenation of the English address, site name, district label, and sub-district
label separated by ` | `. NULL values become empty strings. This field supports
free-text location searches; it is not an enriched postal address and does not
infer missing localities. Its definition lives in
`scripts/branch_service_summary.sql`.

Start with location names, addresses, `sub_district`, coordinates, service
flags, currency fields, branch/self-service hours, accessibility, and remarks.
Use lookup records to translate codes. Use `machines` when users ask about
machine types at a location, and source metadata for evidence provenance.

Account-opening requirements, fees, transaction limits, eligibility, live
queues, and machine uptime require other evidence sources.
