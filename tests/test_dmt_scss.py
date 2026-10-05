"""Regression tests for the Scss (starts/completions) mart build helpers.

Mirrors test_dmt_rental.py -- the dimension-ordering, reliability-sentinel,
and is_canonical helpers in build_dmt_scss.py are adapted from the same logic,
so the test shapes are deliberately parallel. See that file's docstring for
the correctness-pass rationale being guarded here.
"""

import sys
from pathlib import Path

import polars as pl

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import build_dmt_scss as bm  # noqa: E402


# --- sort_order -------------------------------------------------------------

def test_dimension_values_orders_single_first_all_last():
    fact = pl.DataFrame({
        "dimension": ["Dwelling Type"] * 5,
        "category":  ["All", "Row", "Single", "Apartment", "Semi-Detached"],
    })
    dv = bm._build_dimension_values(fact)
    order = dv.sort("sort_order")["category"].to_list()
    assert order == ["Single", "Semi-Detached", "Row", "Apartment", "All"]


def test_dimension_values_intended_market_order():
    fact = pl.DataFrame({
        "dimension": ["Intended Market"] * 4,
        "category":  ["All", "Condo", "Homeowner", "Rental"],
    })
    dv = bm._build_dimension_values(fact)
    order = dv.sort("sort_order")["category"].to_list()
    assert order == ["Homeowner", "Rental", "Condo", "All"]


def test_dimension_values_unknown_category_appended_not_dropped():
    fact = pl.DataFrame({
        "dimension": ["Dwelling Type", "Dwelling Type"],
        "category":  ["All", "Surprise New Category"],
    })
    dv = bm._build_dimension_values(fact)
    cats = dv.sort("sort_order")["category"].to_list()
    assert cats == ["All", "Surprise New Category"]


# --- reliability sentinel ----------------------------------------------------

def test_reliability_sentinel_only_touches_non_suppressed_nulls():
    fact = pl.DataFrame({
        "value":         [100.0, 200.0, None],
        "reliability":   ["a",   None,  None],
        "is_suppressed": [False, False, True],
    })
    out = bm._apply_reliability_sentinel(fact)
    assert out["reliability"].to_list() == ["a", "n/a", None]
    null_rel = out.filter(pl.col("reliability").is_null())
    assert null_rel["is_suppressed"].all()


# --- is_canonical -------------------------------------------------------------

def _obs(table_id, value, metric_id=1, geo_id="CMA:1", period="2026-08-01",
         dimension="Dwelling Type", category="All"):
    return {"metric_id": metric_id, "geo_id": geo_id, "period": period,
            "dimension": dimension, "category": category,
            "table_id": table_id, "value": value}


def test_is_canonical_keeps_exactly_one_per_logical_cell():
    """A CMA's own time-series row vs. the same CMA's latest value arriving
    via a province's Centres-breakdown listing -- the real duplicate pattern
    in this mart (see _add_is_canonical's docstring)."""
    fact = pl.DataFrame([
        _obs("1.1.1.3", 366.0),  # Centres-listing snapshot path
        _obs("1.1.1.3", 366.0),  # exact duplicate row
        _obs("1.2.1",   366.0),  # the CMA's own Historical Time Periods query
    ])
    out = bm._add_is_canonical(fact, ts_table_ids={"1.2.1"})
    assert out["is_canonical"].sum() == 1
    canon = out.filter(pl.col("is_canonical"))
    assert canon["table_id"].to_list() == ["1.2.1"]


def test_is_canonical_independent_per_cell():
    fact = pl.DataFrame([
        _obs("1.2.1",   366.0, category="All"),
        _obs("1.1.1.3", 366.0, category="All"),
        _obs("1.2.1",   183.0, category="Single"),
    ])
    out = bm._add_is_canonical(fact, ts_table_ids={"1.2.1"})
    per_cat = out.filter(pl.col("is_canonical")).group_by("category").len()
    assert set(per_cat["len"].to_list()) == {1}
    assert out["is_canonical"].sum() == 2


# --- Dwelling Type 'All' == Intended Market 'All' check -----------------------

def _total(dimension, value, period="2023-07-01", geo_id="CMA:35535", category="All"):
    return {"metric_id": 1, "geo_id": geo_id, "period": period, "dimension": dimension,
            "category": category, "value": value, "is_canonical": True}


def test_dimension_total_check_flags_the_filter_bug_shape():
    # Toronto July 2023 starts as the buggy mart had them: 977 vs 472.
    fact = pl.DataFrame([_total("Dwelling Type", 977.0), _total("Intended Market", 472.0)])
    assert bm._dimension_total_mismatches(fact).height == 1


def test_dimension_total_check_passes_when_totals_agree():
    fact = pl.DataFrame([
        _total("Dwelling Type", 1235.0), _total("Intended Market", 1235.0),
        # Non-'All' categories and one-sided cells (Share Absorbed has no Intended Market) are ignored.
        _total("Dwelling Type", 841.0, category="Apartment"),
        _total("Dwelling Type", 93.9, geo_id="CMA:35505"),
    ])
    assert bm._dimension_total_mismatches(fact).height == 0


# --- reporting-gap detection (2026-10-04 decision) ----------------------------

from datetime import date  # noqa: E402


def _annual_row(geo_id, year, value, metric_id=1, dimension="Dwelling Type", category="All"):
    return {"metric_id": metric_id, "geo_id": geo_id, "period": date(year, 1, 1),
            "dimension": dimension, "category": category, "value": value}


def _systemic_dropout_fact(n_geos=None, resumes=True, metric_id=1):
    """n_geos (default: the threshold) drop from 5 -> 0 in 2021, each with a
    normal year on both sides. `resumes=False` leaves them at 0 forever."""
    n_geos = n_geos if n_geos is not None else bm._GAP_DROPOUT_THRESHOLD
    rows = []
    for i in range(n_geos):
        geo = f"geo_{i}"
        rows.append(_annual_row(geo, 2020, 5.0, metric_id))
        rows.append(_annual_row(geo, 2021, 0.0, metric_id))
        rows.append(_annual_row(geo, 2022, 5.0 if resumes else 0.0, metric_id))
    return pl.DataFrame(rows)


def test_find_reporting_gaps_flags_a_mass_dropout_year():
    fact = _systemic_dropout_fact()
    gaps = bm._find_reporting_gaps(fact, metric_id=1)
    assert gaps == {(f"geo_{i}", 2021) for i in range(bm._GAP_DROPOUT_THRESHOLD)}


def test_find_reporting_gaps_ignores_background_rate():
    """Fewer geos than the threshold dropping in the same year isn't a
    systemic gap -- could just be unrelated small-area lulls."""
    fact = _systemic_dropout_fact(n_geos=bm._GAP_DROPOUT_THRESHOLD - 1)
    assert bm._find_reporting_gaps(fact, metric_id=1) == set()


def test_find_reporting_gaps_flags_even_without_after_evidence():
    """2026-10-05 redesign: "after" evidence is NOT required. A geo that was
    active for years, then went to exactly zero in a mass-dropout year and
    (in this snapshot) hasn't recovered, is still flagged -- real Ontario
    cases (Erin, Penetanguishene) hadn't recovered as of the 2026-10 pull,
    and requiring "after" excluded them even though dozens of unrelated
    geos went to zero in the exact same year."""
    fact = pl.concat([
        _systemic_dropout_fact(n_geos=bm._GAP_DROPOUT_THRESHOLD),
        _systemic_dropout_fact(n_geos=1, resumes=False).with_columns(
            pl.col("geo_id").str.replace("geo_0", "geo_never_resumes")
        ),
    ])
    gaps = bm._find_reporting_gaps(fact, metric_id=1)
    assert ("geo_never_resumes", 2021) in gaps
    assert ("geo_0", 2021) in gaps


def test_find_reporting_gaps_excludes_a_geo_with_no_before_evidence():
    """A geo whose *first ever* data point falls inside a gap year has
    nothing to compare against, so it's excluded -- real case: Essa, first
    tracked exactly 2023, zero completions 2023-24, resumes 2025. Plausibly
    just a new area whose first completions lag its first starts by the
    construction period, not evidence of the gap."""
    fact = pl.concat([
        _systemic_dropout_fact(n_geos=bm._GAP_DROPOUT_THRESHOLD),
        pl.DataFrame([_annual_row("geo_new", 2021, 0.0), _annual_row("geo_new", 2022, 5.0)]),
    ])
    assert ("geo_new", 2021) not in bm._find_reporting_gaps(fact, metric_id=1)


def test_find_reporting_gaps_flags_years_independently_per_geo():
    """Real case: Kincardine had a real-looking 2023 (one stray nonzero
    quarter summing to a plausible annual figure) but a clean zero 2024;
    Lambton Shores the same shape. Each candidate year is judged on its own
    per geo -- a geo can be flagged for one gap year and not another."""
    fact = pl.concat([
        _systemic_dropout_fact(n_geos=bm._GAP_DROPOUT_THRESHOLD),  # makes 2021 a candidate year
        _systemic_dropout_fact(n_geos=bm._GAP_DROPOUT_THRESHOLD, metric_id=1).with_columns(
            pl.col("geo_id").str.replace_all("geo_", "geo2_")
        ).filter(pl.col("period") != date(2021, 1, 1)),  # drop the clean-zero 2021 rows...
    ])
    partial = pl.DataFrame([_annual_row("geo2_0", 2021, 3.0)])  # ...replace with a stray nonzero
    fact = pl.concat([fact, partial])
    gaps = bm._find_reporting_gaps(fact, metric_id=1)
    assert ("geo2_0", 2021) not in gaps  # real-looking year, not flagged
    assert ("geo_0", 2021) in gaps       # the clean-zero geos still are


def test_find_reporting_gaps_is_per_metric():
    fact = _systemic_dropout_fact(metric_id=1)
    assert bm._find_reporting_gaps(fact, metric_id=2) == set()


def _fact_with_defaults(rows):
    return pl.DataFrame(rows).with_columns(
        pl.lit(None, dtype=pl.String).alias("reliability"),
        pl.lit(False).alias("is_suppressed"),
        pl.lit(False).alias("is_mart_corrected"),
    )


def test_null_reporting_gaps_nulls_every_dimension_and_category():
    """A flagged (geo, year) cell gets every row for that metric nulled --
    not just the Dwelling Type 'All' row used to detect it -- and is marked
    is_mart_corrected so it's distinguishable from real CMHC `**`."""
    base = _systemic_dropout_fact()  # metric_id=1, Dwelling Type / All
    extra_rows = [
        _annual_row("geo_0", 2021, 0.0, metric_id=1, dimension="Dwelling Type", category="Apartment"),
        _annual_row("geo_0", 2021, 0.0, metric_id=1, dimension="Intended Market", category="Rental"),
        _annual_row("geo_0", 2021, 99.0, metric_id=2, dimension="Dwelling Type", category="All"),  # untouched metric
    ]
    fact = _fact_with_defaults(base.to_dicts() + extra_rows)
    metrics_df = pl.DataFrame({"metric_id": [1, 2, 3], "metric_name": ["Completions", "Absorbed Units", "Length of Construction"]})
    out, summary = bm._null_reporting_gaps(fact, metrics_df)

    assert summary["Completions"] == bm._GAP_DROPOUT_THRESHOLD
    assert summary["Absorbed Units"] == 0
    gap_rows = out.filter((pl.col("geo_id") == "geo_0") & (pl.col("period") == date(2021, 1, 1)) & (pl.col("metric_id") == 1))
    assert gap_rows.height == 3  # the two extra rows plus the base annual row
    assert gap_rows["value"].is_null().all()
    assert gap_rows["reliability"].is_null().all()
    assert gap_rows["is_suppressed"].all()
    assert gap_rows["is_mart_corrected"].all()

    # Untouched: a different metric, and a different year for the same geo.
    other_metric = out.filter((pl.col("geo_id") == "geo_0") & (pl.col("metric_id") == 2))
    assert other_metric["value"].to_list() == [99.0]
    assert not other_metric["is_mart_corrected"].any()
    other_year = out.filter((pl.col("geo_id") == "geo_0") & (pl.col("period") == date(2020, 1, 1)))
    assert other_year["value"].to_list() == [5.0]


# --- corrupted-zero-year detection (Length of Construction, 2026-10-05) -------

def test_find_corrupted_zero_years_flags_an_implausible_zero_rate():
    """1 month can't be 0 months of construction; a year where that reading
    dominates (unlike the ~1% background rate of a real metric) is corrupt."""
    rows = [{"metric_id": 4, "value": 0.0 if month <= 10 else 6.0} for month in range(1, 13)]
    rows += [{"metric_id": 4, "value": 6.0} for _ in range(12)]  # a clean comparison year
    fact = pl.DataFrame(rows).with_columns(
        pl.Series("period", [date(2020, m, 1) for m in range(1, 13)] + [date(2021, m, 1) for m in range(1, 13)])
    )
    assert bm._find_corrupted_zero_years(fact, metric_id=4) == {2020}


def test_find_corrupted_zero_years_ignores_a_normal_background_rate():
    rows = [{"metric_id": 4, "value": 0.0 if m == 1 else 6.0, "period": date(2020, m, 1)} for m in range(1, 13)]
    fact = pl.DataFrame(rows)
    assert bm._find_corrupted_zero_years(fact, metric_id=4) == set()


# --- lifetime-unsurveyed geographies (Absorbed/Unabsorbed, 2026-10-05) --------

def test_drop_unsurveyed_geos_drops_a_geo_that_is_always_zero():
    always_zero = [_annual_row("geo_never_surveyed", y, 0.0, metric_id=2) for y in (2020, 2021, 2022)]
    real_geo = [_annual_row("geo_real", y, 10.0, metric_id=2) for y in (2020, 2021, 2022)]
    fact = pl.DataFrame(always_zero + real_geo)
    metrics_df = pl.DataFrame({"metric_id": [2, 7], "metric_name": ["Absorbed Units", "Unabsorbed Inventory"]})
    out, summary = bm._drop_unsurveyed_geos(fact, metrics_df)

    assert summary["Absorbed Units"] == 1
    assert "geo_never_surveyed" not in out["geo_id"].to_list()
    assert "geo_real" in out["geo_id"].to_list()


def test_drop_unsurveyed_geos_leaves_a_temporary_gap_alone():
    """A geo that's zero for a stretch but has real nonzero elsewhere is a
    reporting gap (_find_reporting_gaps' job), not lifetime-unsurveyed."""
    rows = [_annual_row("geo_gap", y, 10.0 if y != 2023 else 0.0, metric_id=2) for y in (2022, 2023, 2024)]
    fact = pl.DataFrame(rows)
    metrics_df = pl.DataFrame({"metric_id": [2, 7], "metric_name": ["Absorbed Units", "Unabsorbed Inventory"]})
    out, summary = bm._drop_unsurveyed_geos(fact, metrics_df)
    assert summary["Absorbed Units"] == 0
    assert out.height == fact.height


# --- geo_level assignment ----------------------------------------------------

def test_assign_geo_level_drops_out_of_scope_geographies():
    df = pl.DataFrame({
        "geography": ["Canada", "Quebec", "Ontario", "Ottawa", "Montréal"],
        "sub_geography": [None] * 5,
        "survey": ["Scss"] * 5,
        "table_id": ["1.2.1"] * 5,
    })
    df = bm._normalize_geo(df)
    out = bm._assign_geo_level(df, provinces={"Ontario"}, cmas={"Ottawa"}, csds=set())
    levels = dict(zip(out["geo_name"].to_list(), out["geo_level"].to_list()))
    # Canada, other provinces and non-Ontario CMAs are dropped, not kept with a null level.
    assert levels == {"Ontario": "Province", "Ottawa": "CMA"}
