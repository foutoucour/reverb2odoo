# Validate Guitars Canada and Kijiji listings

## Intent

Saved ads from Guitars Canada and Kijiji go stale because `validate` only checks Reverb. Recheck
their price and availability daily, so dead ads are not chased and price stats stay honest (the
second reason is our reading, not stated by the owner).

## Goals

- `validate` checks Guitars Canada and Kijiji listings alongside Reverb ones.
- Anything ambiguous is listed for a human and never written.

## Non-goals

- Finding new ads.
- The Gear Page and Facebook Marketplace: both return a login page to anonymous requests.
- Changing how Reverb listings are validated.

## Scope of records

Listings on the two sites with `x_status` of `watching` or `passed` and `x_is_available = True`
(61 on 2027-01-01). Once marked unavailable, a listing is not rechecked.

## Reading each site

### Guitars Canada

The status is the text of the `label--listing` span inside `a.labelLink`. Price comes from
`offers.price` in the page's JSON-LD. **Ignore JSON-LD `availability`**: it says `InStock` even on
sold ads.

| Label | Availability | Price |
|---|---|---|
| For Sale | available | update |
| Sold | unavailable | update if present |
| For Trade | available | update if present (often empty) |
| Want to Buy | no change, needs review | no change |
| Missing or other | no change, needs review | no change |

### Kijiji

Read the ad's own `StandardListing:<ad id>` entry in `__NEXT_DATA__`. The page also embeds other
sellers' ads, so always match on the ad id. Amounts are in cents. **Ignore JSON-LD
`availability`**: it says `InStock` on expired ads.

| Page | Availability | Price |
|---|---|---|
| `status: ACTIVE` | available | update if an amount is given |
| `status: EXPIRED` | unavailable | update if an amount is given |
| Redirect containing `adRemoved=<ad id>` | unavailable | no change |
| Anything else, including 404 | no change, needs review | no change |

## Rules for both sites

- Only `x_price` and `x_is_available` are ever written. Name, notes, image, shipping and
  `x_status` are untouched.
- A price change over 50% is not written and needs review. An availability change on the same ad
  is still written.
- A price that is missing, zero or not in CAD is not written.
- Network errors, blocks and login pages change nothing and need review.
- One Guitars Canada thread can sell several guitars. If several listings share a thread URL,
  none are written and all need review.
- Kijiji listings that share a URL are duplicates of one ad, so each is updated.

## Approaches

1. **Extend `validate` with one reader per site (chosen).** Reuses the report, `--dry-run`,
   confirmation, writing and the daily workflow. Cost: touches working code, covered by its tests.
2. **Separate command and daily job.** Isolates Reverb, but duplicates report and write logic and
   adds a second run to watch.

## Shape of the change

- Each reader turns a page into the same small result: availability, price, or a reason it needs
  review. Parsing is separate from fetching, so it is testable without a network.
- `validate_model.py` picks the reader from the URL. Reverb keeps its current path, and other
  sites are still skipped.
- `--all` currently hides skipped listings when a model has no updates. Add a final
  **Needs review** list, with listing id, name, reason and URL, covering these two sites only.
- `--all` uses several worker threads. Requests to one site are spaced out across all of them.

## Testing

- Parser tests for every table row, using small pages built in the tests, including the
  misleading `InStock` values and another seller's ad on a Kijiji page.
- Report tests for the 50% limit, shared thread URLs, untouched fields and record scope.
- Existing Reverb tests pass unchanged, except where one uses these sites as its skipped example.

## Rollout

1. Run `uv run reverb2odoo validate --all --dry-run` and have the owner review the results.
2. Confirm both sites answer requests from GitHub Actions. If one blocks them, run that check from
   the owner's Mac instead. Do not work around the block.
3. Let the existing daily workflow write changes. Update `README.md`.

## Known limits

- A Guitars Canada price drop mentioned only in the post text is missed.
- A thread with several guitars saved as only one listing cannot be detected. The 50% limit
  catches some of these.

## Calls made while writing this

The shared-thread rule, the CAD-only rule, treating a Kijiji 404 as needing review, the
**Needs review** list and the request spacing were not discussed beforehand.
