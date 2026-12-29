# OKR charts

Boardroom serves the platform OKR charts itself at `/okr`, in place of Workbench's `/okr` page. They are drawn in the browser from Boardroom's own data with plain SVG; there is no Grafana and no chart library.

## What the page shows

- One card per OKR, in OKR id order: the objective, the key result, the latest value, the target with its date, and whether the latest value is on target (with an icon and a word, not color alone).
- When the collector that feeds a card is failing (its last finished run failed) or overdue (no successful run for two intervals plus five minutes), the card says "Not up to date" instead of on or off target, gives the date of its last value and when the job last worked, and greys the number. The line under the page title counts these cards.
- Below them, one card per collector series that no OKR shows yet, so every instrumented metric has a chart from its first day even before someone sets a target for it.
- A daily line with its whole history. A range filter (30 days, 90 days, 1 year, All) trims what is drawn; `?days=30` in the address keeps the choice. Missing days break the line instead of being bridged.
- The target as a solid hairline. Hovering, tapping or using the arrow keys on a chart moves a crosshair to the nearest day and shows its value, whether it was on target, the counts behind it and the rule it was computed with.
- A Table under each chart lists the same values for the range, newest first.

"On target" means at or below the target when lower is better, at or above it otherwise. Lower is better when the target is below the baseline; without a baseline, the series decides (times are lower-is-better, rates higher-is-better).

## Data and access

- `GET /okr`, `/okr/app.js` and `/okr/app.css` are the page shell. They hold no data and need no token, and they are served with a strict Content-Security-Policy (no inline script, same-origin requests only).
- `GET /okr/data` needs any live Boardroom token, like every other read. The page asks for one, keeps it in the browser's local storage and sends it as a Bearer token; "Forget token" removes it, and a rejected token is removed automatically.
- For an OKR linked to a series (`metric`), the chart joins the collector's full `metric_values` history (with each day's counts and rule) and the OKR's own `okr_values`; on a day with both, the OKR's value wins. An OKR without a series shows only the values posted to it.
- Each chart has `stale`: null, or `reason` (`failing` or `overdue`) and `last_success_at` of the job that fills its series. The error text itself is in `GET /collectors/status`.

## Pictures

| | Desktop | Phone |
| --- | --- | --- |
| Before: `/okr` did not exist | ![Before, desktop](okr-charts/before-desktop.png) | ![Before, phone](okr-charts/before-phone.png) |
| After, with demo data | ![After, desktop](okr-charts/after-desktop.png) | ![After, phone](okr-charts/after-phone.png) |
| After, asking for a token | | ![Token form, phone](okr-charts/after-login-phone.png) |

When a collector stops (demo data; the first card's job is failing, the second's is overdue, the third's is healthy):

| | Desktop | Phone |
| --- | --- | --- |
| Before | ![Stopped collector before, desktop](okr-charts/stale-before-desktop.png) | ![Stopped collector before, phone](okr-charts/stale-before-phone.png) |
| After | ![Stopped collector after, desktop](okr-charts/stale-after-desktop.png) | ![Stopped collector after, phone](okr-charts/stale-after-phone.png) |

The "after" pictures use made-up demo values, not real measurements.

## Still to do

- Workbench's `/okr` should redirect to Boardroom's `/okr`. That change lives in Workbench, so it is a separate piece of work.
- The history Workbench's `/okr` page already holds is not copied over; Boardroom's charts start from the first day its collectors ran (each run re-states its 7 or 30 day window).
- The OKRs themselves (objectives and targets) still need to be created in Boardroom with `POST /okrs` and a `metric`, from the platform OKR thread.
