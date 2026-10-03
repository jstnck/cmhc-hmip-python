# CMHC Starts & Completions Data Mart — User Guide

A task-oriented guide to querying `data/marts/cmhc_scss.duckdb`. For the full schema
reference and column conventions, see [DATAMART_SCSS.md](../../docs/DATAMART_SCSS.md);
this doc is the "how do I actually get X" companion.

## Opening the file

```bash
# DuckDB CLI
duckdb data/marts/cmhc_scss.duckdb

# or Python
python -c "import duckdb; con = duckdb.connect('data/marts/cmhc_scss.duckdb', read_only=True)"
```

Everything below is plain SQL — paste it into the CLI or pass it to `con.execute(...)`.

---

## The shape of the data (1-minute orientation)

- **Materialized metric tables** — flat, denormalized, one per `{metric}_by_{dimension}`
  (e.g. `starts_by_dwelling_type`). Geography pre-joined, deduplicated. **Use these for
  ~80% of questions.**
- **Star core** (`scss_observations` + 3 dim tables) — the long fact everything is built
  from. Drop here only for multi-metric pivots or unusual cross-sections.

```mermaid
erDiagram
    metrics ||--o{ scss_observations : metric_id
    geographies ||--o{ scss_observations : geo_id
    dimension_values ||--o{ scss_observations : "dimension+category"
    scss_observations ||..o{ MATERIALIZED_metric_tables : "projected to canonical rows"

    scss_observations {
        SMALLINT  metric_id    FK
        VARCHAR   geo_id       FK
        DATE      period       "start of month"
        VARCHAR   dimension    "Dwelling Type | Intended Market"
        VARCHAR   category     FK
        DOUBLE    value
        VARCHAR   reliability  "a-d, n/a, or NULL=suppressed (rare here)"
        BOOLEAN   is_suppressed
        BOOLEAN   is_canonical "filter this before SUM/COUNT"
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
        VARCHAR geo_id    PK "CA | PR:<code> | CMA:<uid> | CSD:<uid>"
        VARCHAR geo_name
        VARCHAR geo_level "Canada | Province | CMA | CSD"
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
        DOUBLE   the_value "renamed: n_starts, n_completions, avg_months, ..."
        VARCHAR  reliability
        BOOLEAN  is_suppressed
        VARCHAR  source_survey
        VARCHAR  table_id
        TIMESTAMP updated_at
    }
```

`_meta` (not shown) is a single-row provenance/coverage table.

---

## Discover what's available

**What metrics exist?**

```sql
SELECT metric_name, market, unit, description
FROM   metrics
ORDER BY market, metric_name;
```

**What tables can I query?**

```sql
SELECT table_name
FROM   information_schema.tables
WHERE  table_schema = 'main'
ORDER BY table_name;
```

**What values can a dimension take, in display order?**

```sql
SELECT category, sort_order
FROM   dimension_values
WHERE  dimension = 'Dwelling Type'
ORDER BY sort_order;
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
```

### Rank geographies by the latest total

```sql
SELECT geo_name, period, n_starts
FROM   starts_by_dwelling_type
WHERE  geo_level     = 'CMA'
  AND  dwelling_type = 'All'
  AND  period        = (SELECT max(period) FROM starts_by_dwelling_type WHERE geo_level = 'CMA')
ORDER BY n_starts DESC;
```

### Time series for one geography

```sql
SELECT period, n_completions
FROM   completions_by_dwelling_type
WHERE  geo_name     = 'Toronto'
  AND  dwelling_type = 'All'
ORDER BY period;
```

### A full breakdown in logical order (not alphabetical)

```sql
SELECT dwelling_type, n_starts
FROM   starts_by_dwelling_type
WHERE  geo_name = 'Ottawa'
  AND  period   = '2026-08-01'
ORDER BY sort_order;
-- Single -> Semi-Detached -> Row -> Apartment -> All
```

### Canada vs. a province vs. a CMA, side by side

```sql
SELECT geo_name, period, n_starts
FROM   starts_by_dwelling_type
WHERE  geo_name IN ('Canada', 'Ontario', 'Ottawa') AND dwelling_type = 'All'
ORDER BY geo_name, period;
```

### What share of starts are rental-intended?

```sql
SELECT r.period,
       r.n_starts                                      AS rental_starts,
       t.n_starts                                      AS total_starts,
       round(100.0 * r.n_starts / t.n_starts, 1)        AS pct_rental
FROM       starts_by_intended_market r
JOIN       starts_by_dwelling_type   t
       ON  t.geo_name = r.geo_name AND t.period = r.period
WHERE  r.geo_name        = 'Toronto'
  AND  r.intended_market = 'Rental'
  AND  t.dwelling_type   = 'All'
ORDER BY r.period;
```

### Construction pipeline for one metro: starts -> under construction -> completions

```sql
SELECT s.period,
       s.n_starts,
       u.n_under_construction,
       c.n_completions
FROM        starts_by_dwelling_type              s
LEFT JOIN   under_construction_by_dwelling_type  u ON u.geo_name = s.geo_name AND u.period = s.period AND u.dwelling_type = s.dwelling_type
LEFT JOIN   completions_by_dwelling_type         c ON c.geo_name = s.geo_name AND c.period = s.period AND c.dwelling_type = s.dwelling_type
WHERE  s.geo_name = 'Hamilton' AND s.dwelling_type = 'All'
ORDER BY s.period;
```

### Standing unsold/unrented inventory

```sql
SELECT geo_name, period, n_unabsorbed
FROM   unabsorbed_inventory_by_dwelling_type
WHERE  geo_level = 'CMA' AND dwelling_type = 'All'
  AND  period    = (SELECT max(period) FROM unabsorbed_inventory_by_dwelling_type)
ORDER BY n_unabsorbed DESC;
```

### Sum or count from the star — filter `is_canonical` first

```sql
SELECT o.period, round(sum(o.value)) AS total_ontario_cma_starts
FROM   scss_observations o
JOIN   metrics      m USING (metric_id)
JOIN   geographies  g USING (geo_id)
WHERE  m.metric_name = 'Starts'
  AND  o.dimension   = 'Dwelling Type'
  AND  o.category    = 'All'
  AND  g.geo_level   = 'CMA'
  AND  o.is_canonical          -- <-- without this, totals double-count
GROUP BY o.period
ORDER BY o.period;
```

(The materialized tables are already canonical-only, so this caveat is star-specific.)

### Cross-reference the source HMIP table

```sql
SELECT DISTINCT table_id, source_survey
FROM   starts_by_dwelling_type
WHERE  geo_name = 'Ottawa';
-- View on the web: .../TableMapChart/Table?TableId=<table_id>&GeographyId=<id>&GeographyTypeId=<type>
```

### How fresh / where did this come from

```sql
SELECT * FROM _meta;

SELECT max(updated_at) AS freshest, min(updated_at) AS stalest
FROM   scss_observations;
```

### Which CMA-member CSDs does CMHC publish nothing for?

```sql
SELECT geo_name, cma
FROM   geographies
WHERE  geo_level = 'CSD' AND NOT has_data
ORDER BY cma, geo_name;
```

---

## Gotchas cheat-sheet

| If you… | …do this |
|---|---|
| SUM/COUNT over the **star** | add `WHERE is_canonical` |
| SUM/COUNT over a **materialized table** | nothing — already deduplicated |
| Want logical category order | `ORDER BY sort_order`, not the label |
| See `value = 0` | it's a true zero (no activity), not suppression — Scss is administrative data, not a sampled survey |
| See a NULL value | check `is_suppressed`, but expect this to be rare |
| Want "Semi-detached" or "Co-op" | the actual category is `'Semi-Detached'` / `'Co-Op'` — HMIP's response casing differs from the catalogue's request filters |
| Need Canada-level Under Construction | it doesn't exist in this mart — CMHC never publishes a single national figure for it, only population-threshold cuts. See DATAMART_SCSS.md |
| Use a Canada row (Starts/Completions) | remember it's **quarterly**, not monthly, and Dwelling Type only — `period` lands on the quarter's first month |
| Need a level | filter `geo_level IN ('Canada','Province','CMA','CSD')` |
| Join external StatCan data | join on `csduid` / `cma_uid`, not names |
| Latest reading | `MAX(period)` per geo — Scss publishes monthly but sparser geos may lag |

---

## What's not here

Ontario only at the CMA/CSD level; Scss only; CMHC source data only (no forecasts, no
StatCan/MMAH folded in, no boundary polygons); no Canada-level figure for four of the
seven series. See [DATAMART_SCSS.md "What's NOT in the file"](../../docs/DATAMART_SCSS.md)
for the full list and the rebuild procedure.
