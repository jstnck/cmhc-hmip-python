# CMHC Starts & Completions Data Mart

A single-file DuckDB extract of CMHC's Starts and Completions Survey (Scss) for Ontario —
housing starts, completions, units under construction, and the related absorption series,
from January 1990: monthly for most areas, quarterly for 20 smaller centres. Built from the
project's parquet archive (`data/clean/Scss/*.parquet`) into one portable `.duckdb` file an
analyst can query directly with SQL.

> Looking for "how do I query X"? See [SCSS_GUIDE.md](../data/marts/SCSS_GUIDE.md) — an
> ERD plus an example-query cookbook. This doc is the schema/conventions reference. Both
> mirror [DATAMART.md](DATAMART.md) / [DATAMART_GUIDE.md](../data/marts/DATAMART_GUIDE.md)
> for the rental mart; the two marts share most of their design.

---

## Scope

**Source:** one survey — Scss (Starts and Completions Survey), from each geography's own
`Historical Time Periods` table (12 HMIP tables, listed in `metrics.source_table_ids`).

| Series | What it covers | Unit |
|---|---|---|
| Starts | Dwelling units that broke ground in the period | units |
| Completions | Dwelling units finished in the period | units |
| Under Construction | Dwelling units mid-build at period end | units |
| Length of Construction | Average months from start to completion | months |
| Absorbed Units | Newly completed **homeowner and condominium** units sold in the period. Rental units aren't tracked | units |
| Share Absorbed at Completion | % of newly completed homeowner and condominium units already sold at completion | % |
| Unabsorbed Inventory | Completed homeowner and condominium units still unsold at period end | units |

The three absorption series take their scope from HMIP's own table titles ("Absorbed
Homeowner and Condominium Units", "Inventory of Completed and Unabsorbed Homeowner and
Condominium Units").

Dimensions: **Dwelling Type** (Single / Semi-Detached / Row / Apartment / All) for every
series. **Intended Market** for five series, with categories varying by series: Homeowner /
Rental / Condo / Co-Op / All throughout; `Unknown` only for Starts and Under Construction;
Absorbed Units has Homeowner / Condo / All only. No Intended Market cut for Share Absorbed at
Completion or Unabsorbed Inventory.

**Geographic coverage:** Ontario province + 43 Ontario CMAs + 167 Ontario CSDs
(municipalities). "CMA" follows CMHC's "Centres" usage — Census Metropolitan Areas *and*
Census Agglomerations (Collingwood, Petawawa, Timmins, …), same as the rental mart. The CSDs
are every municipality inside one of those CMAs (`csds_ontario_cma_members.csv`, 2021
census); all 167 have data, so there are no placeholder rows. Exact counts are in `_meta`.

**Quarterly areas.** 20 of the 43 CMAs — Brockville, Centre Wellington, Cobourg, Collingwood,
Elliot Lake, Essa, Hawkesbury, Ingersoll, Kenora, Midland, Orillia, Owen Sound, Pembroke,
Petawawa, Port Hope, Stratford, Tillsonburg, Timmins, Wasaga Beach, Woodstock — and 46 CSDs
are published **quarterly**, not monthly. Find them with
`HAVING count(DISTINCT extract(month FROM period)) < 12` (see the guide). These are the same
20 CMAs excluded from Absorbed Units / Unabsorbed Inventory below — CMHC's Market Absorption
Survey covers CMAs of 100,000+ only, which is also roughly the monthly/quarterly line.

**Absorbed Units / Unabsorbed Inventory cover fewer geographies than the other five series.**
CMHC's Market Absorption Survey is scoped to homeowner/condo units in CMAs of 100,000+, so it
never covers the 20 CMAs above or a further 47 (Absorbed Units) / 55 (Unabsorbed Inventory)
CSDs. This mart drops those (geo, metric) rows entirely rather than carry a column of zeros —
see "Column conventions".

**Not covered:**

- **Ontario CSDs outside a CMA/CA** (~400 smaller municipalities) — not pulled; same scope as
  the rental mart's default.
- **Canada and other provinces** — Canada was dropped because CMHC's national "All Areas"
  series doesn't reconcile with Ontario's (Ontario alone comes to 44–62% of it every year,
  where roughly a third would be expected; it's also quarterly with a large Q1/Q3 vs Q2/Q4
  swing). Other provinces are out of scope, mirroring the rental mart. Their raw data may
  sit in `data/clean/Scss/`; `build_dmt_scss.py`'s `_geography_universe()` filters it out.

---

## Layered design

Same two layers as the rental mart:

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
| `period` | DATE | First day of the period: the month for monthly areas, the quarter's first month for quarterly areas (Q1 → Jan 1) |
| `dimension` | VARCHAR | `'Dwelling Type'` or `'Intended Market'` |
| `category` | VARCHAR | Value within the dimension, e.g. `'Apartment'`, `'Rental'` |
| `value` | DOUBLE | NULL when `is_suppressed` |
| `reliability` | VARCHAR | Scss tables carry no reliability rating, so `'n/a'` on every non-suppressed row; NULL only when suppressed |
| `is_suppressed` | BOOLEAN | TRUE where CMHC published `**`, **or** where this mart nulled a value it has strong evidence was never really collected — see `is_mart_corrected` and "Column conventions" |
| `is_mart_corrected` | BOOLEAN | TRUE only for the subset of `is_suppressed` rows this mart itself nulled (CMHC's own `**` cells are `is_suppressed` with this FALSE). Always check this before treating an `is_suppressed` row as CMHC's own confidentiality withholding |
| `is_canonical` | BOOLEAN | Kept for parity with the rental mart. Each cell has exactly one source table, so this is TRUE on every row; `WHERE is_canonical` is harmless |
| `source_survey` | VARCHAR | Always `'Scss'` |
| `table_id` | VARCHAR | HMIP coordinate, e.g. `'1.2.1'` |
| `updated_at` | TIMESTAMP WITH TIME ZONE | mtime of the source parquet |

### `metrics`

| column | type | notes |
|---|---|---|
| `metric_id` | BIGINT | PK |
| `metric_name` | VARCHAR | `'Starts'`, `'Completions'`, … |
| `market` | VARCHAR | `'Construction'` (Starts, Completions, Under Construction, Length of Construction) or `'Absorption'` (Absorbed Units, Share Absorbed at Completion, Unabsorbed Inventory) |
| `source_survey` | VARCHAR | Always `'Scss'` |
| `unit` | VARCHAR | `'units'`, `'months'`, `'%'` |
| `description` | VARCHAR | One-line label |
| `source_table_ids` | VARCHAR | HMIP table_ids feeding this metric |

### `geographies`

| column | type | notes |
|---|---|---|
| `geo_id` | VARCHAR | PK — `'PR:35'` (Ontario), `'CMA:<uid>'`, or `'CSD:<csduid>'` |
| `geo_name` | VARCHAR | Display name, hyphen-normalized (see `cmhc.geographies.normalize_name`). CSDs carry their type: `'Ottawa (CV)'`, `'Barrie (CY)'` |
| `geo_level` | VARCHAR | `'Province'`, `'CMA'` or `'CSD'` |
| `province` | VARCHAR | Always `'Ontario'` |
| `cma` | VARCHAR | Own name for CMA rows; parent CMA for CSD rows; NULL for the province |
| `csduid` | VARCHAR | StatCan CSDUID for CSD rows |
| `cma_uid` | VARCHAR | StatCan CMA UID for CMA rows and CSD rows |
| `has_data` | BOOLEAN | FALSE would mark a CMA-member CSD CMHC publishes nothing for; all 167 have data today |

### `dimension_values`

Sort order for `(dimension, category)` — `ORDER BY sort_order` gives Single → Semi-Detached →
Row → Apartment → All, and Homeowner → Rental → Condo → Co-Op → Unknown → All.

### `_meta`

Single-row provenance: `built_at_utc`, `source_parquet_newest`, `portal_commit`,
`n_observations`, `n_canonical`, `n_suppressed`, `n_mart_corrected`, `n_province`, `n_cma`,
`n_csd_with_data`, `n_csd_no_data`, `coverage_summary`. `portal_commit` is `git describe --always --dirty`: a
`-dirty` suffix means the build ran on uncommitted code, so the named commit isn't the exact
code that built it. (Builds before 2026-10-02 recorded plain HEAD without that check.)

---

## Materialized metric tables

Twelve: `starts_`, `completions_`, `under_construction_`, `length_of_construction_` and
`absorbed_units_` × `by_dwelling_type` / `by_intended_market`, plus
`share_absorbed_at_completion_by_dwelling_type` and `unabsorbed_inventory_by_dwelling_type`.
Common shape:

| column | type |
|---|---|
| `geo_level`, `geo_name`, `province`, `cma` | VARCHAR (pre-joined) |
| `period`, `period_year` | DATE, SMALLINT |
| `dwelling_type` or `intended_market` | VARCHAR |
| `sort_order` | SMALLINT |
| `n_starts` / `n_completions` / `n_under_construction` / `avg_months` / `n_absorbed` / `pct_absorbed_at_completion` / `n_unabsorbed` | DOUBLE |
| `reliability`, `is_suppressed`, `is_mart_corrected` | VARCHAR, BOOLEAN, BOOLEAN |
| `source_survey`, `table_id`, `updated_at` | VARCHAR, VARCHAR, TIMESTAMP |

---

## Column conventions

See [DATAMART.md "Column conventions"](DATAMART.md#column-conventions) for the shared
treatment of suppression, reliability and name normalization. Specific to this mart:

**Suppression is confined to the two per-unit metrics.** CMHC publishes `**` (→
`is_suppressed`) only in Length of Construction and Share Absorbed at Completion, where a
small number of completions makes the average unreliable:

| | Province | CMA | CSD |
|---|---|---|---|
| Length of Construction | 8% | 44% | 60% |
| Share Absorbed at Completion | <1% | 53% | 63% |

CMHC itself never publishes `**` for the five count series — Starts, Completions, Under
Construction, Absorbed Units, Unabsorbed Inventory. This mart marks a small number of cells
suppressed anyway, in two situations CMHC's own data doesn't flag (next two paragraphs). About
16% of all rows are suppressed; query `_meta.n_suppressed` for the live figure — and
`_meta.n_mart_corrected` (about 1%) for how many of those are this mart's own correction
rather than CMHC's `**`. **Every `is_mart_corrected` row is also `is_suppressed`; the reverse
isn't true** — check `is_mart_corrected` before treating a suppressed cell as CMHC's own
confidentiality withholding.

**2023–24 reporting gap in smaller centres — nulled, not left as a false zero.** Completions
drops to 0 for *all* of 2023 and 2024, simultaneously, in dozens of unrelated small centres that
had completions before — a geo-year dropout rate (nonzero year followed by zero) of 75 in 2023
and 14 in 2024, against a background of ~2/year across the other 35 years of history (worst
non-gap year: 6). No real construction market does that. It's CMHC not collecting or
publishing for a stretch, not an absence of building, and it carries into the series derived
from completions: Absorbed Units reads near-zero the same two years, and **Under Construction
inflates**, since nothing gets drawn off the stock when completions go unreported (five small
centres combined: 13,700 in 2022 → 31,470 in 2024 → 23,109 in 2025 once reporting resumed).

The build detects this itself (`build_dmt_scss._find_reporting_gaps`) rather than hardcoding
2023/2024: a year is a candidate gap year only if an unusual number of geographies drop from
nonzero to zero in it (≥10, chosen from the gap above). Within a candidate year, a geo is
flagged if that specific year is zero **and** it has real activity in some earlier year —
years are judged independently per geo, and "after" evidence is deliberately not required:

- A geo can be flagged for one gap year and not another — Kincardine and Lambton Shores each
  have a real-looking 2023 (one stray nonzero quarter, a plausible annual total) but a clean
  zero 2024, so only 2024 is nulled for them.
- "After" isn't required because several affected geos (Erin, Penetanguishene) hadn't
  recovered as of this pull — both were zero every quarter from 2023 through the latest
  2026 data, after decades of near-continuous activity. Requiring recovery would have left
  them as false zeros purely because the gap, for them, hadn't resolved yet in our snapshot.
- A geo whose *first ever* observation falls inside a gap year is excluded, since it has
  nothing earlier to compare against — Essa, first tracked 2023 Q1, reads zero completions
  through 2024 and real completions from 2025. Given completions lag starts by the
  construction period and Essa's first starts are also 2023, this is plausibly just a new
  area with nothing finished yet, not evidence of the gap.

90 geographies are flagged for Completions, 29 for Absorbed Units. Flagged cells are set to
`value = NULL`, `reliability = NULL`, `is_suppressed = TRUE`, `is_mart_corrected = TRUE` — every
dimension and category for that (geo, metric, year), the same shape as any other withheld cell,
so `WHERE NOT is_suppressed` is enough to exclude them. **Under Construction is left exactly as
CMHC published it** — inflated and unflagged — because nulling a number CMHC actually printed
would misrepresent their publication; the inflation is a documented side effect of fixing
Completions, not a mart bug to null away on its own. Starts and the Ontario province series are
unaffected. Outside this gap, in these same geographies, a 0 in a count series is a true zero.

**Length of Construction, 1992–93 — every cell was 0.0, not suppressed.** 0 months to complete
a unit is physically impossible, so any such value is corrupt by construction. In every year
from 1990 to 2026 except two, 0.2–1.7% of non-null Length of Construction cells read exactly
0.0 (plausibly real — a single fast placement rounding down). In 1992 and 1993, **100.0%** did
(956 of 956 cells; 902 of 902). `build_dmt_scss._find_corrupted_zero_years` flags a year when
the zero rate clears 10% (comfortably below 100%, comfortably above the ~1% background) and
nulls every cell for that metric in that year — geography-independent, unlike the Completions
gap, since this affects every geo at once rather than specific ones dropping out.

**Absorbed Units / Unabsorbed Inventory — 20 CMAs and 47–55 CSDs were never surveyed, not
zero.** CMHC's Market Absorption Survey covers homeowner/condo units in CMAs of 100,000+ only.
The 20 smaller CMAs (the same 20 that publish quarterly — see "Scope") and a further 47
(Absorbed Units) / 55 (Unabsorbed Inventory) of their CSDs read exactly 0 for *every single
period* they have, 1990–2026 — unlike the 2023–24 gap, there's no surrounding real activity to
compare against, because these places were simply never in the survey's universe.
`build_dmt_scss._drop_unsurveyed_geos` removes these (geo, metric) rows entirely rather than
null them in place: there's no cell CMHC ever meant to fill here, so a null row would still
misstate that something was published (and withheld) for it. Query
`absorbed_units_by_dwelling_type` / `unabsorbed_inventory_by_dwelling_type` for a geo in this
set and you'll correctly get nothing back, not zeros.

**Two CSDs are zero for their entire tracked history, and are left as-is.** Grey Highlands and
Nipissing, Unorganized, North Part read 0 for every metric, every period, since being added to
CMHC's tracking (2023 and 2017 respectively) — verified live against HMIP, not a pull bug (see
DATA_DISCOVERY.md 2026-10-05). Unlike the Completions gap, there's no population-level evidence
these are part of a systemic failure — nothing here was ever flagged as a mass dropout — so the
mart doesn't null them. It's plausibly genuine: both are small, slow-growing rural
municipalities, and several other CSDs started tracking in 2023 alongside Grey Highlands with
the same initial silence.

**Quarterly areas and the province series.** The province row is CMHC's own Ontario series,
not the sum of the CMA rows. Recently it's built like this: in 2026 it equals the sum of the
23 *monthly* CMAs exactly in every month except quarter-ends, and the quarterly areas (plus
smaller areas outside any CMA) are booked in each quarter's **last** month. The mart dates a
quarterly area's row at the quarter's **first** month, so summing all 43 CMAs by month runs
high in Jan/Apr and low in Mar/Jun relative to Ontario — Jan 2026 starts: CMAs 5,676 vs
Ontario 4,267, the gap being exactly the quarterly areas' Q1 total of 1,409. Further back the
monthly CMAs never match the province exactly (0 of 240 non-quarter-end months before 2020),
so don't assume that construction holds historically. Compare on quarters or years; annually
the CMAs sum to 87–98% of Ontario.

**CSDs sum to their CMA — mostly, and better recently.** Summing a CMA's CSDs reproduces the
CMA figure exactly in 98% of 2020s months, but only 64% of 1990s months; where they differ,
the CSDs sum *low* (over the full series: Midland 61%, Hawkesbury 71%, Hamilton 82%). The CSD
list is 2021-census vintage, so this fits Ontario's 1998–2003 municipal amalgamations and CMA
boundary growth. Since 2021 only four CMAs are off — Greater Sudbury, Brockville, Midland,
Hawkesbury (which extends into Quebec, outside any Ontario CSD list). Unconfirmed. Use the
CMA row for CMA totals.

**Dimension totals agree.** For every (metric, geography, period) that has both cuts, the
Dwelling Type `'All'` equals the Intended Market `'All'`. The build fails if they don't —
see "Validation".

---

## Validation

The first build of this mart was wrong for every province/CMA/CSD figure: HMIP honours only
the first value of a repeated filter, so Dwelling Type tables came back Homeowner-only and
Intended Market tables Single-only. That build was committed in `967b029`; its
`_meta.portal_commit` reads `81d62f1`, the parent it was built on. Fixed in
`catalogue.SCSS_FILTERS_BY_DIMENSION`; write-up in [DATA_DISCOVERY.md](DATA_DISCOVERY.md)
2026-10-02.

| Check | Result |
|---|---|
| Build-time: Dwelling Type `'All'` == Intended Market `'All'` in every cell with both | Passes (under the bug, Toronto Jul 2023 starts were 977 vs 472; now 5,200 vs 5,200) |
| Ottawa Aug 2026 starts vs a live HMIP query with no filters | CMA 1,235 total / 841 apartments; Ottawa (CV) 1,140 / 810 — match |
| Ontario apartment starts vs StatCan | 2022: 50,803; 2024: 45,936. StatCan 34-10-0135 (all areas): 51,055 / 46,096 (99.5% / 99.7%). 34-10-0154 (centres 10,000+): 48,837 / 44,267. StatCan figures as reported by the external review, not fetched here |
| Share Absorbed at Completion | Real values (was 100% null from a `%`-parsing bug in `tidy`) |
| 2023–24 geo-year dropout rate (nonzero → zero) vs. background | Completions: 75 / 14 vs. median 2, max 6 elsewhere in 1990–2026. Absorbed Units: 16 / 12 vs. median 2, max 4. Nulled accordingly — see "Column conventions" |
| Length of Construction zero-rate by year | 1992 / 1993: 100.0% of non-null cells. Every other year, 1990–2026: 0.2–1.7%. Nulled accordingly |
| CMA-by-CMA, month-by-month comparison against StatCan 34-10-0154 | Not run in this repo's build. A second external review reports running it for all 15 of our CMAs that are true (100,000+) CMAs: equal in every cell from 2023 on; each series within 1% over 1990–2026; the only differences are Ottawa (Ontario part, 2003–2022, up to +13% in a year) and Kitchener (2019-09, 6 units) — see "FYI: unexplained, probably not bugs" below. As reported by the review, not independently run here |

Independent `psql`/`duckdb` re-verification of the figures above is encouraged before relying
on them for anything consequential — both external reviews were read and checked against this
mart's own data (see DATA_DISCOVERY.md 2026-10-02/04/05), not against a second copy of the
source CSVs.

---

## Example queries

```sql
-- 1. Ottawa's most recent month, by dwelling type
SELECT dwelling_type, n_starts
FROM   starts_by_dwelling_type
WHERE  geo_name = 'Ottawa'
  AND  period   = (SELECT max(period) FROM starts_by_dwelling_type WHERE geo_name = 'Ottawa')
ORDER BY sort_order;

-- 2. Ontario CMAs ranked by 2025 starts (annual totals are safe for quarterly areas)
SELECT geo_name, sum(n_starts) AS starts_2025
FROM   starts_by_dwelling_type
WHERE  geo_level = 'CMA' AND dwelling_type = 'All' AND period_year = 2025
GROUP BY geo_name
ORDER BY starts_2025 DESC;

-- 3. Rental share of starts, Toronto, by year
SELECT r.period_year,
       sum(r.n_starts)                                     AS rental_starts,
       sum(t.n_starts)                                     AS total_starts,
       round(100.0 * sum(r.n_starts) / sum(t.n_starts), 1) AS pct_rental
FROM   starts_by_intended_market r
JOIN   starts_by_intended_market t
  ON   t.geo_name = r.geo_name AND t.period = r.period AND t.intended_market = 'All'
WHERE  r.geo_name = 'Toronto' AND r.intended_market = 'Rental'
GROUP BY r.period_year
ORDER BY r.period_year;

-- 4. Unsold inventory trend for a CMA
SELECT period, n_unabsorbed
FROM   unabsorbed_inventory_by_dwelling_type
WHERE  geo_name = 'Hamilton' AND dwelling_type = 'All'
ORDER BY period;

-- 5. Construction pipeline, Ontario, annual
SELECT s.period_year, sum(s.n_starts) AS starts, sum(c.n_completions) AS completions
FROM   starts_by_dwelling_type s
JOIN   completions_by_dwelling_type c
  ON   c.geo_name = s.geo_name AND c.period = s.period AND c.dwelling_type = s.dwelling_type
WHERE  s.geo_name = 'Ontario' AND s.dwelling_type = 'All'
GROUP BY 1 ORDER BY 1;

-- 6. Municipalities within a CMA, 2025 starts
SELECT geo_name, sum(n_starts) AS starts_2025
FROM   starts_by_dwelling_type
WHERE  geo_level = 'CSD' AND cma = 'Toronto' AND dwelling_type = 'All' AND period_year = 2025
GROUP BY geo_name
ORDER BY starts_2025 DESC;

-- 7. Browse the metric catalogue
SELECT metric_name, market, unit, source_table_ids FROM metrics ORDER BY market, metric_name;

-- 8. Coverage + provenance
SELECT * FROM _meta;
```

---

## What's NOT in the file

- **Ontario CSDs outside a CMA/CA**, **Canada and other provinces** — see "Scope".
- **Absorbed Units / Unabsorbed Inventory for 20 CMAs and 47–55 CSDs** — outside CMHC's Market
  Absorption Survey scope (CMAs of 100,000+). See "Column conventions".
- **Snapshot listing tables** (HMIP's Provinces / Centres / Census Subdivision / Survey Zone /
  Neighbourhood / Census Tract breakdowns). They add only the latest period for geographies
  the mart already has, and the Centres listing measures a different universe ("CMAs, CAs
  and other municipalities with at least 10,000 people": Ontario Aug 2026 starts 3,882, vs
  3,562 in the province series) under the same category names.
- **Other surveys** — Rms/Srms are in the rental mart; Census, Seniors, Core Housing Need
  would warrant their own.
- **Boundary polygons, census-vintage harmonization, forecasts** — same stance as the rental
  mart.

---

## Rebuilding

```bash
uv run python scripts/build_dmt_scss.py
```

Reads `data/clean/Scss/*.parquet`, writes `data/marts/cmhc_scss.duckdb`. Idempotent, no
HMIP traffic. Fails loudly if the dimension-total check doesn't hold. For `_meta.portal_commit`
to name the exact code, commit the code first, then rebuild and commit the `.duckdb`.

Scss is a **monthly** CMHC release (quarterly areas update every third month). Refresh
sequence:

```bash
# 1. Pull (idempotent -- skips (table, geo) combos already on disk)
uv run python scripts/pull_canada_and_provinces.py --surveys Scss   # Ontario row (also fetches Canada + other provinces)
uv run python scripts/pull_cmas.py --province Ontario --surveys Scss
uv run python scripts/pull_csds.py --surveys Scss                   # ~10,000 requests, ~1h+

# 2. Rebuild parquet, then the mart
uv run python scripts/build_parquet.py
uv run python scripts/build_dmt_scss.py
```

`pull_csds.py` also fetches 48 sub-area listing tables per CSD that the mart doesn't use.
The 2026-10-02 CSD pull skipped them via `bulk_pull(..., exclude_tables=...)` — 2,016 requests,
30 min — but `pull_csds.py` has no flag for that yet.

Pulls skip anything already on disk, so a monthly refresh needs `--refresh-empty-days 0`
for empties, and an existing CSV must be deleted before its table is re-fetched (needed
after any catalogue filter change — the 2026-10-02 fix required moving the old raw data
aside). Expect 12 errors on any CSD pull: one row of `csds_ontario_cma_members.csv` has a
blank name and HMIP 500s on it (DATA_DISCOVERY.md 2026-10-02).

---

## Known limits

- **2023–24 small-centre reporting gap** — Completions and Absorbed Units are nulled
  (`is_suppressed` + `is_mart_corrected`) for 90 / 29 geographies in 2023–24; Under Construction
  is left inflated and unflagged for the same geographies. See "Column conventions".
- **Length of Construction, 1992–93** — every cell nulled, the same two ways. See "Column
  conventions".
- **Absorbed Units / Unabsorbed Inventory** don't cover 20 CMAs and 47–55 CSDs at all (dropped,
  not nulled — CMHC's survey never included them). See "Column conventions".
- **Grey Highlands and Nipissing, Unorganized, North Part** are zero for every metric, every
  period they've been tracked — left as-is, not treated as part of the reporting gap. See
  "Column conventions".
- **Quarterly areas** don't line up with monthly ones month by month, and **CSDs under-sum
  their CMA in older years** — see "Column conventions".
- **The mart is a snapshot.** Scss publishes monthly, so a month-old mart is already behind.
- **The HMIP catalogue drifts.** See [DATA_DISCOVERY.md](DATA_DISCOVERY.md) — this mart has
  already been bitten three times (the filter bug, the `%` parse bug, and the "not collected
  reads as 0" family of bugs this entry's three items above all come from).

---

## FYI: unexplained, probably not bugs

Surfaced by the same external review that found the issues above; checked against this mart's
own data and left alone — flagged here so the next person doesn't re-investigate from scratch.

- **Ottawa runs ~4.5% above StatCan 34-10-0154 every year from 2003 to 2022** (up to +13% in a
  single year), identical before 2003 and from 2023 on. Both figures are reportedly the
  Ontario part of the Ottawa–Gatineau CMA, so the Quebec side isn't the explanation. Cause
  unknown.
- **A CA's own total sometimes exceeds the sum of its CSDs by a wide margin** — reported at
  Hawkesbury (CSDs sum to 32% of the CA, 2015–2025), Midland (60%), Brockville (88%). This is
  the mirror image of the under-summing in "Column conventions" above, at a more extreme
  magnitude for these three specifically; not otherwise investigated.
- **CSDs occasionally sum to just above their CMA** — reported at 14 Starts cells, 10
  Completions, 32 Under Construction (of 11,208 each), mostly London in 1999–2001, by at most
  85 units. Noise-level; not investigated.
- **Length of Construction has outlier highs** — e.g. 250 months reported for a single
  homeowner unit, Pelham, 2009-08. Plausible for a one-off stalled project; not corrected.
