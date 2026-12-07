# Plans — Our Calendar 0.12.0

Plans are independent of calendar events. They are never exported to ICS,
Google or iCloud, do not occupy timeline intervals, and do not participate in
overlap detection. Existing event ownership still means attribution, not privacy.

## Access and navigation

Each plan has an immutable creator and either a concrete personal owner ID or
NULL for shared ownership. Personal plans are visible and mutable only by their
owner. Shared plans are visible and editable by both active calendar members.
Only the creator can change visibility, with explicit confirmation; they can
share their personal plan or make their own shared plan personal again. They
cannot assign a private plan to their partner. A shared completion/reopening is
one status for both, recording who completed it and when.

Every HTTP and service path checks membership, active calendar, and plan ACL.
Hidden and unknown IDs both return `404 plan_not_found`. Filtering happens before
search, grouping and any visible counts. The same ACL covers trash, restoration,
text processing, notifications and ZIP previews. The application cannot recall
text a participant previously received while a plan was shared.

Touch Bar ends in `plans, settings`. Both are fixed; the remaining optional tabs
retain their order. Old profiles, old clients and restored profiles are
normalized. There can now be up to six tabs. The existing long-swipe navigation
includes Plans; short swipes do not advance dates while in Plans.

## Types and time

- `none`: no date, clock or reminder; never overdue.
- `deadline`: required date, optional exact clock; completion can happen early.
- `scheduled`: required date, optional exact clock; independent of events.

Every dated plan stores an explicit IANA zone, initially the creator's current
profile zone. A date without a clock stays that same calendar date for everyone.
Its expiry is the start of the next valid local day in the plan's saved zone.
With a clock there is one UTC instant, rendered in the viewer's zone; Day uses
the resulting local date, which can differ between participants. Missing local
hours are rejected and repeated hours require an explicit `fold` choice.
Completed plans are never overdue. Overdue is computed, not stored; original
dates are not automatically moved. Changing to `none` clears incompatible fields
and both participants' reminders.

The Plans tab groups Overdue / Today / Upcoming / No deadline / Completed.
Completed is collapsible. Filters are All / Mine / Both; search is scoped to
these accessible plans. Day List and Timeline have a separate top block for
plans on the selected date, including completed plans. With no accessible plans
there is no block, heading, border or extra padding. Week and both Month layouts
remain event-only.

## Personal reminders and notifications

A participant can configure one explicit reminder date/time/zone per dated plan.
It is separate from the plan's clock and defaults to off. Each participant reads
and changes only their own reminder. Updating it preserves its identity if the
UTC instant is unchanged, so a zone-only display change does not resend it.
Completing, deleting or removing the date cancels future reminders. Reopening
can rearm an unsent future reminder; historical reminders are not caught up.
The existing main notification switch and reminder switch apply.

Shared actions notify the other participant on creation, type/date/time/zone
change, completion/reopening, deletion and restoration. Text-only edits do not
notify. Personal actions never notify the partner. Plan action/reminder outbox
payloads contain references, not private titles. Each send rechecks current ACL,
audience version, membership, completion/trash and notification settings. The
final check and Telegram request are serialized with privacy edits by a SQLite
transaction. This can temporarily hold the SQLite write lock for the Telegram
request timeout; deployment remains one process/replica.

An enabled daily digest adds active today's and overdue plans. Stored plan
chunks contain at most four IDs, never their titles. Every unsent chunk is
resolved again under the same ACL/send transaction; hidden, moved or completed
plans are omitted. Chunk size is bounded for Telegram UTF-16 limits. Events keep
their existing summary behavior. Normal durable retry deduplicates sends;
Telegram's ambiguous external-send boundary still precludes an exactly-once
physical-delivery guarantee.

## Translation

Plans use the current OpenAI two-request transport: source-language shortening,
then full RU/EN translations and translation of the canonical short title. A
separate plan queue prevents plan activity from affecting shared Smart Events
counts, rules, caches, spending totals or last-result diagnostics. No categories
or category memory are sent with plans. LibreTranslate is the existing fallback
when configured without OpenAI; it does not invent a shortening algorithm.

Personal plan processing requires its owner's existing consent and internal-text
opt-in. Shared plan processing requires both members' opt-in. The existing
translate/title switches apply. Manual translations are preserved and displayed
before automatic short titles; the source title/description remain original.
Revocation changes the generation, so even revoke-then-reenable fences an
in-flight response. Processing errors never roll back ordinary plan edits.
Users can explicitly request processing from the plan details. No live model
quality or external text delivery is claimed from synthetic tests.

## Database and API

Schema 6 adds `plans`, `plan_reminders`, `plan_jobs`, and `plan_tombstones`.
Calendar foreign keys cascade on final deletion. Revision protects all user
edits; audience version fences messages after privacy changes. Deletion is soft
for 30 days. Permanent deletion/expiry leaves only an access tombstone until the
logical calendar is removed, so an old shared archive cannot resurrect a now
private ID for the other participant.

- `GET /api/plans?day=&owner=&q=&trash=` — scoped list; `owner` is empty/mine/both.
- `GET /api/plans/{id}?trash=` — scoped details and only the caller's reminder.
- `POST /api/plans` — title required, ownership defaults to mine.
- `PATCH /api/plans/{id}` — revision required; only explicitly allowed fields.
- `DELETE /api/plans/{id}` — revision and confirmation; optional permanent.
- `POST /api/plans/{id}/restore` — revision required.
- `POST /api/plans/{id}/translate` — ACL and processor consent required.

## ZIP and lifecycle

Signed ZIP schema 3 adds exporter-scoped plans and the exporter's own reminder.
It never includes the partner's private plans. Versions 1 and 2 still read and
have no implied deletion of plans. The preview and apply paths both recheck
current ownership and revisions; restoring a signed file is not an authority to
change ownership. Plan selections are independent of event selections. A
plan-only archive application sends no generic partner restoration notice.

Deleted-calendar recovery still needs both original participants' votes.
Only private plans belonging to the participant requesting recovery enter that
request. The other participant can restore their private plans from their own
archive after the shared calendar returns. Notifications and AI consent remain
disabled by the existing recovery rules. The infrastructure's encrypted SQLite
snapshot covers all new tables; it is not a user-visible ZIP.

## Validation and release boundary

Behavior/security tests in `tests/test_plans.py` cover access through service and
HTTP, creation/types/time/DST, shared completion/revisions, visibility changes,
reminders/deduplication/cancellation, privacy of prepared summary chunks,
archives/tombstones/two-party recovery, in-flight processing consent, migration
from schema 5, and rollback preparation. `tests/browser-plans.cjs` runs real HTTP
flows on disposable synthetic accounts and checks the tab/form, Day layouts,
completion, partner privacy, navigation, empty block, RU/EN, both themes and
320/390/430/1024 px. It is included in CI; existing navigation expectations now
include mandatory Plans. Real Telegram delivery, real OpenAI quality and actual
iPhone WebKit acceptance remain separate from Chromium tests.

## Offline rollback

The existing fail-closed release checkpoint must succeed before deployment.
Before running any pre-0.12 application, stop **all** application workers. Then:

```sh
python -m scripts.prepare_plans_rollback \
  --database /data/calendar.sqlite3 \
  --checkpoint /data/pre-plans-rollback.sqlite3 \
  --workers-stopped
```

Use the actual configured DB path and a fresh checkpoint filename. This command
requires the acknowledgement flag, creates an exclusive SQLite checkpoint,
verifies it, removes Plans from stored Touch Bar arrays, cancels plan jobs and
queued plan/digest messages, and rearms digest settings for future sends. It
keeps all plans, events, provider connections, and signing keys. Then deploy the
previous app commit `b0023128ceacae43e8e4f7bca037c102912c3a4d` while retaining the
persistent volume. Do not start old and new workers together. A future upgrade
normalizes the tab again. Reverting code alone is not the rollback procedure.
Restoring an old snapshot would discard changes after that snapshot, so prefer
keeping the additive tables and data.
