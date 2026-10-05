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


def test_find_reporting_gaps_excludes_geos_that_never_resume():
    """A mass dropout year is still detected (other geos resume), but a geo
    that stays at zero afterward looks like it stopped for good, not a
    reporting gap -- it's excluded even though its own year is flagged."""
    fact = pl.concat([
        _systemic_dropout_fact(n_geos=bm._GAP_DROPOUT_THRESHOLD),
        _systemic_dropout_fact(n_geos=1, resumes=False).with_columns(
            pl.col("geo_id").str.replace("geo_0", "geo_never_resumes")
        ),
    ])
    gaps = bm._find_reporting_gaps(fact, metric_id=1)
    assert ("geo_never_resumes", 2021) not in gaps
    assert ("geo_0", 2021) in gaps


def test_find_reporting_gaps_is_per_metric():
    fact = _systemic_dropout_fact(metric_id=1)
    assert bm._find_reporting_gaps(fact, metric_id=2) == set()


def test_null_reporting_gaps_nulls_every_dimension_and_category():
    """A flagged (geo, year) cell gets every row for that metric nulled --
    not just the Dwelling Type 'All' row used to detect it."""
    base = _systemic_dropout_fact()  # metric_id=1, Dwelling Type / All
    extra_rows = [
        _annual_row("geo_0", 2021, 0.0, metric_id=1, dimension="Dwelling Type", category="Apartment"),
        _annual_row("geo_0", 2021, 0.0, metric_id=1, dimension="Intended Market", category="Rental"),
        _annual_row("geo_0", 2021, 99.0, metric_id=2, dimension="Dwelling Type", category="All"),  # untouched metric
    ]
    fact = pl.concat([base, pl.DataFrame(extra_rows)]).with_columns(
        pl.lit(None, dtype=pl.String).alias("reliability"),
        pl.lit(False).alias("is_suppressed"),
    )
    metrics_df = pl.DataFrame({"metric_id": [1, 2], "metric_name": ["Completions", "Absorbed Units"]})
    out, summary = bm._null_reporting_gaps(fact, metrics_df)

    assert summary == {"Completions": bm._GAP_DROPOUT_THRESHOLD, "Absorbed Units": 0}
    gap_rows = out.filter((pl.col("geo_id") == "geo_0") & (pl.col("period") == date(2021, 1, 1)) & (pl.col("metric_id") == 1))
    assert gap_rows.height == 3  # the two extra rows plus the base annual row
    assert gap_rows["value"].is_null().all()
    assert gap_rows["reliability"].is_null().all()
    assert gap_rows["is_suppressed"].all()

    # Untouched: a different metric, and a different year for the same geo.
    other_metric = out.filter((pl.col("geo_id") == "geo_0") & (pl.col("metric_id") == 2))
    assert other_metric["value"].to_list() == [99.0]
    other_year = out.filter((pl.col("geo_id") == "geo_0") & (pl.col("period") == date(2020, 1, 1)))
    assert other_year["value"].to_list() == [5.0]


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
