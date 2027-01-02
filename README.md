# reverb2odoo

[![CI](https://github.com/foutoucour/reverb2odoo/actions/workflows/ci.yml/badge.svg)](https://github.com/foutoucour/reverb2odoo/actions/workflows/ci.yml)
[![Daily Validation](https://github.com/foutoucour/reverb2odoo/actions/workflows/validate.yml/badge.svg)](https://github.com/foutoucour/reverb2odoo/actions/workflows/validate.yml)
[![Daily Sync (Wanna)](https://github.com/foutoucour/reverb2odoo/actions/workflows/sync-wanna.yml/badge.svg)](https://github.com/foutoucour/reverb2odoo/actions/workflows/sync-wanna.yml)
[![Daily Price Brackets](https://github.com/foutoucour/reverb2odoo/actions/workflows/compute-price-brackets.yml/badge.svg)](https://github.com/foutoucour/reverb2odoo/actions/workflows/compute-price-brackets.yml)

CLI tool to sync gear listings from [Reverb.com](https://reverb.com) into an [Odoo](https://www.odoo.com) database.
It searches the Reverb public API, compares results against existing Odoo records, and creates or updates entries as
needed. It also ships an **MCP server** that exposes the collection as live resources for Claude Desktop.

## Data model

| Model | Purpose |
|---|---|
| `x_listing` | Marketplace entry — one record per listing. Primary sync target. |
| `x_gear` | Physical item — one per guitar/pedal/amp. Owns the item lifecycle. |
| `x_models` | Gear model catalogue (brand, specs, Reverb category, price brackets p25/p50/p75). |
| `x_reverb_category` | Reverb category slugs and default shipping costs. |
| `x_kit` | Kit build project — tracks a build from idea through completion. |
| `x_kit_part` | Individual part in a kit build, linked to an `x_listing` as the supplier entry. |

`x_listing` drives the sync workflow. `x_gear` records are created manually in Odoo when a listing is acquired.

### x_gear status lifecycle

**Buy side**: `watching` → `owned`

**Sell side**: `owned` → `for_sale` → `sold`

`closed` — no longer tracking (not acquired, not sold)

### x_listing status lifecycle

**Buy side** (from sync): `watching` → `acquired` | `passed`

**Sell side** (created manually per platform): `for_sale` → `sold`

## MCP Server — Collection Source of Truth

The `odoo-mcp` server exposes your Odoo collection as live [MCP](https://modelcontextprotocol.io) resources for
Claude Desktop, replacing static markdown knowledge-base files with real-time queries.

### Resources

| URI | Source | Description |
|---|---|---|
| `odoo://collection` | `x_gear` (owned + for_sale) | Gear you own or are currently selling, with listing details |
| `odoo://watchlist` | `x_models` (wanna=True) | Models you want, with score-ranked watching listings and price brackets |
| `odoo://sold` | `x_gear` (sold) | Flip history with P&L per item |
| `odoo://brands` | `res.partner` + GitHub README | Brand catalog by category, enriched with construction details |
| `odoo://models` | `x_models` (all) | Full model catalog; highlights wanna=True models with no listings tracked |
| `odoo://tags` | `x_weighted_tags` + `x_weighted_tag_groups` | Weighted tag catalog grouped by tag group, with scores and multiply factors |
| `odoo://kits` | `x_kit` + `x_kit_part` (status != done) | In-flight kit builds ordered by lifecycle, each with a wanted/ordered/received part rollup |

### Resource templates (parameterized)

Fetch a single item by URI without invoking a tool:

| URI template | Returns |
|---|---|
| `odoo://model/{name}` | One x_models record (name or numeric id), with linked gear and listings |
| `odoo://brand/{name}` | One brand card with country, made_in, description, and linked models |
| `odoo://gear/{gear_id}` | One x_gear record with full listing history |
| `odoo://tag/{name}` | One x_weighted_tags record (name or numeric id) with its group and linked models |
| `odoo://kit/{kit_id}` | One x_kit build with parts grouped by supplier, per-supplier subtotals, and a grand total |

### Tools

| Tool | Params | Returns |
|---|---|---|
| `search_gear` | `brand`, `model_type`, `status`, `intent` (all optional) | Filtered gear cards |
| `search_listings` | `brand`, `model_type`, `max_price`, `platform`, `status` (`watching`/`passed`/`acquired`/`for_sale`/`sold`), `is_candidate`, `too_expensive` (all optional) | Filtered listing cards (with listing id, candidate and model too_expensive flags) sorted by score |
| `search_models` | `query`, `sort_by` (`weighted_score`/`p50`/`name`), `limit` (default 20) | Model cards sorted by the chosen key |
| `get_model` | `name_or_id` | Full model spec with all linked gear and listings |
| `get_gear` | `gear_id` | Single gear detail with scores, notes, and listing history (plus reverse-link to its source kit if any) |
| `get_listing` | `listing_id` | Single listing detail (archived included): model/gear links, price, availability, unavailable date (when recorded), scores, candidate and model wanna/too_expensive flags |
| `listing_history` | `model_id`, `query`, `brand` (at least one required), `is_available` (default `False`; `null` = no filter), `platform`, `published_after` (inclusive), `published_before` (exclusive), `group_by` (`month`/`quarter`/`none`), `exclude_own` (default `True`), `include_archived` (default `False`), `limit` (default 100, max 500), `offset` | Asking-price count, p25, median and p75 per publication period, plus a paged table of deduplicated listings with their publication and unavailable (`Retirée`) dates. Flags non-Reverb listings marked unavailable, because `validate` never checks them |
| `price_index` | `model_type` (default `Guitar`; empty = all types), `brand`, `query`, `model_id`, `is_available` (default `null` = no filter), `published_after` (inclusive, default `2025-01-01`), `published_before` (exclusive), `group_by` (`month`/`quarter`), `min_listings` (default 8, min 2), `max_lag_days`, `exclude_own` (default `True`), `include_archived` (default `False`) | Asking-price index per period at constant model mix: each listing is compared to its own model's median (100). `max_lag_days` drops listings entered in Odoo long after publication, but entry dates only start in April 2026 (bulk import), so it empties earlier periods. Calls with different dates or filters are not comparable point by point |
| `get_kit` | `kit_id` | Single kit build with parts grouped by supplier, status badges, and a grand total |
| `get_brand` | `name` | Brand card with description and linked x_models |
| `get_tag` | `name_or_id` | Weighted tag detail: score, group multiply, and linked x_models |
| `missed_deals` | `days_lookback` (default 30) | Under-p25 active deals + closed/sold listings on wanna models you don't own |
| `recent_activity` | `days` (default 7) | New listings, sold listings, gear updates, and kit/kit_part activity in the window |
| `portfolio_summary` | — | Owned/sold totals, unrealized + realized P&L, by-brand and by-intent pivots, plus kit counts by lifecycle stage |
| `pending_decisions` | — | Watching listings on wanna models that have not been triaged |
| `clear_cache` | — | Drop server-side caches (result, brand, connection) for fresh data |

### Prompts

Canned templates that chain multiple resources and tools:

| Prompt | Use case |
|---|---|
| `daily_check` | Watchlist + missed deals + pending decisions + recent activity in one report |
| `deal_hunt` | Focused hunt with `brand` and/or `model` args, ranked by value vs brackets |
| `portfolio_review` | Financial state of the collection with commentary and suggested actions |

### Caching

Resource renders and tool results are memoized in-process. Defaults:

- TTL — **300 seconds** (5 minutes). Override with `ODOO_MCP_CACHE_TTL_SECONDS`.
- LRU cap — **128 entries**. Override with `ODOO_MCP_CACHE_MAX_SIZE`.

The Odoo connection itself is also memoized with the same TTL. After editing
Odoo data and wanting fresh results immediately, call the `clear_cache` tool
or restart the server.

> **Defense in depth**: although every code path uses `search_read`, the
> Odoo credentials still technically permit writes. Create a dedicated
> read-only Odoo user for the MCP server's `.env` to enforce read-only
> at the Odoo side too.

### Running the MCP server

#### 1. Prerequisites

```bash
uv sync
```

The server requires four Odoo credentials. Provide them via **either** a
`.env` file in the project root (auto-loaded) **or** shell exports:

```bash
# .env (recommended for local use)
ODOO_HOSTNAME=https://yourinstance.odoo.com/odoo
ODOO_DATABASE=yourdb
ODOO_LOGIN=user@example.com
ODOO_PASSWORD=your-password

# Optional cache tuning
ODOO_MCP_CACHE_TTL_SECONDS=300   # default 5 min
ODOO_MCP_CACHE_MAX_SIZE=128      # default LRU cap
```

#### 2. Pick a run mode

##### Option A — Claude Desktop (typical)

Edit `claude_desktop_config.json`:

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`

Add the server entry. If you have a `.env` file, the `env` block is optional:

```json
{
  "mcpServers": {
    "odoo-collection": {
      "command": "uv",
      "args": ["--directory", "/absolute/path/to/reverb2odoo", "run", "odoo-mcp"],
      "env": {
        "ODOO_HOSTNAME": "https://yourinstance.odoo.com/odoo",
        "ODOO_DATABASE": "yourdb",
        "ODOO_LOGIN": "user@example.com",
        "ODOO_PASSWORD": "your-password"
      }
    }
  }
}
```

Restart Claude Desktop. The server appears in the connector list and its
resources, tools, and prompts become available in chat.

##### Option B — Run manually in a terminal

Useful when you want to see server logs while debugging:

```bash
uv run odoo-mcp
```

The process talks MCP over stdio and waits for a client to connect — it
won't print anything until a request arrives. Stop it with `Ctrl-C`.

##### Option C — Interactive inspector

The [MCP Inspector](https://github.com/modelcontextprotocol/inspector) is a
web UI that lets you browse every resource, call every tool, and see the raw
markdown output — perfect for a first smoke test:

```bash
npx @modelcontextprotocol/inspector uv run odoo-mcp
```

Open the printed URL, click **Connect**, then explore the **Resources**,
**Tools**, and **Prompts** tabs.

#### 3. Verify it works

The inspector is the fastest way:

1. Open **Resources** → click `odoo://watchlist` → confirm a markdown report
   appears with your wanna models.
2. Open **Tools** → call `portfolio_summary` (no args) → confirm a totals
   block returns.
3. Open **Prompts** → run `daily_check` → confirm the canned template loads.

If any call returns an Odoo error, your credentials or the Odoo schema is
the problem — not the server wiring.

#### 4. Daily use from Claude

In Claude Desktop chat:

- **Resources** — type `@` to autocomplete URIs like `@odoo://watchlist` or
  `@odoo://model/Les Paul Standard` to pull live markdown into context.
- **Tools** — ask in plain language; Claude picks the right tool ("what
  deals did I miss this week?" → `missed_deals`).
- **Prompts** — type `/daily_check`, `/deal_hunt`, or `/portfolio_review`
  to invoke a canned multi-step workflow.
- After editing Odoo and wanting fresh data immediately, ask Claude to call
  `clear_cache` (or restart the server).

#### 5. Troubleshooting

| Symptom | Likely cause |
|---|---|
| Server starts but every call hangs | Bad `ODOO_HOSTNAME` (try with and without `/odoo` suffix) |
| `AccessDenied` or 401-style error | Wrong `ODOO_LOGIN` / `ODOO_PASSWORD`, or user lacks read access on `x_*` models |
| Empty `odoo://watchlist` | No models marked `x_studio_wanna=True` yet |
| Stale data after a sync run | Wait for TTL (default 5 min) or call `clear_cache` |
| `KeyError: 'ODOO_HOSTNAME'` | Env vars not set — check `.env` is at project root or pass `env` in the Claude config |

> **Read-only**: the MCP server never writes to Odoo. Every operation uses
> `search_read` only — no `write`, `create`, or `unlink` calls. It is safe
> to connect to a production instance.

> **Note**: `x_models` field names (especially computed score fields) should
> be verified against your live Odoo schema before first use. Run
> `conn.get_model("x_models").fields_get()` to inspect.

## Requirements

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) (recommended package manager)
- An Odoo instance with custom models `x_gear`, `x_listing`, `x_models`, `x_reverb_category` (create via Odoo Studio)

## Installation

```bash
uv sync
```

## Configuration

Set the following environment variables with your Odoo credentials:

```bash
export ODOO_HOSTNAME="https://myinstance.odoo.com/odoo"
export ODOO_DATABASE="mydb"
export ODOO_LOGIN="user@example.com"
export ODOO_PASSWORD="your-password"
```

You can also pass them as CLI options (`--odoo-hostname`, `--odoo-database`, `--odoo-login`, `--odoo-password`).

## Usage

All commands are exposed through a single CLI entry point:

```bash
uv run reverb2odoo --help
```

### `sync` — Search Reverb and sync into Odoo

Search Reverb for a gear model, then create new `x_listing` entries and update existing ones in Odoo.
Matching is done first by exact URL (query-string ignored), then by Reverb numeric item ID — so listings that were renamed on Reverb (slug changed) are updated in place rather than duplicated.

URL matches span across models: if a Reverb URL already exists on any `x_listing` — even one attached to a different `x_models` record — the existing listing is updated in place and the report flags it with the other model's id. The listing's `x_model_id` is preserved untouched; if the listing actually belongs under the searched model, move it manually in Odoo.

Archived listings (`x_active = False`) are matched too. Archiving a wrong search hit keeps it out of stats and price brackets, and sync will update it in place — still archived, flagged `archived` in the report — instead of re-creating it. If an archived listing and an active duplicate share a URL, the active one is updated.

Sync **never creates `x_gear` records** — those are created manually in Odoo when a listing is acquired.

By default only **live** listings are searched. Pass `--include-sold` to also include sold/ended listings.

If a model's data cannot be collected, `sync --all` and `sync --wanna` carry on with the others, list the failed models
and their errors at the end, and exit with status 1. The daily workflow then opens a PR with the log.

```bash
uv run reverb2odoo sync "Frank Brothers Arcane"
uv run reverb2odoo sync "Frank Brothers Arcane" --include-sold   # also include sold
uv run reverb2odoo sync --all --include-sold                     # all models, sold included
```

### `validate` — Refresh existing listings from their live ads

Starting from existing `x_listing` records that have a Reverb URL, fetch the current listing data and update fields
that have drifted (price, availability, shipping, etc.). Only updates existing records — never creates new ones.

**Sold/ended** listings are always marked unavailable. Pass `--include-sold` to refresh their other fields (price, offers, etc.) as well.

Archived listings are validated as well; updates never un-archive them.

Odoo limits how fast it can be called. Rate-limited calls and failed connections are retried with backoff,
up to 5 attempts.
If a model still cannot be read, `validate --all` carries on with the others, lists the failed models and their
errors in the final summary, and exits with status 1. The daily workflow then opens a PR with the log.

Notes are compared with the Reverb description by text only, in both `sync` and `validate`. Odoo rewrites the HTML it
stores, so differences in markup or whitespace alone do not trigger an update.

```bash
uv run reverb2odoo validate "Frank Brothers Arcane"
uv run reverb2odoo validate --all --include-sold   # also refresh other fields of sold listings
uv run reverb2odoo validate --all --dry-run        # preview changes without writing to Odoo
```

#### Guitars Canada and Kijiji

`validate` also rechecks Guitars Canada and Kijiji ads, updating only their price and availability. It covers
listings that are `watching` or `passed`, still marked available, and not archived.

| Site | Available | Unavailable | Needs review |
|---|---|---|---|
| Guitars Canada (listing label) | For Sale, For Trade | Sold | Want to Buy, missing or unknown label |
| Kijiji | Active | Expired, removed | Page not found, unknown status |

Ads under **Needs review** are listed at the end of the run with a reason and a link. These cases also land there:

- The price changed by more than 50%. Availability is still updated.
- Several listings share one Guitars Canada thread, or that could not be checked. None of them are changed.
- The page could not be loaded or read.

Requests to each site are spaced two seconds apart, and each saved Guitars Canada `/posts/` link needs an extra one. Once an ad is marked unavailable it is not checked again.

### `set-default-currency` — Set CAD as the default currency on a model

Sets `CAD` as the default value for `x_studio_currency_id` on the given Odoo model.

```bash
uv run reverb2odoo set-default-currency x_gear
uv run reverb2odoo set-default-currency x_listing
```

### `gear-page` — Generate a shareable card for one gear item

Renders a single `x_gear` record as a standalone HTML card plus a PNG export.
`GEAR_REF` is either a numeric gear ID or a name (partial match).

```bash
uv run reverb2odoo gear-page 42
uv run reverb2odoo gear-page "Gibson Les Paul Standard"
uv run reverb2odoo gear-page 42 --output-dir /tmp
uv run reverb2odoo gear-page 42 --no-image        # HTML only, skip the PNG
```

The card uses a three-column layout sized to fit one screen: a left rail holds
the title above the photo, and the spec sections (Instrument, Materials & Finish,
Pickups, Measurements, Weight, Neck Profile) flow across the two right columns.
The PNG is captured at a 1600x900 viewport at 2x scale and cropped to the card,
giving roughly 3120x1250 px. Below 1100px wide the HTML falls back to a single
column, so the file stays readable when opened on a phone.

The card renders in light mode, using the same GitHub Primer palette as
cot-ci-hub: a white sheet on a `#f6f8fa` canvas, hairline `#d1d9e0` borders,
near-black text with muted labels, and colour reserved for the weight gauge.

Output goes to `gear-page/<slug>.html` and `gear-page/<slug>.png` by default.

## Testing

```bash
uv run pytest
```

Tests use [VCR.py](https://vcrpy.readthedocs.io/) (`pytest-recording`) to replay recorded HTTP cassettes so they run
without network access. To re-record cassettes:

```bash
uv run pytest --record-mode=once    # record missing cassettes
uv run pytest --record-mode=all     # re-record everything
```
