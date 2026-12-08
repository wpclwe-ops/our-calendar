"""One-time, opt-in recovery of incomplete Smart Events jobs after 0.10.11."""
from collections import Counter
from datetime import timedelta

from .recurrence import stamp, utcnow
from .security import Problem
from .service import dump, load
from .smart_events import _allowed, _scope, enqueue, missing_outputs

CUTOFF = '2026-11-21T21:10:51+00:00'
MARKER = 'smart_events_recovery_2026_11_21'
ACTIVE = ('pending', 'retry_wait', 'running', 'budget_paused')


def recover_smart_events(service, *, apply=False):
    """Report aggregates only. When enabled, queue missing fields in paced batches."""
    config = service.config
    pair = str(config.telegram_owner_id), str(config.telegram_partner_id)
    with service.db.transaction() as connection:
        if apply and connection.execute('SELECT 1 FROM runtime WHERE key=?', (MARKER,)).fetchone():
            return {'already_queued': True}
        jobs = {(row['event_id'], row['occurrence']): row for row in connection.execute(
            """SELECT j.* FROM smart_jobs j JOIN calendars ca ON ca.id=j.calendar_id
               WHERE ca.state='active' AND ca.first_id IN (?,?) AND (ca.second_id IN (?,?) OR ca.second_id IS NULL)""",
            (*pair, *pair))}
        notices = {(row['event_id'], row['occurrence'] or '') for row in connection.execute(
            """SELECT o.event_id, json_extract(o.payload,'$.data.occurrence') AS occurrence
               FROM outbox o JOIN calendars ca ON ca.id=o.calendar_id
               WHERE ca.state='active' AND ca.first_id IN (?,?) AND (ca.second_id IN (?,?) OR ca.second_id IS NULL)
                 AND o.kind='action' AND o.event_id IS NOT NULL AND o.created_at>=?
                 AND json_extract(o.payload,'$.action') IN
                     ('created','updated','google_imported','icloud_imported','google_updated','icloud_updated')""",
            (*pair, *pair, CUTOFF))}
        rows = connection.execute(
            """SELECT e.id FROM events e JOIN calendars ca ON ca.id=e.calendar_id
               WHERE ca.state='active' AND e.deleted_at IS NULL
                 AND ca.first_id IN (?,?) AND (ca.second_id IN (?,?) OR ca.second_id IS NULL)
               ORDER BY e.id""", (*pair, *pair)).fetchall()
        counts = Counter(row['state'] for row in jobs.values())
        error_counts = Counter(row['error'] for row in jobs.values() if row['error'])
        summary = {'queue': dict(counts), 'errors': dict(error_counts),
                   'eligible': 0, 'unverified_date': 0, 'queued': 0, 'oversized': 0}
        now = utcnow()
        for row in rows:
            event_id = row['id']
            occurrences = [''] + [over['occurrence'] for over in connection.execute(
                'SELECT * FROM overrides WHERE event_id=? ORDER BY occurrence', (event_id,))
                if any(key in load(over['data']) for key in ('title', 'description', 'smart'))]
            for occurrence in occurrences:
                scope = event_id, occurrence
                job = jobs.get(scope)
                if job and job['state'] in (*ACTIVE, 'cancelled'):
                    continue
                scoped = _scope(connection, *scope)
                if not scoped:
                    continue
                event, data, _ = scoped
                settings = _allowed(connection, config, event, data)
                if not settings or not missing_outputs(data, settings):
                    continue
                if scope not in notices and (not job or job['next_at'] < CUTOFF):
                    summary['unverified_date'] += 1
                    continue
                summary['eligible'] += 1
                if not apply:
                    continue
                try:
                    enqueue(connection, config, event_id, only_occurrence=occurrence,
                            force=True, fill_missing=True)
                except Problem as exc:
                    if exc.code != 'smart_input_too_large':
                        raise
                    summary['oversized'] += 1
                    continue
                due = stamp(now + timedelta(minutes=summary['queued'] // 8))
                connection.execute('UPDATE smart_jobs SET next_at=? WHERE event_id=? AND occurrence=?',
                                   (due, *scope))
                summary['queued'] += 1
        if apply:
            connection.execute('INSERT INTO runtime VALUES (?,?)', (MARKER, dump(summary)))
        return summary
