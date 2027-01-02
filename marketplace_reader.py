"""
Read the price and availability of saved Guitars Canada and Kijiji ads.

Parsers are pure functions over page HTML; :func:`read_ads` does the fetching. Anything that
cannot be read with confidence comes back with a ``review_reason`` and no data, so callers never
mistake a blocked or redesigned page for a sold item.

Both sites publish JSON-LD ``availability`` as ``InStock`` even on sold and expired ads, so it is
deliberately never used.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import re
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from loguru import logger
from pydantic import BaseModel

GUITARS_CANADA = "guitars_canada"
KIJIJI = "kijiji"

_SITE_BY_HOST = {
    "guitarscanada.com": GUITARS_CANADA,
    "www.guitarscanada.com": GUITARS_CANADA,
    "kijiji.ca": KIJIJI,
    "www.kijiji.ca": KIJIJI,
}

#: Guitars Canada listing label → is the item still available?
_AVAILABILITY_BY_LABEL = {"For Sale": True, "For Trade": True, "Sold": False}

#: Kijiji ad status → is the item still available?
_AVAILABILITY_BY_STATUS = {"ACTIVE": True, "EXPIRED": False}

_CURRENCY = "CAD"
_CENTS_PER_DOLLAR = 100
_REQUEST_TIMEOUT_SECONDS = 25.0
_REQUEST_INTERVAL_SECONDS = 2.0

_LISTING_LABEL_RE = re.compile(
    r'class="[^"]*\blabelLink\b[^"]*"[^>]*>\s*'
    r'<span[^>]*class="[^"]*\blabel--listing\b[^"]*"[^>]*>([^<]*)<'
)
_JSON_LD_RE = re.compile(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.DOTALL)
_NEXT_DATA_RE = re.compile(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)
_THREAD_RE = re.compile(r"^/threads/(?:[^/]*\.)?(\d+)(?:/|$)")
_POST_RE = re.compile(r"^/posts/\d+(?:/|$)")
_KIJIJI_AD_ID_RE = re.compile(r"/(\d+)/?$")


class MarketplaceAd(BaseModel):
    """What an ad page says about the item right now."""

    resolved_url: str = ""
    #: ``None`` when the page does not say.
    is_available: bool | None = None
    #: Positive CAD amount, or ``None`` when there is no usable price.
    price: float | None = None
    #: When set, nothing on the page was trusted and a human should look.
    review_reason: str | None = None


class SitePacer:
    """Space out requests to each site.

    Uses a thread lock rather than an asyncio one because ``validate --all`` runs a separate
    event loop in every worker thread.
    """

    def __init__(self, interval_seconds: float) -> None:
        self._interval_seconds = interval_seconds
        self._next_slot: dict[str, float] = {}
        self._lock = threading.Lock()

    def reserve(self, site: str) -> float:
        """Claim the next slot for *site* and return how many seconds to wait for it."""
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next_slot.get(site, now))
            self._next_slot[site] = slot + self._interval_seconds
            return slot - now


DEFAULT_PACER = SitePacer(_REQUEST_INTERVAL_SECONDS)


# ---------------------------------------------------------------------------
# URLs
# ---------------------------------------------------------------------------


def site_for_url(url: str) -> str | None:
    """Return the supported site *url* belongs to, or ``None``."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    return _SITE_BY_HOST.get(parts.hostname or "")


def _thread_key(url: str) -> str | None:
    """Identify the Guitars Canada thread in *url*, ignoring its title and query."""
    if site_for_url(url) != GUITARS_CANADA:
        return None
    match = _THREAD_RE.match(urlsplit(url).path)
    return f"thread:{match[1]}" if match else None


def _is_post(url: str) -> bool:
    return _POST_RE.match(urlsplit(url).path) is not None


def _kijiji_ad_id(url: str) -> str | None:
    parts = urlsplit(url)
    if ad_ids := parse_qs(parts.query).get("adId"):
        return ad_ids[0]
    match = _KIJIJI_AD_ID_RE.search(parts.path)
    return match[1] if match else None


def _is_removed_kijiji_ad(resolved_url: str, ad_id: str) -> bool:
    """Kijiji redirects a deleted ad to its category page with ``?adRemoved=<ad id>``."""
    return ad_id in parse_qs(urlsplit(resolved_url).query).get("adRemoved", [])


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _cad_price(amount: Any, currency: Any) -> float | None:
    """Return *amount* as a positive CAD price, or ``None`` if it is not one."""
    if currency != _CURRENCY:
        return None
    try:
        price = float(amount)
    except (TypeError, ValueError):
        return None
    return price if price > 0 else None


def _json_ld_price(html: str) -> float | None:
    for block in _JSON_LD_RE.findall(html):
        try:
            data = json.loads(block, strict=False)
        except json.JSONDecodeError:
            continue
        offers = data.get("offers") if isinstance(data, dict) else None
        if isinstance(offers, dict):
            return _cad_price(offers.get("price"), offers.get("priceCurrency"))
    return None


def parse_guitars_canada(html: str, resolved_url: str) -> MarketplaceAd:
    """Read a Guitars Canada thread. The listing label is the only reliable status."""
    labels = {html_lib.unescape(text).strip() for text in _LISTING_LABEL_RE.findall(html)}
    if not labels:
        return MarketplaceAd(resolved_url=resolved_url, review_reason="no listing label found")
    if len(labels) > 1:
        reason = f"several listing labels: {', '.join(sorted(labels))}"
        return MarketplaceAd(resolved_url=resolved_url, review_reason=reason)

    label = labels.pop()
    is_available = _AVAILABILITY_BY_LABEL.get(label)
    if is_available is None:
        return MarketplaceAd(resolved_url=resolved_url, review_reason=f"labelled '{label}'")
    return MarketplaceAd(
        resolved_url=resolved_url, is_available=is_available, price=_json_ld_price(html)
    )


def _kijiji_ad_data(html: str, ad_id: str) -> dict[str, Any] | None:
    """Return the embedded record for *ad_id*; the page also embeds other sellers' ads."""
    match = _NEXT_DATA_RE.search(html)
    if not match:
        return None
    try:
        data = json.loads(match[1])
        ad = data["props"]["pageProps"]["__APOLLO_STATE__"][f"StandardListing:{ad_id}"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return None
    return ad if isinstance(ad, dict) else None


def parse_kijiji(html: str, resolved_url: str, ad_id: str) -> MarketplaceAd:
    """Read the Kijiji ad *ad_id*."""
    if _is_removed_kijiji_ad(resolved_url, ad_id):
        return MarketplaceAd(resolved_url=resolved_url, is_available=False)

    ad = _kijiji_ad_data(html, ad_id)
    if ad is None:
        return MarketplaceAd(resolved_url=resolved_url, review_reason="no ad data found")

    status = ad.get("status")
    is_available = _AVAILABILITY_BY_STATUS.get(str(status))
    if is_available is None:
        return MarketplaceAd(resolved_url=resolved_url, review_reason=f"ad status is {status}")

    price = ad.get("price")
    price = price if isinstance(price, dict) else {}
    cents = _cad_price(price.get("amount"), price.get("currency"))
    return MarketplaceAd(
        resolved_url=resolved_url,
        is_available=is_available,
        price=cents / _CENTS_PER_DOLLAR if cents else None,
    )


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


def _new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(follow_redirects=True, timeout=_REQUEST_TIMEOUT_SECONDS)


async def _resolve_post(url: str, client: httpx.AsyncClient, pacer: SitePacer) -> str | None:
    """Return the thread a ``/posts/`` link redirects to, without downloading the thread."""
    await asyncio.sleep(pacer.reserve(GUITARS_CANADA))
    try:
        response = await client.head(url, follow_redirects=False)
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        logger.warning("Could not resolve {}: {}", url, type(e).__name__)
        return None
    if not response.has_redirect_location:
        logger.warning("Could not resolve {}: HTTP {}", url, response.status_code)
        return None
    return _thread_key(urljoin(url, response.headers["Location"]))


async def resolve_thread_keys(
    urls: list[str],
    *,
    client: httpx.AsyncClient | None = None,
    pacer: SitePacer = DEFAULT_PACER,
) -> dict[str, str | None]:
    """Map each Guitars Canada URL to its thread, or ``None`` if that cannot be told.

    ``/posts/`` links do not name their thread, so each one costs a small request.
    """
    keys = {url: _thread_key(url) for url in urls if site_for_url(url) == GUITARS_CANADA}
    posts = [url for url, key in keys.items() if key is None and _is_post(url)]
    if not posts:
        return keys
    if client is None:
        async with _new_client() as own_client:
            return await resolve_thread_keys(urls, client=own_client, pacer=pacer)

    resolved = await asyncio.gather(*[_resolve_post(url, client, pacer) for url in posts])
    return keys | dict(zip(posts, resolved, strict=True))


async def _read_ad(
    url: str, site: str, client: httpx.AsyncClient, pacer: SitePacer
) -> MarketplaceAd:
    ad_id = _kijiji_ad_id(url) if site == KIJIJI else None
    if site == KIJIJI and ad_id is None:
        return MarketplaceAd(resolved_url=url, review_reason="no ad number in the link")

    await asyncio.sleep(pacer.reserve(site))
    try:
        response = await client.get(url)
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        reason = f"could not load the page ({type(e).__name__})"
        return MarketplaceAd(resolved_url=url, review_reason=reason)

    resolved_url = str(response.url)
    if site_for_url(resolved_url) != site:
        return MarketplaceAd(resolved_url=resolved_url, review_reason="redirected to another site")
    is_removed = ad_id is not None and _is_removed_kijiji_ad(resolved_url, ad_id)
    if response.status_code != httpx.codes.OK and not is_removed:
        reason = f"page returned HTTP {response.status_code}"
        return MarketplaceAd(resolved_url=resolved_url, review_reason=reason)

    try:
        if ad_id is not None:
            return parse_kijiji(response.text, resolved_url, ad_id)
        return parse_guitars_canada(response.text, resolved_url)
    # Catch all: pages are arbitrary input, and one bad ad must not lose its model's other results.
    except Exception as e:
        logger.exception("Could not parse {}", url)
        reason = f"could not read the page ({type(e).__name__})"
        return MarketplaceAd(resolved_url=resolved_url, review_reason=reason)


async def read_ads(
    urls: list[str],
    *,
    client: httpx.AsyncClient | None = None,
    pacer: SitePacer = DEFAULT_PACER,
) -> dict[str, MarketplaceAd]:
    """Read every supported ad in *urls*, keyed by URL. Unsupported URLs are left out."""
    sites = {url: site for url in urls if (site := site_for_url(url))}
    if not sites:
        return {}
    if client is None:
        async with _new_client() as own_client:
            return await read_ads(urls, client=own_client, pacer=pacer)

    ads = await asyncio.gather(*[_read_ad(url, site, client, pacer) for url, site in sites.items()])
    for url, ad in zip(sites, ads, strict=True):
        if ad.review_reason:
            logger.warning("Needs review: {} — {}", url, ad.review_reason)
    return dict(zip(sites, ads, strict=True))
