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


# --- Canada 'Total' -> 'All' normalization -----------------------------------

def test_normalize_canada_total_category_only_touches_dwelling_type_total():
    df = pl.DataFrame({
        "dimension": ["Dwelling Type", "Dwelling Type", "Intended Market"],
        "category":  ["Total", "Single", "Total"],
    })
    out = bm._normalize_canada_total_category(df)
    assert out["category"].to_list() == ["All", "Single", "Total"]


# --- geo_level assignment ----------------------------------------------------

def test_assign_geo_level_matches_canada_literally():
    df = pl.DataFrame({
        "geography": ["Canada", "Ontario", "Ottawa", "Unmatched Place"],
        "sub_geography": [None, None, None, None],
        "survey": ["Scss"] * 4,
        "table_id": ["1.2.1"] * 4,
    })
    df = bm._normalize_geo(df)
    out = bm._assign_geo_level(df, provinces={"Ontario"}, cmas={"Ottawa"}, csds=set())
    levels = dict(zip(out["geo_name"].to_list(), out["geo_level"].to_list()))
    assert levels == {"Canada": "Canada", "Ontario": "Province", "Ottawa": "CMA"}
    # The unmatched geography (e.g. a non-Ontario CMA from an incidental
    # Canada-wide listing) is dropped, not kept with a null level.
    assert "Unmatched Place" not in out["geo_name"].to_list()
