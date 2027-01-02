"""MCP tool: list x_listing records by availability with asking-price medians per period.

Reads only the fields it needs, in batches: listing images and notes are heavy
enough to exhaust Odoo's memory when many records are serialized at once.
Statistics always cover every deduplicated match, not just the displayed page.
"""

from __future__ import annotations

import re
import statistics
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from loguru import logger

from models import ListingRecord
from odoo_mcp.tools.search_listings import _label, _scalar

LISTING_FIELDS: list[str] = [
    "id",
    "x_url",
    "x_platform",
    "x_status",
    "x_condition",
    "x_published_at",
    "x_price",
    "x_shipping",
    "x_currency_id",
    "x_is_available",
    "x_studio_unavailable_date_1",
    "x_model_id",
]
LISTING_ORDER = "x_published_at desc nulls last, id desc"
BATCH_SIZE = 500
MAX_LIMIT = 500
MIN_LISTINGS_FOR_QUARTILES = 4
GROUP_BY_CHOICES = ("month", "quarter", "none")
DATE_FORMAT = "%Y-%m-%d"

CLOSING_NOTE = (
    "Prix demandés, pas prix de vente. Périodes par date de publication, pas de retrait. "
    "`Retirée` vide : date de retrait non enregistrée."
)

_REVERB_ITEM_RE = re.compile(r"/item/(\d+)")
_REVERB_KEY_PREFIX = "reverb:"


# ---------------------------------------------------------------------------
# Input validation and domain
# ---------------------------------------------------------------------------


def _is_iso_date(value: str) -> bool:
    try:
        return datetime.strptime(value, DATE_FORMAT).strftime(DATE_FORMAT) == value
    except ValueError:
        return False


def _validation_error(filters: dict[str, Any], group_by: str, limit: int, offset: int) -> str:
    """Return a readable message for the first invalid argument, or ``""``."""
    if filters["model_id"] is None and not filters["query"] and not filters["brand"]:
        return "Erreur : indiquer au moins un filtre parmi `model_id`, `query` ou `brand`."
    if group_by not in GROUP_BY_CHOICES:
        choices = ", ".join(GROUP_BY_CHOICES)
        return f"Erreur : `group_by` invalide ({group_by}). Valeurs acceptées : {choices}."
    for name in ("published_after", "published_before"):
        if filters[name] and not _is_iso_date(filters[name]):
            return f"Erreur : `{name}` invalide ({filters[name]}). Format attendu : YYYY-MM-DD."
    if not 1 <= limit <= MAX_LIMIT:
        return f"Erreur : `limit` invalide ({limit}). Valeur attendue : de 1 à {MAX_LIMIT}."
    if offset < 0:
        return f"Erreur : `offset` invalide ({offset}). Valeur attendue : 0 ou plus."
    return ""


def _matching_model_ids(conn: Any, query: str, brand: str) -> list[int]:
    domain: list = []
    if query:
        domain.append(("x_name", "ilike", query))
    if brand:
        domain.append(("x_studio_partner_id", "ilike", brand))
    return [row["id"] for row in conn.get_model("x_models").search_read(domain, ["id"])]


def _build_domain(filters: dict[str, Any]) -> list:
    """Build the x_listing domain for every filter except ``query`` and ``brand``."""
    # Explicit on x_active so the result never depends on Odoo's implicit active_test.
    domain: list = [
        ("x_active", "in", [True, False])
        if filters["include_archived"]
        else ("x_active", "=", True)
    ]
    if filters["model_id"] is not None:
        domain.append(("x_model_id", "=", filters["model_id"]))
    if filters["is_available"] is not None:
        domain.append(("x_is_available", "=", filters["is_available"]))
    if filters["platform"]:
        domain.append(("x_platform", "=", filters["platform"]))
    if filters["published_after"]:
        domain.append(("x_published_at", ">=", f"{filters['published_after']} 00:00:00"))
    if filters["published_before"]:
        domain.append(("x_published_at", "<", f"{filters['published_before']} 00:00:00"))
    if filters["exclude_own"]:
        domain.append(("x_gear_id", "=", False))
    return domain


# ---------------------------------------------------------------------------
# Reading and deduplication
# ---------------------------------------------------------------------------


def _read_listings(conn: Any, domain: list) -> list[ListingRecord]:
    """Read every matching listing, one batch at a time."""
    proxy = conn.get_model("x_listing")
    listings: list[ListingRecord] = []
    while True:
        rows: list[dict] = proxy.search_read(
            domain,
            LISTING_FIELDS,
            offset=len(listings),
            limit=BATCH_SIZE,
            order=LISTING_ORDER,
        )
        listings.extend(ListingRecord.from_odoo(row) for row in rows)
        if len(rows) < BATCH_SIZE:
            return listings


def dedup_key(url: str | None) -> str | None:
    """Return the identity of a listing URL, or ``None`` when there is no URL.

    Reverb slugs change over time, so only the numeric item id counts there.
    """
    if not url:
        return None
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if host == "reverb.com" or host.endswith(".reverb.com"):
        match = _REVERB_ITEM_RE.search(parsed.path)
        if match:
            return f"{_REVERB_KEY_PREFIX}{match.group(1)}"
    return parsed._replace(query="", fragment="").geturl()


def _deduplicate(listings: list[ListingRecord]) -> list[ListingRecord]:
    """Keep the highest id per URL identity, preserving the original order."""
    newest_id: dict[str, int] = {}
    for listing in listings:
        key = dedup_key(listing.x_url)
        if key is not None:
            newest_id[key] = max(listing.id, newest_id.get(key, 0))
    return [
        listing
        for listing in listings
        if (key := dedup_key(listing.x_url)) is None or newest_id[key] == listing.id
    ]


def _is_unverified(listing: ListingRecord) -> bool:
    """True when "unavailable" may just mean "never checked".

    Only Reverb listings get their availability refreshed by sync/validate, and
    Odoo reads a boolean that was never set as ``False``.
    """
    key = dedup_key(listing.x_url) or ""
    return not listing.x_is_available and not key.startswith(_REVERB_KEY_PREFIX)


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


def period_label(published_at: str, group_by: str) -> str:
    """Return the ``2026-09`` or ``2026-Q3`` label of an Odoo datetime string."""
    year, month = published_at[:4], published_at[5:7]
    if group_by == "month":
        return f"{year}-{month}"
    return f"{year}-Q{(int(month) - 1) // 3 + 1}"


def _format_price(value: float | None) -> str:
    if value is None:
        return ""
    return f"{value:.2f}".removesuffix(".00")


def _render_period_table(priced: list[ListingRecord], group_by: str) -> list[str]:
    prices_by_period: dict[str, list[float]] = {}
    for listing in priced:
        if listing.x_published_at:
            label = period_label(listing.x_published_at, group_by)
            prices_by_period.setdefault(label, []).append(listing.x_price or 0)

    lines = ["| Période | n | p25 | Médiane | p75 |", "|---|---:|---:|---:|---:|"]
    for label in sorted(prices_by_period, reverse=True):
        prices = prices_by_period[label]
        p25 = p75 = None
        if len(prices) >= MIN_LISTINGS_FOR_QUARTILES:
            p25, _, p75 = statistics.quantiles(prices, n=4, method="inclusive")
        cells = [_format_price(v) for v in (p25, statistics.median(prices), p75)]
        lines.append(f"| {label} | {len(prices)} | {' | '.join(cells)} |")
    return lines


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _count(number: int, singular: str, plural: str) -> str:
    return f"{number} {singular if number < 2 else plural}"


def _describe(filters: dict[str, Any]) -> str:
    """Render the filters in use as ``name=value`` pairs, skipping the empty ones."""
    return ", ".join(
        f"{name}={value}"
        for name, value in filters.items()
        if name == "is_available" or value not in (None, "")
    )


def _title(filters: dict[str, Any], listings: list[ListingRecord]) -> str:
    if filters["model_id"] is not None:
        subject = _label(listings[0].x_model_id)
    else:
        subject = " ".join(part for part in (filters["brand"], filters["query"]) if part)
    return f"# Listing History: {subject} (is_available={filters['is_available']})"


def _render_row(listing: ListingRecord) -> str:
    price = _format_price(listing.x_price)
    cells = [
        str(listing.id),
        _scalar(listing.x_published_at)[:10],
        _scalar(listing.x_studio_unavailable_date_1),
        f"{price} {_label(listing.x_currency_id)}".strip(),
        _format_price(listing.x_shipping),
        "oui" if listing.x_is_available else "non",
        _scalar(listing.x_status),
        _scalar(listing.x_platform),
        _scalar(listing.x_condition),
        _label(listing.x_model_id),
        _scalar(listing.x_url),
    ]
    escaped = [cell.replace("|", "\\|") for cell in cells]
    return f"| {' | '.join(escaped)} |"


def _render_summary(listings: list[ListingRecord], duplicates: int, group_by: str) -> list[str]:
    priced = [listing for listing in listings if listing.x_price]
    undated = sum(not listing.x_published_at for listing in listings)
    lines = [
        f"{_count(len(listings), 'annonce', 'annonces')}, "
        f"{_count(duplicates, 'doublon retiré', 'doublons retirés')}, "
        f"{len(listings) - len(priced)} sans prix, {undated} sans date"
    ]
    if priced:
        currencies = "/".join(sorted({_label(x.x_currency_id) for x in priced} - {""}))
        median = _format_price(statistics.median(x.x_price or 0 for x in priced))
        lines.append(f"Médiane globale : {median} {currencies}".rstrip())

    unverified = sum(_is_unverified(listing) for listing in listings)
    if unverified:
        lines.append(
            f"Attention : {_count(unverified, 'annonce', 'annonces')} hors Reverb en `non`, "
            "disponibilité non vérifiée automatiquement."
        )
    if priced and group_by != "none":
        lines += ["", *_render_period_table(priced, group_by)]
    return lines


def _render_page(listings: list[ListingRecord], limit: int, offset: int) -> list[str]:
    total = len(listings)
    page = listings[offset : offset + limit]
    if not page:
        return [f"## Annonces (0 sur {total})", f"Aucune annonce à partir de offset={offset}."]

    end = offset + len(page)
    lines = [
        f"## Annonces ({offset + 1}-{end} sur {total})",
        "| id | Publiée | Retirée | Prix | Port | Dispo | Statut | Plateforme | Condition "
        "| Modèle | URL |",
        "|---:|---|---|---:|---:|---|---|---|---|---|---|",
        *(_render_row(listing) for listing in page),
    ]
    if end < total:
        lines += ["", f"Suite : offset={end}"]
    return lines


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def run(
    conn: Any,
    model_id: int | None = None,
    query: str = "",
    brand: str = "",
    is_available: bool | None = False,
    platform: str = "",
    published_after: str = "",
    published_before: str = "",
    group_by: str = "quarter",
    exclude_own: bool = True,
    include_archived: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> str:
    """List listings with their publication date and asking-price statistics.

    Parameters
    ----------
    conn:
        An authenticated ``odoolib`` connection.
    model_id, query, brand:
        Model id, partial model name, partial brand name. At least one is required;
        they combine with AND.
    is_available:
        Filter on ``x_is_available``. ``None`` = no filter.
    platform:
        Exact match on ``x_platform`` (e.g. ``"reverb"``).
    published_after, published_before:
        ``YYYY-MM-DD`` bounds on the publication date, inclusive and exclusive.
    group_by:
        ``"month"``, ``"quarter"`` or ``"none"``.
    exclude_own:
        Leave out listings linked to a gear record.
    include_archived:
        Also read archived listings. They are excluded by default.
    limit, offset:
        Displayed page. Statistics always cover every match.

    Returns
    -------
    str
        Markdown with the statistics followed by one table row per listing, or a
        readable error when an argument is invalid.
    """
    filters: dict[str, Any] = {
        "model_id": model_id,
        "query": query.strip(),
        "brand": brand.strip(),
        "is_available": is_available,
        "platform": platform.strip(),
        "published_after": published_after.strip(),
        "published_before": published_before.strip(),
        "exclude_own": exclude_own,
        "include_archived": include_archived,
    }
    error = _validation_error(filters, group_by, limit, offset)
    if error:
        return error

    no_result = f"Aucune annonce trouvée. Filtres appliqués : {_describe(filters)}."
    domain = _build_domain(filters)
    if filters["query"] or filters["brand"]:
        model_ids = _matching_model_ids(conn, filters["query"], filters["brand"])
        if not model_ids:
            return no_result
        domain.append(("x_model_id", "in", model_ids))

    logger.info("listing_history: domain={}", domain)
    found = _read_listings(conn, domain)
    listings = _deduplicate(found)
    logger.info("listing_history: {} read, {} after dedup", len(found), len(listings))
    if not listings:
        return no_result

    return "\n".join(
        [
            _title(filters, listings),
            *_render_summary(listings, len(found) - len(listings), group_by),
            "",
            *_render_page(listings, limit, offset),
            "",
            CLOSING_NOTE,
        ]
    )
