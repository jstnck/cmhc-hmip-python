# CMHC Starts & Completions Data Mart

A single-file DuckDB extract of CMHC's Starts and Completions Survey (Scss) — housing
starts, completions, units under construction, and the related absorption series. Built
from the project's parquet archive (`data/clean/Scss/*.parquet`) into one portable
`.duckdb` file an analyst can query directly with SQL.

> Looking for "how do I query X"? See [SCSS_GUIDE.md](../data/marts/SCSS_GUIDE.md) — an
> ERD plus an example-query cookbook. This doc is the schema/conventions reference. Both
> docs mirror [DATAMART.md](DATAMART.md) / [DATAMART_GUIDE.md](../data/marts/DATAMART_GUIDE.md)
> for the rental mart — read those first if anything here is under-explained; the two
> marts share almost all their design decisions.

This doc covers:
- What's in the file and how it's structured
- Column conventions the analyst needs to know
- How to query it (worked examples)
- What's deliberately excluded
- How the file is rebuilt and refreshed
- Known limits

---

## Scope

**Source:** one survey — Scss (Starts and Completions Survey).

| Series | What it covers |
|---|---|
| Starts | Dwelling units that broke ground in the period |
| Completions | Dwelling units finished in the period |
| Under Construction | Dwelling units mid-build at period end |
| Length of Construction | Average months from start to completion |
| Absorbed Units | Completed units sold (homeowner) or rented (rental) in the period |
| Share Absorbed at Completion | % of a completion cohort already absorbed by the time it completes |
| Unabsorbed Inventory | Completed units still unsold/unrented — standing inventory |

Each series (except Length of Construction's exceptions noted below) is tracked by two
dimensions: **Dwelling Type** (Single / Semi-Detached / Row / Apartment / All) and
**Intended Market** (Homeowner / Rental / Condo / Co-Op / Unknown / All). Share Absorbed
at Completion and Unabsorbed Inventory carry Dwelling Type only — CMHC doesn't publish
an Intended Market cut for them.

**Geographic coverage:**

- **Canada** — the national total, where CMHC publishes one (see "Known limits": Under
  Construction has no single national figure upstream).
- **13 provinces/territories** — full monthly history for every series.
- **Ontario CMAs** — full monthly history, direct-queried per CMA (mirrors the rental
  mart's Ontario scope).
- **Ontario CMA-member CSDs** — full monthly history where CMHC publishes it, plus
  placeholder rows (no observations) for CMA-member CSDs it doesn't.

**Out of scope:** CMAs/CSDs outside Ontario. HMIP's Canada-wide "Centres" listing
incidentally returns a one-period snapshot for every Canadian CMA while pulling Canada's
own data, but this mart filters that down to Ontario CMAs only, for symmetry with the
CSD level (which is Ontario-only by construction — `csds_ontario_cma_members.csv` has no
other-province rows). Widen scope by running `pull_cmas.py --surveys Scss` without
`--province` and adapting `build_dmt_scss.py`'s `_geography_universe()`.

---

## Layered design

Same two-layer design as the rental mart:

1. **Star core** — long fact + small dimension tables.
2. **Materialized metric tables** — denormalized `{metric}_by_{dimension}` projections.

---

## Star core schema

### `scss_observations` (fact)

One row per (metric, geography, period, dimension, category) cell.

| column | type | notes |
|---|---|---|
| `metric_id` | SMALLINT | FK → `metrics` |
| `geo_id` | VARCHAR | FK → `geographies` |
| `period` | DATE | Start-of-month date — Scss is a monthly series |
| `dimension` | VARCHAR | `'Dwelling Type'` or `'Intended Market'` |
| `category` | VARCHAR | Value within the dimension, e.g. `'Apartment'`, `'Rental'` |
| `value` | DOUBLE | NULL when `is_suppressed` is TRUE |
| `reliability` | VARCHAR | `'a'`–`'d'`, `'n/a'` when the table carries no rating, NULL only when suppressed |
| `is_suppressed` | BOOLEAN | TRUE when CMHC withheld for confidentiality. Rare here — Scss is administrative permit/completion data, not a sampled survey, so most missing cells are true zeros, not suppression. See "Column conventions" |
| `is_canonical` | BOOLEAN | TRUE for exactly one row per `(metric_id, geo_id, period, dimension, category)`. **Filter `WHERE is_canonical` before any SUM/COUNT** |
| `source_survey` | VARCHAR | Always `'Scss'` |
| `table_id` | VARCHAR | CMHC coordinate, e.g. `'1.2.1'` |
| `updated_at` | TIMESTAMP WITH TIME ZONE | mtime of the source parquet |

### `metrics`

| column | type | notes |
|---|---|---|
| `metric_id` | BIGINT | PK |
| `metric_name` | VARCHAR | `'Starts'`, `'Completions'`, … |
| `market` | VARCHAR | `'Construction'` (Starts/Completions/Under Construction/Length of Construction) or `'Absorption'` (Absorbed Units/Share Absorbed at Completion/Unabsorbed Inventory) |
| `source_survey` | VARCHAR | Always `'Scss'` |
| `unit` | VARCHAR | `'units'`, `'months'`, `'%'` |
| `description` | VARCHAR | One-line definition |
| `source_table_ids` | VARCHAR | Comma-separated HMIP table_ids feeding this metric |

### `geographies`

| column | type | notes |
|---|---|---|
| `geo_id` | VARCHAR | PK — `'CA'` (Canada), `'PR:<code>'` (province, StatCan 2-digit code), `'CMA:<uid>'`, or `'CSD:<uid>'` |
| `geo_name` | VARCHAR | Display name, hyphen-normalized (see `cmhc.geographies.normalize_name`) |
| `geo_level` | VARCHAR | `'Canada'`, `'Province'`, `'CMA'`, `'CSD'` |
| `province` | VARCHAR | The geo's own name for Province rows; `'Ontario'` for CMA/CSD rows; NULL for Canada |
| `cma` | VARCHAR | Parent CMA for CSD rows; own name for CMA rows; NULL otherwise |
| `csduid` | VARCHAR | StatCan CSDUID for CSD rows; NULL otherwise |
| `cma_uid` | VARCHAR | StatCan CMA UID for CMA rows + CSD rows with a CMA parent |
| `has_data` | BOOLEAN | FALSE for placeholder CMA-member CSDs CMHC publishes nothing for |

### `dimension_values`

Sort-order lookup for `(dimension, category)` — see "Column conventions" for the actual
casing (it differs from the catalogue's filter-list casing).

### `_meta`

Single-row build provenance: `built_at_utc`, `source_parquet_newest`, `portal_commit`,
`n_observations`, `n_canonical`, `n_suppressed`, `n_canada`, `n_province`, `n_cma`,
`n_csd_with_data`, `n_csd_no_data`, `coverage_summary`.

---

## Materialized metric tables

One table per (metric, dimension) that has data — up to 12 (two dimensions × 5 series,
plus 2 Dwelling-Type-only series). Common shape:

| column | type |
|---|---|
| `geo_level`, `geo_name`, `province`, `cma` | VARCHAR (pre-joined) |
| `period`, `period_year` | DATE, SMALLINT |
| `dwelling_type` or `intended_market` | VARCHAR |
| `sort_order` | SMALLINT |
| `n_starts` / `n_completions` / `avg_months` / etc. | DOUBLE (renamed per metric) |
| `reliability`, `is_suppressed` | VARCHAR, BOOLEAN |
| `source_survey`, `table_id`, `updated_at` | VARCHAR, VARCHAR, TIMESTAMP |

Already deduplicated to canonical rows — SUM/COUNT/AVG are safe without a window function.
Authoritative table list: `SHOW TABLES` + `SELECT * FROM metrics`.

---

## Column conventions

Mostly identical to the rental mart's — read [DATAMART.md "Column conventions"](DATAMART.md#column-conventions)
for the full treatment of suppression, reliability, duplicate publication paths, and
geography normalization. What's different here:

**Zeros aren't suppression.** Scss is administrative data (building permits / completion
inspections), not a sampled survey. A small CSD with no construction that month gets a
true `value = 0` row, not a withheld cell. `is_suppressed = TRUE` should be rare in this
mart; it's kept for schema parity with the rental mart and in case CMHC does withhold a
handful of small-area cells.

**Category casing differs from the catalogue's filter list.** `cmhc.catalogue.DWELLING_TYPES`
and `INTENDED_MARKETS` are the *request* filter values; HMIP's *response* uses different
casing for two of them — `'Semi-Detached'` (not `'Semi-detached'`) and `'Co-Op'` (not
`'Co-op'`) — plus an `'Unknown'` Intended Market category the filter list doesn't mention
at all. `dimension_values` and the materialized tables use the response casing (verified
live against Ottawa CMA and Ontario province data, 2026-10-02).

**Duplicate publication paths, Scss-flavored.** The same cell can arrive via a geo's own
`Historical Time Periods` query *and* via a listing table incidentally pulled alongside
its parent or sibling — Canada's `Centres` breakdown echoes each CMA's latest month;
Ontario's `Centres` breakdown would do the same for each province's CMAs; a CMA-member
CSD's `Census Subdivision` breakdown echoes its sibling CSDs' latest month. `is_canonical`
prefers the geo's own `Historical Time Periods` row, same tie-break as the rental mart.

**No `Summary Statistics`-style exclusion needed**, but the Canada-level population-bucket
variants are excluded for an analogous reason — see "Known limits" below.

---

## Example queries

```sql
-- 1. Ottawa's most recent Starts, by dwelling type
SELECT dwelling_type, n_starts
FROM   starts_by_dwelling_type
WHERE  geo_name = 'Ottawa'
  AND  period   = (SELECT max(period) FROM starts_by_dwelling_type WHERE geo_name = 'Ottawa')
ORDER BY sort_order;

-- 2. Ontario CMAs ranked by latest total Starts
SELECT geo_name, period, n_starts
FROM   starts_by_dwelling_type
WHERE  geo_level     = 'CMA'
  AND  dwelling_type = 'All'
  AND  period_year    = 2026
ORDER BY period DESC, n_starts DESC;

-- 3. Canada vs. Ontario starts trend
SELECT geo_name, period, n_starts
FROM   starts_by_dwelling_type
WHERE  geo_name in ('Canada', 'Ontario') AND dwelling_type = 'All'
ORDER BY geo_name, period;

-- 4. Rental-intended starts share, Toronto
SELECT period,
       rental.n_starts                              AS rental_starts,
       total.n_starts                               AS total_starts,
       round(100.0 * rental.n_starts / total.n_starts, 1) AS pct_rental
FROM       starts_by_intended_market rental
JOIN       starts_by_dwelling_type   total
       ON  total.geo_name = rental.geo_name AND total.period = rental.period
WHERE  rental.geo_name         = 'Toronto'
  AND  rental.intended_market  = 'Rental'
  AND  total.dwelling_type     = 'All'
ORDER BY period;

-- 5. Absorption pressure: unabsorbed inventory trend for a CMA
SELECT period, n_unabsorbed
FROM   unabsorbed_inventory_by_dwelling_type
WHERE  geo_name = 'Hamilton' AND dwelling_type = 'All'
ORDER BY period;

-- 6. Sum across CMAs from the star -- WHERE is_canonical required
SELECT o.period, round(sum(o.value)) AS total_ontario_cma_starts
FROM   scss_observations o
JOIN   metrics      m USING (metric_id)
JOIN   geographies  g USING (geo_id)
WHERE  m.metric_name = 'Starts'
  AND  o.dimension   = 'Dwelling Type'
  AND  o.category    = 'All'
  AND  g.geo_level   = 'CMA'
  AND  o.is_canonical
GROUP BY o.period
ORDER BY o.period;

-- 7. Browse the metric catalogue
SELECT metric_name, market, unit, description FROM metrics ORDER BY market, metric_name;

-- 8. Coverage + provenance
SELECT * FROM _meta;
```

---

## What's NOT in the file

- **Other surveys.** Rms, Srms, Census, Seniors, Core Housing Need — see the rental mart
  for Rms/Srms; the rest would warrant their own mart.
- **CMAs/CSDs outside Ontario.** See "Scope" above.
- **Neighbourhoods, Survey Zones, Census Tracts.** Scss publishes these breakdowns for
  Ontario CMAs, but they're pulled only incidentally (alongside a CMA-member CSD query)
  and dropped at build time — same `geo_level` gap as the rental mart's item #14.
- **Canada-level population-threshold buckets.** CMHC's Historical Time Periods tables
  for Starts/Completions/Under Construction come in four Canada-level cuts: the true
  national total (`All`), and three narrower cuts restricted to centres above a
  population threshold (`10k`, `50k`) or Census Metro areas only (`Metro`). This mart
  keeps only `All` — mixing a different cut into the same `(geo, period, dimension,
  category)` cell as the national total would silently corrupt it, not deduplicate it.
  Query HMIP directly (table_ids `5.6.2`/`1.2.1.5`/`1.2.1.4` for Starts, equivalent IDs
  for Completions/Under Construction via `scripts/probe_table.py`) if you need a
  population-bucket cut.
- **Geographic boundary polygons, census-vintage harmonization, forecasts.** Same stance
  as the rental mart — see [DATAMART.md](DATAMART.md).

---

## Rebuilding

```bash
uv run python scripts/build_dmt_scss.py
```

Reads `data/clean/Scss/*.parquet`. Writes `data/marts/cmhc_scss.duckdb`. Idempotent —
no HMIP traffic.

Full refresh sequence (Scss is a **monthly** CMHC release, unlike Rms's annual cadence —
run this roughly monthly, not annually):

```bash
# 1. Pull fresh CSVs from HMIP (idempotent -- only fetches what's missing/expired)
uv run python scripts/pull_canada_and_provinces.py --surveys Scss
uv run python scripts/pull_cmas.py            --province Ontario --surveys Scss
uv run python scripts/pull_csds.py            --surveys Scss

# 2. Rebuild parquet (mtimes here populate per-row `updated_at`)
uv run python scripts/build_parquet.py

# 3. Rebuild mart
uv run python scripts/build_dmt_scss.py
```

Add `--refresh-empty-days 0` to any pull step to re-attempt (table, geo) combos that
previously came back empty — useful right after a catalogue or `tidy()` fix, same as the
rental mart's refresh story. Run `scripts/compact_mart.py` before committing the `.duckdb`
file if you've rebuilt it in place rather than from scratch (this build script always
deletes and recreates the file, so compaction normally isn't needed here — it matters
more for scripts that mutate an existing mart, like `backfill_province_timeseries.py`
does for the rental mart).

---

## Known limits

- **Canada's national total is quarterly, not monthly, and Dwelling-Type only.** The
  only Canada-level series this mart carries (Starts, Completions) comes from CMHC's
  "Historical ... by Dwelling Type (All Areas)" tables (`5.7.2`, `5.11.2`), which publish
  quarterly history — every province/CMA/CSD row in this mart, and every Intended Market
  row at any level, is monthly. `period` for a Canada row lands on the first month of its
  quarter (e.g. `2026-04-01` for Q2 2026); don't assume it has monthly siblings, and don't
  sum it alongside monthly rows without converting one side first. (Their raw category
  label is also `'Total'`, not `'All'` like everywhere else — normalized to `'All'` at
  build time; see `_normalize_canada_total_category` in `build_dmt_scss.py` if you need
  the detail.) There is no Canada-level Intended Market series at all — CMHC's catalogue
  doesn't define one.
- **Canada's quarterly total has a large, consistent Q1/Q3-vs-Q2/Q4 sawtooth** —
  e.g. 2026 Starts: Q1 51,211, Q2 11,108; 2025: Q1 47,309, Q2 13,705, Q3 70,446, Q4
  10,494. Verified byte-for-byte against `data/raw/Scss/5.7.2/Canada.csv` — this is
  CMHC's own published figure, not a parsing bug. The pattern repeats for every year in
  the series, which smells like a methodology artifact (plausibly: smaller/rural centres
  outside CMHC's monthly urban survey get added in bulk on a semi-annual cycle) rather
  than real seasonal construction activity. **Don't use this series for a headline
  "Canada starts this quarter" claim without cross-checking CMHC's official release** —
  it isn't independently confirmed here, only confirmed to match our own archive.
- **Under Construction has no Canada-level total.** CMHC's catalogue defines it only as
  the three population-threshold buckets (`10k`, `50k`, `Metro`), never `All`. This mart
  has no Canada row for this metric as a result — see "What's NOT in the file".
- **Length of Construction, Absorbed Units, Share Absorbed at Completion, Unabsorbed
  Inventory have no Canada-level total at all.** CMHC's catalogue (ported from the
  upstream R package) defines Canada-level Historical Time Periods tables only for
  Starts/Completions/Under Construction. These four series start at the province level.
- **CSD-level coverage will be uneven,** the same way the rental mart's CSD level is —
  small townships may have had zero recorded construction activity for long stretches,
  which is a true zero, not a gap, but still means a sparse-looking series. Check
  `has_data` on the `geographies` row before concluding a CSD has nothing.
- **The mart is a snapshot.** Rebuild on a cadence matching your staleness tolerance;
  Scss publishes monthly, so a month-old mart is already behind.
- **The HMIP catalogue drifts.** Same caveat as the rental mart — see `DATA_DISCOVERY.md`.
