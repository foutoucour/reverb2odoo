"""MCP tool: constant-model asking-price index per period, from x_listing records.

A raw median moves with the mix of models being tracked. Here each listing is compared
to the median of its own model, so a change of mix alone leaves the index at 100.
"""

from __future__ import annotations

import statistics
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from loguru import logger

from models import ListingRecord, OdooStr
from odoo_mcp.tools.listing_history import (
    BATCH_SIZE,
    LISTING_ORDER,
    _build_domain,
    _count,
    _deduplicate,
    _describe,
    _is_iso_date,
    period_label,
)
from odoo_mcp.tools.search_listings import _label

INDEX_FIELDS: list[str] = [
    "id",
    "x_url",
    "x_published_at",
    "x_price",
    "x_currency_id",
    "x_model_id",
    "create_date",
]
PERIOD_NAMES = {"month": "mois", "quarter": "trimestre"}
INDEX_CURRENCY = "CAD"
LOWEST_MIN_LISTINGS = 2
FRAGILE_BELOW = 30

CLOSING_NOTES = [
    "Prix demandés, pas prix de vente. 100 = médiane du modèle sur la fenêtre choisie. "
    "Neuf et occasion mélangés, sans correction du taux de change.",
    "La référence dépend de la fenêtre et des filtres : deux appels différents ne sont pas "
    "comparables point par point.",
]
LAG_NOTE = (
    "Les annonces saisies longtemps après publication peuvent gonfler les anciennes périodes."
)


class IndexedListing(ListingRecord):
    """A listing with the date it was entered in Odoo."""

    create_date: OdooStr = None


@dataclass
class Selection:
    """Listings kept for the index, their model medians, and what was left out."""

    listings: list[IndexedListing] = field(default_factory=list)
    references: dict[int, float] = field(default_factory=dict)
    discarded: Counter[str] = field(default_factory=Counter)


# ---------------------------------------------------------------------------
# Input validation and reading
# ---------------------------------------------------------------------------


def _validation_error(filters: dict[str, Any], group_by: str) -> str:
    """Return a readable message for the first invalid argument, or ``""``."""
    if group_by not in PERIOD_NAMES:
        choices = ", ".join(PERIOD_NAMES)
        return f"Erreur : `group_by` invalide ({group_by}). Valeurs acceptées : {choices}."
    for name in ("published_after", "published_before"):
        if filters[name] and not _is_iso_date(filters[name]):
            return f"Erreur : `{name}` invalide ({filters[name]}). Format attendu : YYYY-MM-DD."
    min_listings, max_lag_days = filters["min_listings"], filters["max_lag_days"]
    if min_listings < LOWEST_MIN_LISTINGS:
        return (
            f"Erreur : `min_listings` invalide ({min_listings}). "
            f"Valeur attendue : {LOWEST_MIN_LISTINGS} ou plus."
        )
    if max_lag_days is not None and max_lag_days < 0:
        return f"Erreur : `max_lag_days` invalide ({max_lag_days}). Valeur attendue : 0 ou plus."
    return ""


def _model_domain(filters: dict[str, Any]) -> list:
    domain: list = []
    if filters["model_type"]:
        domain.append(("x_studio_model_type", "=ilike", filters["model_type"]))
    if filters["query"]:
        domain.append(("x_name", "ilike", filters["query"]))
    if filters["brand"]:
        domain.append(("x_studio_partner_id", "ilike", filters["brand"]))
    return domain


def _period_domain(published_after: str, published_before: str) -> list:
    """Bound the publication date, letting undated listings through so they get counted."""
    bounds: list = []
    if published_after:
        bounds.append(("x_published_at", ">=", f"{published_after} 00:00:00"))
    if published_before:
        bounds.append(("x_published_at", "<", f"{published_before} 00:00:00"))
    if not bounds:
        return []
    conjunction = ["&"] * (len(bounds) - 1)
    return ["|", ("x_published_at", "=", False), *conjunction, *bounds]


def _read_listings(conn: Any, domain: list) -> list[IndexedListing]:
    """Read every matching listing, one batch at a time."""
    proxy = conn.get_model("x_listing")
    listings: list[IndexedListing] = []
    while True:
        rows: list[dict] = proxy.search_read(
            domain, INDEX_FIELDS, offset=len(listings), limit=BATCH_SIZE, order=LISTING_ORDER
        )
        listings.extend(IndexedListing.from_odoo(row) for row in rows)
        if len(rows) < BATCH_SIZE:
            return listings


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def _discard_reason(listing: IndexedListing) -> str:
    """Return why a listing cannot enter the index, or ``""`` when it can."""
    if not listing.x_published_at:
        return "undated"
    if not listing.x_price:
        return "unpriced"
    if _label(listing.x_currency_id) != INDEX_CURRENCY:
        return "currency"
    if not listing.x_model_id:
        return "no_model"
    return ""


def _lag_days(listing: IndexedListing) -> int:
    """Return the calendar days between publication and entry in Odoo."""
    created = date.fromisoformat((listing.create_date or "")[:10])
    return (created - date.fromisoformat((listing.x_published_at or "")[:10])).days


def _model_id(listing: IndexedListing) -> int:
    return listing.x_model_id[0] if listing.x_model_id else 0


def _select(found: list[IndexedListing], min_listings: int, max_lag_days: int | None) -> Selection:
    """Apply every exclusion in order, then compute each remaining model's median."""
    reasons = [_discard_reason(listing) for listing in found]
    discarded = Counter(reason for reason in reasons if reason)
    usable = [listing for listing, reason in zip(found, reasons, strict=True) if not reason]

    unique = _deduplicate(usable)
    discarded["duplicate"] = len(usable) - len(unique)

    timely = [x for x in unique if max_lag_days is None or _lag_days(x) <= max_lag_days]
    discarded["late"] = len(unique) - len(timely)

    prices: dict[int, list[float]] = {}
    for listing in timely:
        prices.setdefault(_model_id(listing), []).append(listing.x_price or 0)
    references = {
        model_id: statistics.median(values)
        for model_id, values in prices.items()
        if len(values) >= min_listings
    }
    kept = [listing for listing in timely if _model_id(listing) in references]
    discarded["rare"] = len(timely) - len(kept)
    return Selection(kept, references, discarded)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _today() -> date:
    return date.today()


def _period(day: str, group_by: str) -> str:
    return period_label(day, group_by).replace("Q", "T")


def _previous_year(period: str) -> str:
    return f"{int(period[:4]) - 1}{period[4:]}"


def _dominant_model(listings: list[IndexedListing]) -> str:
    counts = Counter(_model_id(listing) for listing in listings)
    model_id, count = counts.most_common(1)[0]
    name = next(_label(x.x_model_id) for x in listings if _model_id(x) == model_id)
    return f"{name} ({100 * count / len(listings):.0f} %)".replace("|", "\\|")


def _render_table(selection: Selection, group_by: str) -> list[str]:
    by_period: dict[str, list[IndexedListing]] = {}
    for listing in selection.listings:
        label = _period(listing.x_published_at or "", group_by)
        by_period.setdefault(label, []).append(listing)
    indices = {
        label: 100
        * statistics.median(
            (listing.x_price or 0) / selection.references[_model_id(listing)]
            for listing in listings
        )
        for label, listings in by_period.items()
    }

    current = _period(_today().isoformat(), group_by)
    lines = [
        "| Période | Indice | Sur 1 an | n | Modèles | Modèle dominant |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for label in sorted(by_period):
        listings = by_period[label]
        marker = " (en cours)" if label == current else ""
        if len(listings) < FRAGILE_BELOW:
            marker += " (fragile)"
        last_year = indices.get(_previous_year(label))
        change = f"{100 * (indices[label] / last_year - 1):+.1f} %" if last_year else ""
        models = len({_model_id(listing) for listing in listings})
        lines.append(
            f"| {label}{marker} | {indices[label]:.1f} | {change} | {len(listings)} "
            f"| {models} | {_dominant_model(listings)} |"
        )
    return lines


def _render_discarded(discarded: Counter[str], max_lag_days: int | None) -> str:
    parts = [
        f"{discarded['undated']} sans date",
        f"{discarded['unpriced']} sans prix",
        f"{discarded['currency']} hors {INDEX_CURRENCY}",
        f"{discarded['no_model']} sans modèle",
        _count(discarded["duplicate"], "doublon", "doublons"),
    ]
    if max_lag_days is not None:
        parts.append(_count(discarded["late"], "saisie trop tard", "saisies trop tard"))
    parts.append(f"{discarded['rare']} de modèles trop rares")
    return f"Écartées : {', '.join(parts)}"


def _title(filters: dict[str, Any], group_by: str) -> str:
    subject = [filters["model_type"] or "tous types", filters["brand"], filters["query"]]
    if filters["model_id"] is not None:
        subject.append(f"model_id={filters['model_id']}")
    return f"# Price Index: {' '.join(filter(None, subject))}, par {PERIOD_NAMES[group_by]}"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def run(
    conn: Any,
    model_type: str = "Guitar",
    brand: str = "",
    query: str = "",
    model_id: int | None = None,
    is_available: bool | None = None,
    published_after: str = "2025-01-01",
    published_before: str = "",
    group_by: str = "quarter",
    min_listings: int = 8,
    max_lag_days: int | None = None,
    exclude_own: bool = True,
    include_archived: bool = False,
) -> str:
    """Return the asking-price index per period, each model weighed against its own median.

    Parameters
    ----------
    conn:
        An authenticated ``odoolib`` connection.
    model_type, brand, query, model_id:
        Exact model type (``""`` = all), partial brand, partial model name, model id.
        They combine with AND.
    is_available:
        Filter on ``x_is_available``. ``None`` = no filter.
    published_after, published_before:
        ``YYYY-MM-DD`` bounds on the publication date, inclusive and exclusive.
    group_by:
        ``"month"`` or ``"quarter"``.
    min_listings:
        Models with fewer remaining listings are left out.
    max_lag_days:
        Keep only listings entered in Odoo at most this many days after publication.
    exclude_own:
        Leave out listings linked to a gear record.
    include_archived:
        Also read archived listings.

    Returns
    -------
    str
        Markdown with one row per period, or a readable message.
    """
    filters: dict[str, Any] = {
        "model_type": model_type.strip(),
        "brand": brand.strip(),
        "query": query.strip(),
        "model_id": model_id,
        "is_available": is_available,
        "published_after": published_after.strip(),
        "published_before": published_before.strip(),
        "min_listings": min_listings,
        "max_lag_days": max_lag_days,
        "exclude_own": exclude_own,
        "include_archived": include_archived,
    }
    error = _validation_error(filters, group_by)
    if error:
        return error

    no_result = f"Aucune annonce trouvée. Filtres appliqués : {_describe(filters)}."
    undated_filters = {"platform": "", "published_after": "", "published_before": ""}
    domain = _build_domain({**filters, **undated_filters})
    model_domain = _model_domain(filters)
    if model_domain:
        rows = conn.get_model("x_models").search_read(model_domain, ["id"])
        if not rows:
            return no_result
        domain.append(("x_model_id", "in", [row["id"] for row in rows]))
    domain += _period_domain(filters["published_after"], filters["published_before"])

    found = _read_listings(conn, domain)
    if not found:
        return no_result
    selection = _select(found, min_listings, max_lag_days)
    logger.info("price_index: {} read, {} kept", len(found), len(selection.listings))

    title = _title(filters, group_by)
    discarded = _render_discarded(selection.discarded, max_lag_days)
    if not selection.listings:
        return "\n".join(
            [
                title,
                f"Aucun modèle retenu (min. {min_listings} annonces par modèle). "
                "Baisser `min_listings` ou élargir les filtres.",
                discarded,
            ]
        )

    return "\n".join(
        [
            title,
            f"{_count(len(selection.listings), 'annonce', 'annonces')}, "
            f"{_count(len(selection.references), 'modèle', 'modèles')} "
            f"(min. {min_listings} annonces par modèle)",
            discarded,
            "",
            *_render_table(selection, group_by),
            "",
            *CLOSING_NOTES,
            *([LAG_NOTE] if max_lag_days is None else []),
        ]
    )
