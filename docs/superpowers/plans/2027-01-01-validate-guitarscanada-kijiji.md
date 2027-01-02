# Validate Guitars Canada and Kijiji Listings Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `validate` rechecks price and availability of saved Guitars Canada and Kijiji ads, and lists anything ambiguous for a human.

**Architecture:** A new `marketplace_reader.py` turns an ad page into a `MarketplaceAd`, with pure parsers kept apart from paced fetching. `validate_model.py` routes in-scope listings to it, turns results into the existing report items, and prints a final "Needs review" list. The Reverb path is unchanged.

**Tech Stack:** Python 3.12+, httpx, pydantic, click, rich, loguru, pytest. No new dependencies.

**Spec:** `docs/superpowers/specs/2027-01-01-validate-guitarscanada-kijiji-design.md`

## Global Constraints

- Only `x_price` and `x_is_available` are ever written for these two sites.
- In scope: `x_status` is `watching` or `passed`, `x_is_available` is true, not archived.
- Never use JSON-LD `availability`: it says `InStock` on sold and expired ads.
- A price change over 50% is not written and needs review; exactly 50% is written.
- Prices are written exactly as listed. Do not use `_round_price`, which absorbs currency noise.
- Errors, blocks and unknown pages change nothing and need review. Never work around a block.
- Existing Reverb tests pass without edits.
- Lines up to 100 characters, type hints, `loguru` not `print`, `pytest.param(..., id=...)`.
- Work on branch `feat/validate-marketplaces`, never on `main`. Nothing writes to Odoo before the
  owner has reviewed the dry run.

## Review Focus

- A 200 page with no ad data (captcha, login, redesign): needs review, never "sold" (Task 1).
- A Kijiji ad priced "Please contact": availability is still checked, price is kept (Task 1).
- A listing whose URL field holds plain text or a lookalike host: never fetched (Task 1).
- A seller blanks or zeroes the price after selling: sold is saved, old price is kept (Task 2).
- One thread saved as both a `/posts/` and a `/threads/` link: treated as shared (Task 2).

---

### Task 1: Read one ad page

**Files:**
- Create: `marketplace_reader.py`
- Test: `tests/test_marketplace_reader.py`

**Interfaces:**
- Produces:

```python
class MarketplaceAd(BaseModel):
    resolved_url: str = ""
    is_available: bool | None = None   # None: could not tell
    price: float | None = None         # CAD, positive, or None
    review_reason: str | None = None   # set means "change nothing, tell the owner"

def site_for_url(url: str) -> str | None            # "guitars_canada" | "kijiji" | None
def thread_key(url: str) -> str | None              # Guitars Canada only
def parse_guitars_canada(html: str, resolved_url: str) -> MarketplaceAd
def parse_kijiji(html: str, resolved_url: str, ad_id: str) -> MarketplaceAd

class SitePacer:
    def __init__(self, interval_seconds: float) -> None
    def reserve(self, site: str) -> float           # seconds the caller must wait

async def read_ads(urls: list[str], *, client: httpx.AsyncClient | None = None,
                   pacer: SitePacer = DEFAULT_PACER) -> dict[str, MarketplaceAd]
```

- [ ] **Step 1: Write failing parser tests**

Add builders `gc_page(label, price="100.00", currency="CAD")` and
`kijiji_page(ad_id, status, amount, currency="CAD", others=())`. Match the live markup:

```html
<a href="/x" class="labelLink"> <span class="label label--listing label--sell ">For Sale</span> </a>
<script type="application/ld+json">{"@type":"Thing","offers":{"@type":"Offer","price":"100.00",
"priceCurrency":"CAD","availability":"https://schema.org/InStock"}}</script>
```

Kijiji: `<script id="__NEXT_DATA__" type="application/json">`, with ads under
`props.pageProps.__APOLLO_STATE__["StandardListing:<ad id>"]` as
`{"status": "ACTIVE", "price": {"amount": 110000, "currency": "CAD"}}`.

| Test id | Input | `is_available` | `price` | `review_reason` |
|---|---|---|---|---|
| `gc-for-sale` | For Sale, `13500.00` | `True` | `13500.0` | `None` |
| `gc-sold-despite-instock` | Sold, `17800.00` | `False` | `17800.0` | `None` |
| `gc-trade-without-price` | For Trade, `""` | `True` | `None` | `None` |
| `gc-zero-price` | Sold, `0.00` | `False` | `None` | `None` |
| `gc-usd-price` | For Sale, currency `USD` | `True` | `None` | `None` |
| `gc-want-to-buy` | Want to Buy, `9999.00` | `None` | `None` | contains `Want to Buy` |
| `gc-unknown-label` | `Reserved` | `None` | `None` | contains `Reserved` |
| `gc-conflicting-labels` | For Sale and Sold on one page | `None` | `None` | set |
| `gc-no-label` | `<html></html>` | `None` | `None` | set |
| `kijiji-active` | `ACTIVE`, `200000` | `True` | `2000.0` | `None` |
| `kijiji-expired` | `EXPIRED`, `110000` | `False` | `1100.0` | `None` |
| `kijiji-please-contact` | `ACTIVE`, `{"type": "CONTACT"}` | `True` | `None` | `None` |
| `kijiji-ignores-other-ads` | expired ad plus another `ACTIVE` ad at `125000` | `False` | its own | `None` |
| `kijiji-removed` | resolved URL has `?adRemoved=<ad id>` | `False` | `None` | `None` |
| `kijiji-removed-other-id` | `?adRemoved=` a different id | `None` | `None` | set |
| `kijiji-unknown-status` | `PENDING` | `None` | `None` | contains `PENDING` |
| `kijiji-no-data` | `<html></html>` | `None` | `None` | set |

- [ ] **Step 2: Write failing URL tests**

```python
assert site_for_url("https://www.guitarscanada.com/posts/3503363/") == "guitars_canada"
assert site_for_url("https://www.kijiji.ca/v-guitar/ottawa/x/1740642681") == "kijiji"
assert site_for_url("https://kijiji.ca.example.com/v-guitar/x/1") is None
assert site_for_url("Gibson Les Paul Special Tribute P-90") is None
assert site_for_url("https://reverb.com/item/1-g") is None

BASE = "https://www.guitarscanada.com/threads/"
assert thread_key(BASE + "some-guitars.339141/?nup=3417434#nupNotice") == "thread:339141"
assert thread_key(BASE + "renamed.339141/") == "thread:339141"
assert thread_key("https://www.guitarscanada.com/posts/3503363/") == "post:3503363"
assert thread_key("https://www.kijiji.ca/v-guitar/ottawa/x/1740642681") is None
```

- [ ] **Step 3: Write failing fetch tests** using `httpx.MockTransport` and `SitePacer(0)`

- `test_read_ads_follows_redirect_to_removed_ad`: a redirect to `?adRemoved=<id>` gives
  `is_available is False`.
- `test_read_ads_reports_problem_for_review`, parameterized `404`, `403`, `500`, `timeout`,
  `redirected-to-another-host`: `is_available is None` and `review_reason` is set.
- `test_read_ads_one_failure_does_not_affect_others`: one 500 and one good ad, both returned.
- `test_read_ads_skips_unsupported_urls`: the result is `{}` and no request is made.
- `test_read_ads_fetches_repeated_url_once`.
- `test_pacer_spaces_same_site_across_threads`: with `SitePacer(10)`, four threads each calling
  `reserve("kijiji")` get waits of about 0, 10, 20 and 30; `reserve("guitars_canada")` gets 0.

- [ ] **Step 4: Run to verify failure**

Run: `uv run pytest tests/test_marketplace_reader.py -q`
Expected: collection error, `No module named 'marketplace_reader'`

- [ ] **Step 5: Implement `marketplace_reader.py`**

- Compare hostnames exactly, with and without `www.`, for `http` and `https` only.
- Parse JSON-LD with `json.loads(..., strict=False)`; skip blocks that fail to parse.
- The Kijiji ad id is the trailing digits of the path, or the `adId` query value.
- `SitePacer` holds the next free time per site behind a `threading.Lock`, because `--all` runs an
  event loop in each worker thread. `DEFAULT_PACER = SitePacer(2.0)`. Wait with `asyncio.sleep`.
- Client: `follow_redirects=True`, 25-second timeout, httpx's default user agent.
- Check `adRemoved` before the HTTP status; otherwise any status other than 200 needs review.
- Turn `httpx.HTTPError` and malformed page data into a `review_reason`, logged as a warning.

- [ ] **Step 6: Run to verify pass**

Run: `uv run pytest tests/test_marketplace_reader.py -q && uv run ruff check . && uv run ruff format --check marketplace_reader.py tests/test_marketplace_reader.py`
Expected: all pass

- [ ] **Step 7: Commit** `feat(validate): read Guitars Canada and Kijiji ad pages`

---

### Task 2: Check these listings in `validate`

**Files:**
- Modify: `validate_model.py`
- Modify: `README.md` (`validate` section)
- Test: `tests/test_validate_model.py`

**Interfaces:**
- Consumes: `MarketplaceAd`, `site_for_url`, `thread_key`, `read_ads` from Task 1.
- Produces:

```python
MAX_PRICE_CHANGE_RATIO = 0.5

def _is_marketplace_candidate(entry: ListingRecord) -> bool
def _fetch_thread_counts(conn) -> Counter[str]      # thread_key -> number of listings
def _build_marketplace_item(entry: ListingRecord, ad: MarketplaceAd,
                            thread_counts: Mapping[str, int]) -> dict[str, Any]
def _print_needs_review(reports: list[list[dict]]) -> int   # number of ads listed
```

- Report items gain an optional `review_reason: str`. `_build_validation_report` gains keyword
  arguments `marketplace_ads: dict[str, MarketplaceAd] | None = None` and
  `thread_counts: Mapping[str, int] | None = None`. `_collect_model_data` gains `thread_counts`
  with the same default.

- [ ] **Step 1: Write failing scope tests** for `_is_marketplace_candidate`

True for `watching` and `passed`. False for `acquired`, `for_sale`, `sold`,
`x_is_available=False`, `x_active=False`, a Reverb URL and an unsupported URL.

- [ ] **Step 2: Write failing item tests**

The entry is $1,200 CAD, watching and available, with a Kijiji URL unless stated.

| Test id | Ad | `changes` | `action` | `review_reason` |
|---|---|---|---|---|
| `unchanged` | available, 1200 | `{}` | `ok` | none |
| `small-drop-is-exact` | available, 1195 | `{"x_price": 1195.0}` | `update` | none |
| `expired-with-price` | unavailable, 1100 | `x_price` 1100.0, `x_is_available` False | `update` | none |
| `sold-without-price` | unavailable, `None` | `{"x_is_available": False}` | `update` | none |
| `exactly-half` | available, 600 | `{"x_price": 600.0}` | `update` | none |
| `over-half` | available, 599 | `{}` | `skip` | contains both prices |
| `sold-and-over-half` | unavailable, 1 | `{"x_is_available": False}` | `update` | set |
| `reader-needs-review` | `review_reason="x"` | `{}` | `skip` | `x` |
| `entry-not-cad` | entry in USD, ad 1100 | `{}` | `skip` | set |

Also:
- `test_price_drop_on_passed_listing_keeps_status`: `x_status` is not in `changes`.
- `test_shared_thread_is_not_written`: `thread_counts={"thread:339141": 2}` with a sold ad gives
  no changes and a reason containing `several listings`.
- `test_post_link_resolving_to_saved_thread_is_shared`: the entry URL is a `/posts/` link, the
  ad's `resolved_url` has thread 339141, `thread_counts={"post:1": 1, "thread:339141": 1}`: shared.
- `test_single_thread_listing_is_written`: a count of 1 for its own thread is not shared.
- `test_duplicate_kijiji_listings_are_both_updated`.

- [ ] **Step 3: Write failing flow tests**

- `_fetch_thread_counts` asks Odoo for `x_url` on all `guitars_canada` listings, archived included
  (`INCLUDE_ARCHIVED_CONTEXT`), and counts by `thread_key`.
- `_collect_model_data` calls `read_ads` with candidate URLs only, and a mixed Reverb and Kijiji
  model reports both correctly.
- `_apply_validation_updates` writes exactly `{"x_price": ..., "x_is_available": ...}` for a
  marketplace item, with no image.
- CLI `--all --dry-run`, with one review-only ad and no updates, prints `Needs review`, the
  listing id, reason and URL, and never calls `write`. The single-model command does too.
- With nothing to review, `Needs review` is not printed.

- [ ] **Step 4: Run to verify failure**

Run: `uv run pytest tests/test_validate_model.py -q`
Expected: import error for `_is_marketplace_candidate`

- [ ] **Step 5: Implement**

- In `_build_validation_report`, handle candidates before the non-Reverb skip. All other
  non-Reverb listings keep the current skip and warning.
- A thread is shared when the count for the entry's own key is above 1, or when the resolved URL's
  key differs from the entry's key and is present in `thread_counts`.
- Fetch thread counts once per command, before worker threads start.
- `--all` prints the review list after the final summary, including for models with no updates.
  Single-model mode prints it straight after the report, before its early returns and prompt.
- Update the module docstring, the progress label and the command help, which all say Reverb only.

- [ ] **Step 6: Document** in the README's `validate` section: the two sites, which listings are
  checked, the label and status rules, the 50% limit, and the Needs review list.

- [ ] **Step 7: Run everything**

Run: `uv run pytest -q && uv run ruff check . && uv run ruff format --check validate_model.py tests/test_validate_model.py`
Expected: all pass, with no existing Reverb test edited. Do not reformat other files: four already
fail the format check on `main`. If one of these two is among them, leave its old lines alone.

- [ ] **Step 8: Commit** `feat(validate): check Guitars Canada and Kijiji listings`

---

### Task 3: Preview, then go live

**Files:**
- Modify: `.github/workflows/validate.yml`

- [ ] **Step 1: Add a `dry_run` boolean input** (default `false`) to `workflow_dispatch`. When it
  is true, run `validate --all --dry-run`; otherwise run `validate --all --yes` as today.
  Scheduled runs are unchanged. Commit `ci(validate): allow a manual dry run`.

- [ ] **Step 2: Preview on the Mac**

Run: `uv run reverb2odoo validate --all --dry-run`, saving the output to the scratchpad.
Expected: no writes. Spot-check several proposed changes against the live pages. On 2027-01-01,
listing 10854 had expired at $1,100 and listing 9407 was removed; skip either if it has since been
marked unavailable in Odoo.

- [ ] **Step 3: STOP.** Show the owner every proposed change and review item for the two sites.
  Ask before pushing the branch.

- [ ] **Step 4: Check access from GitHub**, once the push is approved

Run: `gh workflow run validate.yml --ref feat/validate-marketplaces -f dry_run=true`
Expected: results match Step 2. If either site blocks GitHub, stop and propose running that site's
check from the owner's Mac.

- [ ] **Step 5: STOP.** Ask before opening the pull request. Merging is what goes live: the next
  midnight UTC run then writes to Odoo.
