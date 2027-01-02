"""Tests for marketplace_reader — reading Guitars Canada and Kijiji ad pages."""

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from marketplace_reader import (
    SitePacer,
    parse_guitars_canada,
    parse_kijiji,
    read_ads,
    resolve_thread_keys,
    site_for_url,
)

AD_ID = "1745612328"
GC_URL = "https://www.guitarscanada.com/threads/some-guitar.352075/"
KIJIJI_URL = f"https://www.kijiji.ca/v-guitar/city-of-toronto/some-guitar/{AD_ID}"
KIJIJI_CATEGORY_URL = "https://www.kijiji.ca/b-guitar/city-of-toronto/c613l1700273"


# ── Page builders ────────────────────────────────────────────────────────


def gc_label(text: str) -> str:
    return (
        '<a href="/forums/electric-guitars.54/?listing_type=sell" class="labelLink">\n'
        f'  <span class="label label--listing label--sell ">{text}</span>\n</a>'
    )


def gc_page(label: str, price: str = "100.00", currency: str = "CAD") -> str:
    """Build a forum page. Its JSON-LD always claims InStock, as the live site does."""
    product = {
        "@type": "Thing",
        "offers": {
            "@type": "Offer",
            "price": price,
            "priceCurrency": currency,
            "availability": "https://schema.org/InStock",
        },
    }
    return (
        f"<html><body>{gc_label(label)}"
        f'<script type="application/ld+json">{json.dumps(product)}</script></body></html>'
    )


def kijiji_ad(status: str, price: dict[str, Any] | None) -> dict[str, Any]:
    return {"__typename": "StandardListing", "status": status, "price": price}


def cad_cents(amount: int) -> dict[str, Any]:
    return {"type": "FIXED", "amount": amount, "currency": "CAD"}


def kijiji_page(ads: dict[str, dict[str, Any]]) -> str:
    """Build a Kijiji page embedding *ads* keyed by ad id."""
    state = {f"StandardListing:{ad_id}": ad for ad_id, ad in ads.items()}
    data = {"props": {"pageProps": {"__APOLLO_STATE__": state}}}
    offer = {"offers": {"availability": "https://schema.org/InStock", "price": "1"}}
    return (
        f'<html><script type="application/ld+json">{json.dumps(offer)}</script>'
        f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></html>'
    )


# ── parse_guitars_canada ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "html, is_available, price",
    [
        pytest.param(gc_page("For Sale", "13500.00"), True, 13500.0, id="gc-for-sale"),
        pytest.param(gc_page("Sold", "17800.00"), False, 17800.0, id="gc-sold-despite-instock"),
        pytest.param(gc_page("For Trade", ""), True, None, id="gc-trade-without-price"),
        pytest.param(gc_page("Sold", "0.00"), False, None, id="gc-zero-price"),
        pytest.param(gc_page("For Sale", "100.00", "USD"), True, None, id="gc-usd-price"),
    ],
)
def test_parse_guitars_canada_reads_status_and_price(
    html: str, is_available: bool, price: float | None
):
    ad = parse_guitars_canada(html, GC_URL)

    assert ad.is_available is is_available
    assert ad.price == price
    assert ad.review_reason is None
    assert ad.resolved_url == GC_URL


@pytest.mark.parametrize(
    "html, reason",
    [
        pytest.param(gc_page("Want to Buy", "9999.00"), "Want to Buy", id="gc-want-to-buy"),
        pytest.param(gc_page("Reserved"), "Reserved", id="gc-unknown-label"),
        pytest.param(gc_page("For Sale") + gc_label("Sold"), "Sold", id="gc-conflicting-labels"),
        pytest.param("<html></html>", "label", id="gc-no-label"),
    ],
)
def test_parse_guitars_canada_leaves_unclear_ads_for_review(html: str, reason: str):
    ad = parse_guitars_canada(html, GC_URL)

    assert ad.is_available is None
    assert ad.price is None
    assert reason in (ad.review_reason or "")


# ── parse_kijiji ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "ads, is_available, price",
    [
        pytest.param(
            {AD_ID: kijiji_ad("ACTIVE", cad_cents(200000))}, True, 2000.0, id="kijiji-active"
        ),
        pytest.param(
            {AD_ID: kijiji_ad("EXPIRED", cad_cents(110000))}, False, 1100.0, id="kijiji-expired"
        ),
        pytest.param(
            {AD_ID: kijiji_ad("ACTIVE", {"type": "CONTACT"})},
            True,
            None,
            id="kijiji-please-contact",
        ),
        pytest.param(
            {
                "1748012698": kijiji_ad("ACTIVE", cad_cents(125000)),
                AD_ID: kijiji_ad("EXPIRED", cad_cents(110000)),
            },
            False,
            1100.0,
            id="kijiji-ignores-other-ads",
        ),
    ],
)
def test_parse_kijiji_reads_status_and_price(
    ads: dict[str, dict[str, Any]], is_available: bool, price: float | None
):
    ad = parse_kijiji(kijiji_page(ads), KIJIJI_URL, AD_ID)

    assert ad.is_available is is_available
    assert ad.price == price
    assert ad.review_reason is None


def test_parse_kijiji_treats_removed_ad_as_unavailable():
    ad = parse_kijiji("<html></html>", f"{KIJIJI_CATEGORY_URL}?adRemoved={AD_ID}", AD_ID)

    assert ad.is_available is False
    assert ad.price is None
    assert ad.review_reason is None


@pytest.mark.parametrize(
    "html, resolved_url, reason",
    [
        pytest.param(
            "<html></html>",
            f"{KIJIJI_CATEGORY_URL}?adRemoved=999",
            "ad data",
            id="kijiji-removed-other-id",
        ),
        pytest.param(
            kijiji_page({AD_ID: kijiji_ad("PENDING", cad_cents(100))}),
            KIJIJI_URL,
            "PENDING",
            id="kijiji-unknown-status",
        ),
        pytest.param("<html></html>", KIJIJI_URL, "ad data", id="kijiji-no-data"),
        pytest.param(
            '<script id="__NEXT_DATA__">{broken</script>',
            KIJIJI_URL,
            "ad data",
            id="kijiji-bad-json",
        ),
        pytest.param(
            '<script id="__NEXT_DATA__">{"props": null}</script>',
            KIJIJI_URL,
            "ad data",
            id="kijiji-unexpected-shape",
        ),
    ],
)
def test_parse_kijiji_leaves_unclear_ads_for_review(html: str, resolved_url: str, reason: str):
    ad = parse_kijiji(html, resolved_url, AD_ID)

    assert ad.is_available is None
    assert ad.price is None
    assert reason in (ad.review_reason or "")


# ── URLs ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url, expected",
    [
        pytest.param(
            "https://www.guitarscanada.com/posts/3503363/", "guitars_canada", id="gc-post"
        ),
        pytest.param("https://guitarscanada.com/threads/x.1/", "guitars_canada", id="gc-no-www"),
        pytest.param(KIJIJI_URL, "kijiji", id="kijiji"),
        pytest.param("https://kijiji.ca.example.com/v-guitar/x/1", None, id="lookalike-host"),
        pytest.param("Gibson Les Paul Special Tribute P-90", None, id="plain-text"),
        pytest.param("ftp://www.kijiji.ca/v-guitar/x/1", None, id="unsupported-scheme"),
        pytest.param("https://[broken", None, id="malformed-url"),
        pytest.param("https://reverb.com/item/1-g", None, id="reverb"),
        pytest.param("", None, id="empty"),
    ],
)
def test_site_for_url(url: str, expected: str | None):
    assert site_for_url(url) == expected


@pytest.mark.parametrize(
    "path",
    [
        pytest.param("some-guitars.339141/?nup=3417434#nupNotice", id="with-query"),
        pytest.param("renamed.339141/", id="renamed"),
        pytest.param("339141/", id="without-title"),
    ],
)
async def test_resolve_thread_keys_ignores_title_and_query(path: str):
    url = f"https://www.guitarscanada.com/threads/{path}"

    assert await resolve_thread_keys([url]) == {url: "thread:339141"}


# ── read_ads ─────────────────────────────────────────────────────────────


async def _read(
    handler: Callable[[httpx.Request], httpx.Response], urls: list[str]
) -> dict[str, Any]:
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
        return await read_ads(urls, client=client, pacer=SitePacer(0))


async def test_read_ads_follows_redirect_to_removed_ad():
    def handler(request: httpx.Request) -> httpx.Response:
        if "adRemoved" in request.url.params:
            return httpx.Response(200, text="<html></html>")
        return httpx.Response(302, headers={"Location": f"{KIJIJI_CATEGORY_URL}?adRemoved={AD_ID}"})

    ads = await _read(handler, [KIJIJI_URL])

    assert ads[KIJIJI_URL].is_available is False


async def test_read_ads_supports_old_kijiji_links():
    url = f"https://www.kijiji.ca/v-view-details.html?adId={AD_ID}"
    page = kijiji_page({AD_ID: kijiji_ad("ACTIVE", cad_cents(5000))})

    ads = await _read(lambda _: httpx.Response(200, text=page), [url])

    assert ads[url].price == 50.0


def _status(code: int) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _: httpx.Response(code, text=gc_page("Sold"))


def _timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


def _other_host(request: httpx.Request) -> httpx.Response:
    if request.url.host == "login.example.com":
        return httpx.Response(200, text=gc_page("Sold"))
    return httpx.Response(302, headers={"Location": "https://login.example.com/"})


@pytest.mark.parametrize(
    "handler",
    [
        pytest.param(_status(404), id="404"),
        pytest.param(_status(403), id="403"),
        pytest.param(_status(500), id="500"),
        pytest.param(_timeout, id="timeout"),
        pytest.param(_other_host, id="redirected-to-another-host"),
    ],
)
async def test_read_ads_reports_problem_for_review(
    handler: Callable[[httpx.Request], httpx.Response],
):
    ads = await _read(handler, [GC_URL])

    assert ads[GC_URL].is_available is None
    assert ads[GC_URL].price is None
    assert ads[GC_URL].review_reason


async def test_read_ads_one_failure_does_not_affect_others():
    def handler(request: httpx.Request) -> httpx.Response:
        if "kijiji" in request.url.host:
            return httpx.Response(500)
        return httpx.Response(200, text=gc_page("For Sale"))

    ads = await _read(handler, [KIJIJI_URL, GC_URL])

    assert ads[KIJIJI_URL].review_reason
    assert ads[GC_URL].is_available is True


async def test_read_ads_skips_unsupported_urls():
    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"unexpected request to {request.url}")

    assert await _read(handler, ["https://reverb.com/item/1-g", "plain text", ""]) == {}


async def test_read_ads_fetches_repeated_url_once():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text=gc_page("For Sale"))

    ads = await _read(handler, [GC_URL, GC_URL])

    assert list(ads) == [GC_URL]
    assert len(requests) == 1


def test_pacer_spaces_same_site_across_threads():
    pacer = SitePacer(10)

    with ThreadPoolExecutor(max_workers=4) as pool:
        waits = sorted(pool.map(pacer.reserve, ["kijiji"] * 4))

    assert waits == pytest.approx([0, 10, 20, 30], abs=1)
    assert pacer.reserve("guitars_canada") == 0


async def test_read_ads_reports_unusable_link_for_review():
    url = "https://www.kijiji.ca:bad/v-guitar/x/1"

    ads = await _read(lambda _: httpx.Response(200), [url])

    assert ads[url].review_reason


def test_parse_kijiji_ignores_price_of_unexpected_shape():
    page = kijiji_page({AD_ID: {"status": "EXPIRED", "price": "1100"}})

    ad = parse_kijiji(page, KIJIJI_URL, AD_ID)

    assert ad.is_available is False
    assert ad.price is None


@pytest.mark.parametrize(
    "html",
    [
        pytest.param(
            '<script id="__NEXT_DATA__">' + "[" * 200_000 + "</script>", id="deeply-nested-data"
        ),
        pytest.param(
            kijiji_page({AD_ID: kijiji_ad("ACTIVE", cad_cents(10**400))}), id="huge-price"
        ),
    ],
)
async def test_read_ads_reports_unexpected_parsing_error_for_review(html: str):
    ads = await _read(lambda _: httpx.Response(200, text=html), [KIJIJI_URL])

    assert ads[KIJIJI_URL].is_available is None
    assert ads[KIJIJI_URL].review_reason


async def test_read_ads_default_client_follows_post_links(monkeypatch: pytest.MonkeyPatch):
    post_url = "https://www.guitarscanada.com/posts/1/"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/posts/1/":
            return httpx.Response(301, headers={"Location": GC_URL})
        return httpx.Response(200, text=gc_page("Sold"))

    client_class = partial(httpx.AsyncClient, transport=httpx.MockTransport(handler))
    monkeypatch.setattr("marketplace_reader.httpx.AsyncClient", client_class)

    ads = await read_ads([post_url], pacer=SitePacer(0))

    assert ads[post_url].is_available is False
    assert ads[post_url].resolved_url == GC_URL


async def test_read_ads_waits_for_its_slot(monkeypatch: pytest.MonkeyPatch):
    sleep = AsyncMock()
    monkeypatch.setattr("marketplace_reader.asyncio.sleep", sleep)
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=gc_page("For Sale")))

    async with httpx.AsyncClient(transport=transport) as client:
        await read_ads([GC_URL, f"{GC_URL}?page=2"], client=client, pacer=SitePacer(10))

    waits = sorted(call.args[0] for call in sleep.await_args_list)
    assert waits == pytest.approx([0, 10], abs=1)


# ── resolve_thread_keys ──────────────────────────────────────────────────


async def test_resolve_thread_keys_follows_only_post_links():
    requested: list[str] = []
    posts = {"/posts/1/": 301, "/posts/2/": 404}

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(f"{request.method} {request.url.path}")
        return httpx.Response(posts[request.url.path], headers={"Location": GC_URL})

    base = "https://www.guitarscanada.com"
    conversation = f"{base}/conversations/x.279804/"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        keys = await resolve_thread_keys(
            [GC_URL, f"{base}/posts/1/", f"{base}/posts/2/", conversation, KIJIJI_URL],
            client=client,
            pacer=SitePacer(0),
        )

    assert keys == {
        GC_URL: "thread:352075",
        f"{base}/posts/1/": "thread:352075",
        f"{base}/posts/2/": None,
        conversation: None,
    }
    assert sorted(requested) == ["HEAD /posts/1/", "HEAD /posts/2/"]


async def test_resolve_thread_keys_survives_network_errors():
    url = "https://www.guitarscanada.com/posts/1/"
    async with httpx.AsyncClient(transport=httpx.MockTransport(_timeout)) as client:
        assert await resolve_thread_keys([url], client=client, pacer=SitePacer(0)) == {url: None}
