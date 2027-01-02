"""Tests for validate_model — Odoo→Reverb validation / sanitization."""

import json
from functools import partial
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from click.testing import CliRunner

from marketplace_reader import MarketplaceAd
from models import ListingRecord
from sync_model import _fetch_all_models
from validate_model import (
    ThreadIndex,
    _apply_validation_updates,
    _build_marketplace_item,
    _build_validation_report,
    _collect_model_data,
    _fetch_thread_index,
    _is_marketplace_candidate,
    _is_reverb_url,
    _print_validation_report,
    _scrape_reverb_urls,
    cli,
)

# ── _is_reverb_url ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url, expected",
    [
        pytest.param(
            "https://reverb.com/item/12345-guitar",
            True,
            id="valid-reverb-url",
        ),
        pytest.param(
            "https://reverb.com/item/99999-some-listing?show_sold=true",
            True,
            id="reverb-url-with-query-string",
        ),
        pytest.param(
            "https://other-site.com/item/12345",
            False,
            id="non-reverb-url",
        ),
        pytest.param("", False, id="empty-string"),
        pytest.param(
            "https://reverb.com/shop/cool-guitars",
            False,
            id="reverb-non-item-url",
        ),
        pytest.param(
            "https://reverb.com/ca/item/12345-guitar",
            True,
            id="localized-reverb-url",
        ),
        pytest.param(
            "https://reverb.com/ca/item/99999-listing?show_sold=true",
            True,
            id="localized-reverb-url-with-query",
        ),
    ],
)
def test_is_reverb_url(url: str, expected: bool):
    assert _is_reverb_url(url) == expected


# ── CLI (Click) ──────────────────────────────────────────────────────────


class TestValidateCli:
    """Tests for the Click-based validate CLI."""

    runner = CliRunner()

    def test_no_args_shows_error(self):
        result = self.runner.invoke(cli, [])
        assert result.exit_code != 0
        assert "MODEL_NAME" in result.output or "Usage" in result.output

    def test_help(self):
        result = self.runner.invoke(cli, ["--help"])
        assert result.exit_code == 0
        assert "MODEL_NAME" in result.output
        assert "--all" in result.output
        assert "--dry-run" in result.output
        assert "--workers" in result.output
        assert "--include-sold" in result.output

    def test_flags_only_no_model_no_all(self):
        result = self.runner.invoke(cli, ["--dry-run"])
        assert result.exit_code != 0

    def test_workers_invalid_type_rejected(self):
        result = self.runner.invoke(cli, ["--all", "--workers", "abc"])
        assert result.exit_code != 0


class TestValidateAllFailedModels:
    """``--all`` must report models whose data could not be collected."""

    _MODELS = [
        {"id": 1, "name": "Good Model", "category_slug": None, "default_shipping": 250.0},
        {"id": 2, "name": "Lost Model", "category_slug": None, "default_shipping": 250.0},
    ]

    def _run(self, failing_ids: set[int], *args: str):
        """Run ``validate --all`` with one outdated listing per readable model."""

        async def collect(conn, *, model_id, model_name, default_shipping, **kwargs):
            if model_id in failing_ids:
                raise ValueError("Expecting [value]\nFor more information see docs")
            entry = ListingRecord(id=model_id * 10, x_name=f"{model_name} ad")
            item = {
                "entry": entry,
                "reverb": {},
                "changes": {"x_is_available": False},
                "warnings": [],
                "action": "update",
            }
            return {
                "model_id": model_id,
                "model_name": model_name,
                "default_shipping": default_shipping,
                "entries": [entry],
                "reverb_data": {},
                "report": [item],
                "update_count": 1,
            }

        conn = MagicMock()
        conn.get_model.return_value.search_read.return_value = []
        with (
            patch("validate_model._fetch_all_models", return_value=self._MODELS),
            patch("validate_model._collect_model_data", side_effect=collect),
        ):
            result = CliRunner().invoke(cli, ["--all", *args], obj={"conn": conn})
        return result, conn

    def test_summary_lists_failed_models_with_their_error(self, capsys):
        result, _ = self._run({2}, "--dry-run")

        summary = (result.output + capsys.readouterr().out).split("Final Summary")[1]
        assert "1 model(s) could not be checked" in summary
        assert "Lost Model" in summary
        assert "ValueError: Expecting [value]" in summary
        assert "Good Model" not in summary
        assert "All records up to date" not in summary
        assert "For more information" not in summary

    def test_failed_model_is_not_reported_as_ok(self, capsys):
        result, _ = self._run({2}, "--dry-run")

        output = result.output + capsys.readouterr().out
        assert not [line for line in output.splitlines() if "Lost Model" in line and "✓" in line]

    def test_exits_non_zero_after_updating_the_other_models(self):
        result, conn = self._run({2}, "--yes")

        assert result.exit_code == 1
        conn.get_model.return_value.write.assert_called_once_with(10, {"x_is_available": False})

    def test_ads_needing_review_are_still_listed(self):
        with patch("validate_model._print_needs_review") as print_needs_review:
            self._run({2}, "--dry-run")

        print_needs_review.assert_called_once()

    def test_exits_zero_when_every_model_was_checked(self, capsys):
        result, _ = self._run(set(), "--dry-run")

        assert result.exit_code == 0
        assert "could not be checked" not in result.output + capsys.readouterr().out


# ── _build_validation_report ─────────────────────────────────────────────


class TestBuildValidationReport:
    """Unit tests for _build_validation_report (pure logic, no I/O)."""

    def _make_entry(self, url="https://reverb.com/item/1-g", **kwargs) -> ListingRecord:
        base = {
            "id": 100,
            "x_name": "Guitar",
            "x_url": url,
            "x_price": 5000.0,
            "x_can_accept_offers": True,
            "x_is_available": True,
            "x_shipping": 250.0,
            "x_published_at": "2025-06-20 00:00:00",
        }
        base.update(kwargs)
        return ListingRecord.from_odoo(base)

    def _make_reverb(self, **kwargs):
        base = {
            "url": "https://reverb.com/item/1-g",
            "name": "Guitar",
            "price": "5000.00",
            "price_display": "C$5,000",
            "offers_enabled": True,
            "sale_ended": False,
            "published_at": "2025-06-20",
            "shipping_price": "250.00",
            "ships_to_canada": True,
            "status": "Live",
        }
        base.update(kwargs)
        return base

    def test_archived_entry_is_validated_and_stays_archived(self):
        """Archived listings are validated like any other, flagged as
        archived, and never un-archived by the computed changes."""
        entry = self._make_entry(x_active=False)
        reverb_data = {entry.x_url: self._make_reverb(price="4000.00")}

        report = _build_validation_report([entry], reverb_data)

        assert report[0]["action"] == "update"
        assert report[0]["changes"]["x_price"] == 4000.0
        assert "x_active" not in report[0]["changes"]
        assert "archived" in report[0]["warnings"]

    def test_notes_wrapped_by_odoo_sanitizer_need_no_update(self):
        entry = self._make_entry(x_studio_notes="<p>Great guitar</p>")
        reverb_data = {entry.x_url: self._make_reverb(description=" Great guitar")}

        report = _build_validation_report([entry], reverb_data)

        assert report[0]["action"] == "ok"

    def test_up_to_date_entry(self):
        url = "https://reverb.com/item/1-g"
        entries = [self._make_entry(url=url)]
        reverb_data = {url: self._make_reverb()}

        report = _build_validation_report(entries, reverb_data)

        assert len(report) == 1
        assert report[0]["action"] == "ok"
        assert report[0]["changes"] == {}

    def test_entry_needs_update(self):
        url = "https://reverb.com/item/1-g"
        entries = [self._make_entry(url=url)]
        reverb_data = {url: self._make_reverb(price="4000.00")}

        report = _build_validation_report(entries, reverb_data)

        assert len(report) == 1
        assert report[0]["action"] == "update"
        assert report[0]["changes"]["x_price"] == 4000.0

    def test_non_reverb_url_skipped(self):
        entries = [self._make_entry(url="https://other-site.com/guitar")]
        reverb_data = {}

        report = _build_validation_report(entries, reverb_data)

        assert len(report) == 1
        assert report[0]["action"] == "skip"
        assert "non-Reverb URL" in report[0]["warnings"][0]

    def test_missing_reverb_data_skipped(self):
        url = "https://reverb.com/item/999-missing"
        entries = [self._make_entry(url=url)]
        reverb_data = {}  # URL not in scraped data

        report = _build_validation_report(entries, reverb_data)

        assert len(report) == 1
        assert report[0]["action"] == "skip"
        assert "not found in scraped data" in report[0]["warnings"][0]

    def test_reverb_api_error_skipped(self):
        url = "https://reverb.com/item/1-g"
        entries = [self._make_entry(url=url)]
        reverb_data = {url: {"url": url, "error": "API error: timeout"}}

        report = _build_validation_report(entries, reverb_data)

        assert len(report) == 1
        assert report[0]["action"] == "skip"
        assert "Reverb API error" in report[0]["warnings"][0]

    def test_sold_listing_clears_availability_without_include_sold(self):
        url = "https://reverb.com/item/1-g"
        entries = [self._make_entry(url=url, x_is_available=True)]
        reverb_data = {
            url: self._make_reverb(
                sale_ended=True,
                status="Sold",
                shipping_price=None,
            )
        }

        report = _build_validation_report(entries, reverb_data)

        assert report[0]["action"] == "update"
        assert report[0]["changes"].get("x_is_available") is False
        assert any("status: Sold" in w for w in report[0]["warnings"])

    def test_sold_listing_already_unavailable_is_ok_without_include_sold(self):
        url = "https://reverb.com/item/1-g"
        entries = [self._make_entry(url=url, x_is_available=False)]
        reverb_data = {
            url: self._make_reverb(
                sale_ended=True,
                status="Sold",
                shipping_price=None,
            )
        }

        report = _build_validation_report(entries, reverb_data)

        assert report[0]["action"] == "ok"
        assert report[0]["changes"] == {}
        assert any("status: Sold" in w for w in report[0]["warnings"])

    def test_sold_listing_processed_when_include_sold(self):
        url = "https://reverb.com/item/1-g"
        entries = [self._make_entry(url=url, x_is_available=True)]
        reverb_data = {
            url: self._make_reverb(
                sale_ended=True,
                status="Sold",
                shipping_price=None,
            )
        }

        report = _build_validation_report(entries, reverb_data, include_sold=True)

        assert report[0]["action"] == "update"
        assert report[0]["changes"].get("x_is_available") is False
        assert any("status: Sold" in w for w in report[0]["warnings"])

    def test_sold_listing_ok_when_include_sold_and_already_unavailable(self):
        url = "https://reverb.com/item/1-g"
        entries = [self._make_entry(url=url, x_is_available=False)]
        reverb_data = {
            url: self._make_reverb(
                sale_ended=True,
                status="Sold",
                shipping_price=None,
            )
        }

        report = _build_validation_report(entries, reverb_data, include_sold=True)

        assert report[0]["action"] == "ok"
        assert report[0]["changes"] == {}

    def test_no_ship_to_canada_warns(self):
        url = "https://reverb.com/item/1-g"
        entries = [self._make_entry(url=url)]
        reverb_data = {url: self._make_reverb(ships_to_canada=False)}

        report = _build_validation_report(entries, reverb_data)

        assert any("does NOT ship to Canada" in w for w in report[0]["warnings"])

    def test_mixed_entries(self):
        url1 = "https://reverb.com/item/1-g"
        url2 = "https://reverb.com/item/2-g"
        url3 = "https://other.com/guitar"
        entries = [
            self._make_entry(url=url1, id=100),
            self._make_entry(url=url2, id=200),
            self._make_entry(url=url3, id=300),
        ]
        reverb_data = {
            url1: self._make_reverb(),
            url2: self._make_reverb(price="3000.00"),
        }

        report = _build_validation_report(entries, reverb_data)

        assert len(report) == 3
        assert report[0]["action"] == "ok"
        assert report[1]["action"] == "update"
        assert report[2]["action"] == "skip"

    def test_reverb_dict_attached_to_report_item(self):
        url = "https://reverb.com/item/1-g"
        reverb = self._make_reverb()
        entries = [self._make_entry(url=url)]
        reverb_data = {url: reverb}

        report = _build_validation_report(entries, reverb_data)

        assert report[0]["reverb"] is reverb

    def test_skip_has_no_reverb_attached(self):
        entries = [self._make_entry(url="https://other.com/guitar")]
        report = _build_validation_report(entries, {})

        assert report[0]["reverb"] is None


# ── _print_validation_report ─────────────────────────────────────────────


class TestPrintValidationReport:
    """Test _print_validation_report return values."""

    def test_counts_updates(self, capsys):
        report = [
            {
                "action": "ok",
                "entry": ListingRecord.from_odoo({"id": 1, "x_name": "A"}),
                "reverb": {"price_display": "$1"},
                "changes": {},
                "warnings": [],
            },
            {
                "action": "update",
                "entry": ListingRecord.from_odoo({"id": 2, "x_name": "B"}),
                "reverb": {"price_display": "$2"},
                "changes": {"x_price": 99},
                "warnings": [],
            },
            {
                "action": "skip",
                "entry": ListingRecord.from_odoo({"id": 3, "x_name": "C"}),
                "reverb": None,
                "changes": {},
                "warnings": ["non-Reverb URL — skipped"],
            },
        ]
        update_count = _print_validation_report(report)
        assert update_count == 1

    def test_all_ok_returns_zero(self, capsys):
        report = [
            {
                "action": "ok",
                "entry": ListingRecord.from_odoo({"id": 1, "x_name": "A"}),
                "reverb": {"price_display": "$1"},
                "changes": {},
                "warnings": [],
            },
        ]
        update_count = _print_validation_report(report)
        assert update_count == 0

    def test_empty_report(self, capsys):
        assert _print_validation_report([]) == 0

    def test_long_description_is_truncated_in_diff(self, capsys):
        old_notes = "OLDTAIL " * 50
        new_notes = "NEWTAIL " * 50
        report = [
            {
                "action": "update",
                "entry": ListingRecord.from_odoo({"id": 2, "x_studio_notes": old_notes}),
                "reverb": {"price_display": "$2"},
                "changes": {"x_studio_notes": new_notes},
                "warnings": [],
            },
        ]
        _print_validation_report(report)
        out = capsys.readouterr().out
        assert out.count("OLDTAIL") < 50
        assert out.count("NEWTAIL") < 50


# ── _apply_validation_updates (mocked Odoo) ──────────────────────────────


class TestApplyValidationUpdates:
    """Unit tests for _apply_validation_updates with mocked Odoo connection."""

    def _mock_conn(self):
        conn = MagicMock()
        model = MagicMock()
        conn.get_model.return_value = model
        return conn, model

    def test_writes_updates(self):
        conn, model = self._mock_conn()
        report = [
            {
                "action": "update",
                "entry": ListingRecord.from_odoo({"id": 100}),
                "changes": {"x_price": 4000.0},
            },
            {"action": "ok", "entry": ListingRecord.from_odoo({"id": 200}), "changes": {}},
        ]
        updated = _apply_validation_updates(conn, report)
        assert len(updated) == 1
        model.write.assert_called_once_with(100, {"x_price": 4000.0})

    def test_logs_truncated_description_but_writes_full(self):
        conn, model = self._mock_conn()
        notes = "w" * 500
        report = [
            {
                "action": "update",
                "entry": ListingRecord.from_odoo({"id": 100}),
                "changes": {"x_studio_notes": notes},
            },
        ]
        with patch("validate_model.logger.info") as info:
            updated = _apply_validation_updates(conn, report)
        model.write.assert_called_once_with(100, {"x_studio_notes": notes})
        assert updated[0]["fields"] == ["x_studio_notes"]
        logged = " ".join(str(a) for call in info.call_args_list for a in call.args)
        assert notes not in logged

    def test_skips_ok_and_skip_entries(self):
        conn, model = self._mock_conn()
        report = [
            {"action": "ok", "entry": ListingRecord.from_odoo({"id": 1}), "changes": {}},
            {"action": "skip", "entry": ListingRecord.from_odoo({"id": 2}), "changes": {}},
        ]
        updated = _apply_validation_updates(conn, report)
        assert len(updated) == 0
        model.write.assert_not_called()

    def test_multiple_updates(self):
        conn, model = self._mock_conn()
        report = [
            {
                "action": "update",
                "entry": ListingRecord.from_odoo({"id": 100}),
                "changes": {"x_price": 4000.0},
            },
            {
                "action": "update",
                "entry": ListingRecord.from_odoo({"id": 200}),
                "changes": {"x_is_available": False},
            },
            {"action": "ok", "entry": ListingRecord.from_odoo({"id": 300}), "changes": {}},
        ]
        updated = _apply_validation_updates(conn, report)
        assert len(updated) == 2
        assert model.write.call_count == 2


# ── _scrape_reverb_urls (mocked scraper) ─────────────────────────────────


class TestScrapeReverbUrls:
    """Unit tests for _scrape_reverb_urls with mocked ReverbScraper."""

    async def test_scrapes_reverb_urls_only(self):
        entries = [
            ListingRecord.from_odoo({"id": 1, "x_url": "https://reverb.com/item/1-guitar"}),
            ListingRecord.from_odoo({"id": 2, "x_url": "https://other.com/guitar"}),
            ListingRecord.from_odoo({"id": 3, "x_url": "https://reverb.com/item/2-bass"}),
        ]

        mock_results = [
            {"url": "https://reverb.com/item/1-guitar", "name": "Guitar"},
            {"url": "https://reverb.com/item/2-bass", "name": "Bass"},
        ]

        mock_scraper = AsyncMock()
        mock_scraper.extract_many.return_value = mock_results

        with patch("validate_model.ReverbScraper") as MockCls:
            mock_instance = AsyncMock()
            mock_instance.__aenter__.return_value = mock_scraper
            MockCls.return_value = mock_instance
            result = await _scrape_reverb_urls(entries)

        assert len(result) == 2
        assert "https://reverb.com/item/1-guitar" in result
        assert "https://reverb.com/item/2-bass" in result
        assert "https://other.com/guitar" not in result

    async def test_empty_entries_returns_empty(self):
        result = await _scrape_reverb_urls([])
        assert result == {}

    async def test_no_reverb_urls_returns_empty(self):
        entries = [
            ListingRecord.from_odoo({"id": 1, "x_url": "https://other.com/guitar"}),
            ListingRecord.from_odoo({"id": 2, "x_url": ""}),
        ]
        result = await _scrape_reverb_urls(entries)
        assert result == {}


# ── _fetch_all_models (mocked Odoo) ──────────────────────────────────────


class TestFetchAllModels:
    """Unit tests for _fetch_all_models with mocked Odoo connection."""

    def _mock_conn(self, model_records, cat_records=None):
        conn = MagicMock()
        models_mock = MagicMock()
        models_mock.search_read.return_value = model_records

        cat_mock = MagicMock()
        cat_mock.search_read.return_value = cat_records or []

        def _get_model(name):
            if name == "x_reverb_category":
                return cat_mock
            return models_mock

        conn.get_model.side_effect = _get_model
        return conn

    def test_returns_all_models(self):
        conn = self._mock_conn(
            [
                {"id": 1, "x_name": "Model A", "x_studio_reverb_category_id": False},
                {"id": 2, "x_name": "Model B", "x_studio_reverb_category_id": False},
            ]
        )
        result = _fetch_all_models(conn)

        assert len(result) == 2
        assert result[0]["id"] == 1
        assert result[0]["name"] == "Model A"
        assert result[1]["id"] == 2
        assert result[1]["name"] == "Model B"

    def test_resolves_categories_in_bulk(self):
        conn = self._mock_conn(
            [
                {
                    "id": 1,
                    "x_name": "Guitar Model",
                    "x_studio_reverb_category_id": [10, "Electric Guitars"],
                },
                {
                    "id": 2,
                    "x_name": "Pedal Model",
                    "x_studio_reverb_category_id": [20, "Effects"],
                },
            ],
            cat_records=[
                {
                    "id": 10,
                    "x_studio_slug": "electric-guitars",
                    "x_studio_shipping_default_price": 250.0,
                },
                {
                    "id": 20,
                    "x_studio_slug": "effects-and-pedals",
                    "x_studio_shipping_default_price": 35.0,
                },
            ],
        )
        result = _fetch_all_models(conn)

        assert len(result) == 2
        assert result[0]["category_slug"] == "electric-guitars"
        assert result[0]["default_shipping"] == 250.0
        assert result[1]["category_slug"] == "effects-and-pedals"
        assert result[1]["default_shipping"] == 35.0

    def test_no_category_uses_defaults(self):
        conn = self._mock_conn(
            [{"id": 1, "x_name": "Model A", "x_studio_reverb_category_id": False}]
        )
        result = _fetch_all_models(conn)

        assert len(result) == 1
        assert result[0]["category_slug"] is None
        assert result[0]["default_shipping"] == 250.0

    def test_empty_database_returns_empty(self):
        conn = self._mock_conn([])
        result = _fetch_all_models(conn)
        assert result == []

    def test_mixed_with_and_without_category(self):
        conn = self._mock_conn(
            [
                {
                    "id": 1,
                    "x_name": "With Cat",
                    "x_studio_reverb_category_id": [10, "Guitars"],
                },
                {
                    "id": 2,
                    "x_name": "Without Cat",
                    "x_studio_reverb_category_id": False,
                },
            ],
            cat_records=[
                {
                    "id": 10,
                    "x_studio_slug": "electric-guitars",
                    "x_studio_shipping_default_price": 300.0,
                },
            ],
        )
        result = _fetch_all_models(conn)

        assert result[0]["category_slug"] == "electric-guitars"
        assert result[0]["default_shipping"] == 300.0
        assert result[1]["category_slug"] is None
        assert result[1]["default_shipping"] == 250.0

    def test_bulk_fetches_categories_once(self):
        """Verify categories are fetched with a single ``in`` query."""
        conn = self._mock_conn(
            [
                {
                    "id": 1,
                    "x_name": "A",
                    "x_studio_reverb_category_id": [10, "Guitars"],
                },
                {
                    "id": 2,
                    "x_name": "B",
                    "x_studio_reverb_category_id": [10, "Guitars"],
                },
                {
                    "id": 3,
                    "x_name": "C",
                    "x_studio_reverb_category_id": [20, "Pedals"],
                },
            ],
            cat_records=[
                {"id": 10, "x_studio_slug": "guitars", "x_studio_shipping_default_price": 250.0},
                {"id": 20, "x_studio_slug": "pedals", "x_studio_shipping_default_price": 35.0},
            ],
        )

        _fetch_all_models(conn)

        # x_reverb_category search_read should be called exactly once.
        cat_mock = conn.get_model("x_reverb_category")
        assert cat_mock.search_read.call_count == 1

        # The domain should use 'in' with both category IDs.
        call_domain = cat_mock.search_read.call_args[0][0]
        assert call_domain[0][0] == "id"
        assert call_domain[0][1] == "in"
        assert set(call_domain[0][2]) == {10, 20}


# ── _collect_model_data (mocked I/O) ─────────────────────────────────────


class TestCollectModelData:
    """Unit tests for _collect_model_data, the thread-safe collection phase."""

    def _mock_conn(self, guitar_entries=None):
        conn = MagicMock()
        guitar = MagicMock()
        guitar.search_read.return_value = guitar_entries or []
        conn.get_model.return_value = guitar
        return conn

    async def test_no_entries_returns_empty_result(self):
        conn = self._mock_conn(guitar_entries=[])

        result = await _collect_model_data(
            conn, model_id=1, model_name="Test", default_shipping=250.0
        )

        assert result["model_id"] == 1
        assert result["model_name"] == "Test"
        assert result["entries"] == []
        assert result["reverb_data"] == {}
        assert result["report"] == []
        assert result["update_count"] == 0

    async def test_collects_entries_and_scrapes(self):
        url = "https://reverb.com/item/1-guitar"
        entries = [
            {
                "id": 100,
                "x_name": "Guitar",
                "x_url": url,
                "x_price": 5000.0,
                "x_can_accept_offers": True,
                "x_is_available": True,
                "x_shipping": 250.0,
                "x_published_at": "2025-06-20 00:00:00",
            }
        ]
        reverb_result = {
            url: {
                "url": url,
                "name": "Guitar",
                "price": "4000.00",
                "price_display": "C$4,000",
                "offers_enabled": True,
                "sale_ended": False,
                "published_at": "2025-06-20",
                "shipping_price": "250.00",
                "ships_to_canada": True,
                "status": "Live",
            }
        }

        conn = self._mock_conn(guitar_entries=entries)

        with patch(
            "validate_model._scrape_reverb_urls",
            new_callable=AsyncMock,
            return_value=reverb_result,
        ):
            result = await _collect_model_data(
                conn, model_id=1, model_name="Test", default_shipping=250.0
            )

        assert len(result["entries"]) == 1
        assert url in result["reverb_data"]
        assert len(result["report"]) == 1
        assert result["update_count"] == 1  # price changed 5000 → 4000

    async def test_echoes_back_model_metadata(self):
        conn = self._mock_conn(guitar_entries=[])

        result = await _collect_model_data(
            conn, model_id=42, model_name="My Model", default_shipping=99.0
        )

        assert result["model_id"] == 42
        assert result["model_name"] == "My Model"
        assert result["default_shipping"] == 99.0


# ── _apply_validation_updates (image handling) ───────────────────────────


class TestApplyValidationUpdatesImages:
    """Tests for image download behaviour in _apply_validation_updates."""

    def _mock_conn(self, no_image_ids=None):
        conn = MagicMock()
        model = MagicMock()

        def _search_read(domain, fields, **kwargs):
            if fields == ["id"]:
                return [{"id": eid} for eid in (no_image_ids or [])]
            return []

        model.search_read.side_effect = _search_read
        conn.get_model.return_value = model
        return conn, model

    def test_downloads_image_when_missing(self):
        conn, model = self._mock_conn(no_image_ids=[100])
        report = [
            {
                "action": "update",
                "entry": ListingRecord.from_odoo({"id": 100}),
                "reverb": {"photo_url": "https://img.reverb.com/photo.jpg"},
                "changes": {"x_price": 4000.0},
            },
        ]

        with patch("validate_model._download_image_base64", return_value="IMGDATA"):
            updated = _apply_validation_updates(conn, report)

        assert len(updated) == 1
        call_args = model.write.call_args[0]
        assert call_args[0] == 100
        assert call_args[1]["x_price"] == 4000.0
        assert call_args[1]["x_studio_image"] == "IMGDATA"

    def test_skips_image_when_already_present(self):
        conn, model = self._mock_conn(no_image_ids=[])
        report = [
            {
                "action": "update",
                "entry": ListingRecord.from_odoo({"id": 100}),
                "reverb": {"photo_url": "https://img.reverb.com/photo.jpg"},
                "changes": {"x_price": 4000.0},
            },
        ]

        with patch("validate_model._download_image_base64") as mock_dl:
            updated = _apply_validation_updates(conn, report)

        assert len(updated) == 1
        mock_dl.assert_not_called()
        call_args = model.write.call_args[0]
        assert "x_studio_image" not in call_args[1]

    def test_image_download_fails_gracefully(self):
        conn, model = self._mock_conn(no_image_ids=[100])
        report = [
            {
                "action": "update",
                "entry": ListingRecord.from_odoo({"id": 100}),
                "reverb": {"photo_url": "https://img.reverb.com/broken.jpg"},
                "changes": {"x_price": 4000.0},
            },
        ]

        with patch("validate_model._download_image_base64", return_value=None):
            updated = _apply_validation_updates(conn, report)

        assert len(updated) == 1
        call_args = model.write.call_args[0]
        assert call_args[1]["x_price"] == 4000.0
        assert "x_studio_image" not in call_args[1]

    def test_does_not_mutate_original_changes(self):
        conn, model = self._mock_conn(no_image_ids=[100])
        original_changes = {"x_price": 4000.0}
        report = [
            {
                "action": "update",
                "entry": ListingRecord.from_odoo({"id": 100}),
                "reverb": {"photo_url": "https://img.reverb.com/photo.jpg"},
                "changes": original_changes,
            },
        ]

        with patch("validate_model._download_image_base64", return_value="IMG"):
            _apply_validation_updates(conn, report)

        assert "x_studio_image" not in original_changes

    def test_no_reverb_data_skips_image(self):
        """When reverb data is None (e.g. skip action promoted), no crash."""
        conn, model = self._mock_conn(no_image_ids=[100])
        report = [
            {
                "action": "update",
                "entry": ListingRecord.from_odoo({"id": 100}),
                "reverb": None,
                "changes": {"x_price": 4000.0},
            },
        ]

        with patch("validate_model._download_image_base64", return_value=None) as mock_dl:
            updated = _apply_validation_updates(conn, report)

        assert len(updated) == 1
        mock_dl.assert_called_once_with("")
        call_args = model.write.call_args[0]
        assert "x_studio_image" not in call_args[1]


# ── Guitars Canada and Kijiji ────────────────────────────────────────────

KIJIJI_URL = "https://www.kijiji.ca/v-guitar/ottawa/some-guitar/1740642681"
THREAD_URL = "https://www.guitarscanada.com/threads/some-guitars.339141/"
POST_URL = "https://www.guitarscanada.com/posts/1/"


def _marketplace_row(**kwargs: Any) -> dict[str, Any]:
    base = {
        "id": 200,
        "x_name": "Some Guitar",
        "x_url": KIJIJI_URL,
        "x_status": "watching",
        "x_is_available": True,
        "x_active": True,
        "x_price": 1200.0,
        "x_currency_id": [3, "CAD"],
    }
    return base | kwargs


def _marketplace_entry(**kwargs: Any) -> ListingRecord:
    return ListingRecord.from_odoo(_marketplace_row(**kwargs))


@pytest.mark.parametrize(
    "overrides, expected",
    [
        pytest.param({}, True, id="watching"),
        pytest.param({"x_status": "passed"}, True, id="passed"),
        pytest.param({"x_url": THREAD_URL}, True, id="guitars-canada"),
        pytest.param({"x_status": "acquired"}, False, id="acquired"),
        pytest.param({"x_status": "for_sale"}, False, id="for-sale"),
        pytest.param({"x_status": "sold"}, False, id="sold"),
        pytest.param({"x_is_available": False}, False, id="already-unavailable"),
        pytest.param({"x_active": False}, False, id="archived"),
        pytest.param({"x_url": "https://reverb.com/item/1-g"}, False, id="reverb"),
        pytest.param({"x_url": "https://other.com/g"}, False, id="unsupported-site"),
        pytest.param({"x_url": False}, False, id="no-url"),
    ],
)
def test_is_marketplace_candidate(overrides: dict[str, Any], expected: bool):
    assert _is_marketplace_candidate(_marketplace_entry(**overrides)) is expected


class TestBuildMarketplaceItem:
    """Unit tests for _build_marketplace_item (pure logic, no I/O)."""

    @pytest.mark.parametrize(
        "is_available, price, changes, action",
        [
            pytest.param(True, 1200.0, {}, "ok", id="unchanged"),
            pytest.param(True, None, {}, "ok", id="available-without-price"),
            pytest.param(True, 1195.0, {"x_price": 1195.0}, "update", id="small-drop-is-exact"),
            pytest.param(
                False,
                1100.0,
                {"x_price": 1100.0, "x_is_available": False},
                "update",
                id="expired-with-price",
            ),
            pytest.param(False, None, {"x_is_available": False}, "update", id="sold-without-price"),
            pytest.param(True, 600.0, {"x_price": 600.0}, "update", id="exactly-half"),
        ],
    )
    def test_clear_ad_is_applied(
        self, is_available: bool, price: float | None, changes: dict[str, Any], action: str
    ):
        ad = MarketplaceAd(resolved_url=KIJIJI_URL, is_available=is_available, price=price)

        item = _build_marketplace_item(_marketplace_entry(), ad, ThreadIndex())

        assert item["changes"] == changes
        assert item["action"] == action
        assert item["review_reason"] is None

    def test_price_change_over_half_needs_review(self):
        ad = MarketplaceAd(resolved_url=KIJIJI_URL, is_available=True, price=599.0)

        item = _build_marketplace_item(_marketplace_entry(), ad, ThreadIndex())

        assert item["changes"] == {}
        assert item["action"] == "skip"
        assert "1,200.00" in item["review_reason"]
        assert "599.00" in item["review_reason"]

    def test_sold_with_placeholder_price_saves_only_availability(self):
        ad = MarketplaceAd(resolved_url=KIJIJI_URL, is_available=False, price=1.0)

        item = _build_marketplace_item(_marketplace_entry(), ad, ThreadIndex())

        assert item["changes"] == {"x_is_available": False}
        assert item["action"] == "update"
        assert item["review_reason"]

    def test_unclear_ad_changes_nothing(self):
        ad = MarketplaceAd(resolved_url=KIJIJI_URL, review_reason="no ad data found")

        item = _build_marketplace_item(_marketplace_entry(), ad, ThreadIndex())

        assert item["changes"] == {}
        assert item["action"] == "skip"
        assert item["review_reason"] == "no ad data found"

    def test_price_is_not_written_to_a_listing_in_another_currency(self):
        entry = _marketplace_entry(x_currency_id=[1, "USD"])
        ad = MarketplaceAd(resolved_url=KIJIJI_URL, is_available=True, price=1100.0)

        item = _build_marketplace_item(entry, ad, ThreadIndex())

        assert item["changes"] == {}
        assert "USD" in item["review_reason"]

    def test_first_price_is_written_when_none_was_saved(self):
        ad = MarketplaceAd(resolved_url=KIJIJI_URL, is_available=True, price=1100.0)

        item = _build_marketplace_item(_marketplace_entry(x_price=0.0), ad, ThreadIndex())

        assert item["changes"] == {"x_price": 1100.0}

    def test_price_drop_on_passed_listing_keeps_status(self):
        ad = MarketplaceAd(resolved_url=KIJIJI_URL, is_available=True, price=900.0)

        item = _build_marketplace_item(_marketplace_entry(x_status="passed"), ad, ThreadIndex())

        assert item["changes"] == {"x_price": 900.0}

    @pytest.mark.parametrize(
        "url, threads, reason",
        [
            pytest.param(
                THREAD_URL,
                ThreadIndex.build([THREAD_URL, POST_URL], {THREAD_URL: "t", POST_URL: "t"}),
                "several listings",
                id="thread-also-saved-as-post",
            ),
            pytest.param(
                POST_URL,
                ThreadIndex.build([THREAD_URL, POST_URL], {THREAD_URL: "t", POST_URL: "t"}),
                "several listings",
                id="post-also-saved-as-thread",
            ),
            pytest.param(
                THREAD_URL,
                ThreadIndex.build([THREAD_URL, THREAD_URL], {THREAD_URL: "t"}),
                "several listings",
                id="same-link-saved-twice",
            ),
            pytest.param(
                POST_URL,
                ThreadIndex.build([POST_URL], {POST_URL: None}),
                "could not check",
                id="unresolved-post",
            ),
            pytest.param(THREAD_URL, ThreadIndex(), "could not check", id="threads-not-loaded"),
        ],
    )
    def test_possibly_shared_thread_is_not_written(
        self, url: str, threads: ThreadIndex, reason: str
    ):
        ad = MarketplaceAd(resolved_url=THREAD_URL, is_available=False, price=1100.0)

        item = _build_marketplace_item(_marketplace_entry(x_url=url), ad, threads)

        assert item["changes"] == {}
        assert item["action"] == "skip"
        assert reason in item["review_reason"]

    def test_single_thread_listing_is_written(self):
        ad = MarketplaceAd(resolved_url=THREAD_URL, is_available=False)
        threads = ThreadIndex.build([THREAD_URL], {THREAD_URL: "t"})

        item = _build_marketplace_item(_marketplace_entry(x_url=THREAD_URL), ad, threads)

        assert item["changes"] == {"x_is_available": False}

    def test_reader_reason_wins_over_thread_check(self):
        ad = MarketplaceAd(resolved_url=THREAD_URL, review_reason="page returned HTTP 403")

        item = _build_marketplace_item(_marketplace_entry(x_url=THREAD_URL), ad, ThreadIndex())

        assert item["review_reason"] == "page returned HTTP 403"


def test_duplicate_kijiji_listings_are_both_updated():
    entries = [_marketplace_entry(id=1), _marketplace_entry(id=2)]
    ads = {KIJIJI_URL: MarketplaceAd(resolved_url=KIJIJI_URL, is_available=False)}

    report = _build_validation_report(entries, {}, marketplace_ads=ads)

    assert [item["changes"] for item in report] == [{"x_is_available": False}] * 2


async def test_fetch_thread_index_includes_archived_listings():
    conn = MagicMock()
    listing = conn.get_model.return_value
    listing.search_read.return_value = [
        {"id": 1, "x_url": THREAD_URL},
        {"id": 2, "x_url": POST_URL},
    ]
    keys = AsyncMock(return_value={THREAD_URL: "t", POST_URL: "t"})

    with patch("validate_model.resolve_thread_keys", keys):
        threads = await _fetch_thread_index(conn)

    assert "several listings" in (threads.problem(THREAD_URL) or "")
    assert listing.search_read.call_args.kwargs["context"] == {"active_test": False}


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(json.JSONDecodeError("empty", "", 0), id="empty-odoo-response"),
        pytest.param(httpx.ReadTimeout("slow"), id="odoo-timeout"),
    ],
)
async def test_fetch_thread_index_failure_sends_forum_ads_to_review(error: Exception):
    conn = MagicMock()
    conn.get_model.return_value.search_read.side_effect = error

    threads = await _fetch_thread_index(conn)

    assert "could not check" in (threads.problem(THREAD_URL) or "")
    assert threads.problem(KIJIJI_URL) is None


async def test_collect_model_data_checks_reverb_and_marketplace_listings_together():
    reverb_url = "https://reverb.com/item/1-g"
    conn = MagicMock()
    conn.get_model.return_value.search_read.return_value = [
        {"id": 1, "x_url": reverb_url, "x_is_available": True},
        _marketplace_row(id=2),
        _marketplace_row(id=3, x_status="acquired", x_url=f"{KIJIJI_URL}1"),
    ]
    ads = {KIJIJI_URL: MarketplaceAd(resolved_url=KIJIJI_URL, is_available=False)}
    reverb_data = {reverb_url: {"url": reverb_url, "sale_ended": True}}

    with (
        patch("validate_model._scrape_reverb_urls", AsyncMock(return_value=reverb_data)),
        patch("validate_model.read_ads", AsyncMock(return_value=ads)) as read_ads,
    ):
        data = await _collect_model_data(conn, model_id=1, model_name="M", default_shipping=250.0)

    read_ads.assert_awaited_once_with([KIJIJI_URL])
    assert [item["action"] for item in data["report"]] == ["update", "update", "skip"]
    assert data["update_count"] == 2


def test_apply_writes_only_price_and_availability_for_marketplace_item():
    conn = MagicMock()
    listing = conn.get_model.return_value
    listing.search_read.return_value = [{"id": 200}]
    ad = MarketplaceAd(resolved_url=KIJIJI_URL, is_available=False, price=1100.0)

    _apply_validation_updates(
        conn, [_build_marketplace_item(_marketplace_entry(), ad, ThreadIndex())]
    )

    listing.write.assert_called_once_with(200, {"x_price": 1100.0, "x_is_available": False})


class TestNeedsReviewOutput:
    """The CLI lists ads a human should look at, even when nothing will be written."""

    def _run(self, args: list[str], ad: MarketplaceAd) -> tuple[Any, MagicMock]:
        listing = MagicMock()
        listing.search_read.return_value = [_marketplace_row()]
        x_models = MagicMock()
        x_models.search_read.return_value = [
            {"id": 1, "x_name": "Model", "x_studio_reverb_category_id": False}
        ]
        conn = MagicMock()
        conn.get_model.side_effect = {"x_listing": listing, "x_models": x_models}.__getitem__
        with patch("validate_model.read_ads", AsyncMock(return_value={KIJIJI_URL: ad})):
            result = CliRunner().invoke(cli, args, obj={"conn": conn})
        assert result.exit_code == 0, result.output
        return result, listing

    @pytest.mark.parametrize(
        "args",
        [
            pytest.param(["--all", "--dry-run"], id="all-models-dry-run"),
            pytest.param(["--all", "--yes"], id="all-models"),
            pytest.param(["Model", "--dry-run"], id="single-model-dry-run"),
            pytest.param(["Model", "--yes"], id="single-model"),
        ],
    )
    def test_lists_ads_needing_review(self, args: list[str]):
        ad = MarketplaceAd(resolved_url=KIJIJI_URL, review_reason="ad status is PENDING")

        result, listing = self._run(args, ad)

        assert "Needs review" in result.output
        assert "200" in result.output
        assert "ad status is PENDING" in result.output
        assert KIJIJI_URL in result.output
        listing.write.assert_not_called()

    @pytest.mark.parametrize(
        "args", [pytest.param(["--all"], id="all-models"), pytest.param(["Model"], id="single")]
    )
    def test_prints_nothing_when_no_ad_needs_review(self, args: list[str]):
        ad = MarketplaceAd(resolved_url=KIJIJI_URL, is_available=True, price=1200.0)

        result, _ = self._run(args, ad)

        assert "Needs review" not in result.output


class TestSharedThreadsEndToEnd:
    """Runs the real reader against a fake forum: shared threads must never be written."""

    POSTS = ("https://www.guitarscanada.com/posts/1/", "https://www.guitarscanada.com/posts/2/")

    @staticmethod
    def _forum(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/posts/"):
            return httpx.Response(301, headers={"Location": THREAD_URL})
        label = '<a class="labelLink"><span class="label label--listing">Sold</span></a>'
        return httpx.Response(200, text=label)

    def _run(
        self, monkeypatch: pytest.MonkeyPatch, args: list[str], urls_by_model: dict[int, list[str]]
    ) -> MagicMock:
        rows = [
            (model_id, _marketplace_row(id=model_id * 10 + i, x_url=url))
            for model_id, urls in urls_by_model.items()
            for i, url in enumerate(urls)
        ]

        def search_listings(domain: list, *_: Any, **__: Any) -> list[dict[str, Any]]:
            field, _operator, value = domain[0]
            return [row for model_id, row in rows if field != "x_model_id" or model_id == value]

        listing, x_models = MagicMock(), MagicMock()
        listing.search_read.side_effect = search_listings
        names = {model_id: f"Model {model_id}" for model_id in urls_by_model}
        x_models.search_read.side_effect = lambda domain, *_: [
            {"id": i, "x_name": name, "x_studio_reverb_category_id": False}
            for i, name in names.items()
            if not domain or domain[0][2] == name
        ]
        conn = MagicMock()
        conn.get_model.side_effect = {"x_listing": listing, "x_models": x_models}.__getitem__
        client = partial(httpx.AsyncClient, transport=httpx.MockTransport(self._forum))
        monkeypatch.setattr("marketplace_reader.httpx.AsyncClient", client)
        monkeypatch.setattr("marketplace_reader.asyncio.sleep", AsyncMock())
        result = CliRunner().invoke(cli, args, obj={"conn": conn})
        assert result.exit_code == 0, result.output
        return listing

    @pytest.mark.parametrize(
        "args", [pytest.param(["--all"], id="all-models"), pytest.param(["Model 1"], id="single")]
    )
    @pytest.mark.parametrize(
        "urls_by_model",
        [
            pytest.param({1: [THREAD_URL], 2: [POSTS[0]]}, id="thread-and-post"),
            pytest.param({1: [POSTS[0]], 2: [POSTS[1]]}, id="two-posts"),
            pytest.param({1: list(POSTS)}, id="same-model"),
        ],
    )
    def test_shared_thread_is_never_written(
        self,
        monkeypatch: pytest.MonkeyPatch,
        args: list[str],
        urls_by_model: dict[int, list[str]],
    ):
        listing = self._run(monkeypatch, [*args, "--yes"], urls_by_model)

        listing.write.assert_not_called()

    @pytest.mark.parametrize(
        "args", [pytest.param(["--all"], id="all-models"), pytest.param(["Model 1"], id="single")]
    )
    def test_unshared_post_is_written(self, monkeypatch: pytest.MonkeyPatch, args: list[str]):
        listing = self._run(monkeypatch, [*args, "--yes"], {1: [self.POSTS[0]]})

        listing.write.assert_called_once_with(10, {"x_is_available": False})


async def test_collect_model_data_skips_thread_lookup_without_forum_ads():
    conn = MagicMock()
    conn.get_model.return_value.search_read.return_value = [_marketplace_row()]
    lookup = AsyncMock()

    with (
        patch("validate_model._fetch_thread_index", lookup),
        patch("validate_model.read_ads", AsyncMock(return_value={})),
    ):
        await _collect_model_data(conn, model_id=1, model_name="M", default_shipping=250.0)

    lookup.assert_not_awaited()
