"""Build the Starts/Completions/Under Construction (Scss) data mart.

Reads Scss parquets from data/clean/, tags geo_level (Province/CMA/CSD),
and writes data/marts/cmhc_scss.duckdb containing:
  - scss_observations (long fact)
  - metrics, geographies, dimension_values (dim lookups)
  - _meta (single-row provenance table)
  - materialized metric tables (denormalized projections)

Run from project root:
    uv run python scripts/build_dmt_scss.py

Idempotent. Overwrites the .duckdb file. No HMIP traffic.

See docs/DATAMART_SCSS.md for schema and conventions. Mirrors the structure
of build_dmt_rental.py; see that file's comments for the rationale behind
the is_canonical / reliability-sentinel helpers, reused here unchanged.
"""

import subprocess
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import polars as pl

from cmhc.catalogue import CATALOGUE
from cmhc.config import CLEAN_DIR, PROJECT_ROOT
from cmhc.geographies import PROVINCES, normalize_name


OUT_PATH = PROJECT_ROOT / "data" / "marts" / "cmhc_scss.duckdb"

# (series, metric_name, market_group, unit). market_group mirrors the rental
# mart's Primary/Secondary split: Construction = activity in progress,
# Absorption = what happens to completed units.
_METRICS = [
    ("Starts",                       "Starts",                       "Construction", "units"),
    ("Completions",                  "Completions",                  "Construction", "units"),
    ("Under Construction",           "Under Construction",           "Construction", "units"),
    ("Length of Construction",       "Length of Construction",       "Construction", "months"),
    ("Absorbed Units",               "Absorbed Units",               "Absorption",   "units"),
    ("Share absorbed at completion", "Share Absorbed at Completion", "Absorption",   "%"),
    ("Unabsorbed Inventory",         "Unabsorbed Inventory",         "Absorption",   "units"),
]


def _portal_commit() -> str:
    try:
        return subprocess.run(
            # --dirty: a build from uncommitted code must not claim HEAD built it.
            ["git", "describe", "--always", "--dirty"],
            cwd=PROJECT_ROOT, capture_output=True, text=True, check=True,
        ).stdout.strip()
    except Exception:
        return "unknown"


def _is_mart_table(t) -> bool:
    """Each geography's own monthly series only: Historical Time Periods tables
    with geo_filter "Default".

    Excluded, both HMIP traps (DATA_DISCOVERY.md 2026-10-02):
    - Snapshot *listing* tables (Provinces/Centres/Census Subdivision/... breakdowns).
      They add only the latest month for geos we query directly, and the Centres
      listing measures a different universe -- "CMAs, CAs and other municipalities
      of 10,000+" (Ontario Aug 2026 starts: 3,882) vs the province series, which is
      the sum of Ontario's CMAs + CAs (3,562). Same category names, different number.
    - All/10k/50k/Metro geo_filter tables: Canada-only aggregates; the "All Areas"
      total doesn't reconcile with Ontario's, so the mart has no Canada level.
    """
    return t.survey == "Scss" and t.breakdown == "Historical Time Periods" and t.geo_filter == "Default"


def _build_metric_lookup() -> tuple[pl.DataFrame, dict[str, int]]:
    """metrics dim table + series -> metric_id map."""
    rows = []
    by_series: dict[str, int] = {}
    for i, (series, metric_name, market, unit) in enumerate(_METRICS, start=1):
        by_series[series] = i
        rows.append({
            "metric_id":        i,
            "metric_name":      metric_name,
            "market":           market,
            "source_survey":    "Scss",
            "unit":             unit,
            "description":      f"{metric_name} from CMHC Scss",
            "source_table_ids": "",
        })
    metrics_df = pl.DataFrame(rows)

    table_ids_per_metric: dict[int, set[str]] = {i: set() for i in range(1, len(_METRICS) + 1)}
    for t in CATALOGUE:
        mid = by_series.get(t.series)
        if mid is not None and _is_mart_table(t):
            table_ids_per_metric[mid].add(t.table_id)
    metrics_df = metrics_df.with_columns(
        pl.col("metric_id").map_elements(
            lambda i: ", ".join(sorted(table_ids_per_metric[i])),
            return_dtype=pl.String,
        ).alias("source_table_ids")
    )
    return metrics_df, by_series


def _table_id_to_metric_dimension() -> tuple[dict[str, tuple[int, str | None]], pl.DataFrame]:
    """Build {table_id: (metric_id, dimension)} for the tables _is_mart_table
    admits. Rows from any other table_id drop at _attach_metric_id."""
    metrics_df, by_series = _build_metric_lookup()
    out: dict[str, tuple[int, str | None]] = {}
    for t in CATALOGUE:
        if not _is_mart_table(t):
            continue
        mid = by_series.get(t.series)
        if mid is None:
            continue
        out[t.table_id] = (mid, t.dimension)
    return out, metrics_df


def _geography_universe() -> tuple[set[str], set[str], set[str]]:
    """Return (province_labels, ontario_cma_labels, ontario_csd_labels).

    Ontario-only, mirroring the rental mart. Canada and other provinces'
    parquets may exist in the archive (pull_canada_and_provinces.py fetches
    all of them) but are filtered out here.
    """
    data_dir = Path(__file__).parent.parent / "src" / "cmhc" / "data"

    province_labels = {"Ontario"}

    cmas = pl.read_csv(data_dir / "cmas.csv")
    on_csd_cma = pl.read_csv(data_dir / "csds_ontario_cma_members.csv")
    on_metcodes = set(on_csd_cma["METCODE"].cast(str).unique().to_list())
    ontario_cma_labels = {
        normalize_name(n)
        for n in cmas.filter(pl.col("METCODE").cast(str).is_in(list(on_metcodes)))["NAME_EN"].to_list()
    }

    ontario_csd_labels: set[str] = set()
    for r in on_csd_cma.iter_rows(named=True):
        if r["CSDNAME"] is None or r["CSDTYPE"] is None:
            continue
        ontario_csd_labels.add(normalize_name(f"{r['CSDNAME']} ({r['CSDTYPE']})"))

    return province_labels, ontario_cma_labels, ontario_csd_labels


def _load_parquets() -> pl.DataFrame:
    """Read every Scss parquet into one long frame with updated_at."""
    frames = []
    for f in sorted((CLEAN_DIR / "Scss").glob("*.parquet")):
        mtime = datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc)
        df = pl.read_parquet(f).with_columns(pl.lit(mtime).alias("updated_at"))
        frames.append(df)
    return pl.concat(frames, how="vertical_relaxed")


def _normalize_geo(df: pl.DataFrame) -> pl.DataFrame:
    """Resolve geo_name from parquet's geography / sub_geography pair.

    Same logic as the rental mart: sub_geography wins when present (it's the
    listing-table case -- a child geo named within the parent's snapshot),
    otherwise the geography we queried at.
    """
    return df.with_columns(
        pl.when(pl.col("sub_geography").is_not_null())
          .then(pl.col("sub_geography"))
          .otherwise(pl.col("geography"))
          .alias("geo_name")
    )


def _assign_geo_level(df: pl.DataFrame, provinces: set[str], cmas: set[str], csds: set[str]) -> pl.DataFrame:
    """Tag each row with geo_level; drop rows that match none of our sets.

    Rows that don't match are out of scope: Canada and other provinces,
    non-Ontario CMAs from the Canada-wide "Centres" snapshot, or Survey Zones/
    Neighbourhoods/Census Tracts pulled alongside a CMA-member CSD. See
    DATAMART_SCSS.md "What's NOT in the file".
    """
    return (
        df.with_columns(
            pl.col("geo_name").str.replace_all("/", "-").alias("_geo_name_norm")
        )
        .with_columns(
            pl.when(pl.col("_geo_name_norm").is_in(list(provinces)))
              .then(pl.lit("Province"))
              .when(pl.col("_geo_name_norm").is_in(list(cmas)))
              .then(pl.lit("CMA"))
              .when(pl.col("_geo_name_norm").is_in(list(csds)))
              .then(pl.lit("CSD"))
              .otherwise(pl.lit(None, dtype=pl.String))
              .alias("geo_level"),
        )
        .filter(pl.col("geo_level").is_not_null())
        .with_columns(pl.col("_geo_name_norm").alias("geo_name"))
        .drop("_geo_name_norm")
    )


def _attach_metric_id(df: pl.DataFrame, table_id_map: dict[str, tuple[int, str | None]]) -> pl.DataFrame:
    metric_ids, dimensions = [], []
    for tid in df["table_id"].to_list():
        mapping = table_id_map.get(tid)
        if mapping is None:
            metric_ids.append(None)
            dimensions.append(None)
        else:
            mid, dim = mapping
            metric_ids.append(mid)
            dimensions.append(dim)
    return df.with_columns(
        pl.Series("metric_id", metric_ids, dtype=pl.Int16),
        pl.Series("dimension", dimensions, dtype=pl.String),
    ).filter(pl.col("metric_id").is_not_null())


def _canonical_geo_lookups() -> dict:
    data_dir = Path(__file__).parent.parent / "src" / "cmhc" / "data"
    cmas = pl.read_csv(data_dir / "cmas.csv")
    on_csd_cma = pl.read_csv(data_dir / "csds_ontario_cma_members.csv")

    cma_name_by_metcode = {
        str(r["METCODE"]): normalize_name(r["NAME_EN"])
        for r in cmas.iter_rows(named=True)
    }
    cma_uid_by_name = {
        normalize_name(r["NAME_EN"]): str(r["CMA_UID"])
        for r in cmas.iter_rows(named=True)
    }
    province_code_by_name = {name: str(g.geography_id) for name, g in PROVINCES.items()}

    csd_to_metcode, csd_to_uid = {}, {}
    for r in on_csd_cma.iter_rows(named=True):
        if r["CSDNAME"] is None or r["CSDTYPE"] is None:
            continue
        label = normalize_name(f"{r['CSDNAME']} ({r['CSDTYPE']})")
        csd_to_metcode[label] = str(r["METCODE"])
        csd_to_uid[label] = str(r["CSDUID"])

    return {
        "cma_name_by_metcode":   cma_name_by_metcode,
        "cma_uid_by_name":       cma_uid_by_name,
        "province_code_by_name": province_code_by_name,
        "csd_to_metcode":        csd_to_metcode,
        "csd_to_uid":            csd_to_uid,
        "all_cma_member_csds":   set(csd_to_uid.keys()),
    }


def _build_geographies_dim(fact: pl.DataFrame, lookups: dict, add_placeholders: bool = True) -> tuple[pl.DataFrame, list[str]]:
    cma_uid_by_name     = lookups["cma_uid_by_name"]
    cma_name_by_metcode = lookups["cma_name_by_metcode"]
    province_code        = lookups["province_code_by_name"]
    csd_to_metcode      = lookups["csd_to_metcode"]
    csd_to_uid          = lookups["csd_to_uid"]
    all_cma_member      = lookups["all_cma_member_csds"]

    def _cma_for_csd(label: str) -> str | None:
        mc = csd_to_metcode.get(label)
        return cma_name_by_metcode.get(mc) if mc else None

    def _geo_id(level: str, name: str, csd: str | None, cma_uid: str | None) -> str:
        if level == "Province": return f"PR:{province_code.get(name, name)}"
        if level == "CMA":      return f"CMA:{cma_uid}" if cma_uid else f"CMA:{name}"
        if level == "CSD":      return f"CSD:{csd}" if csd else f"CSD:{name}"
        return name

    fact_geos = (
        fact.select(["geo_name", "geo_level"]).unique().sort(["geo_level", "geo_name"])
    )

    rows = []
    for r in fact_geos.iter_rows(named=True):
        level, name = r["geo_level"], r["geo_name"]
        if level == "CSD":
            cma  = _cma_for_csd(name)
            csd  = csd_to_uid.get(name)
            cmau = cma_uid_by_name.get(cma) if cma else None
            province = "Ontario"
        elif level == "CMA":
            cma, csd, cmau = name, None, cma_uid_by_name.get(name)
            province = "Ontario"
        else:  # Province
            cma = csd = cmau = None
            province = name
        rows.append({
            "geo_id":    _geo_id(level, name, csd, cmau),
            "geo_name":  name,
            "geo_level": level,
            "province":  province,
            "cma":       cma,
            "csduid":    csd,
            "cma_uid":   cmau,
            "has_data":  True,
        })

    placeholder_labels: list[str] = []
    in_fact = set(fact_geos.filter(pl.col("geo_level") == "CSD")["geo_name"].to_list())
    # No CSD rows at all means the CSD level wasn't pulled, not that CMHC
    # publishes nothing for 167 municipalities -- so no placeholders.
    if add_placeholders and in_fact:
        for label in sorted(all_cma_member - in_fact):
            cma  = _cma_for_csd(label)
            csd  = csd_to_uid.get(label)
            cmau = cma_uid_by_name.get(cma) if cma else None
            rows.append({
                "geo_id": _geo_id("CSD", label, csd, cmau), "geo_name": label, "geo_level": "CSD",
                "province": "Ontario", "cma": cma, "csduid": csd, "cma_uid": cmau, "has_data": False,
            })
            placeholder_labels.append(label)

    geos_df = pl.DataFrame(rows).sort(["geo_level", "geo_name"])
    return geos_df, placeholder_labels


def _attach_geo_id(fact: pl.DataFrame, geos: pl.DataFrame) -> pl.DataFrame:
    return fact.join(
        geos.select(["geo_name", "geo_level", "geo_id"]), on=["geo_name", "geo_level"], how="left",
    )


# Casing as HMIP's CSVs publish it ("Semi-Detached", "Co-Op"), verified live
# 2026-10-02. Intended Market also carries an "Unknown" category that HMIP's
# web filter UI doesn't list.
_CATEGORY_ORDER: dict[str, list[str]] = {
    "Dwelling Type":   ["Single", "Semi-Detached", "Row", "Apartment", "All"],
    "Intended Market": ["Homeowner", "Rental", "Condo", "Co-Op", "Unknown", "All"],
}


def _build_dimension_values(fact: pl.DataFrame) -> pl.DataFrame:
    pairs = fact.filter(pl.col("dimension").is_not_null()).select(["dimension", "category"]).unique()
    rows = []
    for (dim,), group in pairs.group_by("dimension"):
        cats = set(group["category"].to_list())
        order = _CATEGORY_ORDER.get(dim, [])
        known = [c for c in order if c in cats]
        unknown = sorted(cats - set(known))
        for i, cat in enumerate(known + unknown, start=1):
            rows.append({"dimension": dim, "category": cat, "sort_order": i})
    return (
        pl.DataFrame(rows, schema={"dimension": pl.String, "category": pl.String, "sort_order": pl.Int16})
          .sort(["dimension", "sort_order"])
    )


def _apply_reliability_sentinel(fact: pl.DataFrame) -> pl.DataFrame:
    """See build_dmt_rental.py's version -- identical logic. Scss carries
    reliability far less often than Rms (it's administrative permit data, not
    a sampled survey), so 'n/a' dominates this column here."""
    return fact.with_columns(
        pl.when(~pl.col("is_suppressed") & pl.col("reliability").is_null())
          .then(pl.lit("n/a"))
          .otherwise(pl.col("reliability"))
          .alias("reliability")
    )


# Background rate of geo-year dropouts (nonzero year -> zero year) is ~2/year
# across 1990-2026 for both Completions and Absorbed Units; the worst non-gap
# year is 6. 2023 (75 Completions dropouts, 16 Absorbed Units) and 2024 (14,
# 12) are 2-12x that. 10 is a threshold with headroom on both sides, chosen
# from this data, not fitted to land on 2023/2024 specifically -- see
# docs/DATA_DISCOVERY.md 2026-10-04.
_GAP_DROPOUT_THRESHOLD = 10


def _find_reporting_gaps(fact: pl.DataFrame, metric_id: int) -> set[tuple[str, int]]:
    """(geo_id, year) cells where `metric_id`'s annual total is zero for a
    *systemic* reason -- CMHC stopped collecting for a stretch, not a real
    lull or a geo that permanently stopped. Detected on Dwelling Type 'All'
    (sufficient: every value is >= 0, so a zero annual total implies every
    row that year, in both dimensions, is zero).

    Two-stage, data-driven -- no hardcoded years:
      1. A year is a *candidate* gap year if an unusual number of geographies
         drop from nonzero to zero that year (>= _GAP_DROPOUT_THRESHOLD).
      2. A specific geo is flagged only if it's zero in every candidate year
         AND has real nonzero activity both before the earliest candidate
         year and after the latest -- this is what rules out a geo that
         simply stopped (amalgamated, wound down) rather than resumed.
    """
    annual = (
        fact.filter((pl.col("metric_id") == metric_id) & (pl.col("dimension") == "Dwelling Type") & (pl.col("category") == "All"))
            .with_columns(pl.col("period").dt.year().alias("year"))
            .group_by(["geo_id", "year"]).agg(pl.col("value").sum().alias("total"))
    )
    by_geo: dict[str, dict[int, float]] = {}
    for geo_id, year, total in annual.iter_rows():
        by_geo.setdefault(geo_id, {})[year] = total

    dropouts: dict[int, int] = {}
    for years in by_geo.values():
        for y in years:
            if y - 1 in years and years[y - 1] > 0 and years[y] == 0:
                dropouts[y] = dropouts.get(y, 0) + 1
    gap_years = {y for y, c in dropouts.items() if c >= _GAP_DROPOUT_THRESHOLD}
    if not gap_years:
        return set()

    lo, hi = min(gap_years), max(gap_years)
    out: set[tuple[str, int]] = set()
    for geo_id, years in by_geo.items():
        if any(years.get(y) != 0 for y in gap_years):
            continue
        before = any(v > 0 for y, v in years.items() if y < lo)
        after = any(v > 0 for y, v in years.items() if y > hi)
        if before and after:
            out.update((geo_id, y) for y in gap_years)
    return out


def _null_reporting_gaps(fact: pl.DataFrame, metrics_df: pl.DataFrame) -> tuple[pl.DataFrame, dict[str, int]]:
    """Null Completions/Absorbed Units cells in a systemic reporting gap
    (approved decision, see docs/DATA_DISCOVERY.md 2026-10-04): value and
    reliability -> NULL, is_suppressed -> TRUE, same shape as any other
    withheld cell. Applied to every row for the affected (geo, metric, year)
    -- both dimensions, every category -- since a zero annual 'All' total
    implies every row that year is zero.

    Deliberately NOT extended to Under Construction, which is inflated by
    the same gap (nothing is drawn off the stock when completions go
    unreported) but isn't itself a reporting failure -- nulling a number
    that was actually published would misrepresent what CMHC said. Length of
    Construction / Share Absorbed at Completion need no action: CMHC already
    publishes them suppressed (`**`) for these cells.
    """
    summary: dict[str, int] = {}
    gap_cells: list[tuple[str, int, int]] = []
    for metric_name in ("Completions", "Absorbed Units"):
        mid = int(metrics_df.filter(pl.col("metric_name") == metric_name)["metric_id"][0])
        cells = _find_reporting_gaps(fact, mid)
        summary[metric_name] = len({g for g, _ in cells})
        gap_cells.extend((g, y, mid) for g, y in cells)

    if not gap_cells:
        return fact, summary

    gaps_df = (
        pl.DataFrame(gap_cells, schema=["geo_id", "year", "metric_id"], orient="row")
          .with_columns(pl.col("metric_id").cast(pl.Int16), pl.lit(True).alias("_is_gap"))
    )
    fact = (
        fact.with_columns(pl.col("period").dt.year().alias("_year"))
            .join(gaps_df, left_on=["geo_id", "metric_id", "_year"], right_on=["geo_id", "metric_id", "year"], how="left")
            .with_columns(pl.col("_is_gap").fill_null(False))
    )
    fact = fact.with_columns(
        pl.when(pl.col("_is_gap")).then(pl.lit(None, dtype=pl.Float64)).otherwise(pl.col("value")).alias("value"),
        pl.when(pl.col("_is_gap")).then(pl.lit(None, dtype=pl.String)).otherwise(pl.col("reliability")).alias("reliability"),
        pl.when(pl.col("_is_gap")).then(True).otherwise(pl.col("is_suppressed")).alias("is_suppressed"),
    ).drop(["_year", "_is_gap"])
    return fact, summary


def _add_is_canonical(fact: pl.DataFrame, ts_table_ids: set[str]) -> pl.DataFrame:
    """See build_dmt_rental.py's version -- identical logic. Kept for schema
    parity with the rental mart: since _is_mart_table admits only each geo's
    own time series, there's one path per cell and every row is canonical
    unless the same CSV row was ingested twice."""
    key = ["metric_id", "geo_id", "period", "dimension", "category"]
    return (
        fact.with_columns(
            pl.when(pl.col("table_id").is_in(list(ts_table_ids))).then(0).otherwise(1).alias("_ts_rank")
        )
        .sort([*key, "_ts_rank", "table_id"])
        .with_columns((pl.int_range(pl.len()).over(key) == 0).alias("is_canonical"))
        .drop("_ts_rank")
    )


def _dimension_total_mismatches(fact: pl.DataFrame) -> pl.DataFrame:
    """Canonical (metric, geo, period) cells where the Dwelling Type 'All' total
    and the Intended Market 'All' total both exist but disagree. They describe the
    same population, so any gap means one table was fetched with a filter that
    narrowed it -- the 2026-10-02 bug made them differ by ~2x."""
    key = ["metric_id", "geo_id", "period"]
    totals = fact.filter(pl.col("is_canonical") & (pl.col("category") == "All") & pl.col("value").is_not_null())
    dt = totals.filter(pl.col("dimension") == "Dwelling Type").select([*key, pl.col("value").alias("dwelling_type_all")])
    im = totals.filter(pl.col("dimension") == "Intended Market").select([*key, pl.col("value").alias("intended_market_all")])
    return (
        dt.join(im, on=key, how="inner")
          .filter((pl.col("dwelling_type_all") - pl.col("intended_market_all")).abs() > 0.05)
          .sort(key)
    )


# (table_name, metric_name, dimension, dim_col, value_col)
_METRIC_TABLES = [
    ("starts_by_dwelling_type",                    "Starts",                       "Dwelling Type",   "dwelling_type",   "n_starts"),
    ("starts_by_intended_market",                  "Starts",                       "Intended Market",  "intended_market", "n_starts"),
    ("completions_by_dwelling_type",               "Completions",                  "Dwelling Type",   "dwelling_type",   "n_completions"),
    ("completions_by_intended_market",             "Completions",                  "Intended Market",  "intended_market", "n_completions"),
    ("under_construction_by_dwelling_type",        "Under Construction",          "Dwelling Type",   "dwelling_type",   "n_under_construction"),
    ("under_construction_by_intended_market",      "Under Construction",          "Intended Market",  "intended_market", "n_under_construction"),
    ("length_of_construction_by_dwelling_type",    "Length of Construction",      "Dwelling Type",   "dwelling_type",   "avg_months"),
    ("length_of_construction_by_intended_market",  "Length of Construction",      "Intended Market",  "intended_market", "avg_months"),
    ("absorbed_units_by_dwelling_type",            "Absorbed Units",              "Dwelling Type",   "dwelling_type",   "n_absorbed"),
    ("absorbed_units_by_intended_market",          "Absorbed Units",              "Intended Market",  "intended_market", "n_absorbed"),
    ("share_absorbed_at_completion_by_dwelling_type", "Share Absorbed at Completion", "Dwelling Type", "dwelling_type", "pct_absorbed_at_completion"),
    ("unabsorbed_inventory_by_dwelling_type",      "Unabsorbed Inventory",         "Dwelling Type",   "dwelling_type",   "n_unabsorbed"),
]


def _materialize_metric_tables(con: duckdb.DuckDBPyConnection) -> list[str]:
    created = []
    for table_name, metric_name, dimension, dim_col, value_col in _METRIC_TABLES:
        sql = f"""
        CREATE TABLE {table_name} AS
        SELECT
            g.geo_level, g.geo_name, g.province, g.cma,
            o.period,
            CAST(extract(year FROM o.period) AS SMALLINT) AS period_year,
            o.category AS {dim_col},
            dv.sort_order,
            o.value AS {value_col},
            o.reliability, o.is_suppressed,
            o.source_survey, o.table_id, o.updated_at
        FROM scss_observations o
        JOIN metrics      m ON o.metric_id = m.metric_id
        JOIN geographies  g ON o.geo_id    = g.geo_id
        LEFT JOIN dimension_values dv ON dv.dimension = o.dimension AND dv.category = o.category
        WHERE m.metric_name = '{metric_name}' AND o.dimension = '{dimension}' AND o.is_canonical
        """
        con.execute(sql)
        n = con.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
        if n == 0:
            con.execute(f"DROP TABLE {table_name}")
            continue
        created.append(table_name)
    return created


def main() -> None:
    print(f"Building Scss data mart -> {OUT_PATH}")
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)

    table_id_map, metrics_df = _table_id_to_metric_dimension()
    print(f"  Catalogue: {len(_METRICS)} metrics, {len(table_id_map)} table_ids mapped")

    provinces, cmas, csds = _geography_universe()
    print(f"  Geography universe: {len(provinces)} province labels, {len(cmas)} Ontario CMA labels, {len(csds)} Ontario CSD labels")

    raw = _load_parquets()
    print(f"  Loaded parquets: {len(raw):,} rows")

    fact = _normalize_geo(raw)
    fact = _assign_geo_level(fact, provinces, cmas, csds)
    print(f"  After geo-scope filter: {len(fact):,} rows")

    fact = _attach_metric_id(fact, table_id_map)
    print(f"  After metric mapping: {len(fact):,} rows")

    fact = fact.with_columns(
        (pl.col("value").is_null() & pl.col("reliability").is_null()).alias("is_suppressed")
    )
    fact = _apply_reliability_sentinel(fact)

    lookups = _canonical_geo_lookups()
    geos_df, placeholders = _build_geographies_dim(fact, lookups, add_placeholders=True)
    fact = _attach_geo_id(fact, geos_df)

    fact, gap_summary = _null_reporting_gaps(fact, metrics_df)
    if gap_summary:
        print(f"  Reporting-gap cells nulled (2026-10-04 decision): {gap_summary}")

    fact = _add_is_canonical(fact, set(table_id_map))
    n_canonical = int(fact["is_canonical"].sum())
    print(f"  Canonical rows: {n_canonical:,} of {len(fact):,} "
          f"({len(fact) - n_canonical:,} duplicate paths flagged non-canonical)")

    mismatches = _dimension_total_mismatches(fact)
    if mismatches.height:
        print(mismatches.head(20))
        raise SystemExit(
            f"  FAIL: {mismatches.height:,} (metric, geo, period) cells where the Dwelling Type "
            f"'All' total disagrees with the Intended Market 'All' total. The two must be "
            f"equal; a mismatch means a catalogue filter is narrowing one of them (see "
            f"DATA_DISCOVERY.md 2026-10-02)."
        )
    print("  Dimension-total check: Dwelling Type 'All' == Intended Market 'All' everywhere both exist")

    n_province = int((geos_df["geo_level"] == "Province").sum())
    n_cma      = int((geos_df["geo_level"] == "CMA").sum())
    n_csd_with = int(((geos_df["geo_level"] == "CSD") & geos_df["has_data"]).sum())
    n_csd_without = int(((geos_df["geo_level"] == "CSD") & ~geos_df["has_data"]).sum())
    print(f"  Geographies: {len(geos_df)} unique "
          f"({n_province} province, {n_cma} CMAs, "
          f"{n_csd_with} CSDs with data + {n_csd_without} CSD placeholders)")

    dim_vals_df = _build_dimension_values(fact)
    print(f"  Dimension values: {len(dim_vals_df)}")

    obs_df = fact.select([
        pl.col("metric_id"), pl.col("geo_id"), pl.col("period"),
        pl.col("dimension"), pl.col("category"), pl.col("value"),
        pl.col("reliability"), pl.col("is_suppressed"), pl.col("is_canonical"),
        pl.col("survey").alias("source_survey"), pl.col("table_id"), pl.col("updated_at"),
    ])

    source_newest = max((f.stat().st_mtime for f in (CLEAN_DIR / "Scss").glob("*.parquet")), default=0)
    csd_note = (
        f"{n_csd_with} Ontario CSDs with data + {n_csd_without} CMA-member CSDs with no CMHC "
        f"Scss publication (placeholder rows, no observations)"
        if n_csd_with else "no CSD level (not pulled for this build)"
    )
    coverage = (
        f"Ontario province + {n_cma} Ontario CMAs; {csd_note}. Series: Starts, Completions, "
        f"Under Construction, Length of Construction, Absorbed Units, Share Absorbed at "
        f"Completion, Unabsorbed Inventory. See DATAMART_SCSS.md."
    )
    meta_df = pl.DataFrame([{
        "built_at_utc":          datetime.now(tz=timezone.utc),
        "source_parquet_newest": datetime.fromtimestamp(source_newest, tz=timezone.utc),
        "portal_commit":         _portal_commit(),
        "n_observations":        len(obs_df),
        "n_canonical":           n_canonical,
        "n_suppressed":          int(obs_df["is_suppressed"].sum()),
        "n_province":            n_province,
        "n_cma":                 n_cma,
        "n_csd_with_data":       n_csd_with,
        "n_csd_no_data":         n_csd_without,
        "coverage_summary":      coverage,
    }])

    if OUT_PATH.exists():
        OUT_PATH.unlink()
    con = duckdb.connect(str(OUT_PATH))
    con.execute("CREATE TABLE metrics            AS SELECT * FROM metrics_df")
    con.execute("CREATE TABLE geographies        AS SELECT * FROM geos_df")
    con.execute("CREATE TABLE dimension_values   AS SELECT * FROM dim_vals_df")
    con.execute("CREATE TABLE scss_observations  AS SELECT * FROM obs_df")
    con.execute("CREATE TABLE _meta              AS SELECT * FROM meta_df")
    print(f"  Star core written: {len(obs_df):,} observations")

    created = _materialize_metric_tables(con)
    print(f"  Materialized metric tables: {len(created)}")
    for t in created:
        n = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        print(f"    {t:50s} {n:>8,} rows")

    con.close()
    size_mb = OUT_PATH.stat().st_size / 1024 / 1024
    print(f"\nDone. {OUT_PATH} ({size_mb:.1f} MB)")


if __name__ == "__main__":
    main()
