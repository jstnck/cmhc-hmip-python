"""Build the Starts/Completions/Under Construction (Scss) data mart.

Reads Scss parquets from data/clean/, tags geo_level (Canada/Province/CMA/CSD),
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

# Canada-level Historical Time Periods tables come in population-threshold
# variants (10k+ centres, 50k+ centres, Census Metro areas only) alongside the
# true national total ("All"). Only "All" represents an actual Canada-wide
# figure; the others are a different cut, not a duplicate of the same cell, so
# mixing them into one canonical row per (metric, geo, period, dimension,
# category) would silently discard real data. We exclude them from the mart
# rather than fake a "Canada" row that isn't CMHC's "Canada" row. Under
# Construction has no "All" variant at all (CMHC publishes it only as 10k/50k/
# Metro buckets) -- see docs/DATAMART_SCSS.md "Known limits".
_EXCLUDED_CANADA_BUCKETS = {"10k", "50k", "Metro"}

# Map catalogue Breakdown labels to the analyst-facing geo_level vocabulary.
# Default/All geo_filter Historical Time Periods tables return the geography's
# own series; Provinces/Centres/Census Subdivision are snapshot *listings* of
# the geo's children, queried incidentally while pulling the parent geo and
# deduplicated away by is_canonical (see _add_is_canonical).
_BREAKDOWN_TO_GEO_LEVEL = {
    "Provinces": "Province",
    "Centres": "CMA",
    "Census Subdivision": "CSD",
}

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
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=PROJECT_ROOT, capture_output=True, text=True, check=True,
        ).stdout.strip()
    except Exception:
        return "unknown"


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
        if t.survey != "Scss":
            continue
        mid = by_series.get(t.series)
        if mid is not None and t.geo_filter not in _EXCLUDED_CANADA_BUCKETS:
            table_ids_per_metric[mid].add(t.table_id)
    metrics_df = metrics_df.with_columns(
        pl.col("metric_id").map_elements(
            lambda i: ", ".join(sorted(table_ids_per_metric[i])),
            return_dtype=pl.String,
        ).alias("source_table_ids")
    )
    return metrics_df, by_series


def _table_id_to_metric_dimension() -> tuple[dict[str, tuple[int, str | None]], pl.DataFrame]:
    """Build {table_id: (metric_id, dimension)} from the catalogue.

    Excludes the Canada population-threshold bucket variants (see
    _EXCLUDED_CANADA_BUCKETS) -- those table_ids are simply never mapped, so
    rows fetched for them get dropped at _attach_metric_id, same mechanism
    the rental mart uses to drop Summary Statistics (2.1.31).
    """
    metrics_df, by_series = _build_metric_lookup()
    out: dict[str, tuple[int, str | None]] = {}
    for t in CATALOGUE:
        if t.survey != "Scss" or t.geo_filter in _EXCLUDED_CANADA_BUCKETS:
            continue
        mid = by_series.get(t.series)
        if mid is None:
            continue
        out[t.table_id] = (mid, t.dimension)
    return out, metrics_df


def _geography_universe() -> tuple[set[str], set[str], set[str]]:
    """Return (province_labels, ontario_cma_labels, ontario_csd_labels).

    CMA/CSD are Ontario-only, mirroring the rental mart and pull_cmas.py's
    `--province Ontario` / pull_csds.py's CMA-member default -- the actual
    scope this mart's data was pulled at. Canada is handled separately (a
    single literal "Canada" match, no lookup needed).
    """
    data_dir = Path(__file__).parent.parent / "src" / "cmhc" / "data"

    province_labels = set(PROVINCES.keys())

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

    Rows that don't match are out-of-scope geographies incidentally returned
    by a listing breakdown -- non-Ontario CMAs from the Canada-wide "Centres"
    snapshot, or Survey Zones/Neighbourhoods/Census Tracts pulled alongside a
    CMA-member CSD (HMIP doesn't let us ask for a CSD's own series without
    also getting its parent CMA's sub-geographies). See DATAMART_SCSS.md
    "What's NOT in the file".
    """
    return (
        df.with_columns(
            pl.col("geo_name").str.replace_all("/", "-").alias("_geo_name_norm")
        )
        .with_columns(
            pl.when(pl.col("_geo_name_norm") == "Canada")
              .then(pl.lit("Canada"))
              .when(pl.col("_geo_name_norm").is_in(list(provinces)))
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


def _normalize_canada_total_category(df: pl.DataFrame) -> pl.DataFrame:
    """The Canada 'All centres' tables (5.7.2 Starts, 5.11.2 Completions) label
    their Dwelling Type total 'Total', not 'All' like every other geography in
    this mart. Normalize so `dwelling_type = 'All'` works uniformly -- verified
    live against data/raw/Scss/5.7.2 and 5.11.2, 2026-10-02."""
    return df.with_columns(
        pl.when((pl.col("dimension") == "Dwelling Type") & (pl.col("category") == "Total"))
          .then(pl.lit("All"))
          .otherwise(pl.col("category"))
          .alias("category")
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
        if level == "Canada":   return "CA"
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
        elif level == "Province":
            cma = csd = cmau = None
            province = name
        else:  # Canada
            cma = csd = cmau = province = None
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
    if add_placeholders:
        in_fact = set(fact_geos.filter(pl.col("geo_level") == "CSD")["geo_name"].to_list())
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


# Actual casing as published by HMIP (verified live against Ottawa CMA +
# Ontario province CSVs, 2026-10-02) -- NOT the catalogue's filter-list
# casing, which differs ("Semi-detached" in the filter vs "Semi-Detached" in
# the response; "Co-op" in the filter vs "Co-Op" in the response).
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


def _add_is_canonical(fact: pl.DataFrame, ts_table_ids: set[str]) -> pl.DataFrame:
    """See build_dmt_rental.py's version -- identical logic. Here the
    duplicate paths are a geo's own Historical Time Periods query vs. a
    listing table incidentally returned while pulling its parent (Canada's
    Centres listing duplicates a CMA's own series; a CMA-member CSD's Census
    Subdivision listing duplicates a sibling CSD's own series)."""
    key = ["metric_id", "geo_id", "period", "dimension", "category"]
    return (
        fact.with_columns(
            pl.when(pl.col("table_id").is_in(list(ts_table_ids))).then(0).otherwise(1).alias("_ts_rank")
        )
        .sort([*key, "_ts_rank", "table_id"])
        .with_columns((pl.int_range(pl.len()).over(key) == 0).alias("is_canonical"))
        .drop("_ts_rank")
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
    print(f"  Geography universe: 13 provinces, {len(cmas)} Ontario CMA labels, {len(csds)} Ontario CSD labels")

    raw = _load_parquets()
    print(f"  Loaded parquets: {len(raw):,} rows")

    fact = _normalize_geo(raw)
    fact = _assign_geo_level(fact, provinces, cmas, csds)
    print(f"  After geo-scope filter: {len(fact):,} rows")

    fact = _attach_metric_id(fact, table_id_map)
    print(f"  After metric mapping: {len(fact):,} rows")

    fact = _normalize_canada_total_category(fact)

    fact = fact.with_columns(
        (pl.col("value").is_null() & pl.col("reliability").is_null()).alias("is_suppressed")
    )
    fact = _apply_reliability_sentinel(fact)

    lookups = _canonical_geo_lookups()
    geos_df, placeholders = _build_geographies_dim(fact, lookups, add_placeholders=True)
    fact = _attach_geo_id(fact, geos_df)

    ts_table_ids = {tid for tid, _ in table_id_map.items()
                    if any(t.table_id == tid and t.breakdown == "Historical Time Periods" for t in CATALOGUE)}
    fact = _add_is_canonical(fact, ts_table_ids)
    n_canonical = int(fact["is_canonical"].sum())
    print(f"  Canonical rows: {n_canonical:,} of {len(fact):,} "
          f"({len(fact) - n_canonical:,} duplicate paths flagged non-canonical)")

    n_canada   = int((geos_df["geo_level"] == "Canada").sum())
    n_province = int((geos_df["geo_level"] == "Province").sum())
    n_cma      = int((geos_df["geo_level"] == "CMA").sum())
    n_csd_with = int(((geos_df["geo_level"] == "CSD") & geos_df["has_data"]).sum())
    n_csd_without = int(((geos_df["geo_level"] == "CSD") & ~geos_df["has_data"]).sum())
    print(f"  Geographies: {len(geos_df)} unique "
          f"({n_canada} Canada, {n_province} provinces, {n_cma} CMAs, "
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
    coverage = (
        f"Canada (national total where CMHC publishes one) + 13 provinces/territories + "
        f"{n_cma} Ontario CMAs + {n_csd_with} Ontario CSDs with data + {n_csd_without} Ontario "
        f"CMA-member CSDs with no CMHC Scss publication (placeholder rows, no observations). "
        f"Series: Starts, Completions, Under Construction, Length of Construction, Absorbed "
        f"Units, Share Absorbed at Completion, Unabsorbed Inventory. CMA/CSD scope is Ontario "
        f"only; see DATAMART_SCSS.md for why."
    )
    meta_df = pl.DataFrame([{
        "built_at_utc":          datetime.now(tz=timezone.utc),
        "source_parquet_newest": datetime.fromtimestamp(source_newest, tz=timezone.utc),
        "portal_commit":         _portal_commit(),
        "n_observations":        len(obs_df),
        "n_canonical":           n_canonical,
        "n_suppressed":          int(obs_df["is_suppressed"].sum()),
        "n_canada":              n_canada,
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
