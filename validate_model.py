"""
Validate and sanitize existing Odoo guitar entries against their live ads.

For each guitar entry linked to a model in Odoo that has a Reverb URL,
fetch the current listing data from Reverb and update Odoo where needed.

Watched and passed Guitars Canada and Kijiji ads that are still marked
available get their price and availability refreshed too. Ads that cannot be
read with confidence are left alone and listed under "Needs review".

Unlike ``sync_model.py`` (which *searches* Reverb and creates new entries),
this command starts from the **existing Odoo records** and refreshes them.

Use ``--all`` to validate every model in the database at once.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Any

import click
import httpx
from loguru import logger
from rich import box
from rich.console import Console
from rich.markup import escape
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)

from marketplace_reader import (
    GUITARS_CANADA,
    MarketplaceAd,
    read_ads,
    resolve_thread_keys,
    site_for_url,
)
from models import ListingRecord
from reverb_scraper import ReverbScraper
from sync_model import (
    ARCHIVED_WARNING,
    DEFAULT_SHIPPING,
    INCLUDE_ARCHIVED_CONTEXT,
    _compute_changes,
    _download_image_base64,
    _fetch_all_models,
    _fetch_listings,
    _find_entries_without_image,
    _find_model,
    _loggable_changes,
    _preview_value,
)

_console = Console()

#: Matches Reverb item URLs with an optional country-code path segment,
#: e.g. ``reverb.com/item/…`` and ``reverb.com/ca/item/…``.
_REVERB_ITEM_RE = re.compile(r"reverb\.com(?:/[a-z]{2})?/item/")

#: Default number of worker threads for ``--all`` mode.
DEFAULT_WORKERS = 4

#: Listing statuses whose Guitars Canada and Kijiji ads are rechecked.
_MARKETPLACE_STATUSES = ("watching", "passed")

#: Larger price changes are more likely a typo or placeholder than a real change.
MAX_PRICE_CHANGE_RATIO = 0.5

#: Guitars Canada and Kijiji prices are only read in this currency.
_MARKETPLACE_CURRENCY = "CAD"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_reverb_url(url: str) -> bool:
    """Return *True* if *url* points to a Reverb item listing."""
    return bool(_REVERB_ITEM_RE.search(url))


def _is_marketplace_candidate(entry: ListingRecord) -> bool:
    """Return *True* if *entry* is a Guitars Canada or Kijiji ad worth rechecking."""
    return (
        entry.x_status in _MARKETPLACE_STATUSES
        and entry.x_is_available is True
        and entry.x_active is not False
        and site_for_url(entry.x_url or "") is not None
    )


@dataclass(frozen=True)
class ThreadIndex:
    """Which saved listings share a Guitars Canada thread.

    One thread can sell several guitars, and its single label and price cannot describe them all.
    An empty index knows nothing, so it reports a problem for every Guitars Canada URL.
    """

    key_by_url: Mapping[str, str | None] = dataclass_field(default_factory=dict)
    listing_counts: Mapping[str, int] = dataclass_field(default_factory=dict)

    @classmethod
    def build(cls, listing_urls: list[str], key_by_url: Mapping[str, str | None]) -> ThreadIndex:
        """Index *listing_urls*, one entry per listing, by their resolved threads."""
        counts = Counter(key for url in listing_urls if (key := key_by_url.get(url)))
        return cls(key_by_url=key_by_url, listing_counts=counts)

    def problem(self, url: str) -> str | None:
        """Explain why the ad at *url* may not describe one listing, or return ``None``."""
        if site_for_url(url) != GUITARS_CANADA:
            return None
        key = self.key_by_url.get(url)
        if key is None:
            return "could not check whether other listings share this thread"
        if self.listing_counts.get(key, 0) > 1:
            return "several listings share this thread"
        return None


async def _fetch_thread_index(conn) -> ThreadIndex:
    """Index the threads of every saved Guitars Canada listing, archived ones included.

    If Odoo does not answer, Guitars Canada ads go to review and the Reverb checks carry on.
    """
    try:
        rows = conn.get_model("x_listing").search_read(
            [("x_url", "ilike", "guitarscanada.com")], ["x_url"], context=INCLUDE_ARCHIVED_CONTEXT
        )
    except (json.JSONDecodeError, httpx.HTTPError) as e:
        logger.warning("Could not load Guitars Canada threads: {}", type(e).__name__)
        return ThreadIndex()
    urls = [row["x_url"] for row in rows]
    return ThreadIndex.build(urls, await resolve_thread_keys(urls))


# ---------------------------------------------------------------------------
# Reverb scraping
# ---------------------------------------------------------------------------


async def _scrape_reverb_urls(
    entries: list[ListingRecord],
    *,
    default_shipping: float = DEFAULT_SHIPPING,
) -> dict[str, dict]:
    """Scrape current Reverb data for every Reverb URL in *entries*.

    Uses :meth:`ReverbScraper.extract_many` for concurrent fetching.

    Returns a dict mapping URL → scraped data dict.
    """
    urls: list[str] = []
    for entry in entries:
        url = entry.x_url or ""
        if _is_reverb_url(url):
            urls.append(url)

    if not urls:
        return {}

    shipping_str = f"{default_shipping:.2f}"

    async with ReverbScraper(
        currency="CAD",
        shipping_region="CA",
        default_shipping=shipping_str,
    ) as scraper:
        results_list = await scraper.extract_many(urls)

    results: dict[str, dict] = {}
    for url, data in zip(urls, results_list, strict=True):
        results[url] = data

    return results


# ---------------------------------------------------------------------------
# Diff / report
# ---------------------------------------------------------------------------


def _marketplace_price_problem(entry: ListingRecord, price: float) -> str | None:
    """Explain why *price* should not be written to *entry*, or return ``None``."""
    currency = entry.x_currency_id[1] if entry.x_currency_id else "no currency"
    if currency != _MARKETPLACE_CURRENCY:
        return f"ad is in {_MARKETPLACE_CURRENCY} but the listing is in {currency}"
    saved = entry.x_price or 0
    if saved > 0 and abs(price - saved) / saved > MAX_PRICE_CHANGE_RATIO:
        return f"price changed from ${saved:,.2f} to ${price:,.2f}"
    return None


def _build_marketplace_item(
    entry: ListingRecord, ad: MarketplaceAd, threads: ThreadIndex
) -> dict[str, Any]:
    """Build the report item for one Guitars Canada or Kijiji listing.

    Only ``x_price`` and ``x_is_available`` are ever changed. Prices are kept exact: unlike
    Reverb's they are not converted, so there is no currency noise to round away.
    """
    changes: dict[str, Any] = {}
    review_reason = ad.review_reason or threads.problem(entry.x_url or "")

    if review_reason is None:
        if ad.price is not None and ad.price != entry.x_price:
            review_reason = _marketplace_price_problem(entry, ad.price)
            if review_reason is None:
                changes["x_price"] = ad.price
        if ad.is_available is False:
            changes["x_is_available"] = False

    action = "update" if changes else "skip" if review_reason else "ok"
    return {
        "entry": entry,
        "reverb": None,
        "changes": changes,
        "warnings": [review_reason] if review_reason else [],
        "action": action,
        "review_reason": review_reason,
    }


def _build_validation_report(
    entries: list[ListingRecord],
    reverb_data: dict[str, dict],
    *,
    include_sold: bool = False,
    marketplace_ads: dict[str, MarketplaceAd] | None = None,
    threads: ThreadIndex | None = None,
) -> list[dict]:
    """Build a validation report comparing Odoo entries against their live ads.

    Each item in the returned list has:

    - ``entry``:    the matching ``ListingRecord``
    - ``reverb``:   the scraped Reverb dict (or ``None``)
    - ``changes``:  field updates needed
    - ``warnings``: list of informational strings
    - ``action``:   ``"update"`` | ``"ok"`` | ``"skip"``
    - ``review_reason``: why a human should look (Guitars Canada and Kijiji only)
    """
    report: list[dict] = []
    marketplace_ads = marketplace_ads or {}

    for entry in entries:
        url = entry.x_url or ""
        if url in marketplace_ads and _is_marketplace_candidate(entry):
            report.append(
                _build_marketplace_item(entry, marketplace_ads[url], threads or ThreadIndex())
            )
            continue

        item: dict[str, Any] = {
            "entry": entry,
            "reverb": None,
            "changes": {},
            "warnings": [],
            "action": "skip",
        }

        if not _is_reverb_url(url):
            item["warnings"].append("non-Reverb URL — skipped")
            report.append(item)
            continue

        reverb = reverb_data.get(url)  # type: ignore[assignment]
        if not reverb:
            item["warnings"].append("URL not found in scraped data")
            report.append(item)
            continue
        if "error" in reverb:
            item["warnings"].append(f"Reverb API error: {reverb['error']}")
            report.append(item)
            continue

        item["reverb"] = reverb
        if entry.x_active is False:
            item["warnings"].append(ARCHIVED_WARNING)

        sale_ended = reverb.get("sale_ended", False)

        if sale_ended:
            item["warnings"].append(f"status: {reverb.get('status', 'ended/sold')}")
            # Always clear availability for ended listings regardless of include_sold
            if entry.x_is_available is True:
                item["changes"]["x_is_available"] = False
            if not include_sold:
                item["action"] = "update" if item["changes"] else "ok"
                report.append(item)
                continue

        item["changes"] = _compute_changes(entry, reverb)
        item["action"] = "update" if item["changes"] else "ok"

        # Informational warnings
        if reverb.get("ships_to_canada") is False:
            item["warnings"].append("does NOT ship to Canada")

        report.append(item)

    return report


def _print_validation_report(report: list[dict]) -> int:
    """Print a rich validation report table.

    Returns the number of entries that need updating.
    """
    from rich.table import Table

    table = Table(box=box.SIMPLE_HEAD, show_header=True, header_style="bold", highlight=False)
    table.add_column("ID", style="dim", width=8, justify="right")
    table.add_column("Name")
    table.add_column("Price", width=14)
    table.add_column("Status")

    update_count = 0
    for item in report:
        entry: ListingRecord = item["entry"]
        eid = str(entry.id)
        name = escape((entry.x_name or "")[:54])
        reverb = item.get("reverb") or {}
        price = escape(reverb.get("price_display", "") or "")
        changes = item["changes"]
        warnings = item["warnings"]

        if item["action"] == "skip":
            warn_str = escape("; ".join(warnings)) if warnings else ""
            table.add_row(eid, name, price, f"[dim]⚠ {warn_str}[/dim]")
        elif changes:
            update_count += 1
            warn_str = escape(f"  (⚠ {'; '.join(warnings)})") if warnings else ""
            table.add_row(eid, name, price, f"[bold yellow]~ NEEDS UPDATE[/bold yellow]{warn_str}")
            for field, new_val in _loggable_changes(changes).items():
                old_val = _preview_value(getattr(entry, field, "—"))
                diff = (
                    f"  [dim]{escape(field)}:[/dim]"
                    f" {escape(str(old_val))} [dim]→[/dim] [bold]{escape(str(new_val))}[/bold]"
                )
                table.add_row("", "", "", diff)
        else:
            pass  # counted in summary; not shown to reduce noise

    _console.print()
    _console.print(table)
    skip_count = sum(1 for item in report if item["action"] == "skip")
    ok_count = len(report) - update_count - skip_count
    _console.print(
        f"  Total: [bold]{len(report)}[/bold]"
        f"  Up to date: [green]{ok_count}[/green]"
        f"  Need update: [yellow]{update_count}[/yellow]"
        f"  Skipped: [dim]{skip_count}[/dim]"
    )
    return update_count


def _print_needs_review(reports: list[list[dict]]) -> int:
    """List the ads a human should look at. Returns how many there are."""
    items = [item for report in reports for item in report if item.get("review_reason")]
    if not items:
        return 0
    _console.print()
    _console.print(f"  [bold yellow]Needs review — {len(items)} ad(s):[/bold yellow]")
    for item in items:
        entry: ListingRecord = item["entry"]
        _console.print(
            f"    [dim]{entry.id}[/dim]  {escape(entry.x_name or '')}"
            f"  [dim]({escape(item['review_reason'])})[/dim]",
            soft_wrap=True,
        )
        _console.print(f"      {escape(entry.x_url or '')}", soft_wrap=True)
    return len(items)


# ---------------------------------------------------------------------------
# Write to Odoo
# ---------------------------------------------------------------------------


def _apply_validation_updates(conn, report: list[dict]) -> list[dict]:
    """Write validation changes back to Odoo.

    Only updates existing x_listing records (no creates).  When an entry
    being updated has no ``x_studio_image``, the first Reverb listing photo
    is downloaded and included in the update.

    Returns a list of dicts with ``id``, ``name``, and ``fields`` (list of
    changed field names) for each updated record.
    """
    listing = conn.get_model("x_listing")

    # Pre-check: which entries being updated lack an image?
    update_ids = [item["entry"].id for item in report if item["action"] == "update"]
    ids_without_image = _find_entries_without_image(conn, update_ids)

    updated_items: list[dict] = []

    for item in report:
        if item["action"] != "update":
            continue
        changes = item["changes"]
        if not changes:
            continue

        entry: ListingRecord = item["entry"]
        eid = entry.id
        changes = dict(changes)

        # Download image if the listing has no image yet
        if eid in ids_without_image:
            photo_url = (item.get("reverb") or {}).get("photo_url", "")
            image_b64 = _download_image_base64(photo_url)
            if image_b64:
                changes["x_studio_image"] = image_b64
                logger.info("  ↳ downloaded image for id={}", eid)

        log_changes = _loggable_changes(changes)
        logger.info("Updating id={}: {}", eid, log_changes)
        listing.write(eid, changes)
        updated_items.append(
            {
                "id": eid,
                "name": entry.x_name or "",
                "fields": list(log_changes.keys()),
            }
        )

    return updated_items


def _print_updated_summary(updated_items: list[dict]) -> None:
    """Print a compact list of all records that were updated."""
    if not updated_items:
        return
    _console.print()
    _console.print(f"  [bold]Updated {len(updated_items)} record(s):[/bold]")
    for item in updated_items:
        fields_str = ", ".join(item["fields"])
        _console.print(
            f"    [dim]{item['id']}[/dim]  {escape(item['name'])}  [dim]({fields_str})[/dim]"
        )


def _print_failed_models(failed_models: list[dict[str, Any]]) -> None:
    """List the models whose listings could not be checked, with the error for each."""
    _console.print()
    _console.print(f"  [bold red]{len(failed_models)} model(s) could not be checked:[/bold red]")
    for data in failed_models:
        _console.print(
            f"    [dim]{data['model_id']}[/dim]  {escape(data['model_name'])}"
            f"  [dim]({escape(data['error'])})[/dim]",
            soft_wrap=True,
        )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


async def _collect_model_data(
    conn,
    *,
    model_id: int,
    model_name: str,
    default_shipping: float,
    include_sold: bool = False,
    threads: ThreadIndex | None = None,
) -> dict[str, Any]:
    """Fetch Odoo entries and read their live ads for a single model.

    This is the **I/O-heavy** phase. *threads* is looked up when needed if not given.

    Returns a dict with keys:

    - ``model_id``, ``model_name``, ``default_shipping`` – echo back inputs
    - ``entries``  – Odoo guitar records for the model
    - ``reverb_data`` – URL → scraped Reverb dict
    - ``report`` – validation report list
    - ``update_count`` – number of entries that need updating
    """
    logger.debug("[{}] Fetching Odoo listing entries…", model_name)
    entries = _fetch_listings(conn, model_id)
    logger.debug("[{}] Found {} listing entries", model_name, len(entries))

    if not entries:
        return {
            "model_id": model_id,
            "model_name": model_name,
            "default_shipping": default_shipping,
            "entries": [],
            "reverb_data": {},
            "report": [],
            "update_count": 0,
        }

    reverb_count = sum(1 for e in entries if _is_reverb_url(e.x_url or ""))
    logger.debug("[{}] Scraping {} Reverb URL(s)…", model_name, reverb_count)
    marketplace_urls = [e.x_url or "" for e in entries if _is_marketplace_candidate(e)]
    if threads is None and any(site_for_url(url) == GUITARS_CANADA for url in marketplace_urls):
        threads = await _fetch_thread_index(conn)
    reverb_data, marketplace_ads = await asyncio.gather(
        _scrape_reverb_urls(entries, default_shipping=default_shipping),
        read_ads(marketplace_urls),
    )
    logger.debug("[{}] Scraped {} Reverb listing(s)", model_name, len(reverb_data))

    report = _build_validation_report(
        entries,
        reverb_data,
        include_sold=include_sold,
        marketplace_ads=marketplace_ads,
        threads=threads,
    )
    update_count = sum(1 for item in report if item["action"] == "update")

    return {
        "model_id": model_id,
        "model_name": model_name,
        "default_shipping": default_shipping,
        "entries": entries,
        "reverb_data": reverb_data,
        "report": report,
        "update_count": update_count,
    }


def _validate_single_model(
    conn,
    *,
    model_id: int,
    model_name: str,
    default_shipping: float,
    dry_run: bool,
    auto_yes: bool,
    include_sold: bool = False,
) -> int:
    """Validate one model's guitar entries against their live ads.

    Returns the number of records updated (0 in dry-run mode).
    """
    logger.info("Resolved model '{}' → x_models id={}", model_name, model_id)
    logger.info("Default shipping: C${:.2f}", default_shipping)

    data = asyncio.run(
        _collect_model_data(
            conn,
            model_id=model_id,
            model_name=model_name,
            default_shipping=default_shipping,
            include_sold=include_sold,
        )
    )

    if not data["entries"]:
        logger.warning("No entries to validate — nothing to do.")
        return 0

    _console.print(f"\n  [bold]{escape(model_name)}[/bold] — {len(data['entries'])} listing(s):")
    for item in data["report"]:
        entry: ListingRecord = item["entry"]
        name = escape((entry.x_name or "")[:70])
        action = item["action"]
        warnings = item.get("warnings", [])
        if action == "update":
            _console.print(f"    [yellow]~[/yellow] {name}")
        elif action == "ok":
            _console.print(f"    [green]✓[/green] {name}")
        else:
            warn_str = escape("; ".join(warnings)) if warnings else "skipped"
            _console.print(f"    [dim]⚠[/dim] {name}  [dim]({warn_str})[/dim]")

    update_count = _print_validation_report(data["report"])
    _print_needs_review([data["report"]])

    if update_count == 0:
        logger.success("Everything is up to date — nothing to do.")
        return 0

    if dry_run:
        logger.info("Dry-run mode — no changes written to Odoo.")
        return 0

    # Confirm & apply -----------------------------------------------------------
    if not auto_yes:
        click.confirm(
            f"\n  Apply {update_count} update(s) to Odoo?",
            abort=True,
        )

    updated_items = _apply_validation_updates(conn, data["report"])
    _print_updated_summary(updated_items)
    logger.success("Updated {} record(s) in Odoo.", len(updated_items))
    return len(updated_items)


@click.command("validate")
@click.argument("model_name", required=False, default=None)
@click.option("--all", "all_models", is_flag=True, help="Validate every model in the database.")
@click.option(
    "--include-sold",
    "include_sold",
    is_flag=True,
    help="Also validate sold/ended listings (skipped by default).",
)
@click.option("--dry-run", is_flag=True, help="Preview changes without writing to Odoo.")
@click.option("--yes", "-y", "auto_yes", is_flag=True, help="Skip confirmation prompts.")
@click.option(
    "--wanna",
    is_flag=True,
    help="Only validate models flagged as 'wanna' (x_studio_wanna) in Odoo. Implies --all.",
)
@click.option(
    "--workers",
    type=int,
    default=DEFAULT_WORKERS,
    show_default=True,
    help="Number of worker threads for --all mode.",
)
@click.pass_context
def cli(
    ctx: click.Context,
    model_name: str | None,
    all_models: bool,
    include_sold: bool,
    dry_run: bool,
    auto_yes: bool,
    wanna: bool,
    workers: int,
) -> None:
    """Validate existing Odoo entries against their live ads.

    Checks Reverb listings, plus watched and passed Guitars Canada and Kijiji ads.

    MODEL_NAME is the guitar model to validate (e.g. "Frank Brothers Arcane").
    Use --all to validate every model in the database at once.
    """
    # --wanna implies --all
    if wanna:
        all_models = True

    if not all_models and not model_name:
        raise click.UsageError("Provide a MODEL_NAME or use --all.")

    conn = ctx.obj["conn"]

    # --all: validate every model in the database (multi-threaded) -------------
    if all_models:
        all_model_info = _fetch_all_models(conn, wanna_only=wanna)
        if not all_model_info:
            logger.warning("No models found — nothing to do.")
            return

        logger.info("Looking up Guitars Canada threads…")
        threads = asyncio.run(_fetch_thread_index(conn))
        n_workers = min(workers, len(all_model_info))
        logger.info(
            "Validating {} model(s) with {} worker thread(s)…",
            len(all_model_info),
            n_workers,
        )

        # Phase 1 — collect data in parallel (I/O-heavy) ----------------------
        collected: list[dict[str, Any]] = [{}] * len(all_model_info)
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=_console,
        ) as progress:
            task = progress.add_task(
                f"[cyan]Checking live ads[/cyan] ({n_workers} workers)…",
                total=len(all_model_info),
            )
            with ThreadPoolExecutor(max_workers=n_workers) as pool:
                future_to_idx = {
                    pool.submit(
                        asyncio.run,
                        _collect_model_data(
                            conn,
                            model_id=mi["id"],
                            model_name=mi["name"],
                            default_shipping=mi["default_shipping"],
                            include_sold=include_sold,
                            threads=threads,
                        ),
                    ): idx
                    for idx, mi in enumerate(all_model_info)
                }
                for future in as_completed(future_to_idx):
                    idx = future_to_idx[future]
                    mi = all_model_info[idx]
                    try:
                        result = future.result()
                        collected[idx] = result
                        n_listings = len(result.get("entries", []))
                        n_updates = result.get("update_count", 0)
                        status = (
                            f"[yellow]{n_updates} to update[/yellow]"
                            if n_updates
                            else "[green]ok[/green]"
                        )
                        progress.console.log(
                            f"[cyan]{escape(mi['name'])}[/cyan]: {n_listings} listing(s) — {status}"
                        )
                    # catch all to avoid crashing the whole batch
                    # It is hard to predict what might go wrong in the scraping phase,
                    # and we want to continue processing other models even if one fails.
                    except Exception as e:  # noqa
                        first_line = str(e).partition("\n")[0]
                        error = f"{type(e).__name__}: {first_line}"
                        progress.console.log(
                            f"[bold red]✗[/bold red] [red]Error collecting data for"
                            f" '{escape(mi['name'])}' (id={mi['id']}): {escape(error)}[/red]"
                        )
                        collected[idx] = {
                            "model_id": mi["id"],
                            "model_name": mi["name"],
                            "default_shipping": mi["default_shipping"],
                            "entries": [],
                            "reverb_data": {},
                            "report": [],
                            "update_count": 0,
                            "error": error,
                        }
                    progress.advance(task)

        # Phase 2 — print reports & apply updates sequentially -----------------
        total_updated = 0
        all_updated_items: list[dict] = []
        for i, data in enumerate(collected, 1):
            if "error" in data:
                continue  # listed in the final summary

            update_count = data["update_count"]

            # Compact one-liner for models with nothing to do
            if not data["entries"] or update_count == 0:
                if not data["entries"]:
                    note = "[dim]no entries[/dim]"
                else:
                    ok_count = sum(1 for item in data["report"] if item["action"] == "ok")
                    note = f"[dim]{ok_count} listing(s) up to date[/dim]"
                _console.print(
                    f"  [dim][{i}/{len(collected)}][/dim]  {escape(data['model_name'])}"
                    f"  [green]✓[/green]  {note}"
                )
                continue

            _console.print()
            _console.rule(
                f"[bold]\\[{i}/{len(collected)}][/bold]  {escape(data['model_name'])}"
                f"  [dim](id={data['model_id']})[/dim]"
            )

            # Show which guitars need updating
            for item in data["report"]:
                if item["action"] == "update":
                    entry: ListingRecord = item["entry"]
                    name = escape((entry.x_name or "")[:70])
                    fields = ", ".join(item["changes"].keys())
                    _console.print(f"    [yellow]~[/yellow] {name}  [dim]({fields})[/dim]")

            update_count = _print_validation_report(data["report"])

            if dry_run:
                logger.info("Dry-run mode — no changes written to Odoo.")
                continue

            if not auto_yes:
                click.confirm(
                    f"\n  Apply {update_count} update(s) to Odoo?",
                    abort=True,
                )

            updated_items = _apply_validation_updates(conn, data["report"])
            all_updated_items.extend(updated_items)
            total_updated += len(updated_items)

        # Final consolidated summary -------------------------------------------
        failed_models = [data for data in collected if "error" in data]
        _console.print()
        _console.rule("[bold]Final Summary[/bold]")
        if all_updated_items:
            _console.print(f"  [bold]{total_updated}[/bold] record(s) updated:")
            for item in all_updated_items:
                fields_str = ", ".join(item["fields"])
                _console.print(
                    f"    [dim]{item['id']}[/dim]  {escape(item['name'])}"
                    f"  [dim]({fields_str})[/dim]"
                )
        elif not failed_models:
            _console.print("  [green]All records up to date — nothing to update.[/green]")
        _print_needs_review([data["report"] for data in collected])
        if failed_models:
            _print_failed_models(failed_models)
            # Non-zero so the daily workflow reports the gap instead of looking successful.
            ctx.exit(1)
        logger.success("All models validated — {} record(s) updated total.", total_updated)
        return

    # Single model -------------------------------------------------------------
    assert model_name is not None  # guaranteed by validation above
    model_info = _find_model(conn, model_name)

    _validate_single_model(
        conn,
        model_id=model_info["id"],
        model_name=model_name,
        default_shipping=model_info["default_shipping"],
        dry_run=dry_run,
        auto_yes=auto_yes,
        include_sold=include_sold,
    )


if __name__ == "__main__":
    cli()
