"""
Connect to an Odoo instance using odoo-client-lib.

Credentials are supplied as explicit arguments (sourced from environment
variables / CLI options by the caller).
"""

import random
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

import httpx
import odoolib
import odoolib.tools
from loguru import logger

#: Read timeout for Odoo JSON-RPC calls.  odoolib uses httpx's 5 s default,
#: which writes that cascade into stored computed fields routinely exceed.
ODOO_RPC_TIMEOUT_SECONDS = 120.0

#: How often a retryable Odoo call is sent before giving up.
ODOO_MAX_ATTEMPTS = 5

#: Longest wait between two attempts, even if ``Retry-After`` asks for more.
MAX_RETRY_DELAY_SECONDS = 60.0

#: Random extra wait, so threads rejected together do not all retry together.
_RETRY_JITTER_SECONDS = 1.0

# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------


def _hostname_from_url(raw: str) -> str:
    """Extract a clean hostname from a possibly-full URL.

    ``https://reverb2odoo.odoo.com/odoo`` → ``reverb2odoo.odoo.com``
    ``localhost`` → ``localhost``
    """
    if "://" in raw:
        return urlparse(raw).hostname or raw
    return raw.split("/")[0]


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------


def _retry_delay(error: Exception, attempt: int) -> float:
    """Return how long to wait after *attempt* failed with *error*.

    Uses the response's ``Retry-After`` seconds if present, else ``2 ** attempt`` plus jitter.
    """
    if isinstance(error, httpx.HTTPStatusError):
        retry_after = error.response.headers.get("Retry-After", "")
        if retry_after.isdecimal():
            return min(float(retry_after), MAX_RETRY_DELAY_SECONDS)
    backoff = 2**attempt + random.uniform(0, _RETRY_JITTER_SECONDS)
    return min(backoff, MAX_RETRY_DELAY_SECONDS)


def call_with_retry[T](
    call: Callable[[], T], *, retry_on: type[Exception] | tuple[type[Exception], ...]
) -> T:
    """Return ``call()``, retrying with backoff while it raises *retry_on*.

    The last error propagates after :data:`ODOO_MAX_ATTEMPTS` attempts.
    """
    for attempt in range(1, ODOO_MAX_ATTEMPTS):
        try:
            return call()
        except retry_on as e:
            delay = _retry_delay(e, attempt)
            logger.warning(
                "Odoo call failed with {} (attempt {}/{}), retrying in {:.1f}s…",
                type(e).__name__,
                attempt,
                ODOO_MAX_ATTEMPTS,
                delay,
            )
            time.sleep(delay)
    return call()


def _post_rpc(*args: Any, **kwargs: Any) -> httpx.Response:
    """``httpx.post`` with :data:`ODOO_RPC_TIMEOUT_SECONDS`, retried if Odoo never ran the call.

    Odoo's front end answers 429 with an HTML page, which odoolib would try to parse as JSON.
    A 429 or a failed connection means Odoo never ran the call, so resending is safe even for
    writes.  Other errors give no such guarantee and are passed through.
    """

    def post() -> httpx.Response:
        response = httpx.post(*args, timeout=ODOO_RPC_TIMEOUT_SECONDS, **kwargs)
        if response.status_code == httpx.codes.TOO_MANY_REQUESTS:
            response.raise_for_status()
        return response

    return call_with_retry(post, retry_on=(httpx.HTTPStatusError, httpx.ConnectError))


def _patch_odoolib_transport() -> None:
    """Make odoolib send its JSON-RPC calls through :func:`_post_rpc`.

    HACK: odoolib exposes no timeout or retry option and calls the module-level
    ``httpx.post`` from ``odoolib.tools.json_rpc``.  Swapping that module's
    ``httpx`` reference scopes the override to odoolib without touching
    ``httpx.post`` for the rest of the process.
    """
    odoolib.tools.httpx = SimpleNamespace(post=_post_rpc)


def get_connection(
    hostname: str,
    database: str,
    login: str,
    password: str,
) -> odoolib.main.Connection:
    """Return an authenticated ``odoolib`` connection.

    *hostname* may be a full URL (``https://mydb.odoo.com/odoo``) or a
    bare host (``localhost``).  Protocol and port are inferred from the
    URL scheme.
    """
    clean_host = _hostname_from_url(hostname)

    is_https = hostname.startswith("https://")
    protocol = "jsonrpcs" if is_https else "jsonrpc"
    port = 443 if is_https else 8069

    logger.info("Connecting to Odoo at {}:{} ({})…", clean_host, port, protocol)

    _patch_odoolib_transport()
    connection = odoolib.get_connection(
        hostname=clean_host,
        database=database,
        login=login,
        password=password,
        protocol=protocol,
        port=port,
    )
    return connection


# ---------------------------------------------------------------------------
# Model helpers
# ---------------------------------------------------------------------------
#
# Field lists for x_gear, x_listing and x_models now live on the pydantic
# classes in ``models.py`` — see ``GearRecord.odoo_fields()``,
# ``ListingRecord.odoo_fields()``, ``ModelsRecord.odoo_fields()``.
#
# Only x_guitar still has a flat field list here, because it is being
# decommissioned (migration to x_gear + x_listing is in progress) and no
# longer needs a typed wrapper.


# ---------------------------------------------------------------------------
# x_guitar lookups (legacy — kept during transition from x_guitar to x_gear)
# ---------------------------------------------------------------------------

#: Fields typically needed when looking up a guitar entry.
GUITAR_FIELDS: list[str] = [
    "x_name",
    "x_studio_url",
    "x_studio_models",
    "x_studio_value",
    "x_studio_best_price",
    "x_studio_best_price_ht",
    "x_studio_shipping",
    "x_studio_taxed",
    "x_studio_is_available",
    "x_studio_active",
    "x_studio_accept_offers",
    "x_studio_score",
    "x_studio_model_type",
    "x_studio_currency_id",
    "x_studio_average",
    "x_studio_my_cad_ttc",
    "x_studio_target_price_ht",
    "x_studio_target_price_ttc",
    "x_studio_published_at",
]


def find_guitar_by_url(
    conn: odoolib.main.Connection,
    url: str,
    fields: list[str] | None = None,
) -> dict | None:
    """Look up a single ``x_guitar`` record by its Reverb / listing URL.

    The search tries, in order:

    1. **Exact match** on ``x_studio_url``.
    2. **Partial match** using the Reverb item ID extracted from the URL
       (e.g. ``94370297`` from
       ``https://reverb.com/item/94370297-godin-stadium-…``).

    Parameters
    ----------
    conn:
        An authenticated ``odoolib`` connection.
    url:
        The full listing URL to search for.
    fields:
        Fields to return.  Defaults to :data:`GUITAR_FIELDS`.

    Returns
    -------
    dict | None
        The matching record, or ``None`` if nothing was found.
    """
    if fields is None:
        fields = GUITAR_FIELDS

    model = conn.get_model("x_guitar")

    # 1. Exact match ----------------------------------------------------------
    results = model.search_read([("x_studio_url", "=", url)], fields, limit=1)
    if results:
        logger.success("Exact URL match → id={}", results[0]["id"])
        return results[0]

    # 2. Partial match on Reverb item ID --------------------------------------
    item_id = _extract_reverb_item_id(url)
    if item_id:
        logger.debug("Trying partial match with Reverb item ID '{}'…", item_id)
        results = model.search_read(
            [("x_studio_url", "ilike", item_id)],
            fields,
            limit=1,
        )
        if results:
            logger.success("Partial URL match (item {}) → id={}", item_id, results[0]["id"])
            return results[0]

    logger.warning("No x_guitar record found for URL: {}", url)
    return None


def find_listing_by_url(
    conn: odoolib.main.Connection,
    url: str,
    fields: list[str] | None = None,
) -> dict | None:
    """Look up a single ``x_listing`` record by its marketplace URL.

    The search tries, in order:

    1. **Exact match** on ``x_url``.
    2. **Partial match** using the Reverb item ID extracted from the URL.

    Parameters
    ----------
    conn:
        An authenticated ``odoolib`` connection.
    url:
        The full listing URL to search for.
    fields:
        Fields to return.  Defaults to ``ListingRecord.odoo_fields()``.

    Returns
    -------
    dict | None
        The matching record, or ``None`` if nothing was found.
    """
    if fields is None:
        from models import ListingRecord

        fields = ListingRecord.odoo_fields()

    model = conn.get_model("x_listing")

    results = model.search_read([("x_url", "=", url)], fields, limit=1)
    if results:
        logger.success("Exact URL match → id={}", results[0]["id"])
        return results[0]

    item_id = _extract_reverb_item_id(url)
    if item_id:
        logger.debug("Trying partial match with Reverb item ID '{}'…", item_id)
        results = model.search_read(
            [("x_url", "ilike", item_id)],
            fields,
            limit=1,
        )
        if results:
            logger.success("Partial URL match (item {}) → id={}", item_id, results[0]["id"])
            return results[0]

    logger.warning("No x_listing record found for URL: {}", url)
    return None


def _extract_reverb_item_id(url: str) -> str | None:
    """Extract the numeric Reverb item ID from a URL.

    ``https://reverb.com/item/94370297-godin-…`` → ``"94370297"``

    Returns ``None`` when the URL does not look like a Reverb item link.
    """
    # Path looks like /item/94370297-slug-text
    parsed = urlparse(url)
    parts = parsed.path.strip("/").split("/")
    if len(parts) >= 2 and parts[-2] == "item":
        slug = parts[-1]
        # The item ID is the leading digits before the first hyphen
        segment = slug.split("-", 1)[0]
        if segment.isdigit():
            return segment
    return None
