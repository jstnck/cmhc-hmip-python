# CMHC Starts & Completions Data Mart — User Guide

A task-oriented guide to querying `cmhc_scss.duckdb`: housing starts, completions, units under
construction and absorption for **Ontario, its 43 CMAs, and the 167 municipalities (CSDs)
inside them**, from January 1990 — monthly for most areas, quarterly for 20 smaller centres.
For the schema reference and column conventions, see `docs/DATAMART_SCSS.md` in the
cmhc-hmip-python repo; this doc is the "how do I actually get X" companion.

## Opening the file

```bash
# DuckDB CLI
duckdb data/marts/cmhc_scss.duckdb

# or Python
python -c "import duckdb; con = duckdb.connect('data/marts/cmhc_scss.duckdb', read_only=True)"
```

Everything below is plain SQL.

---

## The shape of the data (1-minute orientation)

- **Materialized metric tables** — twelve flat tables named `{metric}_by_{dimension}`
  (e.g. `starts_by_dwelling_type`). Geography pre-joined, one row per cell. **Use these for
  most questions.**
- **Star core** (`scss_observations` + 3 dim tables) — the long fact the tables are built
  from. Use it for multi-metric pivots.

```mermaid
erDiagram
    metrics ||--o{ scss_observations : metric_id
    geographies ||--o{ scss_observations : geo_id
    dimension_values ||--o{ scss_observations : "dimension+category"
    scss_observations ||..o{ MATERIALIZED_metric_tables : "projected"

    scss_observations {
        SMALLINT  metric_id    FK
        VARCHAR   geo_id       FK
        DATE      period       "first of the month"
        VARCHAR   dimension    "Dwelling Type | Intended Market"
        VARCHAR   category     FK
        DOUBLE    value
        VARCHAR   reliability  "n/a, or NULL = suppressed"
        BOOLEAN   is_suppressed
        BOOLEAN   is_mart_corrected "TRUE subset of is_suppressed: WE nulled it, not CMHC's **"
        BOOLEAN   is_canonical "always TRUE here"
        VARCHAR   source_survey "always Scss"
        VARCHAR   table_id
        TIMESTAMP updated_at
    }
    metrics {
        BIGINT  metric_id   PK
        VARCHAR metric_name "Starts, Completions, Under Construction, ..."
        VARCHAR market      "Construction | Absorption"
        VARCHAR unit        "units | months | %"
        VARCHAR description
        VARCHAR source_table_ids
    }
    geographies {
        VARCHAR geo_id    PK "PR:35 | CMA:<uid> | CSD:<csduid>"
        VARCHAR geo_name
        VARCHAR geo_level "Province | CMA | CSD"
        VARCHAR province
        VARCHAR cma
        VARCHAR csduid
        VARCHAR cma_uid
        BOOLEAN has_data
    }
    dimension_values {
        VARCHAR  dimension  PK
        VARCHAR  category   PK
        SMALLINT sort_order "display order"
    }
    MATERIALIZED_metric_tables {
        VARCHAR  geo_level
        VARCHAR  geo_name
        VARCHAR  province
        VARCHAR  cma
        DATE     period
        SMALLINT period_year
        VARCHAR  dwelling_type_or_intended_market
        SMALLINT sort_order
        DOUBLE   the_value "n_starts, n_completions, avg_months, ..."
        VARCHAR  reliability
        BOOLEAN  is_suppressed
        BOOLEAN  is_mart_corrected
        VARCHAR  source_survey
        VARCHAR  table_id
        TIMESTAMP updated_at
    }
```

`_meta` (not shown) is a single-row provenance/coverage table.

---

## Discover what's available

```sql
-- Metrics, their units, and the HMIP tables behind them
SELECT metric_name, market, unit, source_table_ids FROM metrics ORDER BY market, metric_name;

-- Tables you can query
SELECT table_name FROM information_schema.tables WHERE table_schema = 'main' ORDER BY 1;

-- Categories of a dimension, in display order
SELECT category FROM dimension_values WHERE dimension = 'Intended Market' ORDER BY sort_order;
```

---

## Cookbook

### Latest month for one geography

```sql
SELECT dwelling_type, n_starts
FROM   starts_by_dwelling_type
WHERE  geo_name = 'Ottawa'
  AND  period   = (SELECT max(period) FROM starts_by_dwelling_type WHERE geo_name = 'Ottawa')
ORDER BY sort_order;
-- Aug 2026: Single 183, Semi-Detached 14, Row 197, Apartment 841, All 1,235
```

### Rank CMAs by a year's total

```sql
SELECT geo_name, sum(n_starts) AS starts_2025
FROM   starts_by_dwelling_type
WHERE  geo_level = 'CMA' AND dwelling_type = 'All' AND period_year = 2025
GROUP BY geo_name
ORDER BY starts_2025 DESC;
```

### Municipalities within a CMA

CSD names carry their type: `'Toronto (C)'`, `'Ottawa (CV)'`, `'Barrie (CY)'`.

```sql
SELECT geo_name, sum(n_starts) AS starts_2025
FROM   starts_by_dwelling_type
WHERE  geo_level = 'CSD' AND cma = 'Toronto' AND dwelling_type = 'All' AND period_year = 2025
GROUP BY geo_name
ORDER BY starts_2025 DESC;
-- Toronto (C) 10,561, Milton (T) 2,323, Mississauga (CY) 2,129, ...
```

### Time series

```sql
SELECT period, n_completions
FROM   completions_by_dwelling_type
WHERE  geo_name = 'Toronto' AND dwelling_type = 'All'
ORDER BY period;
```

### Which areas are quarterly?

20 CMAs and 46 CSDs publish quarterly; their `period` is the quarter's first month (Q1 → Jan 1).

```sql
SELECT geo_level, geo_name
FROM   starts_by_dwelling_type
GROUP BY 1, 2
HAVING count(DISTINCT extract(month FROM period)) < 12
ORDER BY 1, 2;
```

### The 2023–24 small-centre reporting gap — already handled

For 90 geographies, CMHC stopped reporting Completions for 2023 and/or 2024; 29 of those also
drop out in Absorbed Units. The build detects this (a mass dropout from nonzero to zero, not a
hand-picked year list) and nulls those cells, so `WHERE NOT is_suppressed` is all you need:

```sql
SELECT geo_name, period, n_completions
FROM   completions_by_dwelling_type
WHERE  cma = 'Collingwood' AND dwelling_type = 'All' AND NOT is_suppressed
ORDER BY period;
```

**Under Construction is not nulled** — the gap inflates it (nothing gets drawn off the stock
when completions go unreported), but that number is what CMHC actually published, so the mart
leaves it alone rather than null a real published figure:

```sql
SELECT period, n_under_construction
FROM   under_construction_by_dwelling_type
WHERE  geo_name = 'Collingwood' AND dwelling_type = 'All'
ORDER BY period;
-- climbs through 2023-24 as completions go unreported, then drops once reporting resumes
```

### Checking a cell is CMHC's own suppression, not this mart's

`is_suppressed` covers both CMHC's native `**` cells and the ones this mart nulled itself (the
2023–24 gap above, and Length of Construction's 1992–93 — next section). `is_mart_corrected`
tells you which:

```sql
SELECT geo_name, period, is_suppressed, is_mart_corrected
FROM   completions_by_dwelling_type
WHERE  geo_name = 'Collingwood' AND dwelling_type = 'All' AND period_year = 2023
ORDER BY period;
-- is_suppressed = TRUE, is_mart_corrected = TRUE: this mart's call, not CMHC's
```

### Length of Construction: 1992 and 1993 are also nulled

Every non-null cell in those two years read exactly 0.0 months — physically impossible, not a
real reading. Already nulled; `NOT is_suppressed` (see the per-unit-metrics section above)
excludes 1992–93 the same way it excludes CMHC's own `**` cells.

### Absorbed Units / Unabsorbed Inventory: some geos just aren't in these two tables

CMHC's Market Absorption Survey only covers CMAs of 100,000+. 20 smaller CMAs (Collingwood,
Timmins, …) and 47–55 of their CSDs have **no rows at all** in `absorbed_units_by_*` /
`unabsorbed_inventory_by_*` — not zeros, no rows:

```sql
SELECT count(*) FROM absorbed_units_by_dwelling_type WHERE geo_name = 'Collingwood';
-- 0 -- expected; Collingwood was never in this survey's universe, not withheld
```

### What share of starts are rental-intended?

Take the total from the same table's `'All'` row:

```sql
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
```

### Construction pipeline: starts → under construction → completions

```sql
SELECT s.period, s.n_starts, u.n_under_construction, c.n_completions
FROM        starts_by_dwelling_type             s
LEFT JOIN   under_construction_by_dwelling_type u USING (geo_name, period, dwelling_type)
LEFT JOIN   completions_by_dwelling_type        c USING (geo_name, period, dwelling_type)
WHERE  s.geo_name = 'Hamilton' AND s.dwelling_type = 'All'
ORDER BY s.period;
```

### Standing unsold inventory (homeowner + condo), latest month

```sql
SELECT geo_name, n_unabsorbed
FROM   unabsorbed_inventory_by_dwelling_type
WHERE  geo_level = 'CMA' AND dwelling_type = 'All'
  AND  period    = (SELECT max(period) FROM unabsorbed_inventory_by_dwelling_type)
ORDER BY n_unabsorbed DESC;
```

### Per-unit metrics: filter suppressed cells first

Length of Construction and Share Absorbed at Completion are averages; CMHC withholds them
(`**`) when too few units completed — about half of CMA cells and ~60% of CSD cells.

```sql
SELECT geo_name, period, avg_months
FROM   length_of_construction_by_dwelling_type
WHERE  dwelling_type = 'Apartment' AND geo_level = 'CMA' AND NOT is_suppressed
  AND  period_year = 2025
ORDER BY geo_name, period;
```

### Combine metrics from the star

```sql
SELECT m.metric_name, o.value
FROM   scss_observations o
JOIN   metrics     m USING (metric_id)
JOIN   geographies g USING (geo_id)
WHERE  g.geo_name = 'Ottawa' AND o.period = '2026-08-01'
  AND  o.dimension = 'Dwelling Type' AND o.category = 'All'
ORDER BY m.metric_id;
```

### How fresh / where did this come from

```sql
SELECT * FROM _meta;
SELECT max(updated_at) AS freshest, min(updated_at) AS stalest FROM scss_observations;
```

---

## Gotchas cheat-sheet

| If you… | …do this |
|---|---|
| Sum CMAs expecting the Ontario figure | don't — the province is CMHC's own series; CMAs add up to 87–98% of it annually, and single months can differ either way |
| Compare quarterly areas, or province vs CMA | use quarters or years, not single months — quarterly rows are dated at the quarter's first month, and the province books them in its last |
| Sum a CMA's CSDs | matches the CMA in 98% of 2020s months, but CSDs sum low further back (2021 boundaries vs older CMA figures) — use the CMA row for CMA totals |
| See `value = 0` in a count metric | a true zero. The 2023–24 reporting gap (Completions/Absorbed Units, 90/29 geos) is already nulled, not left as 0 — see below |
| See Under Construction climb oddly in 2023–24 for a small centre | the 2023–24 gap inflates it; CMHC's own published number, left as-is |
| Need to tell CMHC's own `**` apart from this mart's nulling | check `is_mart_corrected` — TRUE only for this mart's own calls |
| Use Length of Construction / Share Absorbed | filter `NOT is_suppressed`; ~half of CMA and ~60% of CSD cells are `**` (plus 1992–93 for Length of Construction, nulled by this mart) |
| Look for a CMA/CSD in `absorbed_units_by_*` or `unabsorbed_inventory_by_*` and get nothing | expected for ~20 CMAs / 47–55 CSDs below CMHC's 100,000+ Market Absorption Survey threshold — not withheld, never surveyed |
| Read the absorption series | homeowner and condominium units only, counted when **sold**; rental units aren't tracked |
| Look for the `'Unknown'` intended market | exists only for Starts and Under Construction; Absorbed Units has Homeowner / Condo / All only |
| See a CSD that's zero for its *entire* history | Grey Highlands / Nipissing, Unorganized, North Part — left as-is; no evidence they're part of the reporting gap, just small and newly tracked |
| Want logical category order | `ORDER BY sort_order` |
| Filter on `reliability IN ('a','b')` | you'll get nothing — Scss has no reliability ratings (`'n/a'` throughout) |
| Want "Semi-detached" or "Co-op" | the categories are `'Semi-Detached'` and `'Co-Op'` |
| Need Canada, another province, or a municipality outside a CMA | not in this mart — see `docs/DATAMART_SCSS.md` "Scope" |
| Join external StatCan data | join on `csduid` / `cma_uid`, not names |

---

## What's not here

Ontario province, its CMAs, and the municipalities inside them (no Canada, no other
provinces, no municipalities outside a CMA); Scss only; CMHC source data only. See
`docs/DATAMART_SCSS.md` in the cmhc-hmip-python repo for the full list and the rebuild
procedure.
