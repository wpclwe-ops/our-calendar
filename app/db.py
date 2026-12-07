import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = '''
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY);
INSERT OR IGNORE INTO schema_version VALUES(1);
CREATE TABLE IF NOT EXISTS users(
 id TEXT PRIMARY KEY, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS calendars(
 id TEXT PRIMARY KEY, first_id TEXT NOT NULL, second_id TEXT,
 state TEXT NOT NULL DEFAULT 'active', votes TEXT NOT NULL DEFAULT '[]', delete_at TEXT,
 created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS members(
 user_id TEXT PRIMARY KEY REFERENCES users(id), calendar_id TEXT NOT NULL REFERENCES calendars(id) ON DELETE CASCADE,
 active INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS members_calendar ON members(calendar_id);
CREATE TABLE IF NOT EXISTS invites(
 token_hash TEXT PRIMARY KEY, calendar_id TEXT UNIQUE NOT NULL REFERENCES calendars(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS categories(
 id TEXT PRIMARY KEY, calendar_id TEXT NOT NULL REFERENCES calendars(id) ON DELETE CASCADE, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events(
 id TEXT PRIMARY KEY, calendar_id TEXT NOT NULL REFERENCES calendars(id) ON DELETE CASCADE,
 revision INTEGER NOT NULL DEFAULT 1, schedule_version INTEGER NOT NULL DEFAULT 1,
 data TEXT NOT NULL, deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS events_calendar ON events(calendar_id, deleted_at);
CREATE TABLE IF NOT EXISTS overrides(
 event_id TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
 occurrence TEXT NOT NULL, data TEXT NOT NULL,
 PRIMARY KEY(event_id,occurrence)
);
CREATE TABLE IF NOT EXISTS outbox(
 id TEXT PRIMARY KEY, calendar_id TEXT REFERENCES calendars(id) ON DELETE CASCADE,
 user_id TEXT NOT NULL, event_id TEXT, kind TEXT NOT NULL, payload TEXT NOT NULL,
 due TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
 lease_until TEXT, error TEXT, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS outbox_due ON outbox(status, due);
CREATE TABLE IF NOT EXISTS backup_previews(
 id TEXT PRIMARY KEY, user_id TEXT NOT NULL, calendar_id TEXT NOT NULL REFERENCES calendars(id) ON DELETE CASCADE,
 archive_sha TEXT NOT NULL, data TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS translation_jobs(
 kind TEXT NOT NULL,resource_id TEXT NOT NULL,calendar_id TEXT NOT NULL REFERENCES calendars(id) ON DELETE CASCADE,
 version TEXT NOT NULL,payload TEXT NOT NULL,state TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,
 error TEXT,next_at TEXT NOT NULL,PRIMARY KEY(kind,resource_id)
);
CREATE TABLE IF NOT EXISTS smart_jobs(
 event_id TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE, occurrence TEXT NOT NULL DEFAULT '',
 calendar_id TEXT NOT NULL REFERENCES calendars(id) ON DELETE CASCADE,
 generation TEXT NOT NULL,input_hash TEXT NOT NULL,cache_hash TEXT NOT NULL,payload TEXT NOT NULL,
 state TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,error TEXT,next_at TEXT NOT NULL,lease_until TEXT,
 PRIMARY KEY(event_id,occurrence)
);
CREATE INDEX IF NOT EXISTS smart_jobs_due ON smart_jobs(state,next_at);
CREATE TABLE IF NOT EXISTS smart_cache(
 calendar_id TEXT NOT NULL REFERENCES calendars(id) ON DELETE CASCADE,hash TEXT NOT NULL,model TEXT NOT NULL,
 result TEXT NOT NULL,expires_at TEXT NOT NULL,PRIMARY KEY(calendar_id,hash,model)
);
CREATE TABLE IF NOT EXISTS smart_rules(
 id TEXT PRIMARY KEY,calendar_id TEXT NOT NULL REFERENCES calendars(id) ON DELETE CASCADE,data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS smart_previews(
 id TEXT PRIMARY KEY,user_id TEXT NOT NULL,calendar_id TEXT NOT NULL REFERENCES calendars(id) ON DELETE CASCADE,
 data TEXT NOT NULL,expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS smart_usage(
 id TEXT PRIMARY KEY,month TEXT NOT NULL,reserved REAL NOT NULL,model TEXT NOT NULL,state TEXT NOT NULL,usage TEXT
);
CREATE INDEX IF NOT EXISTS smart_usage_month ON smart_usage(month);
CREATE TABLE IF NOT EXISTS bot_updates(id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS runtime(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS restore_requests(
 id TEXT PRIMARY KEY, calendar_id TEXT UNIQUE NOT NULL, first_id TEXT NOT NULL, second_id TEXT NOT NULL,
 archive TEXT NOT NULL, votes TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS google_oauth_requests(
 state_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 calendar_id TEXT NOT NULL REFERENCES calendars(id) ON DELETE CASCADE,
 state TEXT NOT NULL, secret TEXT, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS google_accounts(
 id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 calendar_id TEXT NOT NULL REFERENCES calendars(id) ON DELETE CASCADE,
 subject TEXT NOT NULL, email TEXT NOT NULL, credentials TEXT,
 state TEXT NOT NULL DEFAULT 'connected', generation INTEGER NOT NULL DEFAULT 1,
 UNIQUE(user_id,calendar_id,subject)
);
CREATE TABLE IF NOT EXISTS google_sources(
 id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES google_accounts(id) ON DELETE CASCADE,
 remote_id TEXT NOT NULL, name TEXT NOT NULL, timezone TEXT NOT NULL,
 selected INTEGER NOT NULL DEFAULT 0, auto_import INTEGER NOT NULL DEFAULT 0, sync_token TEXT, next_at TEXT NOT NULL DEFAULT '',
 state TEXT NOT NULL DEFAULT 'ready', attempts INTEGER NOT NULL DEFAULT 0,
 lease_until TEXT, generation INTEGER NOT NULL DEFAULT 1,
 UNIQUE(account_id,remote_id)
);
CREATE TABLE IF NOT EXISTS google_links(
 id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES google_sources(id) ON DELETE CASCADE,
 remote_id TEXT NOT NULL, event_id TEXT REFERENCES events(id) ON DELETE SET NULL,
 scope TEXT NOT NULL, base TEXT NOT NULL, remote TEXT NOT NULL,
 state TEXT NOT NULL, etag TEXT, checked_at TEXT NOT NULL,
 parent_id TEXT NOT NULL DEFAULT '',
 UNIQUE(source_id,remote_id)
);
CREATE INDEX IF NOT EXISTS google_links_event ON google_links(event_id);
CREATE TABLE IF NOT EXISTS google_previews(
 id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 source_id TEXT NOT NULL REFERENCES google_sources(id) ON DELETE CASCADE,
 generation INTEGER NOT NULL, data TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS google_auto_skips(
 source_id TEXT NOT NULL REFERENCES google_sources(id) ON DELETE CASCADE,
 remote_id TEXT NOT NULL, etag TEXT NOT NULL,
 PRIMARY KEY(source_id,remote_id)
);
CREATE TABLE IF NOT EXISTS google_watches(
 channel_id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES google_sources(id) ON DELETE CASCADE,
 token_hash TEXT NOT NULL, resource_id TEXT, expires_at TEXT NOT NULL,
 source_generation INTEGER NOT NULL, account_generation INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS icloud_accounts(
 id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 calendar_id TEXT NOT NULL REFERENCES calendars(id) ON DELETE CASCADE,
 email TEXT NOT NULL, credentials TEXT,
 state TEXT NOT NULL DEFAULT 'connected', generation INTEGER NOT NULL DEFAULT 1,
 UNIQUE(user_id,calendar_id,email)
);
CREATE TABLE IF NOT EXISTS icloud_sources(
 id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES icloud_accounts(id) ON DELETE CASCADE,
 remote_id TEXT NOT NULL, name TEXT NOT NULL, timezone TEXT NOT NULL DEFAULT 'UTC',
 selected INTEGER NOT NULL DEFAULT 0, auto_import INTEGER NOT NULL DEFAULT 0,
 state TEXT NOT NULL DEFAULT 'ready', attempts INTEGER NOT NULL DEFAULT 0,
 next_at TEXT NOT NULL DEFAULT '', checked_at TEXT NOT NULL DEFAULT '',
 lease_until TEXT, generation INTEGER NOT NULL DEFAULT 1,
 UNIQUE(account_id,remote_id)
);
CREATE TABLE IF NOT EXISTS icloud_links(
 id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES icloud_sources(id) ON DELETE CASCADE,
 remote_id TEXT NOT NULL, event_id TEXT REFERENCES events(id) ON DELETE SET NULL,
 base TEXT NOT NULL, remote TEXT NOT NULL, state TEXT NOT NULL,
 etag TEXT, checked_at TEXT NOT NULL,
 UNIQUE(source_id,remote_id)
);
CREATE INDEX IF NOT EXISTS icloud_links_event ON icloud_links(event_id);
CREATE TABLE IF NOT EXISTS plans(
 id TEXT PRIMARY KEY, calendar_id TEXT NOT NULL REFERENCES calendars(id) ON DELETE CASCADE,
 creator_id TEXT NOT NULL, owner_id TEXT, revision INTEGER NOT NULL DEFAULT 1,
 audience_version INTEGER NOT NULL DEFAULT 1, data TEXT NOT NULL, deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS plans_access ON plans(calendar_id,owner_id,deleted_at);
CREATE TABLE IF NOT EXISTS plan_reminders(
 plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE, user_id TEXT NOT NULL,
 due TEXT NOT NULL, timezone TEXT NOT NULL, local_time TEXT NOT NULL, fold INTEGER,
 generation TEXT NOT NULL, PRIMARY KEY(plan_id,user_id)
);
CREATE TABLE IF NOT EXISTS plan_jobs(
 plan_id TEXT PRIMARY KEY REFERENCES plans(id) ON DELETE CASCADE,
 generation TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
 next_at TEXT NOT NULL,error TEXT
);
CREATE TABLE IF NOT EXISTS plan_tombstones(
 id TEXT PRIMARY KEY,calendar_id TEXT NOT NULL REFERENCES calendars(id) ON DELETE CASCADE,
 creator_id TEXT NOT NULL,owner_id TEXT
);
'''

class Database:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as c:
            c.executescript(SCHEMA)
            columns_tr = {row[1] for row in c.execute('PRAGMA table_info(translation_jobs)')}
            if 'generation' not in columns_tr:
                c.execute("ALTER TABLE translation_jobs ADD COLUMN generation TEXT NOT NULL DEFAULT ''")
            c.execute('INSERT OR IGNORE INTO schema_version VALUES(2)')
            # Existing 0.8.1 databases must retain imports and consent state.
            columns = {row[1] for row in c.execute('PRAGMA table_info(google_sources)')}
            if 'auto_import' not in columns:
                c.execute('ALTER TABLE google_sources ADD COLUMN auto_import INTEGER NOT NULL DEFAULT 0')
            columns = {row[1] for row in c.execute('PRAGMA table_info(calendars)')}
            if 'profile' not in columns:
                c.execute("ALTER TABLE calendars ADD COLUMN profile TEXT NOT NULL DEFAULT '{}'")
                c.execute('ALTER TABLE calendars ADD COLUMN profile_revision INTEGER NOT NULL DEFAULT 1')
            c.execute('INSERT OR IGNORE INTO schema_version VALUES(3)')
            columns = {row[1] for row in c.execute('PRAGMA table_info(smart_usage)')}
            if 'calendar_id' not in columns:
                c.execute('ALTER TABLE smart_usage ADD COLUMN calendar_id TEXT REFERENCES calendars(id) ON DELETE SET NULL')
                calendars=c.execute('SELECT id FROM calendars').fetchall()
                if len(calendars)==1:
                    c.execute('UPDATE smart_usage SET calendar_id=?',(calendars[0]['id'],))
            c.execute('INSERT OR IGNORE INTO schema_version VALUES(4)')
            # Diagnostics contain fixed codes only; existing secrets/consents stay intact.
            for table in ('google_accounts','icloud_accounts','google_sources','icloud_sources'):
                columns = {row[1] for row in c.execute(f'PRAGMA table_info({table})')}
                if 'last_error' not in columns:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")
            columns = {row[1] for row in c.execute('PRAGMA table_info(google_sources)')}
            if 'checked_at' not in columns:
                c.execute("ALTER TABLE google_sources ADD COLUMN checked_at TEXT NOT NULL DEFAULT ''")
            columns = {row[1] for row in c.execute('PRAGMA table_info(icloud_accounts)')}
            for name,definition in (('auth_failures','INTEGER NOT NULL DEFAULT 0'),
                                    ('auth_failed_at',"TEXT NOT NULL DEFAULT ''"),
                                    ('auth_checked_at',"TEXT NOT NULL DEFAULT ''")):
                if name not in columns:c.execute(f'ALTER TABLE icloud_accounts ADD COLUMN {name} {definition}')
            c.execute('INSERT OR IGNORE INTO schema_version VALUES(5)')
            c.execute('INSERT OR IGNORE INTO schema_version VALUES(6)')
            # Categories move to Settings once. Users can add the shortcut back.
            c.execute('BEGIN IMMEDIATE')
            if not c.execute('SELECT 1 FROM schema_version WHERE version=7').fetchone():
                c.execute("""UPDATE users SET data=json_set(data,'$.touch_bar',
                    json((SELECT json_group_array(value) FROM (SELECT value FROM json_each(users.data,'$.touch_bar')
                    WHERE value!='categories' ORDER BY key))))
                    WHERE json_type(data,'$.touch_bar')='array'
                    AND EXISTS (SELECT 1 FROM json_each(users.data,'$.touch_bar') WHERE value='categories')""")
                c.execute('INSERT INTO schema_version VALUES(7)')


    def connect(self):
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA foreign_keys=ON')
        c.execute('PRAGMA busy_timeout=30000')
        return c

    @contextmanager
    def transaction(self):
        c = self.connect()
        try:
            c.execute('BEGIN IMMEDIATE')
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

