"""Tests for odoo_mcp/tools/price_index.py."""

from __future__ import annotations

from datetime import date

import pytest

from odoo_mcp import server
from odoo_mcp.tools import price_index
from odoo_mcp.tools.price_index import run
from tests.test_listing_history_tool import FakeConn

MODEL_A = [1, "Model A"]
MODEL_B = [2, "Model B"]
Q1 = "2025-02-01 00:00:00"
Q2 = "2025-05-01 00:00:00"
Q1_NEXT_YEAR = "2026-02-01 00:00:00"


@pytest.fixture(autouse=True)
def _fixed_today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(price_index, "_today", lambda: date(2026, 12, 31))


def _listing(listing_id: int, **overrides: object) -> dict:
    row: dict = {
        "id": listing_id,
        "x_url": f"https://reverb.com/item/{listing_id}-guitar",
        "x_published_at": Q1,
        "x_price": 1000.0,
        "x_currency_id": [3, "CAD"],
        "x_model_id": MODEL_A,
        "create_date": "2025-02-01 10:00:00",
    }
    row.update(overrides)
    return row


def _listings(count: int, first_id: int = 1, **overrides: object) -> list[dict]:
    return [_listing(first_id + i, **overrides) for i in range(count)]


def _conn(listings: list[dict]) -> FakeConn:
    return FakeConn(listings, models=[{"id": 1}, {"id": 2}])


def _table(output: str) -> dict[str, list[str]]:
    """Return the table rows as ``{period: remaining cells}``, in output order."""
    rows = [line for line in output.splitlines() if line.startswith("| 20")]
    cells = [[cell.strip() for cell in line.strip("|").split("|")] for line in rows]
    return {row[0]: row[1:] for row in cells}


# ---------------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------------


def test_mix_change_alone_leaves_index_at_100() -> None:
    rows = [
        *_listings(9, 1, x_model_id=MODEL_A, x_price=1000.0, x_published_at=Q1),
        *_listings(3, 11, x_model_id=MODEL_B, x_price=5000.0, x_published_at=Q1),
        *_listings(3, 21, x_model_id=MODEL_A, x_price=1000.0, x_published_at=Q2),
        *_listings(9, 31, x_model_id=MODEL_B, x_price=5000.0, x_published_at=Q2),
    ]
    table = _table(run(_conn(rows)))
    assert {period: cells[0] for period, cells in table.items()} == {
        "2025-T1 (fragile)": "100.0",
        "2025-T2 (fragile)": "100.0",
    }


def test_real_drop_is_measured_against_model_median() -> None:
    rows = [
        *_listings(4, 1, x_price=900.0, x_published_at=Q2),
        *_listings(4, 11, x_price=1000.0, x_published_at=Q1),
    ]
    table = _table(run(_conn(rows)))
    assert [(period, cells[0]) for period, cells in table.items()] == [
        ("2025-T1 (fragile)", "105.3"),
        ("2025-T2 (fragile)", "94.7"),
    ]


def test_group_by_month_labels() -> None:
    output = run(_conn(_listings(8)), group_by="month")
    assert output.startswith("# Price Index: Guitar, par mois")
    assert list(_table(output)) == ["2025-02 (fragile)"]


def test_year_over_year_uses_same_period_last_year() -> None:
    rows = [
        *_listings(4, 1, x_price=1000.0, x_published_at=Q1),
        *_listings(4, 11, x_price=900.0, x_published_at=Q1_NEXT_YEAR),
    ]
    table = _table(run(_conn(rows)))
    assert table["2026-T1 (fragile)"][1] == "-10.0 %"


def test_year_over_year_is_empty_when_last_year_is_missing() -> None:
    rows = [
        *_listings(4, 1, x_published_at=Q2),
        *_listings(4, 11, x_published_at=Q1_NEXT_YEAR),
    ]
    assert [cells[1] for cells in _table(run(_conn(rows))).values()] == ["", ""]


def test_count_models_and_dominant_model_columns() -> None:
    rows = [*_listings(24, 1, x_model_id=MODEL_A), *_listings(8, 101, x_model_id=MODEL_B)]
    assert _table(run(_conn(rows))) == {"2025-T1": ["100.0", "", "32", "2", "Model A (75 %)"]}


@pytest.mark.parametrize(
    "count, published_at, expected",
    [
        pytest.param(29, Q1, "2025-T1 (fragile)", id="under-30-is-fragile"),
        pytest.param(30, Q1, "2025-T1", id="30-is-not-fragile"),
        pytest.param(30, "2026-12-01 00:00:00", "2026-T4 (en cours)", id="current"),
        pytest.param(8, "2026-12-01 00:00:00", "2026-T4 (en cours) (fragile)", id="both"),
    ],
)
def test_period_markers(count: int, published_at: str, expected: str) -> None:
    assert list(_table(run(_conn(_listings(count, x_published_at=published_at))))) == [expected]


# ---------------------------------------------------------------------------
# Exclusions
# ---------------------------------------------------------------------------


def test_model_needs_min_listings() -> None:
    rows = [*_listings(7, 1, x_model_id=MODEL_A), *_listings(8, 11, x_model_id=MODEL_B)]
    output = run(_conn(rows))
    assert "8 annonces, 1 modèle (min. 8 annonces par modèle)" in output
    assert "7 de modèles trop rares" in output


def test_threshold_applies_after_deduplication() -> None:
    duplicate = _listing(99, x_url="https://reverb.com/item/1-new-slug")
    output = run(_conn([*_listings(7), duplicate]))
    assert "Aucun modèle retenu" in output
    assert "1 doublon," in output
    assert "min_listings" in output


def test_threshold_applies_after_max_lag_days() -> None:
    late = _listing(99, create_date="2026-02-01 00:00:00")
    output = run(_conn([*_listings(7), late]), max_lag_days=30)
    assert "Aucun modèle retenu" in output
    assert "1 saisie trop tard" in output


@pytest.mark.parametrize(
    "create_date, max_lag_days, kept",
    [
        pytest.param("2025-03-03 23:00:00", 30, 8, id="30-days-kept"),
        pytest.param("2025-03-04 00:00:00", 30, 7, id="31-days-excluded"),
        pytest.param("2025-01-01 00:00:00", 30, 8, id="negative-lag-kept"),
        pytest.param("2025-02-02 00:00:00", 0, 7, id="zero-is-not-ignored"),
        pytest.param("2026-12-01 00:00:00", None, 8, id="none-means-no-filter"),
    ],
)
def test_max_lag_days(create_date: str, max_lag_days: int | None, kept: int) -> None:
    rows = [*_listings(7), _listing(99, create_date=create_date)]
    output = run(_conn(rows), max_lag_days=max_lag_days, min_listings=2)
    assert f"\n{kept} annonces, 1 modèle" in output


def test_unusable_listings_are_counted_separately() -> None:
    rows = [
        *_listings(8),
        _listing(20, x_published_at=False),
        *_listings(2, 30, x_price=0.0),
        *_listings(3, 40, x_currency_id=[1, "USD"]),
        *_listings(4, 50, x_model_id=False),
    ]
    output = run(_conn(rows), model_type="")
    assert (
        "Écartées : 1 sans date, 2 sans prix, 3 hors CAD, 4 sans modèle, 0 doublon, "
        "0 de modèles trop rares"
    ) in output
    assert "\n8 annonces, 1 modèle" in output


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "is_available, expected",
    [
        pytest.param(False, [("x_is_available", "=", False)], id="false-is-not-ignored"),
        pytest.param(True, [("x_is_available", "=", True)], id="true"),
        pytest.param(None, [], id="none-means-no-filter"),
    ],
)
def test_is_available_domain(is_available: bool | None, expected: list) -> None:
    conn = _conn(_listings(8))
    run(conn, is_available=is_available)
    domain = conn.listing_calls[0]["domain"]
    assert [term for term in domain if term[0] == "x_is_available"] == expected


def test_default_domain_keeps_undated_listings_so_they_can_be_counted() -> None:
    conn = _conn(_listings(8))
    run(conn)
    assert conn.listing_calls[0]["domain"] == [
        ("x_active", "=", True),
        ("x_gear_id", "=", False),
        ("x_model_id", "in", [1, 2]),
        "|",
        ("x_published_at", "=", False),
        ("x_published_at", ">=", "2025-01-01 00:00:00"),
    ]


def test_both_date_bounds_domain() -> None:
    conn = _conn(_listings(8))
    run(conn, published_after="2025-04-01", published_before="2026-01-01")
    assert conn.listing_calls[0]["domain"][-5:] == [
        "|",
        ("x_published_at", "=", False),
        "&",
        ("x_published_at", ">=", "2025-04-01 00:00:00"),
        ("x_published_at", "<", "2026-01-01 00:00:00"),
    ]


def test_no_date_bound_and_no_model_filter_domain() -> None:
    conn = _conn(_listings(8))
    run(conn, model_type="", published_after="", exclude_own=False, include_archived=True)
    assert conn.listing_calls[0]["domain"] == [("x_active", "in", [True, False])]
    assert conn.model_calls == []


def test_type_query_and_brand_resolve_models() -> None:
    conn = _conn(_listings(8))
    run(conn, model_type="Pedal", query="Klon", brand="Wampler", model_id=2)
    assert conn.model_calls[0]["domain"] == [
        ("x_studio_model_type", "=ilike", "Pedal"),
        ("x_name", "ilike", "Klon"),
        ("x_studio_partner_id", "ilike", "Wampler"),
    ]
    domain = conn.listing_calls[0]["domain"]
    assert ("x_model_id", "in", [1, 2]) in domain
    assert ("x_model_id", "=", 2) in domain


def test_reads_only_light_fields() -> None:
    conn = _conn(_listings(8))
    run(conn)
    assert set(conn.listing_calls[0]["fields"]) == {
        "id",
        "x_price",
        "x_currency_id",
        "x_published_at",
        "x_url",
        "x_model_id",
        "create_date",
    }


def test_reads_every_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(price_index, "BATCH_SIZE", 3)
    conn = _conn(_listings(8))
    assert "\n8 annonces, 1 modèle" in run(conn)
    assert [call["limit"] for call in conn.listing_calls] == [3, 3, 3]


@pytest.mark.parametrize(
    "listings, models",
    [
        pytest.param(_listings(8), [], id="no-matching-model"),
        pytest.param([], [{"id": 1}], id="no-listing"),
    ],
)
def test_no_result_reports_filters(listings: list[dict], models: list[dict]) -> None:
    output = run(FakeConn(listings, models), brand="Nope")
    assert "Aucune annonce trouvée" in output
    assert "model_type=Guitar" in output
    assert "brand=Nope" in output


# ---------------------------------------------------------------------------
# Validation, notes and registration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs, name",
    [
        pytest.param({"group_by": "none"}, "group_by", id="group-by"),
        pytest.param({"published_after": "2025-1-1"}, "published_after", id="after"),
        pytest.param({"published_before": "hier"}, "published_before", id="before"),
        pytest.param({"min_listings": 1}, "min_listings", id="min-listings"),
        pytest.param({"max_lag_days": -1}, "max_lag_days", id="max-lag-days"),
    ],
)
def test_invalid_argument_returns_readable_error(kwargs: dict, name: str) -> None:
    conn = _conn(_listings(8))
    output = run(conn, **kwargs)
    assert output.startswith(f"Erreur : `{name}` invalide")
    assert conn.listing_calls == []


@pytest.mark.parametrize(
    "max_lag_days, warned",
    [pytest.param(None, True, id="without-lag"), pytest.param(0, False, id="with-lag")],
)
def test_closing_notes(max_lag_days: int | None, warned: bool) -> None:
    rows = _listings(8, create_date="2025-02-01 00:00:00")
    output = run(_conn(rows), max_lag_days=max_lag_days)
    assert (
        "Prix demandés, pas prix de vente. 100 = médiane du modèle sur la fenêtre choisie. "
        "Neuf et occasion mélangés, sans correction du taux de change."
    ) in output
    assert "ne sont pas comparables" in output
    assert ("peuvent gonfler les anciennes périodes" in output) is warned


def test_server_tool_forwards_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _conn(_listings(3))
    monkeypatch.setattr(server, "get_connection_from_env", lambda: conn)
    output = server.price_index(
        model_type="Amp", is_available=False, min_listings=3, max_lag_days=5, group_by="month"
    )
    assert output.startswith("# Price Index: Amp, par mois")
    assert ("x_is_available", "=", False) in conn.listing_calls[0]["domain"]
