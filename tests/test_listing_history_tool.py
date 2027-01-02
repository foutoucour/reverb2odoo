"""Tests for odoo_mcp/tools/listing_history.py."""

from __future__ import annotations

from typing import Any

import pytest

from odoo_mcp.tools import listing_history
from odoo_mcp.tools.listing_history import dedup_key, period_label, run


class FakeProxy:
    """Stand-in for an odoolib model proxy: records calls and honours paging."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.calls: list[dict[str, Any]] = []

    def search_read(
        self,
        domain: list,
        fields: list[str],
        offset: int = 0,
        limit: int | None = None,
        order: str = "",
    ) -> list[dict]:
        self.calls.append({"domain": domain, "fields": fields, "limit": limit, "order": order})
        end = None if limit is None else offset + limit
        return self.rows[offset:end]


class FakeConn:
    """Stand-in for an odoolib connection serving ``x_listing`` and ``x_models``."""

    def __init__(self, listings: list[dict] | None = None, models: list[dict] | None = None):
        self.proxies = {
            "x_listing": FakeProxy(listings or []),
            "x_models": FakeProxy(models or []),
        }

    def get_model(self, name: str) -> FakeProxy:
        return self.proxies[name]

    @property
    def listing_calls(self) -> list[dict[str, Any]]:
        return self.proxies["x_listing"].calls

    @property
    def model_calls(self) -> list[dict[str, Any]]:
        return self.proxies["x_models"].calls


def _listing(listing_id: int, **overrides: object) -> dict:
    row: dict = {
        "id": listing_id,
        "x_url": f"https://reverb.com/item/{listing_id}-guitar",
        "x_platform": "reverb",
        "x_status": "watching",
        "x_condition": "excellent",
        "x_published_at": "2026-08-01 00:00:00",
        "x_price": 1000.0,
        "x_shipping": 250.0,
        "x_currency_id": [3, "CAD"],
        "x_is_available": False,
        "x_model_id": [1289, "H-535 Standard"],
    }
    row.update(overrides)
    return row


def _stats_block(output: str) -> str:
    return output.split("## Annonces")[0]


# ---------------------------------------------------------------------------
# Domain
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
    conn = FakeConn([_listing(1)])
    run(conn, model_id=1289, is_available=is_available)
    domain = conn.listing_calls[0]["domain"]
    assert [term for term in domain if term[0] == "x_is_available"] == expected


@pytest.mark.parametrize(
    "kwargs, expected, absent_field",
    [
        pytest.param({}, ("x_active", "=", True), None, id="archived-excluded-by-default"),
        pytest.param(
            {"include_archived": True},
            ("x_active", "in", [True, False]),
            None,
            id="archived-included-on-request",
        ),
        pytest.param({}, ("x_gear_id", "=", False), None, id="own-excluded-by-default"),
        pytest.param(
            {"exclude_own": False}, ("x_model_id", "=", 1289), "x_gear_id", id="own-included"
        ),
        pytest.param({"platform": "kijiji"}, ("x_platform", "=", "kijiji"), None, id="platform"),
        pytest.param(
            {"published_after": "2026-01-01"},
            ("x_published_at", ">=", "2026-01-01 00:00:00"),
            None,
            id="published-after-inclusive",
        ),
        pytest.param(
            {"published_before": "2026-07-01"},
            ("x_published_at", "<", "2026-07-01 00:00:00"),
            None,
            id="published-before-exclusive",
        ),
    ],
)
def test_filters_domain(kwargs: dict, expected: tuple, absent_field: str | None) -> None:
    conn = FakeConn([_listing(1)])
    run(conn, model_id=1289, **kwargs)
    domain = conn.listing_calls[0]["domain"]
    assert expected in domain
    assert absent_field not in [term[0] for term in domain]


def test_query_and_brand_resolve_models_then_filter_listings() -> None:
    conn = FakeConn([_listing(1)], models=[{"id": 7}, {"id": 8}])
    run(conn, query="H-535", brand="Heritage")
    assert conn.model_calls[0]["domain"] == [
        ("x_name", "ilike", "H-535"),
        ("x_studio_partner_id", "ilike", "Heritage"),
    ]
    assert ("x_model_id", "in", [7, 8]) in conn.listing_calls[0]["domain"]


def test_unknown_brand_returns_no_result_without_reading_listings() -> None:
    conn = FakeConn([_listing(1)], models=[])
    result = run(conn, brand="Nope")
    assert "Aucune annonce" in result
    assert "brand=Nope" in result
    assert conn.listing_calls == []


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs, fragment",
    [
        pytest.param({}, "model_id", id="no-filter"),
        pytest.param({"query": "  ", "brand": " "}, "model_id", id="blank-filters"),
        pytest.param({"platform": "reverb"}, "model_id", id="platform-alone-is-not-enough"),
        pytest.param({"model_id": 1, "group_by": "year"}, "group_by", id="bad-group-by"),
        pytest.param(
            {"model_id": 1, "published_after": "2026-13-01"}, "published_after", id="bad-after"
        ),
        pytest.param(
            {"model_id": 1, "published_before": "20260101"}, "published_before", id="bad-before"
        ),
        pytest.param({"model_id": 1, "limit": 0}, "limit", id="limit-too-small"),
        pytest.param({"model_id": 1, "limit": 501}, "limit", id="limit-too-large"),
        pytest.param({"model_id": 1, "offset": -1}, "offset", id="negative-offset"),
    ],
)
def test_invalid_input_returns_error_without_calling_odoo(kwargs: dict, fragment: str) -> None:
    conn = FakeConn([_listing(1)])
    result = run(conn, **kwargs)
    assert result.startswith("Erreur")
    assert fragment in result
    assert conn.listing_calls == []
    assert conn.model_calls == []


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def test_never_requests_notes_or_images() -> None:
    conn = FakeConn([_listing(1)])
    run(conn, model_id=1289)
    fields = conn.listing_calls[0]["fields"]
    assert fields
    assert not [name for name in fields if "note" in name or "image" in name]


def test_reads_every_batch_in_stable_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(listing_history, "BATCH_SIZE", 2)
    conn = FakeConn([_listing(i) for i in range(1, 6)])
    result = run(conn, model_id=1289)
    assert "5 annonces" in result
    assert [call["limit"] for call in conn.listing_calls] == [2, 2, 2]
    assert {call["order"] for call in conn.listing_calls} == {
        "x_published_at desc nulls last, id desc"
    }


# ---------------------------------------------------------------------------
# Deduplication
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url, expected",
    [
        pytest.param("https://reverb.com/item/42-a?x=1", "reverb:42", id="reverb-slug-and-query"),
        pytest.param("https://reverb.com/ca/item/42-b", "reverb:42", id="reverb-locale"),
        pytest.param("https://reverb.com/item/42", "reverb:42", id="reverb-no-slug"),
        pytest.param("https://shop.ca/p/1?utm=2#top", "https://shop.ca/p/1", id="other-platform"),
        pytest.param(
            "https://www.facebook.com/marketplace/item/42/",
            "https://www.facebook.com/marketplace/item/42/",
            id="item-path-outside-reverb",
        ),
        pytest.param(None, None, id="no-url"),
    ],
)
def test_dedup_key(url: str | None, expected: str | None) -> None:
    assert dedup_key(url) == expected


def test_duplicates_keep_highest_id_and_do_not_skew_stats() -> None:
    conn = FakeConn(
        [
            _listing(1, x_url="https://reverb.com/item/42-old-slug", x_price=9000.0),
            _listing(5, x_url="https://reverb.com/item/42-new-slug?show=1", x_price=2000.0),
        ]
    )
    result = run(conn, model_id=1289)
    assert "1 annonce, 1 doublon retiré" in result
    assert "Médiane globale : 2000 CAD" in result
    assert "| 5 |" in result
    assert "| 1 | 2026" not in result


def test_listings_without_url_are_not_deduplicated() -> None:
    conn = FakeConn([_listing(1, x_url=False), _listing(2, x_url=False)])
    assert "2 annonces, 0 doublon retiré" in run(conn, model_id=1289)


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "published, group_by, expected",
    [
        pytest.param("2026-09-30 00:00:00", "quarter", "2026-Q3", id="last-day-of-q3"),
        pytest.param("2026-10-03 00:00:00", "quarter", "2026-Q4", id="start-of-q4"),
        pytest.param("2026-01-01 00:00:00", "quarter", "2026-Q1", id="first-day-of-year"),
        pytest.param("2026-09-30 00:00:00", "month", "2026-09", id="month"),
    ],
)
def test_period_label(published: str, group_by: str, expected: str) -> None:
    assert period_label(published, group_by) == expected


def test_groups_by_quarter_most_recent_first() -> None:
    conn = FakeConn(
        [
            _listing(2, x_published_at="2026-10-03 00:00:00", x_price=3000.0),
            _listing(1, x_published_at="2026-09-30 00:00:00", x_price=2000.0),
        ]
    )
    result = run(conn, model_id=1289)
    assert "| 2026-Q4 | 1 |  | 3000 |  |\n| 2026-Q3 | 1 |  | 2000 |  |" in result


def test_group_by_none_omits_period_table() -> None:
    result = run(FakeConn([_listing(1)]), model_id=1289, group_by="none")
    assert "| Période |" not in result
    assert "Médiane globale : 1000 CAD" in result


@pytest.mark.parametrize(
    "prices, expected",
    [
        pytest.param([100.0, 200.0, 300.0], "| 2026-Q3 | 3 |  | 200 |  |", id="under-four"),
        pytest.param(
            [100.0, 200.0, 300.0, 400.0], "| 2026-Q3 | 4 | 175 | 250 | 325 |", id="four-inclusive"
        ),
    ],
)
def test_quartiles_need_four_listings(prices: list[float], expected: str) -> None:
    conn = FakeConn([_listing(i, x_price=p) for i, p in enumerate(prices, 1)])
    assert expected in run(conn, model_id=1289)


def test_unpriced_and_undated_listings_are_counted_and_set_aside() -> None:
    conn = FakeConn(
        [
            _listing(1, x_price=1000.0),
            _listing(2, x_price=0.0),
            _listing(3, x_price=False),
            _listing(4, x_price=3000.0, x_published_at=False),
        ]
    )
    result = run(conn, model_id=1289)
    assert "4 annonces, 0 doublon retiré, 2 sans prix, 1 sans date" in result
    assert "Médiane globale : 2000 CAD" in result
    assert "| 2026-Q3 | 1 |  | 1000 |  |" in result


def test_statistics_do_not_depend_on_limit() -> None:
    rows = [_listing(i, x_price=i * 100.0) for i in range(1, 11)]
    small = run(FakeConn(rows), model_id=1289, limit=1)
    large = run(FakeConn(rows), model_id=1289, limit=500)
    assert _stats_block(small) == _stats_block(large)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def test_renders_title_row_and_closing_note() -> None:
    result = run(FakeConn([_listing(9, x_is_available=True)]), model_id=1289, is_available=None)
    assert result.startswith("# Listing History: H-535 Standard (is_available=None)")
    assert (
        "| 9 | 2026-08-01 |  | 1000 CAD | 250 | oui | watching | reverb | excellent "
        "| H-535 Standard | https://reverb.com/item/9-guitar |"
    ) in result
    assert result.rstrip().endswith(
        "Prix demandés, pas prix de vente. Périodes par date de publication, pas de retrait. "
        "`Retirée` vide : date de retrait non enregistrée."
    )


def test_shows_date_listing_became_unavailable() -> None:
    conn = FakeConn([_listing(9, x_studio_unavailable_date_1="2027-01-02")])
    result = run(conn, model_id=1289)
    assert "x_studio_unavailable_date_1" in conn.listing_calls[0]["fields"]
    assert "| id | Publiée | Retirée | Prix |" in result
    assert "| 9 | 2026-08-01 | 2027-01-02 | 1000 CAD |" in result


def test_unavailable_listing_shows_non() -> None:
    assert "| 250 | non | watching |" in run(FakeConn([_listing(9)]), model_id=1289)


def test_pipe_in_value_does_not_break_the_table() -> None:
    conn = FakeConn([_listing(9, x_model_id=[1289, "A | B"])])
    assert "| A \\| B |" in run(conn, model_id=1289)


def test_pagination_points_to_next_offset() -> None:
    rows = [_listing(i) for i in range(1, 6)]
    first = run(FakeConn(rows), model_id=1289, limit=2)
    last = run(FakeConn(rows), model_id=1289, limit=2, offset=4)
    assert "## Annonces (1-2 sur 5)" in first
    assert "offset=2" in first
    assert "## Annonces (5-5 sur 5)" in last
    assert "offset=6" not in last


def test_offset_past_the_end_says_so() -> None:
    result = run(FakeConn([_listing(1)]), model_id=1289, offset=50)
    assert "## Annonces (0 sur 1)" in result
    assert "offset=50" in result


def test_no_result_recalls_filters() -> None:
    result = run(FakeConn([]), model_id=1289, platform="kijiji", published_after="2026-01-01")
    assert "Aucune annonce" in result
    for fragment in (
        "model_id=1289",
        "is_available=False",
        "platform=kijiji",
        "published_after=2026-01-01",
        "exclude_own=True",
        "include_archived=False",
    ):
        assert fragment in result


@pytest.mark.parametrize(
    "overrides, warned",
    [
        pytest.param({"x_url": "https://kijiji.ca/v/1"}, True, id="non-reverb-unavailable"),
        pytest.param({"x_url": False}, True, id="no-url-unavailable"),
        pytest.param({}, False, id="reverb-unavailable"),
        pytest.param(
            {"x_url": "https://kijiji.ca/v/1", "x_is_available": True},
            False,
            id="non-reverb-available",
        ),
    ],
)
def test_warns_when_unavailable_was_never_verified(overrides: dict, warned: bool) -> None:
    result = run(FakeConn([_listing(1, **overrides)]), model_id=1289, is_available=None)
    assert ("1 annonce hors Reverb" in result) is warned
