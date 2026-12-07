# Plans 0.12.0 — verification record

Date: 7 December 2026. Base: main
`b0023128ceacae43e8e4f7bca037c102912c3a4d` (0.10.11).
New module is implemented on an isolated branch; this record does not establish
production publication or real Telegram/OpenAI/iPhone acceptance.

## Local checks

- Python 3.12: `python -m pytest -q` — **520 passed**, two upstream deprecation
  warnings (OpenTelemetry logs and Starlette/httpx). 53 additional parametrized
  behavior/security cases relative to the 467-test baseline.
- `python -m compileall -q app scripts` — passed.
- `node --test tests/*.test.cjs` — **55 passed**.
- `node --check web/app.js` and `node --check web/plans.js` — passed.
- `git diff --check` — passed.
- Playwright 1.56.0 / Chromium 141 / Linux: all **16 existing browser scenarios**
  listed in the workflow passed, plus new `browser-plans.cjs` (**17 total**).
  Existing touchbar/tab-navigation assertions now include mandatory Plans.
  The four scenarios affected by this requirement were rerun successfully after
  updating the expectations. Plans was rerun after final request-generation and
  source/viewer-zone rendering fixes.

Existing browser scenarios: calendar-transition-races, google-import,
smart-events, settings, calendar-week, calendar-design, calendar-tab-swipes,
calendar-touchbar, calendar-interactions, calendar-navigation,
calendar-date-navigation, list-swipe-actions, event-touch-scroll,
event-datetime, event-surface, event-owners.

`tests/test_plans.py` includes independent server/HTTP access attacks, actual
ZIP member inspection, stale shared archive/visibility and permanent deletion,
signed v1/v2 archive compatibility, two-party full recovery and owner-only
private restoration, exact expiry and DST folds/gaps, timed cross-date views,
personal reminder generations and deduplication, prepared/retried summary
privacy, UTF-16 batch bounds, in-flight revoke/re-enable, partner settings not
cancelling private processing, schema 5 migration/restart and offline rollback.

The new browser scenario uses real HTTP requests and disposable synthetic pair
accounts. It checks create/edit/complete/reopen, preservation of draft fields
when type changes, no-date field removal, Day List/Timeline, empty Day without a
block, absence in Week/Month, shared completion on another account, private API
and DOM absence, animated navigation, fixed tab editor, RU/EN and both themes at
320/390/430/1024 px. It verifies both the viewer's time and correctly labelled
source time for a Warsaw plan viewed in Los Angeles.

## Release and rollback

Runtime/package/health/config/cache asset versions are 0.12.0. Schema 6 and ZIP
v3 preserve event/provider data and older archive reads. The existing release
checkpoint must succeed. Review [the module contract](../../PLANS.md) and its
offline rollback procedure before deployment. No unrelated PRs were merged.

Production publication awaits the user's separate permission. Live delivery,
real model quality and Telegram iOS/WebKit need separate acceptance; synthetic
transport and Chromium tests do not establish those outcomes.
