"""Tests for odoo_connector helper functions."""

import json
from unittest.mock import MagicMock, patch

import httpx
import odoolib.tools
import pytest

from models import ListingRecord
from odoo_connector import (
    GUITAR_FIELDS,
    MAX_RETRY_DELAY_SECONDS,
    ODOO_MAX_ATTEMPTS,
    ODOO_RPC_TIMEOUT_SECONDS,
    _extract_reverb_item_id,
    _hostname_from_url,
    call_with_retry,
    find_guitar_by_url,
    find_listing_by_url,
    get_connection,
)

# ── _hostname_from_url ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw, expected",
    [
        pytest.param(
            "https://reverb2odoo.odoo.com/odoo", "reverb2odoo.odoo.com", id="https-with-path"
        ),
        pytest.param("https://mydb.odoo.com", "mydb.odoo.com", id="https-no-path"),
        pytest.param("http://localhost:8069", "localhost", id="http-localhost"),
        pytest.param("http://192.168.1.10:8069/web", "192.168.1.10", id="http-ip-with-port"),
        pytest.param("localhost", "localhost", id="bare-localhost"),
        pytest.param(
            "myhost.example.com/path/to/something",
            "myhost.example.com",
            id="bare-hostname-with-path",
        ),
        pytest.param("10.0.0.1", "10.0.0.1", id="bare-ip"),
    ],
)
def test_hostname_from_url(raw: str, expected: str):
    assert _hostname_from_url(raw) == expected


# ── get_connection ────────────────────────────────────────────────────────


def test_get_connection_sends_rpc_calls_with_extended_timeout(monkeypatch):
    # Restore odoolib's module-level httpx reference after the test.
    monkeypatch.setattr(odoolib.tools, "httpx", httpx)
    response = MagicMock()
    response.json.return_value = {"result": True}

    with patch("odoo_connector.odoolib.get_connection"):
        get_connection("https://mydb.odoo.com", "db", "login", "secret")
    with patch("httpx.post", return_value=response) as mock_post:
        odoolib.tools.json_rpc("https://mydb.odoo.com/jsonrpc", "call", {})

    assert mock_post.call_args.kwargs["timeout"] == ODOO_RPC_TIMEOUT_SECONDS


def test_get_connection_leaves_global_httpx_post_untouched(monkeypatch):
    monkeypatch.setattr(odoolib.tools, "httpx", httpx)
    original_post = httpx.post

    with patch("odoo_connector.odoolib.get_connection"):
        get_connection("https://mydb.odoo.com", "db", "login", "secret")

    assert httpx.post is original_post


# ── rate limiting (HTTP 429) ──────────────────────────────────────────────

_RPC_URL = "https://mydb.odoo.com/jsonrpc"


def _rate_limited(headers: dict[str, str] | None = None) -> httpx.Response:
    """The HTML page Odoo's nginx front end sends when calls come too fast."""
    return httpx.Response(
        429,
        headers=headers,
        text="<html><title>Rate limit exceeded</title></html>",
        request=httpx.Request("POST", _RPC_URL),
    )


def _rpc_ok() -> httpx.Response:
    return httpx.Response(200, json={"result": [7]}, request=httpx.Request("POST", _RPC_URL))


@pytest.fixture
def rpc(monkeypatch):
    """Route odoolib's RPC calls through the connector, without jitter or real sleeps."""
    monkeypatch.setattr(odoolib.tools, "httpx", httpx)
    with patch("odoo_connector.odoolib.get_connection"):
        get_connection("https://mydb.odoo.com", "db", "login", "secret")
    with (
        patch("httpx.post") as post,
        patch("odoo_connector.time.sleep") as sleep,
        patch("odoo_connector.random.uniform", return_value=0.0),
    ):
        yield post, sleep


def test_rate_limited_call_succeeds_after_backing_off(rpc):
    post, sleep = rpc
    post.side_effect = [_rate_limited(), _rate_limited(), _rpc_ok()]

    assert odoolib.tools.json_rpc(_RPC_URL, "call", {}) == [7]

    assert [c.args[0] for c in sleep.call_args_list] == [2, 4]


def test_rate_limited_call_raises_http_error_once_attempts_are_exhausted(rpc):
    """The error names the 429 instead of surfacing as a JSONDecodeError."""
    post, sleep = rpc
    post.side_effect = lambda *args, **kwargs: _rate_limited()

    with pytest.raises(httpx.HTTPStatusError, match="429"):
        odoolib.tools.json_rpc(_RPC_URL, "call", {})

    assert post.call_count == ODOO_MAX_ATTEMPTS
    assert sleep.call_count == ODOO_MAX_ATTEMPTS - 1


@pytest.mark.parametrize(
    "retry_after, expected_delay",
    [
        pytest.param("7", 7, id="seconds-are-respected"),
        pytest.param("9999", MAX_RETRY_DELAY_SECONDS, id="long-wait-is-capped"),
        pytest.param("Sat, 02 Jan 2027 01:20:30 GMT", 2, id="http-date-falls-back-to-backoff"),
    ],
)
def test_retry_after_header_sets_the_delay(rpc, retry_after: str, expected_delay: float):
    post, sleep = rpc
    post.side_effect = [_rate_limited({"Retry-After": retry_after}), _rpc_ok()]

    odoolib.tools.json_rpc(_RPC_URL, "call", {})

    sleep.assert_called_once_with(expected_delay)


def test_failed_connection_is_retried(rpc):
    """The request never left, e.g. because of a DNS hiccup, so resending is safe."""
    post, _ = rpc
    post.side_effect = [httpx.ConnectError("nodename nor servname provided"), _rpc_ok()]

    assert odoolib.tools.json_rpc(_RPC_URL, "call", {}) == [7]


def test_read_timeout_is_not_resent(rpc):
    """Odoo may still be running the call, so resending it could duplicate a write."""
    post, _ = rpc
    post.side_effect = httpx.ReadTimeout("timed out")

    with pytest.raises(httpx.ReadTimeout):
        odoolib.tools.json_rpc(_RPC_URL, "call", {})

    assert post.call_count == 1


def test_server_error_is_not_resent(rpc):
    """Odoo may have acted on a 5xx call, so resending it could duplicate a write."""
    post, _ = rpc
    post.return_value = httpx.Response(502, text="", request=httpx.Request("POST", _RPC_URL))

    with pytest.raises(json.JSONDecodeError):
        odoolib.tools.json_rpc(_RPC_URL, "call", {})

    assert post.call_count == 1


def test_call_with_retry_does_not_retry_other_exceptions():
    call = MagicMock(side_effect=ValueError("boom"))

    with pytest.raises(ValueError, match="boom"):
        call_with_retry(call, retry_on=KeyError)

    assert call.call_count == 1


# ── _extract_reverb_item_id ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "url, expected",
    [
        pytest.param(
            "https://reverb.com/item/94370297-godin-stadium-ht-with-rosewood-fretboard-2022-matte-black",
            "94370297",
            id="standard-reverb-url",
        ),
        pytest.param(
            "https://reverb.com/item/12345-short-slug",
            "12345",
            id="short-item-id",
        ),
        pytest.param(
            "https://reverb.com/item/999999999-a",
            "999999999",
            id="large-item-id",
        ),
        pytest.param(
            "https://reverb.com/item/94370297-godin-stadium-ht-with-rosewood-fretboard-2022-matte-black`",
            "94370297",
            id="trailing-backtick",
        ),
        pytest.param(
            "https://www.kijiji.ca/v-guitar/city-of-toronto/something/123456",
            None,
            id="non-reverb-url",
        ),
        pytest.param(
            "https://reverb.com/shop/some-shop",
            None,
            id="reverb-non-item-url",
        ),
        pytest.param(
            "https://reverb.com/item/not-a-number-slug",
            None,
            id="non-numeric-item-id",
        ),
        pytest.param(
            "localhost",
            None,
            id="bare-hostname",
        ),
    ],
)
def test_extract_reverb_item_id(url: str, expected: str | None):
    assert _extract_reverb_item_id(url) == expected


# ── find_guitar_by_url ────────────────────────────────────────────────────


def _make_mock_conn(search_read_side_effect):
    """Build a mock ``odoolib`` connection whose model responds to search_read."""
    conn = MagicMock()
    model = MagicMock()
    model.search_read.side_effect = search_read_side_effect
    conn.get_model.return_value = model
    return conn, model


class TestFindGuitarByUrl:
    """Unit tests for find_guitar_by_url (no real Odoo connection)."""

    def test_exact_match(self):
        record = {"id": 1884, "x_name": "Godin Stadium HT"}
        conn, model = _make_mock_conn(lambda *a, **kw: [record])

        result = find_guitar_by_url(conn, "https://reverb.com/item/94370297-godin")

        assert result == record
        conn.get_model.assert_called_once_with("x_guitar")
        # Only one call needed (exact match found on first try)
        assert model.search_read.call_count == 1

    def test_fallback_to_partial_match(self):
        record = {"id": 42, "x_name": "Some Guitar"}
        # First call (exact) returns nothing; second call (partial) returns hit
        conn, model = _make_mock_conn(
            lambda domain, *a, **kw: [record] if ("ilike",) and domain[0][2] == "94370297" else [],
        )
        # Override to distinguish the two calls
        model.search_read.side_effect = [[], [record]]

        result = find_guitar_by_url(
            conn,
            "https://reverb.com/item/94370297-godin-stadium-ht",
        )

        assert result == record
        assert model.search_read.call_count == 2

    def test_no_match_returns_none(self):
        conn, model = _make_mock_conn(lambda *a, **kw: [])

        result = find_guitar_by_url(
            conn,
            "https://reverb.com/item/99999999-nonexistent",
        )

        assert result is None

    def test_non_reverb_url_skips_partial(self):
        conn, model = _make_mock_conn(lambda *a, **kw: [])

        result = find_guitar_by_url(
            conn,
            "https://www.kijiji.ca/v-guitar/city-of-toronto/cool-guitar/123",
        )

        assert result is None
        # Only exact match attempted (no Reverb item ID to extract)
        assert model.search_read.call_count == 1

    def test_custom_fields(self):
        record = {"id": 10, "x_name": "Test"}
        conn, model = _make_mock_conn(lambda *a, **kw: [record])
        custom = ["x_name", "x_studio_url"]

        find_guitar_by_url(conn, "https://reverb.com/item/1-test", fields=custom)

        call_args = model.search_read.call_args
        assert call_args[0][1] == custom

    def test_default_fields(self):
        record = {"id": 10, "x_name": "Test"}
        conn, model = _make_mock_conn(lambda *a, **kw: [record])

        find_guitar_by_url(conn, "https://reverb.com/item/1-test")

        call_args = model.search_read.call_args
        assert call_args[0][1] == GUITAR_FIELDS


# ── find_listing_by_url ───────────────────────────────────────────────────


class TestFindListingByUrl:
    """Unit tests for find_listing_by_url (no real Odoo connection)."""

    def test_exact_match(self):
        record = {"id": 500, "x_name": "Godin Stadium HT"}
        conn, model = _make_mock_conn(lambda *a, **kw: [record])

        result = find_listing_by_url(conn, "https://reverb.com/item/94370297-godin")

        assert result == record
        conn.get_model.assert_called_once_with("x_listing")
        assert model.search_read.call_count == 1

    def test_fallback_to_partial_match(self):
        record = {"id": 42, "x_name": "Some Guitar"}
        conn, model = _make_mock_conn(lambda *a, **kw: [])
        model.search_read.side_effect = [[], [record]]

        result = find_listing_by_url(conn, "https://reverb.com/item/94370297-godin-stadium-ht")

        assert result == record
        assert model.search_read.call_count == 2

    def test_no_match_returns_none(self):
        conn, model = _make_mock_conn(lambda *a, **kw: [])

        result = find_listing_by_url(conn, "https://reverb.com/item/99999999-nonexistent")

        assert result is None

    def test_default_fields(self):
        record = {"id": 10, "x_name": "Test"}
        conn, model = _make_mock_conn(lambda *a, **kw: [record])

        find_listing_by_url(conn, "https://reverb.com/item/1-test")

        call_args = model.search_read.call_args
        assert call_args[0][1] == ListingRecord.odoo_fields()
