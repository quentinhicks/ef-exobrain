import os
import re
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager

import day_plan
import recurrence
import schedule
from datetime import date as date_cls, datetime, timedelta, timezone

DB_PATH = 'tracker.db'


def get_conn():
    pool = getattr(_scope, 'pool', None)
    if pool is None:
        conn = sqlite3.connect(DB_PATH)
    else:
        conn = pool.pop() if pool else sqlite3.connect(DB_PATH, factory=_LentConn)
        conn.lent = True
    conn.row_factory = sqlite3.Row
    return conn


# A CONNECTION SCOPE (2026-11-16, Quentin's instruction: dramatically improve
# performance). Every storage function opens its own connection, and a new
# connection pays for opening the file and parsing the whole schema (131
# objects) on its first statement — ~2-3ms on the laptop, before the query.
# The week's calendar read opened 21 of them for 101 trivial statements. Inside
# `with conn_scope():` (every request, app.py) a closed connection is not
# closed but LENT AGAIN to the next get_conn on this thread, and the scope's
# end really closes them all. Each borrower still has a connection of its own
# (a nested get_conn while one is out opens a second), and giving one back
# rolls back anything it did not commit — exactly what close() did — so no
# answer is kept and nothing reads stale: unlike read_scope, it is safe around
# writes. Never across requests: a connection held open past the request would
# hold the db file open (a test, or a restore, replaces it).
class _LentConn(sqlite3.Connection):
    lent = False

    def close(self):
        if not self.lent:
            return
        self.lent = False
        if self.in_transaction:
            self.rollback()
        pool = getattr(_scope, 'pool', None)
        if pool is None:
            super().close()
        else:
            pool.append(self)


@contextmanager
def conn_scope():
    outer = getattr(_scope, 'pool', None)
    if outer is None:
        _scope.pool = []
    try:
        yield
    finally:
        if outer is None:
            pool, _scope.pool = _scope.pool, None
            for conn in pool:
                sqlite3.Connection.close(conn)


# A READ SCOPE (2026-10-11, Quentin: gates were slow to load). Resolving one
# gate's day asks the same three single-row questions dozens of times — its
# override, its sealed window, the schedule sources — and each ask opened its
# own connection: ~380 connections for /api/accountability/nodes with three
# gates, 1s on a laptop. Inside `with read_scope():` those answers are kept for
# the length of the block, on this thread only. ONLY a read-only route opens
# one (nothing inside writes, so nothing can go stale), and never the judge:
# the money path reads the store fresh every time.
_scope = threading.local()


@contextmanager
def read_scope():
    outer = getattr(_scope, 'memo', None)
    if outer is None:
        _scope.memo = {}
    try:
        yield
    finally:
        if outer is None:
            _scope.memo = None


def _memo(key, read):
    memo = getattr(_scope, 'memo', None)
    if memo is None:
        return read()
    if key not in memo:
        memo[key] = read()
    return memo[key]


# THE ONE CLOCK. The whole app dates things in LOCAL time (date_cls.today(),
# naive datetimes, the iCal expansion), so `setting.timezone` is applied by
# setting the PROCESS TZ — no call-site changes anywhere.
#
# It lives HERE, not in app.py, because the setting reaches a process only if
# that process asks for it, and three of them date things: Flask, qr_judge (on
# a systemd timer — it converts scan windows to UTC bounds and decides which
# day is "yesterday", with real money on the answer) and qr_scan_server. The
# judge ran under the OS zone for its whole life while a comment claimed
# otherwise; a VM in one zone and a setting in another judged a satisfied
# night absent. Every entrypoint calls this before touching a date.
def apply_timezone():
    # NEVER set TZ without tzset. Windows has no tzset, and its CRT does not
    # understand IANA names — it reads TZ once, fails to parse
    # 'America/New_York', and falls back to UTC, moving the whole process by
    # hours. That only stayed hidden while this ran late in app.py's import
    # (the CRT had already resolved local time); moving the lever to where it
    # belongs, before anything dates anything, is exactly what would expose it.
    # On Windows the OS zone is therefore the app's zone, deliberately.
    if not hasattr(time, 'tzset'):
        return None
    tz = get_settings().get('timezone')
    if not tz:
        return None
    os.environ['TZ'] = tz
    time.tzset()
    return tz


# "not passed" for the update_* functions, so None can mean "clear it". Defined
# at the top because the partial-update idiom is used all over the file, not
# only by update_inbox_item, which is where it used to sit.
_UNSET = object()


# `project` used to mean GTD's Horizon 2 (a standing area of responsibility);
# it is now `area`, and `project` means Horizon 1 — an outcome that completes.
# This has to run BEFORE the CREATE TABLE block, or `CREATE TABLE IF NOT EXISTS
# area` would make an empty area table and the rename would then be skipped,
# stranding the real rows in `project`.
def _migrate_project_to_area(conn):
    tables = {r['name'] for r in
              conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'project' in tables and 'area' not in tables:
        conn.execute('ALTER TABLE project RENAME TO area')
        conn.commit()
    for t in ('inbox_item', 'recurring_block', 'recurring_task', 'monthly_project_status'):
        if t not in tables:
            continue
        cols = {r['name'] for r in conn.execute(f'PRAGMA table_info({t})')}
        if 'project_id' in cols and 'area_id' not in cols:
            conn.execute(f'ALTER TABLE {t} RENAME COLUMN project_id TO area_id')
            conn.commit()
    # Only now is the name free for the Horizon 1 FK that was called parent_id.
    if 'inbox_item' in tables:
        cols = {r['name'] for r in conn.execute('PRAGMA table_info(inbox_item)')}
        if 'parent_id' in cols and 'project_id' not in cols:
            conn.execute('ALTER TABLE inbox_item RENAME COLUMN parent_id TO project_id')
            conn.commit()


# DOMAINS AND AREAS ARE TWO THINGS (2026-09-15, Quentin's instruction,
# reversing "every domain has a general area" of 2026-09-08). There are
# domains, there are areas, an area MAY be assigned to a domain, and each row
# below is filed under an area, or under a domain, or under neither - never
# both. Nothing makes an area per domain, and nothing is undeletable.
#
# Still ONE filing per row: `domain_id` is written only where `area_id` is not
# (`filing_updates` is the one place that decides it), so a row under an area
# takes that area's domain and cannot also claim a different one of its own.
FILED_TABLES = ('inbox_item', 'recurring_block', 'day_block', 'plan_span', 'recurring_task',
                'flow')

# The one SQL answer to "which domain is this row in", for a row aliased `i`
# LEFT JOINed to its area as `a`. Served under the name `domain_id`, so every
# reader gets the answer rather than the column.
FILED_DOMAIN_SQL = 'COALESCE(a.domain_id, i.domain_id)'


# The two filing columns of a write, exclusive. `area_id` wins when both are
# sent, because it is the more specific answer (and carries a domain of its own).
def filing_updates(area_id=None, domain_id=None):
    if area_id:
        return {'area_id': area_id, 'domain_id': None}
    return {'area_id': None, 'domain_id': domain_id or None}


# TAGS ARE THEIR OWN CONFIGURATION (2026-11-12, Quentin's instruction): a
# physical tag is one `nfc_tag` row — its name, its UID, its read counter — and
# a gate holds an ASSIGNMENT of it to the days of its schedule
# (`qr_gate_tag`). Before, `qr_tag` was a row per gate per tag carrying the
# tag's name and counter, so one tag on two gates was two rows that each had
# to be told the same things. Split ONCE: a tag per UID (the first row's name,
# the highest counter, the latest tap), and every old row kept as an
# assignment UNDER ITS OWN ID — qr_scan.tag_id, qr_tap_attempt.tag_id and the
# 24h waits (easing_pending kind 'gate_tag') all name those ids. Then qr_tag
# goes; the guard is its absence.
def _split_qr_tags(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                        "AND name = 'qr_tag'").fetchone():
        return
    cols = {r['name'] for r in conn.execute('PRAGMA table_info(qr_tag)')}
    rows = [dict(r) for r in conn.execute('SELECT * FROM qr_tag ORDER BY id')]
    by_uid = {}
    for r in rows:
        uid = (r['uid'] or '').upper()
        t = by_uid.get(uid)
        if t is None:
            by_uid[uid] = {'label': r['label'], 'last_counter': r['last_counter'],
                           'last_tap_at': r['last_tap_at'], 'created_at': r['created_at']}
            continue
        t['last_counter'] = max(t['last_counter'], r['last_counter'])
        if (r['last_tap_at'] or '') > (t['last_tap_at'] or ''):
            t['last_tap_at'] = r['last_tap_at']
    ids = {}
    for uid, t in by_uid.items():
        cur = conn.execute(
            'INSERT INTO nfc_tag (label, uid, last_counter, last_tap_at, created_at) '
            'VALUES (?,?,?,?,?)',
            (t['label'], uid, t['last_counter'], t['last_tap_at'], t['created_at']))
        ids[uid] = cur.lastrowid
    for r in rows:
        conn.execute(
            'INSERT INTO qr_gate_tag (id, node_id, tag_id, days_of_week, active, created_at) '
            'VALUES (?,?,?,?,?,?)',
            (r['id'], r['node_id'], ids[(r['uid'] or '').upper()],
             r['days_of_week'] if 'days_of_week' in cols else None,
             r['active'], r['created_at']))
    conn.execute('DROP TABLE qr_tag')
    conn.commit()


def _add_filing_columns(conn):
    for t in FILED_TABLES:
        cols = {r['name'] for r in conn.execute(f'PRAGMA table_info({t})')}
        if 'domain_id' not in cols:
            conn.execute(f'ALTER TABLE {t} ADD COLUMN domain_id INTEGER')
    conn.commit()
    # recurring_task was created with `area_id NOT NULL`, which a task filed
    # under a domain cannot satisfy, and SQLite cannot drop a constraint in
    # place. Rebuilt under a NEW name and renamed over the old one - renaming
    # the OLD table away would rewrite the references other tables hold to it.
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' "
                       "AND name = 'recurring_task'").fetchone()['sql']
    if re.search(r'area_id\s+INTEGER\s+NOT NULL', sql):
        cols = ', '.join(r['name'] for r in conn.execute('PRAGMA table_info(recurring_task)'))
        new = re.sub(r'(area_id\s+INTEGER)\s+NOT NULL', r'\1', sql, count=1)
        new = re.sub(r'CREATE TABLE\s+(IF NOT EXISTS\s+)?"?recurring_task"?',
                     'CREATE TABLE recurring_task_new', new, count=1)
        conn.execute(new)
        conn.execute(f'INSERT INTO recurring_task_new ({cols}) SELECT {cols} FROM recurring_task')
        conn.execute('DROP TABLE recurring_task')
        conn.execute('ALTER TABLE recurring_task_new RENAME TO recurring_task')
        conn.commit()


# The general areas are dissolved ONCE, recorded in
# `setting.domain_generals_dissolved`: what was filed under a domain's general
# area (or the global `General`) is filed under that DOMAIN itself, and the
# area goes. An area still named by a routine checklist or a monthly review is
# kept as an ordinary area instead, since those rows cannot file to a domain.
# Never clear the setting: a re-run would dissolve an area made since.
def _dissolve_domain_generals(conn):
    if conn.execute("SELECT 1 FROM setting WHERE key = 'domain_generals_dissolved'").fetchone():
        return
    cols = {r['name'] for r in conn.execute('PRAGMA table_info(area)')}
    flag = 'is_domain_default = 1 OR is_default = 1' if 'is_domain_default' in cols         else 'is_default = 1'
    moved = 0
    for g in conn.execute(f'SELECT id, domain_id FROM area WHERE {flag}').fetchall():
        for t in FILED_TABLES:
            moved += conn.execute(
                f'UPDATE {t} SET domain_id = ?, area_id = NULL WHERE area_id = ?',
                (g['domain_id'], g['id'])).rowcount
        held = any(conn.execute(f'SELECT 1 FROM {t} WHERE area_id = ? LIMIT 1',
                                (g['id'],)).fetchone()
                   for t in ('routine_item', 'monthly_project_status'))
        if held:
            conn.execute('UPDATE area SET is_default = 0 WHERE id = ?', (g['id'],))
            if 'is_domain_default' in cols:
                conn.execute('UPDATE area SET is_domain_default = 0 WHERE id = ?', (g['id'],))
        else:
            conn.execute('DELETE FROM area WHERE id = ?', (g['id'],))
    conn.execute("INSERT OR REPLACE INTO setting (key, value) VALUES "
                 "('domain_generals_dissolved', datetime('now','localtime'))")
    conn.commit()
    if moved:
        print('filing: %d row(s) moved from general areas onto their domains' % moved)


def init_db():
    conn = get_conn()
    _migrate_project_to_area(conn)
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS domain (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            is_default INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS area (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            type TEXT NOT NULL DEFAULT 'standard',
            is_default INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS recurring_block (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            label TEXT NOT NULL,
            color TEXT NOT NULL,
            day_of_week INTEGER NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            area_id INTEGER REFERENCES area(id),
            location_id INTEGER REFERENCES location(id)
        );

        CREATE TABLE IF NOT EXISTS block_override (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            block_id INTEGER NOT NULL REFERENCES recurring_block(id),
            date TEXT NOT NULL,
            cancelled INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS location (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            lat REAL NOT NULL,
            lng REAL NOT NULL,
            radius_m INTEGER NOT NULL DEFAULT 150
        );

        CREATE TABLE IF NOT EXISTS daily_todo (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            content TEXT NOT NULL DEFAULT '',
            planning_started_at TEXT,
            planning_finished_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS todo_sync (
            date TEXT PRIMARY KEY
        );

        CREATE TABLE IF NOT EXISTS setting (
            key TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE TABLE IF NOT EXISTS qr_todo_push (
            node_id INTEGER NOT NULL,
            date TEXT NOT NULL,
            PRIMARY KEY (node_id, date)
        );

        CREATE TABLE IF NOT EXISTS inbox_item (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            content TEXT NOT NULL,
            captured_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            status TEXT,
            area_id INTEGER REFERENCES area(id),
            defer_until TEXT
        );

        CREATE TABLE IF NOT EXISTS review (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            type TEXT NOT NULL,
            date TEXT NOT NULL,
            content TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS gcal_event (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            uid TEXT NOT NULL,
            summary TEXT NOT NULL,
            start TEXT NOT NULL,
            end TEXT NOT NULL,
            allday INTEGER NOT NULL DEFAULT 0
        );

        -- WHAT THIS ROW USED TO SAY, AND UNTIL WHEN (2026-08-24, Quentin:
        -- "it changed the routine window settings in the past").
        --
        -- A standing rule resolved FOR A DATE was resolved against the rule as
        -- it is NOW, so changing a routine's window this morning changed what
        -- last Tuesday says it was due at. The day you already lived was
        -- rewritten under you. Gates survive that by a different mechanism — a
        -- judged day is frozen with the window it was judged against — but
        -- that only covers days money ran on, and nothing covered routines.
        --
        -- easing_pending is the FUTURE half of the same question (a change
        -- that has not landed yet, applied on read from its effective_date).
        -- This is the PAST half: the value that was in force BEFORE that date.
        -- `row_as_of` is the one function that layers both, so a caller keeps
        -- asking one question — what did this row say on that day.
        CREATE TABLE IF NOT EXISTS row_revision (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            kind           TEXT NOT NULL,
            row_id         INTEGER NOT NULL,
            field          TEXT NOT NULL,
            old_value      TEXT,
            effective_date TEXT NOT NULL,
            recorded_at    TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE INDEX IF NOT EXISTS idx_row_revision_row
            ON row_revision (kind, row_id, effective_date);

        CREATE TABLE IF NOT EXISTS gcal_recurring_seen (
            uid TEXT PRIMARY KEY
        );

        -- A LOCAL NUDGE to a fetched event's time (2026-08-24, Quentin asked
        -- to be able to move events). gcal stays a read-only mirror: the row
        -- in gcal_event keeps GOOGLE'S time, and this says where the day
        -- actually put it, applied on read by get_gcal_events.
        --
        -- Keyed by (uid, the ORIGINAL start), the same per-occurrence key the
        -- timeline's dismissals use — so it survives replace_source_events
        -- (which deletes and re-inserts the mirror on every refresh), it moves
        -- ONE occurrence of a recurring event rather than the series, and if
        -- GOOGLE later moves that occurrence the key stops matching and the
        -- feed's new time simply wins. That last part is deliberate: the
        -- calendar changed under you, and a nudge you made against the old
        -- time is not a claim about the new one.
        CREATE TABLE IF NOT EXISTS gcal_move (
            uid TEXT NOT NULL,
            start TEXT NOT NULL,
            new_start TEXT NOT NULL,
            new_end TEXT NOT NULL,
            moved_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            PRIMARY KEY (uid, start)
        );

        CREATE TABLE IF NOT EXISTS calendar_source (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            url TEXT NOT NULL,
            color TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            last_fetched_at TEXT
        );

        CREATE TABLE IF NOT EXISTS deadline (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            course TEXT NOT NULL,
            name TEXT NOT NULL,
            due_date TEXT NOT NULL,
            due_time TEXT NOT NULL DEFAULT '',
            done INTEGER NOT NULL DEFAULT 0,
            UNIQUE(course, name, due_date)
        );

        CREATE TABLE IF NOT EXISTS review_annotation (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_hash TEXT NOT NULL,
            line_index INTEGER NOT NULL,
            annotation TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS sheets_item_seed (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sheets_key TEXT NOT NULL UNIQUE,
            item_id INTEGER,
            tab TEXT NOT NULL DEFAULT '',
            row_number INTEGER,
            done_col INTEGER,
            title_col INTEGER,
            title TEXT NOT NULL DEFAULT '',
            written_back INTEGER NOT NULL DEFAULT 0,
            seeded_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS yearly_review (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            year             INTEGER NOT NULL UNIQUE,
            annual_theme     TEXT,
            major_goals      TEXT,
            paper_notes_path TEXT,
            created_at       TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS quarterly_review (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            quarter          TEXT NOT NULL UNIQUE,
            theme            TEXT,
            focuses          TEXT,
            hamming_insight  TEXT NOT NULL,
            paper_notes_path TEXT,
            created_at       TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS life_area_rating (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            quarterly_review_id INTEGER REFERENCES quarterly_review(id),
            yearly_review_id    INTEGER REFERENCES yearly_review(id),
            life_area           TEXT NOT NULL CHECK(life_area IN (
                                    'values_purpose','contribution_impact','location_tangibles',
                                    'money_finances','career_work','health_fitness',
                                    'education_skills','social_relationships',
                                    'emotions_wellbeing','character_identity',
                                    'productivity_organization','adventure_creativity'
                                )),
            rating              INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 7),
            is_bottom_3         INTEGER NOT NULL DEFAULT 0,
            notes               TEXT,
            created_at          TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS weekly_review (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            week_start_date  TEXT NOT NULL UNIQUE,
            learning_capture TEXT NOT NULL,
            next_focuses     TEXT,
            inbox_cleared_at TEXT,
            created_at       TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS monthly_review (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            month        TEXT NOT NULL UNIQUE,
            synthesis    TEXT NOT NULL,
            next_focuses TEXT,
            created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS monthly_project_status (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            monthly_review_id INTEGER NOT NULL REFERENCES monthly_review(id),
            area_id        INTEGER NOT NULL REFERENCES area(id),
            status            TEXT NOT NULL CHECK(status IN ('on_track','stalled','completed')),
            notes             TEXT,
            created_at        TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS daily_review (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            date           TEXT NOT NULL UNIQUE,
            pdsa_study     TEXT NOT NULL DEFAULT '',
            synthesis      TEXT NOT NULL DEFAULT '',
            tomorrow_focus TEXT NOT NULL DEFAULT '',
            created_at     TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS observation (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            kind        TEXT NOT NULL CHECK(kind IN ('interruption','switch','note')),
            block_id    INTEGER REFERENCES recurring_block(id),
            note        TEXT NOT NULL DEFAULT '',
            captured_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS block_feedback (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            block_id INTEGER NOT NULL REFERENCES recurring_block(id),
            date     TEXT NOT NULL,
            positive INTEGER NOT NULL DEFAULT 1,
            UNIQUE(block_id, date)
        );

        -- Right-click timeline dismissals (view-only, persisted across restarts):
        -- type block/qr keyed `id:date`, event keyed `uid|start`.
        CREATE TABLE IF NOT EXISTS timeline_dismissal (
            type       TEXT NOT NULL,
            key        TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            PRIMARY KEY (type, key)
        );

        CREATE TABLE IF NOT EXISTS recurring_task (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT NOT NULL,
            area_id  INTEGER NOT NULL REFERENCES area(id),
            kind        TEXT NOT NULL CHECK(kind IN ('weekly','monthly_nth','monthly_date','every_n_days')),
            days_of_week TEXT,
            nth         INTEGER,
            weekday     INTEGER,
            interval    INTEGER NOT NULL DEFAULT 1,
            anchor_date TEXT NOT NULL,
            last_seeded TEXT,
            active      INTEGER NOT NULL DEFAULT 1,
            created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );


        -- Nightly journal (filled on the sleep-QR phone form, mirrored here).
        -- bottleneck/active_experiment are written the night BEFORE (for this
        -- date); rating/habit_mark the night OF. All nullable — blanks are legal.
        CREATE TABLE IF NOT EXISTS journal_day (
            date              TEXT PRIMARY KEY,
            bottleneck        TEXT NOT NULL DEFAULT '',
            active_experiment TEXT NOT NULL DEFAULT '',
            rating            INTEGER CHECK(rating IS NULL OR rating BETWEEN 1 AND 7),
            habit_mark        TEXT CHECK(habit_mark IS NULL OR habit_mark IN ('ehh','good','great')),
            updated_at        TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );

        -- One habit per week, set when the weekly review is filed; runs from
        -- week_start_date until the next weekly review. Rated daily via
        -- journal_day.habit_mark.
        CREATE TABLE IF NOT EXISTS habit_week (
            week_start_date TEXT PRIMARY KEY,
            habit           TEXT NOT NULL,
            created_at      TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );

        -- Social gamification: editable point catalog + one row per logged
        -- interaction. points = max(1, value*effort), x1.5 if structural.
        -- Kept separate from the CRM person/interaction tables on purpose.
        CREATE TABLE IF NOT EXISTS social_action (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            label        TEXT NOT NULL UNIQUE,
            category     TEXT NOT NULL,
            value        INTEGER NOT NULL,
            effort       INTEGER NOT NULL,
            structural   INTEGER NOT NULL DEFAULT 0,
            initiation   INTEGER NOT NULL DEFAULT 0,
            once_per_day INTEGER NOT NULL DEFAULT 0,
            points       INTEGER NOT NULL,
            active       INTEGER NOT NULL DEFAULT 1,
            sort_order   INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS social_log (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            action_id  INTEGER NOT NULL REFERENCES social_action(id),
            date       TEXT NOT NULL,
            points     INTEGER NOT NULL,
            person_id  INTEGER,
            note       TEXT NOT NULL DEFAULT '',
            source     TEXT NOT NULL DEFAULT 'desktop',
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );
    ''')
    conn.execute(
        # noon UTC so the UTC→local date conversion still lands on Jan 1
        "INSERT OR IGNORE INTO yearly_review (year, annual_theme, major_goals, created_at) VALUES (2026, NULL, NULL, '2026-01-01 20:00:00')"
    )
    conn.commit()
    try:
        conn.execute('SELECT once_per_day FROM social_action LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE social_action ADD COLUMN once_per_day INTEGER NOT NULL DEFAULT 0')
        conn.commit()
    _seed_social_actions(conn)
    conn.execute("INSERT OR IGNORE INTO setting (key, value) VALUES ('social_floor', '40')")
    # THE MISS STREAK counts verdicts from here on (gate_miss_streak): a gate
    # missed before the escalating stake existed was priced under the old
    # rule and does not reach forward. Written ONCE — never clear it, or
    # every miss since the last met gate would raise the next stake.
    conn.execute("INSERT OR IGNORE INTO setting (key, value) "
                 "VALUES ('gate_streak_since', datetime('now','localtime'))")
    conn.commit()
    try:
        conn.execute('SELECT type FROM area LIMIT 1')
    except Exception:
        conn.execute("ALTER TABLE project ADD COLUMN type TEXT NOT NULL DEFAULT 'standard'")
        conn.commit()
    try:
        conn.execute('SELECT is_default FROM area LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE project ADD COLUMN is_default INTEGER NOT NULL DEFAULT 0')
        conn.commit()
    # No `General` area or domain is made any more (2026-09-15): nothing has to
    # be filed, so nothing needs a fallback to be filed in, and a row made here
    # on every start could never be deleted. `is_default` is a dead column.
    # The Calendar overlay's "Due" strip is retired (2026-09-03). It read the
    # SAME sheet feed the pool now seeds real items from, so it was one feed
    # rendered in two places, disagreeing the moment either half refreshed -
    # the shape CLAUDE.md calls a class, not a coincidence. Dropped rather
    # than left dark: it held no user decision, only a copy of the sheet.
    conn.execute('DROP TABLE IF EXISTS sheets_inbox_item')
    conn.commit()
    try:
        conn.execute('SELECT domain_id FROM area LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE area ADD COLUMN domain_id INTEGER')
        conn.commit()
    # A routine can anchor to a QR instead of a block: it nests directly under
    # that QR's hairline on Engage (Morning routine under Wake QR).
    try:
        conn.execute('SELECT qr_node_id FROM area LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE area ADD COLUMN qr_node_id INTEGER')
        conn.commit()
    try:
        conn.execute('SELECT updated_at FROM daily_todo LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE daily_todo ADD COLUMN updated_at TEXT')
        conn.commit()
    try:
        conn.execute('SELECT start_time FROM block_override LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE block_override ADD COLUMN start_time TEXT')
        conn.execute('ALTER TABLE block_override ADD COLUMN end_time TEXT')
        conn.commit()
    conn.execute('DELETE FROM daily_todo WHERE id NOT IN (SELECT MIN(id) FROM daily_todo GROUP BY date)')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_todo_date ON daily_todo (date)')
    conn.commit()
    try:
        conn.execute('SELECT source_id FROM gcal_event LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE gcal_event ADD COLUMN source_id INTEGER')
        conn.execute('DELETE FROM gcal_event')
        conn.execute('DELETE FROM gcal_recurring_seen')
        conn.commit()
    # WHAT THE FEED SAID BESIDE THE TITLE (2026-09-02, Quentin asked to see it).
    # Nothing is dropped to get them: they are nullable, and replace_source_events
    # only rewrites from today forward, so a PAST event keeps the NULL it was
    # stored with rather than pretending we captured a location we never read.
    try:
        conn.execute('SELECT location FROM gcal_event LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE gcal_event ADD COLUMN location TEXT')
        conn.execute('ALTER TABLE gcal_event ADD COLUMN description TEXT')
        conn.commit()
    conn.execute('DROP INDEX IF EXISTS idx_gcal_event_uid_start')
    conn.execute('''CREATE UNIQUE INDEX IF NOT EXISTS idx_gcal_event_source_uid_start
        ON gcal_event (source_id, uid, start)''')
    conn.commit()
    try:
        conn.execute('SELECT recurring_task_id FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE inbox_item ADD COLUMN recurring_task_id INTEGER')
        conn.commit()
    try:
        conn.execute('SELECT location_id FROM recurring_block LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE recurring_block ADD COLUMN location_id INTEGER')
        conn.commit()
    # A block's DESCRIPTION (what the hours are for, in words) and PRIORITY
    # (2026-09-23, Quentin's instruction): 1 is the most important and may not
    # be infringed, 3 the least and may be; NULL says nothing. Stated, not yet
    # enforced — no surface moves or refuses anything on it.
    try:
        conn.execute('SELECT description FROM recurring_block LIMIT 1')
    except Exception:
        conn.execute("ALTER TABLE recurring_block ADD COLUMN description TEXT NOT NULL DEFAULT ''")
        conn.commit()
    try:
        conn.execute('SELECT priority FROM recurring_block LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE recurring_block ADD COLUMN priority INTEGER')
        conn.commit()
    try:
        conn.execute('SELECT now_block FROM observation LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE observation ADD COLUMN now_block TEXT')
        conn.commit()
    conn.commit()
    # GTD projects (Horizon 1). A project is an inbox_item with kind='project';
    # actions point at it via project_id. area_id stays the AREA on both, so a
    # project and its actions always agree on area.
    try:
        conn.execute('SELECT kind FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute("ALTER TABLE inbox_item ADD COLUMN kind TEXT NOT NULL DEFAULT 'item'")
        conn.commit()
    try:
        conn.execute('SELECT project_id FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE inbox_item ADD COLUMN project_id INTEGER')
        conn.commit()
    # How many times "not today" has pushed this item. The daily list never
    # shows it — a running tally there is a guilt tax on a surface you glance at
    # dozens of times a day. It is a WEEKLY REVIEW signal: an item pushed over
    # and over is too big, not real, or being avoided.
    try:
        conn.execute('SELECT pushed FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE inbox_item ADD COLUMN pushed INTEGER NOT NULL DEFAULT 0')
        conn.commit()
    # Free-form tags: space-separated lowercase tokens ('light errand'). Inert
    # metadata — no cascade, no invariant; the GTD tab and NOW filter on them.
    try:
        conn.execute('SELECT tags FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute("ALTER TABLE inbox_item ADD COLUMN tags TEXT NOT NULL DEFAULT ''")
        conn.commit()
    # Project support material (Allen ch.7): notes that live WITH the project,
    # not on the action lists. Any item can carry them; the GTD projects list
    # is where they're written and read.
    try:
        conn.execute('SELECT notes FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute("ALTER TABLE inbox_item ADD COLUMN notes TEXT NOT NULL DEFAULT ''")
        conn.commit()
    # In-progress mark (long-press on an Engage checkbox): a glance state,
    # not availability — NULL until started, cleared only by completion.
    try:
        conn.execute('SELECT started_at FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE inbox_item ADD COLUMN started_at TEXT')
        conn.commit()
    # SENT TO PROJECTS (2026-10-08, Quentin's instruction): an available
    # action that lives on Projects instead of the to-do list. Not
    # availability — the pool's queries are unchanged — only the list's own
    # rule (onTodoList) reads it. Clarify's Project flow sets it, To-do clears it.
    try:
        conn.execute('SELECT on_projects FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE inbox_item ADD COLUMN on_projects INTEGER NOT NULL DEFAULT 0')
        conn.commit()
    # RE-ENTERED (2026-10-11, Quentin's instruction, Forster's FVP): a task
    # worked on and not finished goes back to the END of the to-do list. The
    # list sorts by entered_at where it is set, else captured_at; same local
    # 'YYYY-MM-DD HH:MM:SS' shape, stamped here, never by a client clock.
    try:
        conn.execute('SELECT entered_at FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE inbox_item ADD COLUMN entered_at TEXT')
        conn.commit()
    # THE AREAS' ORDER IS QUENTIN'S (2026-10-14, his instruction: reorder the
    # areas on Projects). NULL sorts after every placed area, by name, so an
    # area made since the last reorder lands at the end.
    try:
        conn.execute('SELECT position FROM area LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE area ADD COLUMN position INTEGER')
        conn.commit()
    # SUBAREAS (2026-11-28, Quentin's instruction): an area may sit inside
    # another. NULL is a top-level area. Deleting one moves its subareas up a
    # level (delete_area); a move that would make a cycle is refused.
    try:
        conn.execute('SELECT parent_id FROM area LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE area ADD COLUMN parent_id INTEGER')
        conn.commit()
    # SENT FROM PROJECTS (2026-10-14, Quentin's instruction): 'T' or 'C' when
    # clarify, opened from Projects, sent the row to the To-do list or the
    # Calendar. Projects keeps showing it, marked, until it is completed; the
    # Project flow clears it. Only sends from now on carry it.
    try:
        conn.execute('SELECT sent_from FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE inbox_item ADD COLUMN sent_from TEXT')
        conn.commit()
    # A LIST'S ITEMS ARE TO-DOS (2026-11-19, Quentin's instruction: "the same
    # data type as the to-do list"): the ref_list (kind 'list') the action is
    # in. In a list it is off the to-do list and Projects (_IN_A_LIST).
    try:
        conn.execute('SELECT list_id FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE inbox_item ADD COLUMN list_id INTEGER REFERENCES ref_list(id)')
        conn.commit()
    # ONE CAPTURE, ONE ITEM (2026-12-07, Quentin's report: captures landing
    # twice). The key a capture door sends with its create; a create carrying
    # a key already written returns that row instead (create_inbox_item).
    try:
        conn.execute('SELECT capture_key FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE inbox_item ADD COLUMN capture_key TEXT')
        conn.commit()
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_inbox_capture_key '
                 'ON inbox_item(capture_key) WHERE capture_key IS NOT NULL')
    # Delegation (Allen: date everything you hand off): who has it and when to
    # chase. chase_on may stay blank — the date is optional by design.
    try:
        conn.execute('SELECT waiting_on FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE inbox_item ADD COLUMN waiting_on TEXT')
        conn.execute('ALTER TABLE inbox_item ADD COLUMN chase_on TEXT')
        conn.commit()
    # Hard due date (YMD) — for REAL deadlines only, on an action or a project.
    # It is display/priority metadata: defer_until stays the start gate, and no
    # availability predicate reads deadline.
    try:
        conn.execute('SELECT deadline FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE inbox_item ADD COLUMN deadline TEXT')
        conn.commit()
    # Dependency chains: after_id points at the SIBLING action this one waits
    # on. Blocked = the target row still EXISTS — completion deletes rows here,
    # so a dangling after_id IS the unblock, with no state to maintain. Unlike
    # deadline this one DOES gate availability (a dependent action is not a
    # next action); the predicate lives in the two get_active_items_* WHERE
    # clauses, in lockstep.
    try:
        conn.execute('SELECT after_id FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE inbox_item ADD COLUMN after_id INTEGER')
        conn.commit()
    try:
        conn.execute('SELECT project_id FROM recurring_task LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE recurring_task ADD COLUMN project_id INTEGER')
        conn.commit()
    # A RECURRING PROJECT (2026-08-19). "Pay my taxes" comes back every year and
    # is an OUTCOME, not one action: it wants decomposing each time. So the same
    # table, the same due predicate and the same seeder answer one more question
    # -- WHAT the occurrence is -- rather than a second scheduler growing beside
    # this one and drifting from it.
    #
    #   spawn        'item' (a next action, the old behaviour) or 'project'
    #   deadline_md  'MM-DD' -- the day the occurrence is DUE, resolved to a
    #                real date at seed time. A recurring thing cannot carry a
    #                fixed deadline, and "73 days after it appears" is not what
    #                anybody means by tax day.
    #   notes        the support material the occurrence starts life with, so a
    #                yearly project does not begin from nothing every year.
    for col, decl in (('spawn', "TEXT NOT NULL DEFAULT 'item'"),
                      ('deadline_md', 'TEXT'),
                      ('notes', 'TEXT')):
        try:
            conn.execute('SELECT %s FROM recurring_task LIMIT 1' % col)
        except Exception:
            conn.execute('ALTER TABLE recurring_task ADD COLUMN %s %s' % (col, decl))
            conn.commit()
    # An occasion's TEMPLATE actions are ordinary inbox_item rows carrying
    # status 'occasion'. That status is what keeps them out of the inventory
    # with no query edits anywhere: every availability predicate wants
    # status = 'active', MAP wants active/waiting/on_hold, the inbox wants a
    # NULL status, and the review counts name their statuses one by one. A
    # template matches none of them. Minting COPIES the row into a real active
    # item; the template itself is never scheduled and never completes.
    try:
        conn.execute('SELECT occasion_id FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE inbox_item ADD COLUMN occasion_id INTEGER')
        conn.commit()
    conn.execute('''
        CREATE TABLE IF NOT EXISTS gtd_review (
            week_start_date TEXT PRIMARY KEY,
            steps           TEXT NOT NULL DEFAULT '{}',
            note            TEXT NOT NULL DEFAULT '',
            started_at      TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            completed_at    TEXT
        )''')
    # Engage-panel day placements: an action dropped between the day's fixed
    # points (events/QRs/blocks). minute is a semantic-minute sort key, NOT a
    # commitment — the item itself stays an ordinary next action.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS engage_placement (
            date    TEXT NOT NULL,
            item_id INTEGER NOT NULL,
            minute  REAL NOT NULL,
            PRIMARY KEY (date, item_id)
        )''')
    # WHICH THING ON THE CALENDAR a placement was put on (2026-10-11, Quentin:
    # a task added to an event must not also land on the block under it). An
    # event's key (`uid|original start`, eventKey in app.js) or NULL — the
    # minute alone could not tell an event from a block starting with it.
    try:
        conn.execute('SELECT anchor FROM engage_placement LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE engage_placement ADD COLUMN anchor TEXT')
        conn.commit()
    # OCCASIONS: the actions a KIND of event always brings with it.
    #
    # An occasion is recognised by TEXT, not by a calendar series uid: the same
    # meeting is often booked ad hoc — Tuesday 14:00, then Friday 17:00 — as two
    # unrelated events with two different uids, so a uid rule would fire on
    # neither. `match_text` is a case-insensitive substring of the event's
    # summary, which is the one thing both bookings share.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS occasion (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL,
            match_text TEXT NOT NULL,
            active     INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )''')
    # One row per (day, template) the moment it is minted — and it OUTLIVES the
    # item, which is the whole point: completing a minted action DELETES the row
    # (see delete_inbox_item), so "has this already been minted today" cannot be
    # answered by looking for the item. Without this table the day would re-mint
    # every action the moment you finished it.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS occasion_mint (
            date        TEXT NOT NULL,
            template_id INTEGER NOT NULL,
            item_id     INTEGER,
            PRIMARY KEY (date, template_id)
        )''')
    # Routine checklists: their OWN datatype, attached to a routine-type AREA
    # — not inbox items, not recurring-task seeds. done_date makes the check
    # daily: checked iff done_date == today, so it resets itself at midnight.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS routine_item (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            area_id   INTEGER NOT NULL,
            content   TEXT NOT NULL,
            position  INTEGER NOT NULL DEFAULT 0,
            done_date TEXT
        )''')
    # GTD Reference: non-actionable keeps (books, movies, gifts, places…).
    # Their OWN datatype, deliberately OUTSIDE the inbox_item inventory — no
    # availability predicate, no MAP row, no review count reads these. Unlike
    # routine_item's daily done_date, ref_item.done is PERMANENT (a book read
    # stays read).
    conn.execute('''
        CREATE TABLE IF NOT EXISTS ref_list (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL,
            position   INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )''')
    # Interactive routines (surface name; 'flow' because routine_item was
    # taken by the area checklists). A flow is an ORDERED list of steps run
    # page-by-page; steps are plain text (soft = a smaller version still
    # credits, hard = the real thing or nothing) or FEATURE pages (social
    # spec, nightly journal, CRM fill). flow_run is the per-day wizard state,
    # so a half-finished routine resumes. qr_node_id/offset_min/before_node_id
    # anchor the deadline to a QR and (per 2026-08-07 decision, reversing
    # presence-only) gate that QR's judgment on completion — the Worker learns
    # the link via /internal/routine-config and completion via
    # /internal/routine-done.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS flow (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            name           TEXT NOT NULL,
            position       INTEGER NOT NULL DEFAULT 0,
            qr_node_id     INTEGER,
            offset_min     INTEGER,
            before_node_id INTEGER
        )''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS flow_step (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            flow_id     INTEGER NOT NULL REFERENCES flow(id),
            position    INTEGER NOT NULL DEFAULT 0,
            kind        TEXT NOT NULL DEFAULT 'text',
            content     TEXT NOT NULL DEFAULT '',
            requirement TEXT NOT NULL DEFAULT 'hard'
        )''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS flow_run (
            flow_id      INTEGER NOT NULL,
            date         TEXT NOT NULL,
            steps        TEXT NOT NULL DEFAULT '{}',
            completed_at TEXT,
            PRIMARY KEY (flow_id, date)
        )''')
    # PAUSING is a verb every settings item now has (2026-08-15): areas,
    # recurring tasks, calendars, gates and blocks already carried `active`, so
    # domains and locations get the same column rather than a second idiom.
    # Paused means "stop offering it" — never a deletion, and never a change to
    # anything already pointing at it (a gate copies a location's coordinates,
    # it does not reference them).
    for table in ('domain', 'location'):
        try:
            conn.execute(f'SELECT active FROM {table} LIMIT 1')
        except Exception:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN active INTEGER NOT NULL DEFAULT 1')
            conn.commit()
    # A DOMAIN HAS A COLOUR (2026-09-10, Quentin's instruction), and it is the
    # domain's rather than the span's: a drawn span already derives its domain
    # from its area, so hanging the colour there means the day reads as domains
    # at a glance and one edit re-colours every day ever drawn. A per-span
    # colour would be a second answer to "what is this stretch for" — the
    # question the area already answers. NULL = no colour of its own, and the
    # span keeps the accent it has always drawn in.
    try:
        conn.execute('SELECT color FROM domain LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE domain ADD COLUMN color TEXT')
        conn.commit()
    # Which days a routine step runs. Same grammar the rest of the app already
    # speaks — a digit string, '0'=Mon..'6'=Sun, NULL = every day (exactly how
    # recurring_task.days_of_week and nodes.days_of_week read). NULL meaning
    # every day is what keeps every step written before this column running.
    try:
        conn.execute('SELECT days_of_week FROM flow_step LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE flow_step ADD COLUMN days_of_week TEXT')
        conn.commit()
    # ONE recurrence grammar for everything that repeats (RFC 5545 RRULE, see
    # recurrence.py). Both tables keep their older, narrower columns as the
    # fallback: rrule wins where it is set, so nothing written before this
    # has to be migrated and the two can coexist indefinitely.
    for table in ('recurring_task', 'flow_step'):
        try:
            conn.execute(f'SELECT rrule FROM {table} LIMIT 1')
        except Exception:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN rrule TEXT')
            conn.commit()
    # A rule needs a start date to have a PHASE: "every 10 days" is meaningless
    # without one, and anchoring it to a fixed epoch would put the cycle on an
    # arbitrary footing the user never chose. recurring_task already has
    # anchor_date; flow_step gets its own, stamped when a rule is set.
    try:
        conn.execute('SELECT dtstart FROM flow_step LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE flow_step ADD COLUMN dtstart TEXT')
        conn.commit()
    # TIME PRESETS — RETIRED 2026-08-11, superseded by schedule_source (a
    # preset was a Rule in all but name). The table is kept unread: it is the
    # only copy of what _migrate_time_presets derived the rule sources from, so
    # dropping it would make a bad conversion unrecoverable. Nothing reads it.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS time_preset (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL,
            rrule      TEXT,
            start_time TEXT,
            end_time   TEXT,
            dtstart    TEXT
        )''')
    # The three things a CONTEXT TAG can be bound to. One row per tag per axis,
    # keyed by the tag string — tags have no id, they are just tokens in
    # inbox_item.tags, which is what keeps them free to invent.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS tag_time (
            tag        TEXT PRIMARY KEY,
            source_uid TEXT NOT NULL REFERENCES schedule_source(uid)
        )''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS tag_device (
            tag    TEXT PRIMARY KEY,
            device TEXT NOT NULL
        )''')
    # A tag ASKED ABOUT EACH DAY (2026-08-12). Some contexts are contingent on
    # the day rather than on a place, a device or a clock: whether you will see
    # a particular person. `tag_daily` is which tags to ask about; `tag_day` is
    # the answer for one date. NO ROW MEANS NO EXCLUSION (Quentin) — skipping
    # the morning routine must never hide work, exactly like the other three
    # gates fail open. Only an explicit "not today" hides anything, and the pool
    # header counts what it hid.
    # ── Self-monitoring (2026-08-16) ─────────────────────────
    #
    # A metric is a QUESTION you answer on a routine step, and `metric_entry` is
    # the answers. The definition/instance split is the one flow/flow_run and
    # ref_list/ref_item already use.
    #
    # `metric_step` is a JOIN, not a column on metric, because a metric may be
    # asked TWICE A DAY (Quentin, 2026-08-16): morning AND night. That is also
    # why an entry records the STEP that asked it — without it the night answer
    # would land on the morning's row and silently overwrite it.
    #
    # There is no time-of-day column anywhere here. The routine already knows
    # when it runs, so "morning" and "night" are WHICH ROUTINE the step is in;
    # a `when` field would be a second grammar for what the calendar answers.
    #
    # NO ROW MEANS NO DATA — never zero. Same rule as tag_day above: skipping
    # the routine must leave the series silent rather than record a false zero,
    # which would lie in the one direction that ruins a trend.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS metric (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            name      TEXT NOT NULL,
            kind      TEXT NOT NULL DEFAULT 'scale',
            prompt    TEXT NOT NULL DEFAULT '',
            scale_min INTEGER NOT NULL DEFAULT 1,
            scale_max INTEGER NOT NULL DEFAULT 7,
            unit      TEXT NOT NULL DEFAULT '',
            active    INTEGER NOT NULL DEFAULT 1,
            position  INTEGER NOT NULL DEFAULT 0,
            -- WHICH DAYS this question is asked on, in the app's one weekday
            -- grammar ('0'=Mon … '6'=Sun; NULL = every day, see step_due_on).
            -- A SECOND filter under the step's own days, not a copy of them:
            -- the step decides whether the routine asks anything today, this
            -- decides whether THIS question is one of the things it asks.
            days_of_week TEXT
        )''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS metric_step (
            metric_id INTEGER NOT NULL REFERENCES metric(id),
            step_id   INTEGER NOT NULL REFERENCES flow_step(id),
            PRIMARY KEY (metric_id, step_id)
        )''')
    # value_num carries scale, count and yes/no (0/1); value_text carries text.
    # Both nullable: an entry exists only because something was answered, and
    # which column holds it is the metric's kind, not a guess.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS metric_entry (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            date       TEXT NOT NULL,
            metric_id  INTEGER NOT NULL REFERENCES metric(id),
            step_id    INTEGER NOT NULL,
            value_num  REAL,
            value_text TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            UNIQUE (date, metric_id, step_id)
        )''')
    # Here rather than with the other ALTERs above: those run before this block,
    # and on a fresh database there is no `metric` table yet to alter.
    try:
        conn.execute('SELECT days_of_week FROM metric LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE metric ADD COLUMN days_of_week TEXT')
        conn.commit()
    # The 'tags' kind's vocabulary (2026-08-19), space-separated. Empty for
    # every other kind, which is why it defaults to '' rather than NULL.
    try:
        conn.execute('SELECT options FROM metric LIMIT 1')
    except Exception:
        conn.execute("ALTER TABLE metric ADD COLUMN options TEXT NOT NULL DEFAULT ''")
        conn.commit()
    conn.execute('''
        CREATE TABLE IF NOT EXISTS tag_daily (
            tag TEXT PRIMARY KEY
        )''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS tag_day (
            tag     TEXT NOT NULL,
            date    TEXT NOT NULL,
            applies INTEGER NOT NULL,
            PRIMARY KEY (tag, date)
        )''')
    # A tag bound to a location preset: items carrying the tag are only
    # AVAILABLE (pool-side, client-enforced) while the device is inside that
    # location's geofence. GTD's @contexts, literally.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS tag_location (
            tag         TEXT PRIMARY KEY,
            location_id INTEGER NOT NULL REFERENCES location(id)
        )''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS ref_item (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            list_id    INTEGER NOT NULL REFERENCES ref_list(id),
            content    TEXT NOT NULL,
            done       INTEGER NOT NULL DEFAULT 0,
            position   INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )''')
    # Social exposure v1 (dryrun — no money path). The GRID: every social move
    # is a cell of axis levels; a rep's price is the sum of its levels' ratings
    # (the calibration). Distinct from the dormant social_action/social_log
    # points system — different currency (anticipatory pressure, not
    # value×effort), so a separate datatype rather than a migration.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS social_axis_level (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            axis     TEXT NOT NULL,
            label    TEXT NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            rating   INTEGER,
            UNIQUE (axis, label)
        )''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS social_rep (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            date       TEXT NOT NULL,
            family     TEXT NOT NULL,
            levels     TEXT NOT NULL DEFAULT '{}',
            price      INTEGER NOT NULL,
            planned    INTEGER NOT NULL DEFAULT 0,
            person     TEXT NOT NULL DEFAULT '',
            pre_rating INTEGER,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS social_spec (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            date       TEXT NOT NULL,
            family     TEXT NOT NULL,
            levels     TEXT NOT NULL DEFAULT '{}',
            person     TEXT NOT NULL DEFAULT '',
            opener     TEXT NOT NULL DEFAULT '',
            price      INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )''')
    # A day used to hold ONE spec (date was the primary key); a plan can be
    # several interactions now (2026-08-11), so specs are id-keyed rows. The
    # old shape has no id column — rebuild in place, keeping the rows.
    try:
        conn.execute('SELECT id FROM social_spec LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE social_spec RENAME TO social_spec_v1')
        conn.execute('''
            CREATE TABLE social_spec (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                date       TEXT NOT NULL,
                family     TEXT NOT NULL,
                levels     TEXT NOT NULL DEFAULT '{}',
                person     TEXT NOT NULL DEFAULT '',
                opener     TEXT NOT NULL DEFAULT '',
                price      INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
            )''')
        conn.execute('''INSERT INTO social_spec
                        (date, family, levels, person, opener, price, created_at)
                        SELECT date, family, levels, person, opener, price, created_at
                        FROM social_spec_v1''')
        conn.execute('DROP TABLE social_spec_v1')
        conn.commit()
    # QR accountability (2026-08-08, migrated off Cloudflare Workers + D1).
    # Prefixed qr_ because 'nodes' is too generic to share a 50-table schema.
    # The Worker's routine gate, /todo page and phone capture pages are NOT
    # ported: in-app flows replaced them, so a QR URL is location proof again.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS qr_node (
            id                     INTEGER PRIMARY KEY,
            label                  TEXT NOT NULL,
            token                  TEXT UNIQUE NOT NULL,
            window_start           TEXT NOT NULL,
            window_end             TEXT NOT NULL,
            window_end_offset_days INTEGER DEFAULT 0,
            geofence_lat           REAL,
            geofence_lng           REAL,
            geofence_radius_m      INTEGER,
            active                 INTEGER DEFAULT 1,
            days_of_week           TEXT NOT NULL DEFAULT '0123456',
            weekly_windows         TEXT
        )''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS qr_scan (
            id            INTEGER PRIMARY KEY,
            node_id       INTEGER NOT NULL REFERENCES qr_node(id),
            scanned_at    TEXT NOT NULL,
            lat           REAL,
            lng           REAL,
            geofence_pass INTEGER,
            accuracy_m    REAL
        )''')
    # A PHYSICAL TAG — its own configuration, on no gate until assigned. Its AES
    # keys are NOT here: config.json, keyed by UID, never the db (backed up).
    conn.execute('''
        CREATE TABLE IF NOT EXISTS nfc_tag (
            id           INTEGER PRIMARY KEY,
            label        TEXT NOT NULL,
            uid          TEXT NOT NULL UNIQUE,
            -- The tag's read counter, the highest one ACCEPTED. -1 means no
            -- tap yet; a tap at or below it is a replay and is refused. ONE
            -- counter per tag, so a tap is spent once whatever it clears.
            last_counter INTEGER NOT NULL DEFAULT -1,
            last_tap_at  TEXT,
            created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )''')
    # A TAG ASSIGNED TO A GATE'S SCHEDULE. Which days it clears are the gate's
    # weekday digits, '0' = Monday (qr_judge._dow_of); NULL is every day the
    # gate runs. A tap counts only on its assignment's days —
    # qr_judge.scan_satisfies, the one answer. The sheet shows each schedule
    # row with the tags whose days cover it; a day belongs to one row, so the
    # days ARE the row. `active` is this gate's pause, and its 24h wait.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS qr_gate_tag (
            id           INTEGER PRIMARY KEY,
            node_id      INTEGER NOT NULL REFERENCES qr_node(id),
            tag_id       INTEGER NOT NULL REFERENCES nfc_tag(id),
            days_of_week TEXT,
            active       INTEGER NOT NULL DEFAULT 1,
            created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            UNIQUE (node_id, tag_id)
        )''')
    _split_qr_tags(conn)
    # EVERY TAP, VERIFIED OR NOT — the only place a REFUSED one is written.
    #
    # qr_scan holds taps that PROVED themselves, and the judge reads it. A tap
    # that fails does not belong there at any price: a refusal the money path
    # could see is a refusal that could clear a gate. But a refusal that is
    # written nowhere is worse in a different way — it was a print() on the
    # scan server's stdout, so "did my tag work?" had no answer inside the app,
    # and "no taps yet" read identically whether you had never tapped or tapped
    # ten times against the factory key. That is exactly the state a tag is in
    # while being set up.
    #
    # So: its own table, nothing in qr_judge reads it, and it never decides
    # anything. node_id and tag_id are NULL when the tap could not be
    # attributed — a tap that does not decrypt belongs to no gate, which is
    # precisely the failure worth showing.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS qr_tap_attempt (
            id        INTEGER PRIMARY KEY,
            tapped_at TEXT NOT NULL,
            node_id   INTEGER,
            tag_id    INTEGER,
            uid       TEXT,
            counter   INTEGER,
            ok        INTEGER NOT NULL,
            reason    TEXT
        )''')
    # EVERY WRITE AN ASSISTANT MADE (2026-09-29, Quentin's instruction): what,
    # when, the reason it gave and the status it got — refusals included. The
    # Claude Code gate tool marks its requests; app.py's guard and logger are
    # the only writers. Nothing on the money path reads it.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS assistant_change (
            id         INTEGER PRIMARY KEY,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            method     TEXT NOT NULL,
            path       TEXT NOT NULL,
            body       TEXT,
            reason     TEXT,
            status     INTEGER
        )''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS qr_override (
            id                     INTEGER PRIMARY KEY,
            node_id                INTEGER NOT NULL REFERENCES qr_node(id),
            date                   TEXT NOT NULL,
            window_start           TEXT NOT NULL,
            window_end             TEXT NOT NULL,
            window_end_offset_days INTEGER DEFAULT 0,
            -- THE DAY IS OFF. A day-level statement that this gate does not run
            -- on this date: qr_judge.applies_on refuses it, so the judge lands
            -- 'n/a' exactly like a non-run weekday and no money moves. The
            -- window columns are still filled on a skip -- with the window the
            -- day RESOLVED to when it was skipped -- so the row says what was
            -- called off, and override_locked can still find the close it locks
            -- against. Skipping is a LOOSENING and takes the same 24h lock the
            -- window drag does; un-skipping re-commits the day and does not.
            skipped                INTEGER NOT NULL DEFAULT 0,
            -- HIDDEN (2026-10-21): a called-off day the calendar does not
            -- draw and is not clipped by. Only ever set WITH skipped -- a day
            -- that charges is never hidden -- so nothing the judge reads
            -- changes; it is a view fact about a day that is already off.
            hidden                 INTEGER NOT NULL DEFAULT 0,
            UNIQUE(node_id, date)
        )''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS qr_pending_change (
            id        INTEGER PRIMARY KEY,
            node_id   INTEGER NOT NULL REFERENCES qr_node(id),
            field     TEXT NOT NULL,
            new_value TEXT NOT NULL,
            apply_at  TEXT NOT NULL
        )''')
    # THE MINUTES A DAY WAS WORKED (2026-09-02), for a gate whose proof is a
    # NUMBER rather than a scan. One row per gate-day, revisable until that
    # day's window closes and refused after — the close is the deadline, and
    # that deadline is the whole accountability.
    #
    # MINUTES, never float hours. The target is 2400/7 = 342.857..., which has
    # no exact float, and "worked >= required" is a money decision made exactly
    # at that boundary: a day worked to the minute would pass or fail on a
    # rounding artifact. The UI may render hours; nothing below it ever does.
    #
    # `date` is the day the work is ABOUT, sent explicitly by the surface that
    # knows it (flowRunView.date), never inferred from the clock — this gate's
    # day runs to 04:00 the next morning, so the clock and the day disagree for
    # four hours every night, which is exactly the span it is written in.
    # THE SPANS DRAWN ON A DAY (2026-09-02) — the PLAN half, and deliberately
    # a different store from study_entry, which is the RECORD. A drawn span is
    # a claim about the future; a logged minute is a claim about the past.
    # Merging them would force the record to lie, because a plan later
    # "confirmed" is not evidence that the work happened — and the comparison
    # between the two is the entire reason for having both.
    #
    # NOTHING JUDGES THIS TABLE. qr_judge never reads it, so drawing five hours
    # neither earns nor costs anything; the day is decided by study_entry alone.
    # That is what keeps the plan free to be optimistic, which is what makes it
    # worth drawing.
    #
    # start_min/end_min are minutes from midnight of `date` and end_min may
    # exceed 1440 for a span running past it — the app's one convention for
    # times, and never an HH:MM string, which only orders correctly inside a
    # single day.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS plan_span (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            date       TEXT NOT NULL,
            start_min  INTEGER NOT NULL,
            end_min    INTEGER NOT NULL,
            area_id    INTEGER REFERENCES area(id),
            -- WHERE the stretch is meant to happen, as the words you typed
            -- (2026-09-14, Quentin's instruction). Free TEXT, not a row in
            -- `location`: those are Settings' geofences, pinned and offered
            -- to gates, and a place you mean to study is not one of them —
            -- making it one first was a form standing between a double-click
            -- and a word. Nothing judges a span, so nothing needs coordinates.
            location   TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )''')
    # The same column on a db that already had the table. It lives HERE, not up
    # with the other ALTERs: those run before this CREATE, so on a fresh db the
    # migration fired against a table that did not exist yet and init_db threw.
    # A migration belongs after the shape it migrates.
    #
    # `location_id` (2026-09-10 to -14) pointed at the `location` table and is
    # RETIRED: nothing reads or writes it. It is not dropped because SQLite
    # refuses DROP COLUMN on a column with a REFERENCES clause. A span that had
    # one is carried over as that location's NAME, once, in the same branch
    # that adds the column — so it cannot re-fill a location you later cleared.
    cols = {r['name'] for r in conn.execute('PRAGMA table_info(plan_span)')}
    if 'location' not in cols:
        conn.execute('ALTER TABLE plan_span ADD COLUMN location TEXT')
        if 'location_id' in cols:
            conn.execute('''UPDATE plan_span SET location =
                              (SELECT name FROM location WHERE id = plan_span.location_id)
                            WHERE location_id IS NOT NULL''')
        conn.commit()
    # A BLOCK FOR ONE DATE (2026-10-03, Quentin's instruction: "make sure there
    # is a difference between global changes and local day to day changes, and
    # do NOT mix the two"). The week is recurring_block — GLOBAL, one row per
    # weekday, dated forward through easing_pending. A day is LOCAL, and had
    # only half a store: block_override can cancel or move a weekly block on a
    # date, but nothing could ADD one, so "two hours of COS330 on Tuesday the
    # 7th" could only be written as a weekly block — a local fact filed in the
    # global store. This is the other half. It never names a weekday, nothing
    # weekly reads it, and block_segments_for resolves it beside the week, so
    # every surface that draws a day draws it with no second answer.
    # Minutes from midnight of `date`; end_min past 1440 runs into tomorrow.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS day_block (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            date        TEXT NOT NULL,
            start_min   INTEGER NOT NULL,
            end_min     INTEGER NOT NULL,
            label       TEXT NOT NULL,
            color       TEXT NOT NULL,
            area_id     INTEGER REFERENCES area(id),
            domain_id   INTEGER,
            location_id INTEGER REFERENCES location(id),
            description TEXT NOT NULL DEFAULT '',
            created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )''')
    # GROUPINGS, STAGED BESIDE THE CALENDAR (2026-11-28, Quentin's design
    # "Calendar Staging"): a block not yet on a day — a name ("COS333: A4"),
    # a length, and the to-dos it carries while it floats. Placing one makes
    # an ordinary day_block (group_id names the grouping) and moves its to-dos
    # onto that block as placements; floating it back reverses both. One store
    # at a time holds the to-dos, so nothing has to agree with anything.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS block_group (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            label      TEXT NOT NULL,
            dur_min    INTEGER NOT NULL DEFAULT 60,
            position   INTEGER,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS block_group_task (
            group_id INTEGER NOT NULL REFERENCES block_group(id),
            item_id  INTEGER NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (group_id, item_id)
        )''')
    try:
        conn.execute('SELECT group_id FROM day_block LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE day_block ADD COLUMN group_id INTEGER')
    # A PHOTO GATE MOVED TO GROUPINGS STAYS ONE (2026-12-03): put back down
    # it is written as a `!` line again.
    # 0, or the gate it was: 1 a `!` photo gate, 2 a strict `!!` one.
    if 'gate' not in {r[1] for r in conn.execute('PRAGMA table_info(block_group)')}:
        conn.execute('ALTER TABLE block_group ADD COLUMN gate INTEGER NOT NULL DEFAULT 0')
    # A DAY'S PLAN, AS TEXT (2026-10-28, Quentin's design "Calendar Plan"):
    # one row per date, the text he wrote. Its blocks are never stored —
    # block_segments_for parses it (day_plan.py) on every read, so editing a
    # line moves the block with nothing to reconcile. LOCAL, like day_block:
    # it takes the hours it names from whatever else is drawn there.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS day_plan (
            date       TEXT PRIMARY KEY,
            body       TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )''')
    # A PLAN REPLACES THE DAY ONLY WHEN ASKED (2026-11-28, Quentin's
    # instruction): `replaces` off, the plan takes only the hours it names and
    # the day's blocks and events stand around it; on, it is the whole day.
    if 'replaces' not in {r[1] for r in conn.execute('PRAGMA table_info(day_plan)')}:
        conn.execute('ALTER TABLE day_plan ADD COLUMN replaces INTEGER NOT NULL DEFAULT 0')
    # A PHOTO GATE (2026-10-30, Quentin's instruction): a `!` line in a day's
    # plan (day_plan.gate_lines), as committed. The plan's text is the source;
    # this row is the commitment projected from it — written provisionally on
    # every look before the window opens, SEALED at the first look after
    # (qr_judge, THE COMMITMENT, the qr_commitment rule), then judged and
    # frozen like qr_charge_log: charge_status NULL until then. Keyed by the
    # window, so rewording a line before it opens is the same gate.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS plan_gate (
            id             INTEGER PRIMARY KEY,
            date           TEXT NOT NULL,
            start_min      INTEGER NOT NULL,
            end_min        INTEGER NOT NULL,
            title          TEXT NOT NULL,
            task           TEXT NOT NULL,
            staked_cents   INTEGER,
            checked_at     TEXT,
            sealed_at      TEXT,
            failure_reason TEXT,
            charge_status  TEXT,
            amount_cents   INTEGER,
            charge_id      TEXT,
            judged_at      TEXT,
            notified       TEXT,
            created_at     TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            UNIQUE(date, start_min, end_min)
        )''')
    # Which notices of an open window have gone out, as 'channel:kind' tokens
    # (qr_judge.plan_gate_notices). Beside `notified`, which is the failure's.
    if 'noticed' not in {r[1] for r in conn.execute('PRAGMA table_info(plan_gate)')}:
        conn.execute("ALTER TABLE plan_gate ADD COLUMN noticed TEXT NOT NULL DEFAULT ''")
    # A `!!` line: STRICT (qr_judge.plan_gate_state, photo_judge's standard).
    # Written with the provisional row and frozen with it at the seal.
    if 'strict' not in {r[1] for r in conn.execute('PRAGMA table_info(plan_gate)')}:
        conn.execute('ALTER TABLE plan_gate ADD COLUMN strict INTEGER NOT NULL DEFAULT 0')
    # What was sent to clear one, and what Claude said: 'proof' inside the
    # window, 'appeal' in the hour after a failure. verdict NULL is waiting
    # for the judge on the desktop; it is written once (plan_gate_verdict).
    conn.execute('''
        CREATE TABLE IF NOT EXISTS plan_gate_proof (
            id         INTEGER PRIMARY KEY,
            gate_id    INTEGER NOT NULL REFERENCES plan_gate(id),
            kind       TEXT NOT NULL,
            photos     TEXT NOT NULL,
            comment    TEXT NOT NULL DEFAULT '',
            verdict    TEXT,
            reason     TEXT,
            judged_at  TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS study_entry (
            node_id    INTEGER NOT NULL REFERENCES qr_node(id),
            date       TEXT NOT NULL,
            minutes    INTEGER NOT NULL,
            entered_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            PRIMARY KEY (node_id, date)
        )''')
    # ONE EASING STORE (2026-08-17). The 24h delay had two implementations
    # wearing one name: this qr_pending_change table for gates, and a JSON blob
    # on flow / flow_step for routines. Two stores, two appliers, two cancel
    # paths — and the doors that bypassed both (delete_flow, update_schedule_
    # source) were not bypassing anything in particular, because there was no
    # single thing to bypass. "Every door owes the rule" is only enforceable
    # when there is one door.
    #
    # kind is the owning table ('gate' for qr_node, 'flow', 'flow_step'), and
    # the PRIMARY KEY is the per-field guarantee: queueing a second easing can
    # never silently delete another field's countdown, which the one-slot blob
    # did. qr_pending_change and the two `pending` columns are kept as the
    # MIGRATION SOURCE and never written again — the same reason
    # gtd_review.steps and time_preset are still there.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS easing_pending (
            kind     TEXT NOT NULL,
            row_id   INTEGER NOT NULL,
            field    TEXT NOT NULL,
            value    TEXT,
            apply_at TEXT NOT NULL,
            PRIMARY KEY (kind, row_id, field)
        )''')
    # UNIQUE(node_id, date) is the reservation that stops a re-judge — the
    # judge INSERTs before acting, so a second tick is a no-op rather than a
    # duplicate. Kept from the Worker verbatim; it was the anti-double-charge
    # guard and it is still the anti-double-judge guard.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS qr_charge_log (
            id             INTEGER PRIMARY KEY,
            node_id        INTEGER NOT NULL REFERENCES qr_node(id),
            date           TEXT NOT NULL,
            failure_reason TEXT,
            charge_status  TEXT,
            charge_ref     TEXT,
            amount_cents   INTEGER,
            created_at     TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            UNIQUE(node_id, date)
        )''')
    # THE COMMITMENT (2026-10-01, Quentin's instruction: simplify the money
    # route). What a gate's day was held to, written BEFORE the window opens
    # and sealed the moment it does — the only thing the judge charges
    # against. No sealed row, no charge, whatever the settings say later:
    # every earlier money bug was a past day re-read under current state.
    # Unsealed rows are the judge's provisional copy, refreshed every tick
    # until the window opens (checked_at); `terms` is the JSON of the node
    # fields the verdict reads; staked_cents NULL means the record only.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS qr_commitment (
            id            INTEGER PRIMARY KEY,
            node_id       INTEGER NOT NULL REFERENCES qr_node(id),
            date          TEXT NOT NULL,
            window_start  TEXT,
            window_end    TEXT,
            offset_days   INTEGER,
            terms         TEXT,
            staked_cents  INTEGER,
            checked_at    TEXT,
            sealed_at     TEXT,
            created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            UNIQUE(node_id, date)
        )''')
    # THE SCHEDULE STORE (2026-08-11) — one occurrence source, three
    # constructors; see schedule.py and CLAUDE.md's "Schedule model". Columns
    # are JSCalendar (RFC 8984) field names, so what is stored reads as the
    # standard rather than as a private vocabulary; `kind`, `ends` and
    # `follows` are the three sf: additions. A NULL title is an UNNAMED source,
    # private to whatever holds it — naming is what makes it shared, which is
    # why only named ones appear in Settings → Times.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS schedule_source (
            uid              TEXT PRIMARY KEY,
            kind             TEXT NOT NULL,
            title            TEXT,
            start            TEXT,
            duration         TEXT,
            recurrence_rules TEXT,
            overrides        TEXT,
            entries          TEXT,
            follows          TEXT,
            ends             TEXT,
            used_at          TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            created_at       TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )''')
    # A day-level "this gate does not run today". See the qr_override schema
    # above for why the window columns stay filled on a skip.
    try:
        conn.execute('SELECT skipped FROM qr_override LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE qr_override ADD COLUMN skipped INTEGER NOT NULL DEFAULT 0')
        conn.commit()
    try:
        conn.execute('SELECT hidden FROM qr_override LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE qr_override ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0')
        conn.commit()
    # ONE-TIME: the gate half of timeline_dismissal is retired. Right-clicking a
    # gate used to file it there — a VIEW-only store the judge has no reason to
    # read — so the pill vanished for good while the day was judged and charged
    # exactly as before. The gesture writes a real skip now. The stale rows have
    # to go: nothing renders them any more, so a gate hidden under the old
    # meaning would stay invisible with no surface left to bring it back.
    # Recorded rather than done silently, like every other one-time repair —
    # re-running it would delete skips a person made on purpose. NEVER clear it.
    if not conn.execute("SELECT value FROM setting WHERE key = "
                        "'qr_dismissals_retired'").fetchone():
        conn.execute("DELETE FROM timeline_dismissal WHERE type = 'qr'")
        conn.execute("INSERT OR REPLACE INTO setting (key, value) "
                     "VALUES ('qr_dismissals_retired', '1')")
        conn.commit()
    _migrate_time_presets(conn)
    _repair_time_preset_conversion(conn)
    _migrate_journal_metrics(conn)
    _migrate_journal_prompts(conn)
    _adopt_gate_schedules(conn)
    _migrate_easing_pendings(conn)
    _migrate_utc_stamps(conn)
    _retire_operating_experiments(conn)
    # HOW A GATE MAY BE PROVED (2026-08-19). 'link' is what every gate did
    # before: open the scan link, and pass the geofence where one is set.
    # 'tag' demands a verified NTAG 424 DNA tap — see ntag.py. The DEFAULT is
    # 'link' because a default that silently made every existing gate
    # unclearable would be a charge for a day that was never missed.
    for table, col, ddl in (
            ('qr_node', 'proof_mode', "TEXT NOT NULL DEFAULT 'link'"),
            # What actually proved this scan. Written by the scan server after
            # it verifies, never sent by a client — see authority_test.
            ('qr_scan', 'proof', "TEXT NOT NULL DEFAULT 'link'"),
            ('qr_scan', 'tag_id', 'INTEGER'),
            # THE WINDOW STOPS JUDGING (2026-09-03, Quentin's instruction). An
            # all-day gate's commitment is the WALL DAY: its window still says
            # where the pill sits and when the day opens, and decides nothing.
            # Default 0, because turning it on for an existing gate would
            # loosen every one of them silently — and a loosening waits 24h.
            ('qr_node', 'all_day', 'INTEGER NOT NULL DEFAULT 0')):
        try:
            conn.execute(f'SELECT {col} FROM {table} LIMIT 1')
        except Exception:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN {col} {ddl}')
    # A CHANGE CAN BE DATED (2026-08-17). The store already held changes that
    # had not landed yet; the only thing it could not say was WHICH DAY one
    # starts counting from, so every pending was "24h from now" and nothing
    # could be moved to a date on purpose. `effective_date` is that day, and
    # it is what the future timeline resolves against — see effective_date_for
    # for why it is a stored column and not date(apply_at) read twice.
    try:
        conn.execute('SELECT effective_date FROM easing_pending LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE easing_pending ADD COLUMN effective_date TEXT')
        conn.commit()
    # Pawning a routine step onto a later routine — see pawn_flow_step. Three
    # lazy ALTERs: two settings and one per-day state — plus (2026-08-11) the
    # NAMED soft version, the checklist link, and the 24h easing gate
    # (`pending` JSON {field, value, apply_at}, applied on read — see
    # apply_due_flow_pendings).
    # `duration_min` (2026-08-16) is how long the step TAKES — a description of
    # the step, NULL when you have not said. Deliberately not the same field as
    # `pawn_minutes`, which is what carrying the step COSTS the routine that
    # receives it: that one shortens a gate on the money path, so the two stay
    # independent and setting a duration never moves a deadline.
    for column, ddl in (('pawn_to_flow_id', 'INTEGER'),
                        ('pawn_minutes', 'INTEGER'),
                        ('pawned_date', 'TEXT'),
                        ('soft_content', 'TEXT'),
                        ('ref_list_id', 'INTEGER'),
                        ('duration_min', 'INTEGER'),
                        # WHICH hours gate a study_hours step files its minutes
                        # under (2026-09-02). Deliberately NOT called
                        # qr_node_id: on a flow that name means "gates this",
                        # and this is the opposite — the step writes a number
                        # the gate reads, and the routine holding it must stay
                        # unlinked, or day_credit would refund half the stake
                        # for finishing the routine that entered the number.
                        ('hours_node_id', 'INTEGER'),
                        ('pending', 'TEXT')):
        try:
            conn.execute(f'SELECT {column} FROM flow_step LIMIT 1')
        except Exception:
            conn.execute(f'ALTER TABLE flow_step ADD COLUMN {column} {ddl}')
            conn.commit()
    try:
        conn.execute('SELECT pending FROM flow LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE flow ADD COLUMN pending TEXT')
        conn.commit()
    # A ROUTINE HOLDS ITS OWN WINDOW (2026-08-12): open at one time, due at
    # another, set independently of the gate it gates. `offset_min` stays as the
    # fallback for routines that never got one — the source WINS where set, the
    # same additive shape gates use. Because it is a schedule source it can also
    # be DERIVED: "ends 30 min before the work scan closes" is one follow.
    try:
        conn.execute('SELECT source_uid FROM flow LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE flow ADD COLUMN source_uid TEXT')
        conn.commit()
    # How OFTEN a routine runs (2026-08-12). NULL/'day' = the daily routine every
    # flow was until now; 'week' = once per week, which is what the weekly review
    # is. It changes exactly one thing: the KEY a flow_run is filed under
    # (flow_period_key) — a weekly run is keyed by its Monday, so ticking on
    # Saturday and finishing on Sunday are the same run. Everything else about a
    # flow is unchanged.
    try:
        conn.execute('SELECT period FROM flow LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE flow ADD COLUMN period TEXT')
    # A ROUTINE CAN ALSO BE A TASK (2026-08-16). Running it was only ever
    # reachable from the Lists surface or the GTD fold-out's ▶ — so a routine
    # you do weekly was invisible on the day you were supposed to do it. With
    # `as_task` on, the routine seeds an ordinary next action on the days it
    # runs, and that action is the door back into the runner.
    #
    # `days_of_week` is the app's one weekday grammar ('0'=Mon … '6'=Sun, NULL =
    # every day) read by the same step_due_on predicate — on the FLOW it says
    # which day the task appears, which is a different question from which day a
    # STEP is due, and the two never meet.
    try:
        conn.execute('SELECT as_task FROM flow LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE flow ADD COLUMN as_task INTEGER NOT NULL DEFAULT 0')
        conn.execute('ALTER TABLE flow ADD COLUMN days_of_week TEXT')
        conn.execute('ALTER TABLE flow ADD COLUMN area_id INTEGER')
        conn.commit()
    # The seeded action's way back to the routine that made it.
    try:
        conn.execute('SELECT flow_id FROM inbox_item LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE inbox_item ADD COLUMN flow_id INTEGER')
        conn.commit()
    # ONE row per routine per PERIOD, written the moment its task is seeded and
    # OUTLIVING that task — the same reason occasion_mint is a table and not a
    # lookup. Completing an action deletes the row, so "is one already out
    # there?" cannot be answered by looking for one: without this ledger,
    # ticking the task off would re-seed it on the very next pool read and the
    # task could never be finished at all.
    #
    # Keyed by the flow's period (storage.flow_period_key), so a daily routine
    # asks again tomorrow and a weekly one not until next week.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS flow_task_seed (
            flow_id INTEGER NOT NULL,
            date    TEXT NOT NULL,
            item_id INTEGER,
            PRIMARY KEY (flow_id, date)
        )''')
    conn.commit()
    # Before anything below seeds a row that files somewhere.
    _add_filing_columns(conn)
    _dissolve_domain_generals(conn)
    _seed_tax_project(conn)
    # Reference lists NEST (2026-08-11): a list can live inside a list. The
    # split at the root is what the index shows; delete splices children up a
    # level, the same rule projects follow.
    try:
        conn.execute('SELECT parent_id FROM ref_list LIMIT 1')
    except Exception:
        conn.execute('ALTER TABLE ref_list ADD COLUMN parent_id INTEGER')
        conn.commit()
    for col, decl in (('kind', "TEXT NOT NULL DEFAULT 'list'"), ('body', "TEXT NOT NULL DEFAULT ''")):
        try:
            conn.execute('SELECT %s FROM ref_list LIMIT 1' % col)
        except Exception:
            conn.execute('ALTER TABLE ref_list ADD COLUMN %s %s' % (col, decl))
            conn.commit()
    # AFTER the ref_list migrations above: this WRITES ref_lists (and nests
    # them), so it must run against the finished table.
    _routines_to_lists(conn)
    # And this after THAT: the routines it made nest, so they are directories.
    _lists_to_files(conn)
    # And last: the items both of those wrote become to-dos.
    _ref_items_to_todos(conn)
    _horizon_docs_to_markdown(conn)
    # Habits v2 (2026-08-11). An EXPERIMENT is an object with an ending: it
    # runs (one at a time), resolves with a note, and is EVALUATED only at the
    # weekly review — extend / habit / drop. A HABIT is a standing commitment
    # rated nightly on two axes: mark (adherence — did it happen) and effort
    # (automaticity — did it run on its own; SRBAI-style, asked not inferred).
    # Value is the experiment's question and is settled before a habit exists,
    # which is why habit_day carries no 1-7. habit_week stays untouched as
    # read-only history.
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS habit_experiment (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            content      TEXT NOT NULL,
            started_on   TEXT NOT NULL,
            status       TEXT NOT NULL DEFAULT 'running',
            resolution   TEXT,
            resolved_on  TEXT,
            outcome      TEXT,
            evaluated_on TEXT,
            created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );
        CREATE TABLE IF NOT EXISTS habit (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            content       TEXT NOT NULL,
            started_on    TEXT NOT NULL,
            status        TEXT NOT NULL DEFAULT 'forming',
            verdict       TEXT,
            ended_on      TEXT,
            experiment_id INTEGER,
            created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        );
        CREATE TABLE IF NOT EXISTS habit_day (
            habit_id INTEGER NOT NULL,
            date     TEXT NOT NULL,
            mark     TEXT CHECK(mark IS NULL OR mark IN ('ehh','good','great')),
            effort   TEXT CHECK(effort IS NULL OR effort IN ('auto','deliberate')),
            PRIMARY KEY (habit_id, date)
        );
    ''')
    _seed_social_axes(conn)
    conn.commit()
    conn.close()


# The time presets were the closest thing the app already had to a Rule: a name,
# the DAYS as an RRULE, and a time-of-day window. They become rule sources, and
# the tag bindings follow them by uid — a preset's id was an integer and a
# source's identity is a uid, so the binding table is rebuilt rather than
# widened. Runs once; the marker is tag_time already having source_uid.
def _migrate_time_presets(conn):
    cols = [r[1] for r in conn.execute('PRAGMA table_info(tag_time)').fetchall()]
    if 'preset_id' not in cols:
        return                      # fresh database, or already migrated
    presets = conn.execute('SELECT * FROM time_preset').fetchall()
    mapping = {}
    for p in presets:
        uid = _new_uid('rule')
        mapping[p['id']] = uid
        start_time = p['start_time'] or '00:00'
        # A preset with no dtstart was answered against RRULE_EPOCH, so it was
        # due on ANY date. Anchoring the converted rule to today instead would
        # silently empty every PAST date — which the pool's time gate reads
        # whenever you look at a day that isn't today.
        anchor = p['dtstart'] or RRULE_EPOCH.isoformat()
        rules = schedule.rules_from_rrule(p['rrule'])
        conn.execute(
            'INSERT INTO schedule_source (uid, kind, title, start, duration,'
            ' recurrence_rules, ends) VALUES (?, ?, ?, ?, ?, ?, ?)',
            (uid, 'rule', p['name'], f'{anchor[:10]}T{start_time}:00',
             _window_duration(p['start_time'], p['end_time']),
             json.dumps(rules), None))
    conn.execute('''
        CREATE TABLE IF NOT EXISTS tag_time_new (
            tag        TEXT PRIMARY KEY,
            source_uid TEXT NOT NULL REFERENCES schedule_source(uid)
        )''')
    for row in conn.execute('SELECT tag, preset_id FROM tag_time').fetchall():
        uid = mapping.get(row['preset_id'])
        if uid:
            conn.execute('INSERT OR REPLACE INTO tag_time_new (tag, source_uid)'
                         ' VALUES (?, ?)', (row['tag'], uid))
    conn.execute('DROP TABLE tag_time')
    conn.execute('ALTER TABLE tag_time_new RENAME TO tag_time')
    # time_preset itself is left in place, unread. It is the only copy of what
    # the migration was derived from, and dropping it would make a bad
    # conversion unrecoverable.
    conn.commit()


# The first version of the migration above shipped (swept into 50a217a and
# pushed before it was finished) with two defaults that narrowed what a preset
# meant, and it is ONE-SHOT — the guard is tag_time no longer having preset_id,
# so fixing the derivation does not re-derive anything already converted. This
# repairs those rows instead:
#
#   1. A preset with no dtstart was due on ANY date (it was answered against
#      RRULE_EPOCH). Anchoring the rule to the deploy date emptied every past
#      date, which the pool's time gate reads whenever you look at another day.
#   2. A preset with no end_time meant "until midnight", and one with no window
#      at all meant "all of those days". A null duration means a MOMENT, so a
#      tag bound to such a preset was gated to a single instant.
#
# Safe to run every start-up: it rewrites a row only when the row still holds
# exactly what the buggy derivation produced from the preset it came from, so a
# source that has since been edited in the picker is left alone, and a correct
# row is already equal to its target and is skipped.
def _repair_time_preset_conversion(conn):
    try:
        presets = conn.execute('SELECT * FROM time_preset').fetchall()
    except sqlite3.OperationalError:
        return                       # no legacy table, nothing to repair
    for p in presets:
        want_rules = json.dumps(schedule.rules_from_rrule(p['rrule']))
        rows = conn.execute(
            'SELECT * FROM schedule_source WHERE kind = ? AND title IS ?'
            ' AND recurrence_rules = ?', ('rule', p['name'], want_rules)).fetchall()
        if len(rows) != 1:
            continue                 # ambiguous or already reshaped — leave it
        row = rows[0]
        anchor = p['dtstart'] or RRULE_EPOCH.isoformat()
        want_start = f"{anchor[:10]}T{p['start_time'] or '00:00'}:00"
        want_duration = _window_duration(p['start_time'], p['end_time'])
        # Untouched means the TIME OF DAY is still the preset's, and the date is
        # either already right or is the deploy date the bug stamped on it (only
        # possible when the preset had no dtstart of its own). Anything else is
        # somebody's edit, and their value wins.
        same_time = row['start'][11:16] == (p['start_time'] or '00:00')
        date_ok = row['start'][:10] == want_start[:10] or not p['dtstart']
        if not (same_time and date_ok):
            continue
        if row['start'] == want_start and row['duration'] == want_duration:
            continue                 # already correct
        conn.execute('UPDATE schedule_source SET start = ?, duration = ? WHERE uid = ?',
                     (want_start, want_duration, row['uid']))
    conn.commit()


# A gate's hours become a schedule source (2026-08-11). Additive, the way every
# other adoption in this repo is: `qr_node.source_uid` WINS where set, and
# window_start / window_end / window_end_offset_days / days_of_week /
# weekly_windows stay as the fallback and as the record the conversion came from.
# Nothing is dropped, so a bad conversion is re-derivable and the Worker-side
# copy of those columns keeps working.
#
# The shape falls out of the data: a gate with no per-day windows is ONE rule; a
# gate with weekly_windows is a SCHEDULE, one rule per day, each with its own
# duration — which is exactly the case the model exists for ("Wednesday is
# shorter"). The source is UNNAMED, so a gate's hours stay private to it and
# Settings → Times is not filled with one entry per gate; naming one in the
# picker is what would share it.
# One-time, and idempotent: it only ever moves rows that are still in the old
# stores, and it empties them as it goes, so a second run finds nothing.
# THE UTC STAMPS (2026-08-17). SQLite's datetime('now') is UTC and does NOT
# follow setting.timezone, while the whole app dates in LOCAL — so every
# column defaulting to it was stamped hours ahead. Anything captured after
# ~20:00 EDT carried tomorrow's date: it never appeared in its own daybook
# file (and a past day is written once, so it could be lost outright) and
# clarify showed it captured a day late.
#
# The DEFAULTs now say 'localtime'. This converts what was already written,
# ONCE — and CLAUDE.md is right that history must not be rewritten SILENTLY,
# so it records what it did in a setting rather than doing it quietly. The
# alternative was worse than the bug: half a column in UTC and half in local,
# with nothing to tell them apart.
#
# The SETTING is the only guard against a double shift — the conversion is not
# idempotent by shape, because a converted stamp still looks like one. Do not
# clear utc_stamps_localised to "re-run" it.
#
# It converts ONLY the shape SQLite's default produces — 'YYYY-MM-DD HH:MM:SS',
# space-separated, no zone. Every stamp written by Python is ISO with a 'T'
# (and often an offset), carries its own convention, and is left alone. That
# is what keeps flow_run.completed_at, journal_day.updated_at and the scan
# server's '...Z' out of this.
_UTC_SHAPE = "%_-__-__ __:__:__"


def _migrate_utc_stamps(conn):
    if conn.execute("SELECT value FROM setting WHERE key = 'utc_stamps_localised'"
                    ).fetchone():
        return
    pairs = []
    for r in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table'").fetchall():
        for line in (r['sql'] or '').splitlines():
            if 'datetime(' in line and "'now'" in line and 'DEFAULT' in line:
                pairs.append((r['name'], line.strip().split()[0]))
    moved = 0
    for table, col in pairs:
        try:
            cur = conn.execute(
                f'''UPDATE "{table}" SET {col} = datetime({col}, 'localtime')
                    WHERE {col} LIKE ? AND length({col}) = 19''', (_UTC_SHAPE,))
            moved += cur.rowcount or 0
        except sqlite3.OperationalError:
            continue
    conn.execute(
        "INSERT OR REPLACE INTO setting (key, value) VALUES ('utc_stamps_localised', ?)",
        (f'{date_cls.today().isoformat()}: {moved} stamp(s) UTC->local '
         f'across {len(pairs)} column(s)',))
    conn.commit()
    if moved:
        print(f'timezone: localised {moved} UTC stamp(s) written before the '
              f'DEFAULTs were fixed')


# THE OPERATING-EXPERIMENT SCHEMA IS RETIRED (2026-08-19, Quentin's
# instruction). `experiment` (title / hypothesis / prediction / scope, verdicts
# in `monthly_experiment_verdict`) was a SECOND self-monitoring system beside
# `habit_experiment`: same question — is this change worth keeping — asked in a
# vocabulary nothing rendered any more, since the reflective monthly-review UI
# that judged it was removed. Two stores answering one question is the shape
# the abstractions rule bans, and the live one is habit_experiment.
#
# The rows are ARCHIVED beside the db before the tables go, and the setting
# records what happened rather than the drop being silent: history that
# outlives a schema is the daybook's whole premise, and a dropped table is
# gone from every future daybook file. Never clear the setting to "re-run" it
# — the tables are gone, so a second pass would archive nothing and overwrite
# the note that says where the rows went.
def _retire_operating_experiments(conn):
    if conn.execute("SELECT value FROM setting WHERE key = 'operating_experiments_retired'"
                    ).fetchone():
        return
    dump = {}
    for table in ('experiment', 'monthly_experiment_verdict'):
        try:
            dump[table] = [dict(r) for r in conn.execute(f'SELECT * FROM "{table}"').fetchall()]
        except sqlite3.OperationalError:
            continue            # never existed here — nothing to keep
    rows = sum(len(v) for v in dump.values())
    where = ''
    if rows:
        where = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)),
                             'retired-operating-experiments.json')
        with open(where, 'w', encoding='utf-8') as f:
            json.dump(dump, f, indent=2, ensure_ascii=False)
        print(f'retired the operating-experiment schema: {rows} row(s) -> {where}')
    for table in ('monthly_experiment_verdict', 'experiment'):
        conn.execute(f'DROP TABLE IF EXISTS "{table}"')
    conn.execute(
        "INSERT OR REPLACE INTO setting (key, value) VALUES ('operating_experiments_retired', ?)",
        (f'{date_cls.today().isoformat()}: dropped experiment + '
         f'monthly_experiment_verdict, {rows} row(s)'
         + (f' archived to {where}' if rows else ', none to archive'),))
    conn.commit()


def _migrate_easing_pendings(conn):
    # `value` is JSON in the new store, always. The gate table's new_value was
    # raw TEXT NOT NULL, which quietly turned a False into 0 and None into an
    # error; the flow blob already held native JSON. One encoding, decoded in
    # one place (_pending_value).
    try:
        rows = conn.execute('SELECT * FROM qr_pending_change').fetchall()
    except sqlite3.OperationalError:
        rows = []
    for r in rows:
        conn.execute(
            '''INSERT OR IGNORE INTO easing_pending (kind, row_id, field, value, apply_at)
               VALUES (?,?,?,?,?)''',
            ('gate', r['node_id'], r['field'], json.dumps(r['new_value']),
             r['apply_at']))
    if rows:
        conn.execute('DELETE FROM qr_pending_change')
    for table in ('flow', 'flow_step'):
        try:
            live = conn.execute(
                f'SELECT id, pending FROM {table} WHERE pending IS NOT NULL').fetchall()
        except sqlite3.OperationalError:
            continue
        for r in live:
            for pnd in _pendings(r['pending']):
                conn.execute(
                    '''INSERT OR IGNORE INTO easing_pending
                         (kind, row_id, field, value, apply_at)
                       VALUES (?,?,?,?,?)''',
                    (table, r['id'], pnd.get('field'),
                     json.dumps(pnd.get('value')), pnd.get('apply_at')))
            conn.execute(f'UPDATE {table} SET pending = NULL WHERE id = ?', (r['id'],))
    conn.commit()


def _adopt_gate_schedules(conn):
    cols = [r[1] for r in conn.execute('PRAGMA table_info(qr_node)').fetchall()]
    if not cols:
        return
    if 'source_uid' not in cols:
        conn.execute('ALTER TABLE qr_node ADD COLUMN source_uid TEXT')
        conn.commit()
    # WHEN THE GATE WAS MADE (2026-11-05). A gate created at 10:12 used to run
    # that morning's 07:00 window — drawn on today as missed, a day it was
    # never a commitment for. Local, like every stamp; NULL on the gates that
    # predate the column, which have always existed as far as any day can tell.
    if 'created_at' not in cols:
        conn.execute('ALTER TABLE qr_node ADD COLUMN created_at TEXT')
        conn.commit()
    rows = conn.execute('SELECT * FROM qr_node WHERE source_uid IS NULL').fetchall()
    for n in rows:
        uid = _gate_source_from_windows(conn, n)
        conn.execute('UPDATE qr_node SET source_uid = ? WHERE id = ?', (uid, n['id']))
    if rows:
        conn.commit()


def qr_ensure_node_source(node_id):
    """Derive a gate's source from its window columns if it has none yet. Called
    when a gate is created, so a new gate arrives with a schedule rather than
    waiting for the next start-up's adoption pass."""
    conn = get_conn()
    row = conn.execute('SELECT * FROM qr_node WHERE id = ?', (node_id,)).fetchone()
    if row is None or row['source_uid']:
        conn.close()
        return None
    uid = _gate_source_from_windows(conn, row)
    conn.execute('UPDATE qr_node SET source_uid = ? WHERE id = ?', (uid, node_id))
    conn.commit()
    conn.close()
    return uid


def qr_windows_from_source(uid, days=21):
    """The legacy window columns a gate needs, derived from a source.

    A gate created from the picker has no window fields of its own, but
    `window_start` / `window_end` / `days_of_week` are still the fallback and are
    what the Worker-side copy reads, so they are derived here rather than left to
    a default that would disagree with the schedule.
    """
    resolve, _ = schedule_resolver()
    src = resolve(uid)
    if not src:
        return {}
    today = date_cls.today()
    try:
        occs = schedule.occurrences(src, resolve, today, today + timedelta(days=days))
    except schedule.Cycle:
        return {}
    if not occs:
        return {}
    # days_of_week is Mon=0..Sun=6 (qr_judge._dow_of uses weekday()), which is
    # the same convention as weekly_windows' keys.
    dows = sorted({str(s.weekday()) for s, _ in occs})
    first_start, first_end = occs[0]
    return {
        'window_start': first_start.strftime('%H:%M'),
        'window_end': first_end.strftime('%H:%M'),
        'window_end_offset_days': (first_end.date() - first_start.date()).days,
        'days_of_week': ''.join(dows),
    }


# THE GATE AS IT WILL BE ON `ymd` — its queued changes dated on or before that
# day laid over it (row_as_of), None if it is deleted by then. The ONE answer
# for every reader of a future gate day: qr_gate_day_windows asked it and the
# day read-out (/api/gates/day[s]) did not, so a window moved from Saturday
# drew at its old time on the calendar until the change landed (2026-10-22).
def qr_node_as_of(node, ymd, revisions=None):
    if revisions is None:
        revisions = revisions_for('gate', node['id'])
    return row_as_of(node, revisions, ymd) if revisions else node


def qr_gate_day_windows(node, days=17, start=None):
    """The gate's effective window for each of `days` dates, as the JUDGE
    resolves it (qr_judge.resolve_window). The client is given this rather
    than a rule, so the timeline, the engage day and the panel cannot disagree
    with what will actually be judged.

    Starts THREE DAYS BACK by default, matching navBounds()' clamp: the client
    looks a date up exactly, so a past day inside the nav range must be in the
    map or it falls back to scanning for a weekday — which is the flattening
    this map exists to replace."""
    import qr_judge
    start = start or (date_cls.today() - timedelta(days=3))
    resolve, _ = schedule_resolver()
    # A CHANGE DATED FORWARD IS PART OF THE ANSWER (2026-08-17). Each day is
    # resolved against the gate AS IT WILL BE on that day, so a window moved to
    # 07:00 from Wednesday shows at 07:00 on Wednesday and at its old time on
    # Tuesday, and a gate paused from Wednesday leaves the timeline there
    # rather than the moment the pause lands. Days at or before today resolve
    # identically to the plain node — see row_as_of.
    revisions = revisions_for('gate', node['id'])
    out = {}
    for i in range(days):
        day = (start + timedelta(days=i)).isoformat()
        as_of = qr_node_as_of(node, day, revisions)
        # Gone, or switched off, on that day: no window, so nothing is drawn
        # and nothing claims a deadline the gate will not have.
        if not as_of or falsy(as_of.get('active', 1)):
            continue
        # A CALLED-OFF DAY STILL DRAWS. applies_on refuses it, so the judge
        # will land 'n/a' and no money moves — but dropping it from the map
        # would take the pill off the timeline entirely, and the pill is the
        # only door back to un-skipping it. So the day is served with the mark
        # instead: struck through, undraggable, and still tappable.
        ov = qr_get_override(node['id'], day)
        skipped = bool(ov and ov.get('skipped'))
        if not skipped and not qr_judge.applies_on(as_of, day, ov):
            continue
        w = qr_judge.resolve_window(as_of, day)
        out[day] = {'window_start': w[0], 'window_end': w[1],
                    'window_end_offset_days': w[2], 'skipped': skipped}
        # Named so a surface can SAY the day is different, instead of quietly
        # drawing a time nobody scheduled.
        if any(r['effective_date'] <= day for r in revisions):
            out[day]['scheduled_change'] = True
    return out


def _gate_source_from_windows(conn, node):
    """One rule, or a schedule of per-day rules. Returns the new source's uid."""
    days = str(node['days_of_week'] or '0123456')
    weekly = {}
    if node['weekly_windows']:
        try:
            weekly = json.loads(node['weekly_windows']) or {}
        except (ValueError, TypeError):
            weekly = {}

    def rule_uid(day_nums, start, end, offset):
        # RRULE_EPOCH as the anchor, so no past date is left empty — a gate is
        # judged against days that have already happened.
        minutes = _hhmm(end) + (int(offset or 0) * 24 * 60) - _hhmm(start)
        if minutes <= 0:
            minutes += 24 * 60            # a window that crosses midnight
        uid = _new_uid('rule')
        rule = {'@type': 'RecurrenceRule', 'frequency': 'weekly',
                'byDay': [{'@type': 'NDay', 'day': schedule._DAYS[int(d)]}
                          for d in sorted(day_nums)]}
        conn.execute(
            'INSERT INTO schedule_source (uid, kind, title, start, duration,'
            ' recurrence_rules) VALUES (?, ?, NULL, ?, ?, ?)',
            (uid, 'rule', f'{RRULE_EPOCH.isoformat()}T{start}:00',
             schedule.format_duration(timedelta(minutes=minutes)), json.dumps([rule])))
        return uid

    # Days that have their own window are grouped by that window, so five
    # identical per-day entries collapse to one rule rather than five.
    groups = {}
    for d in days:
        w = weekly.get(str(d)) or {}
        key = (w.get('window_start') or node['window_start'],
               w.get('window_end') or node['window_end'],
               int(w.get('window_end_offset_days') or node['window_end_offset_days'] or 0))
        groups.setdefault(key, []).append(d)

    if len(groups) == 1:
        (start, end, offset), day_nums = next(iter(groups.items()))
        return rule_uid(day_nums, start, end, offset)

    entries = [rule_uid(day_nums, start, end, offset)
               for (start, end, offset), day_nums in groups.items()]
    uid = _new_uid('schedule')
    conn.execute(
        'INSERT INTO schedule_source (uid, kind, title, entries)'
        ' VALUES (?, ?, NULL, ?)', (uid, 'schedule', json.dumps(entries)))
    return uid


def _window_duration(start_time, end_time):
    """A preset's start/end window becomes a DURATION — the model never stores
    an end time, because a duration is what survives a start moving.

    The defaults have to match what the old time gate did, or the conversion
    silently narrows a period: a MISSING end meant midnight (`to = 1440`), and
    a preset with no window at all meant "all of those days" — not a moment at
    00:00, which is what a null duration would now mean.
    """
    s = _hhmm(start_time or '00:00')
    e = _hhmm(end_time) if end_time else 24 * 60
    minutes = (e - s) if e > s else (e + 24 * 60 - s)   # a window over midnight
    return schedule.format_duration(timedelta(minutes=minutes))


def _hhmm(text):
    parts = str(text).split(':')
    return int(parts[0]) * 60 + int(parts[1] if len(parts) > 1 else 0)


def _new_uid(kind):
    return f'{kind}-{uuid.uuid4().hex[:12]}'


def get_areas():
    conn = get_conn()
    rows = conn.execute('SELECT * FROM area ORDER BY position IS NULL, position, name').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def rename_area(id, name):
    conn = get_conn()
    conn.execute('UPDATE area SET name = ? WHERE id = ?', (name, id))
    conn.commit()
    row = conn.execute('SELECT * FROM area WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row) if row else None


# The whole order in one write: `ids` first to last. An area left out keeps
# its place after them (NULL), so a stale list cannot lose one. 0 is GENERAL
# — what is filed under no area, a label and not a row — and its place in the
# list is kept in `setting.general_area_position` (2026-10-14, Quentin: every
# area reorders, General too).
def set_area_order(ids):
    if 0 in ids:
        set_setting('general_area_position', str(ids.index(0)))
        ids = [i for i in ids if i != 0]
    conn = get_conn()
    conn.execute('UPDATE area SET position = NULL')
    for n, id in enumerate(ids):
        conn.execute('UPDATE area SET position = ? WHERE id = ?', (n, id))
    conn.commit()
    conn.close()
    return get_areas()


# No domain is picked for you: an area is assigned to one only when you say so.
def create_area(name, type, domain_id=None, parent_id=None):
    conn = get_conn()
    cur = conn.execute('INSERT INTO area (name, type, domain_id, parent_id) VALUES (?, ?, ?, ?)',
                       (name, type, domain_id or None, parent_id or None))
    row_id = cur.lastrowid
    conn.commit()
    row = conn.execute('SELECT * FROM area WHERE id = ?', (row_id,)).fetchone()
    conn.close()
    return dict(row)


# The refusal, or None. An area cannot sit inside itself or anything inside it.
def area_parent_error(id, parent_id):
    if not parent_id:
        return None
    conn = get_conn()
    parents = {r['id']: r['parent_id'] for r in conn.execute('SELECT id, parent_id FROM area')}
    conn.close()
    if parent_id not in parents:
        return 'That area does not exist.'
    cur, seen = parent_id, set()
    while cur and cur not in seen:
        if cur == id:
            return 'An area cannot sit inside itself or one of its subareas.'
        seen.add(cur)
        cur = parents.get(cur)
    return None


def set_area_parent(id, parent_id):
    conn = get_conn()
    conn.execute('UPDATE area SET parent_id = ? WHERE id = ?', (parent_id or None, id))
    conn.commit()
    row = conn.execute('SELECT * FROM area WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def set_area_domain(id, domain_id):
    conn = get_conn()
    conn.execute('UPDATE area SET domain_id = ? WHERE id = ?', (domain_id or None, id))
    conn.commit()
    row = conn.execute('SELECT * FROM area WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row)


def set_area_qr_node(id, qr_node_id):
    conn = get_conn()
    conn.execute('UPDATE area SET qr_node_id = ? WHERE id = ?', (qr_node_id, id))
    conn.commit()
    row = conn.execute('SELECT * FROM area WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row)


# --- Domains ------------------------------------------------------------

def get_domains():
    conn = get_conn()
    rows = conn.execute('SELECT * FROM domain ORDER BY name').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def create_domain(name, color=None):
    conn = get_conn()
    cur = conn.execute('INSERT INTO domain (name, color) VALUES (?,?)', (name, color or None))
    row_id = cur.lastrowid
    conn.commit()
    row = conn.execute('SELECT * FROM domain WHERE id = ?', (row_id,)).fetchone()
    conn.close()
    return dict(row)


def update_domain(id, name=None, active=None, color=_UNSET):
    conn = get_conn()
    if name is not None:
        conn.execute('UPDATE domain SET name = ? WHERE id = ?', (name, id))
    if active is not None:
        conn.execute('UPDATE domain SET active = ? WHERE id = ?', (1 if active else 0, id))
    if color is not _UNSET:
        # Blank CLEARS it — the swatch row carries a "no colour" chip, so an
        # empty string is a decision here, not an absent field.
        conn.execute('UPDATE domain SET color = ? WHERE id = ?', (color or None, id))
    conn.commit()
    row = conn.execute('SELECT * FROM domain WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row) if row else None


# ANY domain can go, completely (2026-09-15). Nothing is re-homed onto another
# domain, because nothing has to have one: its areas stay, assigned to no
# domain, and whatever was filed under the domain itself is filed under
# nothing and keeps showing (an unfiled row is in every domain's pool).
def delete_domain(id):
    conn = get_conn()
    conn.execute('UPDATE area SET domain_id = NULL WHERE domain_id = ?', (id,))
    for t in FILED_TABLES:
        conn.execute(f'UPDATE {t} SET domain_id = NULL WHERE domain_id = ?', (id,))
    conn.execute('DELETE FROM domain WHERE id = ?', (id,))
    conn.commit()
    conn.close()


def get_inbox_items():
    today = date_cls.today().isoformat()
    conn = get_conn()
    rows = conn.execute(
        '''SELECT * FROM inbox_item
           WHERE (defer_until IS NULL OR defer_until <= ?)
             AND status IS NULL
             AND kind = 'item'
           ORDER BY captured_at ASC, id ASC''',
        (today,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# AVAILABILITY, written ONCE. Active, not waiting, no future defer date, and
# either unblocked or blocked by a row that no longer exists (completion deletes
# rows, so a dangling after_id IS the unblock). Every query that answers "what
# could I do now" interpolates this fragment and binds `today` where the ? sits.
#
# It used to be hand-copied into each of them and kept in step by a comment
# saying they must be. They were not: the per-area query had drifted out of the
# inherited-deadline pass. A constant cannot drift (2026-08-16). Callers must
# alias inbox_item as `i` — the correlated sub-select names it.
# IN A LIST: a to-do whose place is a list on the Lists page (2026-11-19,
# Quentin's instruction), so it is on neither the to-do list nor Projects —
# asked by the availability and deferred fragments below, by get_map_items,
# and by get_ref_lists for the other side. A list_id naming no list is in
# none, the dangling-after_id idiom: the row comes back rather than vanishing.
_IN_A_LIST = 'EXISTS (SELECT 1 FROM ref_list rl WHERE rl.id = i.list_id)'
# A GROUPING'S TO-DOS ARE OFF THE TO-DO LIST (2026-12-04, Quentin's
# instruction): the grouping carries them, as a list does its own, so a task
# left on a past day and moved into one stops coming back to the pool. Every
# clarify exit but "into a grouping" takes it out (update_inbox_item's
# group_id), so no flow leaves a row on neither.
_IN_A_GROUPING = ('EXISTS (SELECT 1 FROM block_group_task gt JOIN block_group bg '
                  'ON bg.id = gt.group_id WHERE gt.item_id = i.id)')

_AVAILABLE = f"""i.status = 'active'
             AND (i.defer_until IS NULL OR i.defer_until <= ?)
             AND (i.after_id IS NULL
                  OR NOT EXISTS (SELECT 1 FROM inbox_item p WHERE p.id = i.after_id))
             AND NOT {_IN_A_LIST} AND NOT {_IN_A_GROUPING}"""


# DEFERRED is the same kind of shared predicate, and for the same reason: the
# calendar's "what comes back that day" list required status = 'active' and the
# review's count did not, so a waiting or someday item with a future date was
# COUNTED as deferred and then never appeared on the day it was said to return.
# (It was also counted twice — once as deferred, once as someday.) Active is
# the right half: a deferred item is a live thing parked until a date; one that
# is waiting or on hold is already on another list. Callers alias inbox_item as
# `i` and bind today where the ? sits.
_DEFERRED = f"""i.kind = 'item' AND i.status = 'active'
             AND i.defer_until IS NOT NULL AND i.defer_until > ?
             AND NOT {_IN_A_LIST} AND NOT {_IN_A_GROUPING}"""


# A PROJECT'S DEADLINE BINDS EVERYTHING UNDER IT. If the outcome is due today
# then so is every next action that serves it — an action can't be later than
# the thing it is for. So `effective_deadline` is the EARLIEST deadline on the
# walk from the row up through its ancestor projects.
#
# DERIVED, never written: cascading the date onto children would make clearing
# the project's deadline un-doable (which child dates were inherited and which
# were typed?), and `deadline` is the user's own discipline — the app must not
# invent one on a row he set by hand. It also stays out of every availability
# predicate, exactly as a plain deadline does.
# A PROJECT'S TAGS BIND EVERYTHING UNDER IT TOO (2026-08-19, Quentin's
# instruction). @errands on the project is the same statement about each of its
# actions — you do not do them anywhere else — so the contexts a project carries
# are the contexts every active item under it is filtered by: the pool's gates,
# MAP's lens and the chips on a row all read the inherited set.
#
# DERIVED like the deadline, and for the same reason: cascading tokens onto the
# children would make removing one from the project impossible to undo (which of
# a row's tags were typed, and which were inherited?). One walk answers both
# questions, so there is one chain query and one place a cycle is guarded.
#
# ORDER: the row's own tags first, then each ancestor's, deduped. What the item
# says about itself leads, which is what a reader expects of a chip row.
def _inherit_chain(conn):
    return {r['id']: (r['project_id'], r['deadline'], r['tags'])
            for r in conn.execute(
                'SELECT id, project_id, deadline, tags FROM inbox_item')}


def _walk_up(chain, item_id):
    best, tags, seen = None, [], set()
    cur = item_id
    # The seen-set is the cycle guard: update_inbox_item refuses to create one,
    # but a walk that trusts the data is a walk that hangs the server if it ever
    # is wrong.
    while cur is not None and cur not in seen:
        seen.add(cur)
        node = chain.get(cur)
        if node is None:
            break
        parent, deadline, own = node
        if deadline and (best is None or deadline < best):
            best = deadline
        for t in (own or '').split():
            if t not in tags:
                tags.append(t)
        cur = parent
    return best, ' '.join(tags)


def _apply_inherited(conn, rows):
    chain = _inherit_chain(conn)
    for r in rows:
        r['effective_deadline'], r['effective_tags'] = _walk_up(chain, r['id'])
        # The item's DOMAIN, resolved (FILED_DOMAIN_SQL), served under the
        # column's own name: selected under an alias because `i.*` already
        # carries a `domain_id`, and a Row answers a repeated name with the
        # first one.
        if 'filed_domain_id' in r:
            r['domain_id'] = r.pop('filed_domain_id')
    return rows


def get_active_items_all():
    # Every AVAILABLE item, whatever domain it belongs to — the universe the
    # Engage context filter selects from client-side. Predicates are identical
    # to get_active_items_for_domain (status='active', no future defer date);
    # they must stay in lockstep or the review counts stop agreeing.
    today = date_cls.today().isoformat()
    conn = get_conn()
    rows = conn.execute(
        f'''SELECT i.*, {FILED_DOMAIN_SQL} AS filed_domain_id, a.name AS area_name
           FROM inbox_item i LEFT JOIN area a ON a.id = i.area_id
           WHERE {_AVAILABLE}
           ORDER BY i.captured_at DESC''',
        (today,)
    ).fetchall()
    out = _apply_inherited(conn, [dict(r) for r in rows])
    conn.close()
    return out


def get_active_items_for_domain(domain_id):
    # The same rows get_active_items_for_area returns, for every area in the
    # domain at once. Still flat: the client groups by area_id and builds each
    # area's tree from project_id.
    today = date_cls.today().isoformat()
    conn = get_conn()
    rows = conn.execute(
        f'''SELECT i.*, {FILED_DOMAIN_SQL} AS filed_domain_id
           FROM inbox_item i LEFT JOIN area a ON a.id = i.area_id
           WHERE ({FILED_DOMAIN_SQL} = ? OR {FILED_DOMAIN_SQL} IS NULL) AND {_AVAILABLE}
           ORDER BY i.captured_at DESC''',
        (domain_id, today)
    ).fetchall()
    out = _apply_inherited(conn, [dict(r) for r in rows])
    conn.close()
    return out


def items_at_location(location_id, day=None):
    # WHAT IS LIVE AT A PLACE — the question an arrival asks, and the first
    # time the server has been asked it. Until now the location gate has only
    # ever run in app.js (engagePoolGates' locOk, geoDistM against the live
    # fix), and the DISTANCE half stays there: the fix is known on the device
    # and nowhere else. This is the other half — membership, not proximity.
    #
    # Two rules are borrowed rather than restated:
    #   * AVAILABILITY is `_AVAILABLE`, the same fragment get_active_items_all
    #     and the review counts already share. Not a fourth copy.
    #   * BINDING mirrors locOk exactly: an item shows at L when at least one
    #     of its tags is bound to L and none of its tags is bound anywhere
    #     ELSE. locOk demands EVERY bound tag be satisfied, and one fix cannot
    #     satisfy two places, so an item pinned to two locations shows at
    #     neither — here or there.
    #
    # If locOk's rule ever changes, this changes with it. There is no mechanical
    # check tying them together (resolution_test covers day-projecting COLUMNS,
    # which this adds none of), so the pairing rests on these comments and the
    # one in app.js pointing back.
    today = day or date_cls.today().isoformat()
    conn = get_conn()
    binds = {r['tag']: r['location_id'] for r in conn.execute(
        'SELECT tag, location_id FROM tag_location').fetchall()}
    rows = conn.execute(
        f'''SELECT i.*, a.name AS area_name, {FILED_DOMAIN_SQL} AS filed_domain_id
            FROM inbox_item i LEFT JOIN area a ON a.id = i.area_id
            WHERE {_AVAILABLE}
            ORDER BY i.captured_at DESC''',
        (today,)
    ).fetchall()
    # Inherited FIRST, then filtered: a project pinned to a location speaks for
    # its actions, so the gate has to ask the same set of tags every other
    # reader asks. Filtering on the row's own tags left an action under an
    # @office project visible from anywhere.
    out = _apply_inherited(conn, [dict(r) for r in rows])
    out = [r for r in out
           if len({binds[t] for t in (r['effective_tags'] or '').split() if t in binds}
                  ) == 1
           and location_id in {binds[t] for t in (r['effective_tags'] or '').split()
                               if t in binds}]
    conn.close()
    return out


def get_map_items():
    # MAP is the whole inventory in one tree: every triaged item, regardless of
    # whether it is available today. Untriaged rows (status NULL) are still "in"
    # and belong to the inbox, not here. Rows go out flat; the client builds the
    # tree from project_id, same as the NOW list does. A to-do a list or a
    # GROUPING carries is that thing's, never Projects' (2026-12-07, Quentin's
    # report: a plan block's to-dos, moved to groupings, landed on Projects
    # once they left the to-do list).
    conn = get_conn()
    rows = conn.execute(
        f'''SELECT i.*, a.name AS area_name, {FILED_DOMAIN_SQL} AS filed_domain_id,
                  d.name AS domain_name
           FROM inbox_item i
           LEFT JOIN area a ON a.id = i.area_id
           LEFT JOIN domain d ON d.id = {FILED_DOMAIN_SQL}
           WHERE i.status IN ('active', 'waiting', 'on_hold') AND NOT {_IN_A_LIST}
                 AND NOT {_IN_A_GROUPING}
           ORDER BY d.name, a.name, i.id'''
    ).fetchall()
    out = _apply_inherited(conn, [dict(r) for r in rows])
    conn.close()
    return out


# ONE ITEM BY ID, whichever list or lens it is on or off (2026-12-07,
# Quentin's report: a grouping's to-do said "That to-do is gone" — the card
# looked only among the to-do list's rows, which a grouping's leave). The
# same shape the lenses serve, inherited fields included.
def get_inbox_item(id):
    conn = get_conn()
    row = conn.execute(
        f'''SELECT i.*, a.name AS area_name, {FILED_DOMAIN_SQL} AS filed_domain_id
           FROM inbox_item i LEFT JOIN area a ON a.id = i.area_id
           WHERE i.id = ?''', (id,)).fetchone()
    out = _apply_inherited(conn, [dict(row)])[0] if row else None
    conn.close()
    return out


def get_deferred_items():
    # Everything parked on a FUTURE date, so the day view can show what is
    # scheduled to come back on the day you are looking at. Fetched once with
    # no date and filtered client-side, the same way the pool is — walking the
    # calendar then costs no round trip.
    today = date_cls.today().isoformat()
    conn = get_conn()
    rows = conn.execute(
        f'''SELECT i.*, a.name AS area_name, {FILED_DOMAIN_SQL} AS filed_domain_id,
                   p.content AS project_name
            FROM inbox_item i
            LEFT JOIN area a ON a.id = i.area_id
            LEFT JOIN inbox_item p ON p.id = i.project_id
            WHERE {_DEFERRED}
            ORDER BY i.defer_until, i.captured_at''',
        (today,)
    ).fetchall()
    out = _apply_inherited(conn, [dict(r) for r in rows])
    conn.close()
    return out


def push_item_to_tomorrow(id):
    # "not today" as a verb, not a date — the whole point is that parking
    # something costs no decision. Local date, to match the rest of the app.
    tomorrow = (date_cls.today() + timedelta(days=1)).isoformat()
    conn = get_conn()
    conn.execute('UPDATE inbox_item SET defer_until = ?, pushed = pushed + 1 WHERE id = ?',
                 (tomorrow, id))
    conn.commit()
    row = conn.execute('SELECT * FROM inbox_item WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row)


def get_area_projects(area_id):
    conn = get_conn()
    rows = conn.execute(
        '''SELECT * FROM inbox_item
           WHERE kind = 'project' AND area_id = ?
           ORDER BY captured_at ASC''',
        (area_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_all_projects():
    # Every project with its area name and live action count. A zero count is
    # the GTD stall signal — the project has no next action. Projects nest, so
    # an action anywhere in the subtree counts toward every ancestor. A handed-off
    # action ('waiting') still counts: the project is moving, just not by you —
    # chasing it is the waiting-for review step's job, not the stall list's.
    # A future-deferred action counts too: a tickler IS a decided next action,
    # so a project waiting on a date is parked, not stalled.
    conn = get_conn()
    rows = conn.execute(
        '''WITH RECURSIVE tree(root, id) AS (
               SELECT id, id FROM inbox_item WHERE kind = 'project'
               UNION
               SELECT t.root, i.id FROM inbox_item i JOIN tree t ON i.project_id = t.id
           )
           SELECT pr.*, a.name AS area_name,
                  (SELECT COUNT(*) FROM tree t JOIN inbox_item c ON c.id = t.id
                    WHERE t.root = pr.id AND c.status IN ('active', 'waiting')
                      AND c.kind = 'item') AS action_count
           FROM inbox_item pr
           LEFT JOIN area a ON a.id = pr.area_id
           WHERE pr.kind = 'project'
           ORDER BY a.name, pr.captured_at ASC'''
    ).fetchall()
    # Projects nest, so a sub-project inherits its parent's deadline too.
    out = _apply_inherited(conn, [dict(r) for r in rows])
    conn.close()
    return out


def _week_start(d=None):
    d = d or date_cls.today()
    return (d - timedelta(days=d.weekday())).isoformat()


def get_gtd_review(week_start_date=None):
    week = week_start_date or _week_start()
    conn = get_conn()
    row = conn.execute('SELECT * FROM gtd_review WHERE week_start_date = ?', (week,)).fetchone()
    if not row:
        conn.execute('INSERT INTO gtd_review (week_start_date) VALUES (?)', (week,))
        conn.commit()
        row = conn.execute('SELECT * FROM gtd_review WHERE week_start_date = ?', (week,)).fetchone()
    conn.close()
    out = dict(row)
    out['steps'] = json.loads(out['steps'] or '{}')
    return out


# gtd_review.steps IS NO LONGER WRITTEN (2026-08-12): the ticks belong to the
# review's flow_run now, one store for both the fold-out and the runner. The
# column stays as the only copy of what _seed_review_flow migrated from, so a
# bad conversion is recoverable — the same reason time_preset was kept.


def finish_gtd_review(week_start_date, note=''):
    conn = get_conn()
    conn.execute('''UPDATE gtd_review SET completed_at = datetime('now','localtime'), note = ?
                    WHERE week_start_date = ?''', (note, week_start_date))
    conn.commit()
    conn.close()
    return get_gtd_review(week_start_date)


def get_gtd_review_counts():
    # The live numbers the review reads: "in" depth, the someday pile, the
    # waiting-for list, the items that keep getting pushed, and the stalled
    # projects — the check GTD leans on hardest and the one that is impossible
    # to run by hand.
    today = date_cls.today().isoformat()
    conn = get_conn()
    inbox = conn.execute(
        '''SELECT COUNT(*) n FROM inbox_item
           WHERE kind = 'item' AND status IS NULL
             AND (defer_until IS NULL OR defer_until <= ?)''', (today,)).fetchone()['n']
    someday = conn.execute(
        "SELECT COUNT(*) n FROM inbox_item WHERE kind = 'item' AND status = 'on_hold'").fetchone()['n']
    deferred = conn.execute(
        f'''SELECT COUNT(*) n FROM inbox_item i WHERE {_DEFERRED}''',
        (today,)).fetchone()['n']
    # Waiting-for is what the review step of that name has always asked for and
    # never had: the things handed off, with how long they have been out.
    waiting_list = [dict(r) for r in conn.execute(
        '''SELECT i.id, i.content, i.captured_at, a.name AS area_name
           FROM inbox_item i LEFT JOIN area a ON a.id = i.area_id
           WHERE i.status = 'waiting'
           ORDER BY i.captured_at''').fetchall()]
    # Items "not today"-ed repeatedly. Three is the point where it stops being a
    # scheduling accident and starts being information about the item itself.
    pushed_list = [dict(r) for r in conn.execute(
        '''SELECT i.id, i.content, i.pushed, a.name AS area_name
           FROM inbox_item i LEFT JOIN area a ON a.id = i.area_id
           WHERE i.status = 'active' AND i.pushed >= 3
           ORDER BY i.pushed DESC, i.content''').fetchall()]
    # EVERY active project WITH its next actions, and `stalled` DERIVED from it
    # (2026-08-17). The review used to ask two questions — "review your
    # next-action lists" and "every project has a next action" — and answer the
    # second with its own query. They are one question: per project, is there a
    # next action? Deriving the stalled set from the same rows is what keeps the
    # list you read and the verdict you are given from ever disagreeing.
    #
    # ONLY ACTIVE projects. The step says "every ACTIVE project", so anything
    # not active is not being asked the question: a someday/maybe project is not
    # expected to have a next action, and neither is one handed off and waiting.
    # Counting either as stalled was noise in the one check GTD leans on
    # hardest. Predicate otherwise in lockstep with get_all_projects'
    # action_count — waiting AND future-deferred children both count as live,
    # because parked-on-a-date is not stalled, it just isn't startable today.
    # Actions are gathered over the whole SUBTREE, so a project whose only live
    # work sits in a sub-project is not stalled either.
    project_rows = [dict(r) for r in conn.execute(
        '''SELECT pr.id, pr.content, a.name AS area_name FROM inbox_item pr
           LEFT JOIN area a ON a.id = pr.area_id
           WHERE pr.kind = 'project' AND COALESCE(pr.status, 'active') = 'active'
           ORDER BY a.name, pr.content''').fetchall()]
    action_rows = conn.execute(
        '''WITH RECURSIVE tree(root, id) AS (
               SELECT id, id FROM inbox_item WHERE kind = 'project'
               UNION
               SELECT t.root, i.id FROM inbox_item i JOIN tree t ON i.project_id = t.id
           )
           SELECT t.root AS root_id, c.id, c.content, c.status, c.defer_until,
                  c.deadline, c.pushed
           FROM tree t JOIN inbox_item c ON c.id = t.id
           WHERE c.kind = 'item' AND c.status IN ('active', 'waiting')
           ORDER BY c.content''').fetchall()
    by_project = {}
    for r in action_rows:
        by_project.setdefault(r['root_id'], []).append(
            {k: r[k] for k in ('id', 'content', 'status', 'defer_until', 'deadline', 'pushed')})
    for p in project_rows:
        p['actions'] = by_project.get(p['id'], [])
    stalled = [{'id': p['id'], 'content': p['content'], 'area_name': p['area_name']}
               for p in project_rows if not p['actions']]
    projects = conn.execute(
        "SELECT COUNT(*) n FROM inbox_item WHERE kind = 'project'").fetchone()['n']
    conn.close()
    return {'inbox': inbox, 'someday': someday, 'deferred': deferred,
            'projects': projects, 'stalled': stalled,
            'project_list': project_rows,
            'waiting': len(waiting_list), 'waiting_list': waiting_list,
            'pushed_list': pushed_list}


def create_project(content, area_id=None, domain_id=None):
    f = filing_updates(area_id, domain_id)
    conn = get_conn()
    cur = conn.execute(
        '''INSERT INTO inbox_item (content, status, area_id, domain_id, kind)
           VALUES (?, 'active', ?, ?, 'project')''',
        (content, f['area_id'], f['domain_id'])
    )
    row_id = cur.lastrowid
    conn.commit()
    row = conn.execute('SELECT * FROM inbox_item WHERE id = ?', (row_id,)).fetchone()
    conn.close()
    return dict(row)


def delete_project(id):
    # Children move up one level: under the deleted project's own parent, or
    # loose in the same area when there isn't one.
    conn = get_conn()
    conn.execute('''UPDATE inbox_item
                    SET project_id = (SELECT project_id FROM inbox_item WHERE id = ?)
                    WHERE project_id = ?''', (id, id))
    conn.execute("DELETE FROM inbox_item WHERE id = ? AND kind = 'project'", (id,))
    conn.commit()
    conn.close()


def create_inbox_item(content, status=None, area_id=None, project_id=None, tags=None,
                      domain_id=None, list_id=None, capture_key=None):
    # Bare capture (no status/area) is still the default — that is "in".
    # The next-actions prompt bar passes status='active' plus an area or a
    # domain to write straight onto a list, skipping the inbox. Neither is
    # required: an unfiled action is in every domain's pool.
    # A to-do added IN A LIST (the Lists page's add row) is an active action.
    f = filing_updates(area_id, domain_id)
    conn = get_conn()
    if list_id is not None:
        err = _list_error(conn, list_id)
        if err:
            conn.close()
            raise ValueError(err)
        status, project_id = 'active', None
    # A WRITE WHOSE ANSWER WAS LOST IS SENT AGAIN WITH THE SAME KEY, and gets
    # the row it already made (2026-12-07). A capture that timed out had often
    # landed: the bar put the text back and Enter sent it twice, and the
    # hotkey fell through from the bridge to the server and posted it twice.
    # The unique index settles two arriving at once.
    def keyed():
        row = conn.execute('SELECT * FROM inbox_item WHERE capture_key = ?',
                           (capture_key,)).fetchone()
        return dict(row) if row else None
    if capture_key:
        found = keyed()
        if found:
            conn.close()
            return found
    try:
        cur = conn.execute('INSERT INTO inbox_item (content, status, area_id, domain_id, tags, list_id, capture_key) '
                           'VALUES (?, ?, ?, ?, ?, ?, ?)',
                           (content, status, f['area_id'], f['domain_id'], tags or '', list_id,
                            capture_key or None))
    except sqlite3.IntegrityError:
        conn.rollback()
        found = keyed() if capture_key else None
        conn.close()
        if found:
            return found
        raise
    row_id = cur.lastrowid
    conn.commit()
    row = conn.execute('SELECT * FROM inbox_item WHERE id = ?', (row_id,)).fetchone()
    conn.close()
    # Filing at capture time goes through the same path as filing later, so the
    # parent still becomes a project and area still follows it.
    if project_id is not None:
        return update_inbox_item(row_id, project_id=project_id)
    return dict(row)


def delete_inbox_item(id):
    # Children of a completed/deleted project move up one level instead of
    # dangling against a missing parent.
    conn = get_conn()
    conn.execute('''UPDATE inbox_item
                    SET project_id = (SELECT project_id FROM inbox_item WHERE id = ?)
                    WHERE project_id = ?''', (id, id))
    # Chains splice the same way: whatever waited on this row now waits on
    # whatever THIS row waited on (or nothing) — completing [2] out of order
    # from MAP re-links [3] to [1] rather than silently unblocking it.
    conn.execute('''UPDATE inbox_item
                    SET after_id = (SELECT after_id FROM inbox_item WHERE id = ?)
                    WHERE after_id = ?''', (id, id))
    conn.execute('DELETE FROM inbox_item WHERE id = ?', (id,))
    conn.execute('DELETE FROM engage_placement WHERE item_id = ?', (id,))
    _plan_edit_lines(conn, id, day_plan.strike_line)
    conn.commit()
    conn.close()


def get_inbox_snapshot(id):
    # Everything a delete would destroy: the row, the children it would splice
    # up a level, and its day placements. Undo replays this verbatim.
    conn = get_conn()
    row = conn.execute('SELECT * FROM inbox_item WHERE id = ?', (id,)).fetchone()
    if not row:
        conn.close()
        return None
    kids = [r['id'] for r in conn.execute(
        'SELECT id FROM inbox_item WHERE project_id = ?', (id,)).fetchall()]
    places = [dict(r) for r in conn.execute(
        'SELECT date, minute, anchor FROM engage_placement WHERE item_id = ?', (id,)).fetchall()]
    # Chain successors: delete splices them past this row, so undo has to
    # re-point them back at it.
    chain = [r['id'] for r in conn.execute(
        'SELECT id FROM inbox_item WHERE after_id = ?', (id,)).fetchall()]
    # The groupings carrying it: a clarify exit takes it out of them.
    groups = [dict(r) for r in conn.execute(
        'SELECT group_id, position FROM block_group_task WHERE item_id = ?', (id,)).fetchall()]
    conn.close()
    return {'row': dict(row), 'children': kids, 'placements': places, 'chain': chain,
            'groups': groups}


def restore_inbox_item(snap):
    # Re-insert with the ORIGINAL id: everything that referenced this item
    # (children, placements, recurring links) stays coherent.
    row = dict(snap.get('row') or {})
    if not row.get('id'):
        return None
    conn = get_conn()
    cols = [r['name'] for r in conn.execute('PRAGMA table_info(inbox_item)').fetchall()]
    keep = [c for c in cols if c in row]
    conn.execute(
        f"INSERT OR REPLACE INTO inbox_item ({', '.join(keep)}) VALUES ({', '.join('?' * len(keep))})",
        [row[c] for c in keep])
    for kid in snap.get('children') or []:
        conn.execute('UPDATE inbox_item SET project_id = ? WHERE id = ?', (row['id'], kid))
    # Verbatim means placements added AFTER the snapshot (a clarify that
    # scheduled a time) go away too, not just the snapshotted ones coming back.
    conn.execute('DELETE FROM engage_placement WHERE item_id = ?', (row['id'],))
    for p in snap.get('placements') or []:
        conn.execute('INSERT OR REPLACE INTO engage_placement (date, item_id, minute, anchor) VALUES (?, ?, ?, ?)',
                     (p['date'], row['id'], p['minute'], p.get('anchor')))
    for cid in snap.get('chain') or []:
        conn.execute('UPDATE inbox_item SET after_id = ? WHERE id = ?', (row['id'], cid))
    # Verbatim here too, where the snapshot says (one taken before groupings
    # were in it leaves them alone): a grouping still standing gets it back.
    if 'groups' in snap:
        conn.execute('DELETE FROM block_group_task WHERE item_id = ?', (row['id'],))
        for g in snap['groups'] or []:
            conn.execute('INSERT OR IGNORE INTO block_group_task (group_id, item_id, position) '
                         'SELECT id, ?, ? FROM block_group WHERE id = ?',
                         (row['id'], g.get('position') or 0, g['group_id']))
    _plan_edit_lines(conn, row['id'], day_plan.unstrike_line)
    conn.commit()
    out = conn.execute('SELECT * FROM inbox_item WHERE id = ?', (row['id'],)).fetchone()
    conn.close()
    return dict(out)


def restore_routine_item(row):
    conn = get_conn()
    conn.execute('''INSERT OR REPLACE INTO routine_item (id, area_id, content, position, done_date)
                    VALUES (?, ?, ?, ?, ?)''',
                 (row['id'], row['area_id'], row['content'], row.get('position', 0),
                  row.get('done_date')))
    conn.commit()
    out = conn.execute('SELECT * FROM routine_item WHERE id = ?', (row['id'],)).fetchone()
    conn.close()
    return dict(out) if out else None


def get_engage_placements(date):
    conn = get_conn()
    rows = conn.execute('SELECT * FROM engage_placement WHERE date = ? ORDER BY minute',
                        (date,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_engage_placements_from(date):
    # Every placement on/after a date — the pool's "already scheduled" test.
    # An item placed on a future day is committed and leaves "Not scheduled"
    # on all days before it; a placement whose day has PASSED is deliberately
    # not included, so an unfinished item surfaces in the pool again.
    conn = get_conn()
    rows = conn.execute('SELECT * FROM engage_placement WHERE date >= ? ORDER BY date, minute',
                        (date,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# THE TASKS ON A CALENDAR OCCURRENCE (2026-10-08, Quentin's design "Calendar
# Tasks" 7a): what is placed on each day of a range, with the action's own
# words, so the week can count and list what sits at a block's or event's
# start without a second read per item. Only live actions: a completed one is
# deleted, and a parked one is not a task on that day any more.
def get_placed_tasks(frm, to):
    conn = get_conn()
    rows = conn.execute(
        """SELECT p.date, p.minute, p.anchor, i.id, i.content
             FROM engage_placement p JOIN inbox_item i ON i.id = p.item_id
            WHERE p.date >= ? AND p.date <= ? AND i.status = 'active'
            ORDER BY p.date, p.minute, i.id""", (frm, to)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def set_engage_placement(date, item_id, minute, anchor=None):
    conn = get_conn()
    conn.execute('INSERT OR REPLACE INTO engage_placement (date, item_id, minute, anchor) VALUES (?, ?, ?, ?)',
                 (date, item_id, minute, anchor or None))
    _plan_placed(conn, date, item_id)
    conn.commit()
    conn.close()


def delete_engage_placement(date, item_id):
    conn = get_conn()
    conn.execute('DELETE FROM engage_placement WHERE date = ? AND item_id = ?', (date, item_id))
    _plan_unplaced(conn, date, item_id)
    conn.commit()
    conn.close()


# ── OCCASIONS ────────────────────────────────────────────────────
#
# "Every time I meet this guy I have to do X and Y." The occasion holds the
# TEMPLATE actions; a calendar event whose summary contains `match_text`
# (case-insensitively) mints copies of them onto that day, placed at the
# event's start.
#
# Template rows are inbox_item rows with status 'occasion' — see the migration
# note on inbox_item.occasion_id. Keeping them in inbox_item is what lets the
# clarify sheet author them: a template carries an area, a project, tags and
# notes because it IS an item, not a parallel little schema that would drift.

_OCC_COPIED = ('content', 'area_id', 'domain_id', 'project_id', 'tags', 'notes')


def get_occasions():
    conn = get_conn()
    occs = [dict(r) for r in conn.execute(
        'SELECT * FROM occasion ORDER BY active DESC, name').fetchall()]
    for o in occs:
        o['items'] = [dict(r) for r in conn.execute(
            """SELECT * FROM inbox_item
               WHERE occasion_id = ? AND status = 'occasion' ORDER BY id""",
            (o['id'],)).fetchall()]
    conn.close()
    return occs


def get_occasion(id):
    conn = get_conn()
    row = conn.execute('SELECT * FROM occasion WHERE id = ?', (id,)).fetchone()
    if row is None:
        conn.close()
        return None
    occ = dict(row)
    occ['items'] = [dict(r) for r in conn.execute(
        """SELECT * FROM inbox_item
           WHERE occasion_id = ? AND status = 'occasion' ORDER BY id""",
        (id,)).fetchall()]
    conn.close()
    return occ


def create_occasion(name, match_text):
    conn = get_conn()
    cur = conn.execute('INSERT INTO occasion (name, match_text) VALUES (?, ?)',
                       (name, match_text))
    new_id = cur.lastrowid
    conn.commit()
    conn.close()
    return get_occasion(new_id)


def update_occasion(id, name=_UNSET, match_text=_UNSET, active=_UNSET):
    conn = get_conn()
    if name is not _UNSET:
        conn.execute('UPDATE occasion SET name = ? WHERE id = ?', (name, id))
    if match_text is not _UNSET:
        conn.execute('UPDATE occasion SET match_text = ? WHERE id = ?', (match_text, id))
    if active is not _UNSET:
        conn.execute('UPDATE occasion SET active = ? WHERE id = ?', (1 if active else 0, id))
    conn.commit()
    conn.close()
    return get_occasion(id)


def delete_occasion(id):
    # The templates go with it — they are the occasion's own rows and belong to
    # nothing else. Already-minted actions are ordinary items and STAY: they are
    # on a day you may have already started, and deleting the rule is not a
    # statement about work that has already landed.
    conn = get_conn()
    tpl = [r['id'] for r in conn.execute(
        """SELECT id FROM inbox_item
           WHERE occasion_id = ? AND status = 'occasion'""", (id,)).fetchall()]
    for t in tpl:
        conn.execute('DELETE FROM occasion_mint WHERE template_id = ?', (t,))
        conn.execute('DELETE FROM inbox_item WHERE id = ?', (t,))
    conn.execute('DELETE FROM occasion WHERE id = ?', (id,))
    conn.commit()
    conn.close()


def add_occasion_item(occasion_id, content, area_id=None, project_id=None,
                      tags='', notes='', domain_id=None):
    f = filing_updates(area_id, domain_id)
    conn = get_conn()
    cur = conn.execute(
        """INSERT INTO inbox_item (content, status, kind, area_id, domain_id, project_id,
                                   tags, notes, occasion_id)
           VALUES (?, 'occasion', 'item', ?, ?, ?, ?, ?, ?)""",
        (content, f['area_id'], f['domain_id'], project_id, tags, notes, occasion_id))
    new_id = cur.lastrowid
    conn.commit()
    row = conn.execute('SELECT * FROM inbox_item WHERE id = ?', (new_id,)).fetchone()
    conn.close()
    return dict(row)


def delete_occasion_item(item_id):
    conn = get_conn()
    conn.execute('DELETE FROM occasion_mint WHERE template_id = ?', (item_id,))
    conn.execute("DELETE FROM inbox_item WHERE id = ? AND status = 'occasion'", (item_id,))
    conn.commit()
    conn.close()


# The reconciliation the mint comment always claimed: "an event that moved to
# another day takes its actions with it". The ledger was insert-only, so it did
# not — the old day kept orphaned actions and the new day minted a SECOND set,
# and the prep for one meeting existed twice.
#
# Only what is still OUTSTANDING is retracted. A mint whose item is already
# gone was completed or deleted by hand, and its ledger row stays exactly where
# it is: that row is what stops a finished action being minted again. A mint
# still sitting in the pool for an event that is no longer on the day is work
# that was never owed, so it goes — ledger row included, so the event coming
# back mints it afresh.
def _retract_stale_mints(conn, day):
    summaries = [(r['summary'] or '').lower() for r in conn.execute(
        """SELECT e.summary FROM gcal_event e
           JOIN calendar_source c ON e.source_id = c.id
           WHERE c.active = 1 AND substr(e.start, 1, 10) = ?""", (day,)).fetchall()]
    rows = conn.execute(
        """SELECT m.template_id, m.item_id, o.match_text
           FROM occasion_mint m
           JOIN inbox_item t ON t.id = m.template_id
           JOIN occasion o ON o.id = t.occasion_id
           WHERE m.date = ?""", (day,)).fetchall()
    for m in rows:
        needle = (m['match_text'] or '').strip().lower()
        if needle and any(needle in s for s in summaries):
            continue                       # still on the day; nothing to do
        live = conn.execute('SELECT 1 FROM inbox_item WHERE id = ?',
                            (m['item_id'],)).fetchone()
        if not live:
            continue                       # already finished — the ledger stands
        conn.execute('DELETE FROM engage_placement WHERE item_id = ?', (m['item_id'],))
        conn.execute('DELETE FROM inbox_item WHERE id = ?', (m['item_id'],))
        conn.execute('DELETE FROM occasion_mint WHERE date = ? AND template_id = ?',
                     (day, m['template_id']))


def mint_occasions(day):
    # Idempotent, and TODAY-FORWARD only: a past day is what it was, and minting
    # into it would invent work that never existed (the same rule the daybook
    # keeps). Runs off the day's calendar mirror, so an event that moved to
    # another day takes its actions with it — that is the entire reason this is
    # anchored to the event rather than to a weekday.
    today = date_cls.today().isoformat()
    if day < today:
        return
    conn = get_conn()
    # Committed here on purpose: the no-events path below returns early, and an
    # uncommitted retraction would be rolled back by the close — which is
    # exactly the case that matters, a day whose event has GONE.
    _retract_stale_mints(conn, day)
    conn.commit()
    # Same JOIN get_gcal_events uses: an event on a calendar you switched OFF is
    # not on your day, so it may not bring actions onto it either.
    events = [dict(r) for r in conn.execute(
        """SELECT e.uid, e.summary, e.start FROM gcal_event e
           JOIN calendar_source c ON e.source_id = c.id
           WHERE c.active = 1 AND substr(e.start, 1, 10) = ?
           ORDER BY e.start""",
        (day,)).fetchall()]
    if not events:
        conn.close()
        return
    occs = [dict(r) for r in conn.execute(
        'SELECT * FROM occasion WHERE active = 1').fetchall()]
    for o in occs:
        needle = (o['match_text'] or '').strip().lower()
        if not needle:
            continue
        hit = next((e for e in events if needle in (e['summary'] or '').lower()), None)
        if hit is None:
            continue
        # The EARLIEST matching event of the day decides the slot: two bookings
        # of the same occasion on one day are still one set of actions.
        minute = 0
        if 'T' in (hit['start'] or ''):
            try:
                minute = _hhmm_to_min(hit['start'].split('T')[1][:5])
            except Exception:
                minute = 0
        for t in conn.execute(
                """SELECT * FROM inbox_item
                   WHERE occasion_id = ? AND status = 'occasion' ORDER BY id""",
                (o['id'],)).fetchall():
            done = conn.execute(
                'SELECT 1 FROM occasion_mint WHERE date = ? AND template_id = ?',
                (day, t['id'])).fetchone()
            if done:
                continue
            # FILING UNDER A PROJECT ADOPTS ITS AREA, unconditionally — the
            # inventory's rule, and a raw INSERT was the one path that skipped
            # it, minting children into a split no interactive path can create.
            area_id, domain_id = t['area_id'], t['domain_id']
            if t['project_id']:
                parent = conn.execute('SELECT area_id, domain_id FROM inbox_item WHERE id = ?',
                                      (t['project_id'],)).fetchone()
                if parent:
                    area_id, domain_id = parent['area_id'], parent['domain_id']
            # A mint for a FUTURE day is deferred to it. Without this, walking
            # the timeline to Friday put Friday's prep in TODAY's pool, MAP and
            # review counts — the pool's availability predicate reads
            # defer_until and knows nothing about placements.
            cur = conn.execute(
                """INSERT INTO inbox_item (content, status, kind, area_id, domain_id,
                                           project_id, tags, notes, occasion_id, defer_until)
                   VALUES (?, 'active', 'item', ?, ?, ?, ?, ?, ?, ?)""",
                (t['content'], area_id, domain_id, t['project_id'], t['tags'], t['notes'],
                 o['id'], day if day > today else None))
            item_id = cur.lastrowid
            conn.execute(
                'INSERT OR REPLACE INTO engage_placement (date, item_id, minute, anchor) VALUES (?, ?, ?, ?)',
                (day, item_id, minute, f"{hit['uid']}|{hit['start']}"))
            conn.execute(
                'INSERT INTO occasion_mint (date, template_id, item_id) VALUES (?, ?, ?)',
                (day, t['id'], item_id))
    conn.commit()
    conn.close()


def _hhmm_to_min(t):
    h, m = t.split(':')
    return int(h) * 60 + int(m)


# THE ONE BLOCK RESOLUTION (2026-08-17). "Which blocks are in force on date D,
# and when" was answered in six places that disagreed: get_engage_day wrapped a
# past-midnight block and added yesterday's continuation at -1440, while
# app.js's detectCurrentStandardBlock compared 'HH:MM' strings with no wrap and
# never looked at yesterday — so a 22:00–01:00 block matched at NEITHER 23:00
# ('23:00' < '01:00' is false) NOR 00:30 (wrong weekday), and the DOMAIN IN
# FORCE was wrong for the block's whole span.
#
# Segments are in semantic minutes: a continuation from the previous day starts
# negative, and an overnight block ends past 1440. Overrides are applied here,
# cancellations dropped here, and nothing downstream re-decides any of it.
# with_cancelled is for the surface that has to STRIKE THROUGH what you called
# off (the timeline) rather than merely not run it. Same resolution, same
# rules, one extra row kind — a second function would be a second answer.
def block_segments_for(date_str, with_cancelled=False, plan=True):
    day = date_cls.fromisoformat(date_str)
    conn = get_conn()
    apply_due_block_pendings(conn)
    out = []
    # Every block, filtered in PYTHON rather than by `day_of_week = ?` in SQL:
    # a block scheduled to MOVE to another weekday has to appear on the new day
    # from its date and stop appearing on the old one, and a WHERE clause reads
    # the block as it is today. Same reason `active` is checked below rather
    # than in the query — a pause dated forward is not a pause yet.
    blocks = [dict(r) for r in conn.execute('SELECT * FROM recurring_block').fetchall()]
    revisions = _revisions_by_row(conn, 'block')

    def add(day_dow, on_date, offset):
        for raw in blocks:
            # Resolved against the date the block STARTS on, which for the
            # overnight tail below is yesterday — last night ran under
            # yesterday's rules, whatever changes today.
            b = row_as_of(raw, revisions.get(raw['id'], ()), on_date)
            if not b or falsy(b['active']) or int(b['day_of_week']) != day_dow:
                continue
            ov = conn.execute('SELECT * FROM block_override WHERE block_id = ? AND date = ?',
                              (b['id'], on_date)).fetchone()
            cancelled = bool(ov and ov['cancelled'] == 1)
            if cancelled and not with_cancelled:
                continue
            start_t = ov['start_time'] if ov and ov['start_time'] else b['start_time']
            end_t = ov['end_time'] if ov and ov['end_time'] else b['end_time']
            start = _hhmm_to_min(start_t) + offset
            end = _hhmm_to_min(end_t) + (1440 if end_t < start_t else 0) + offset
            if end <= 0:
                continue
            out.append({'block_id': b['id'], 'area_id': b['area_id'],
                        'domain_id': b.get('domain_id'), 'label': b['label'],
                        'start': start, 'end': end, 'date': on_date,
                        'overridden': bool(ov), 'cancelled': cancelled,
                        # Presentation, resolved the same way as the times: a
                        # dated change to a colour or a place has to travel
                        # with the day it belongs to, not be joined on later.
                        'color': b['color'], 'location_id': b['location_id'],
                        'description': b.get('description') or '',
                        'priority': b.get('priority'),
                        'scheduled_change': any(r['effective_date'] <= on_date
                                                for r in revisions.get(raw['id'], ()))})

    # The LOCAL half: blocks that exist on one date only. Already the day's own
    # statement, so no override and no revision applies to them — moving one
    # moves the row. `block_id` is None on purpose: nothing keyed by a weekly
    # block (an override, a hide, the Block Editor) may match one.
    def add_day_blocks(on_date, offset):
        for r in conn.execute('SELECT * FROM day_block WHERE date = ?', (on_date,)):
            start, end = r['start_min'] + offset, r['end_min'] + offset
            if end <= 0:
                continue
            out.append({'block_id': None, 'day_block_id': r['id'], 'area_id': r['area_id'],
                        'group_id': r['group_id'],
                        'domain_id': r['domain_id'], 'label': r['label'],
                        'start': start, 'end': end, 'date': on_date,
                        'overridden': False, 'cancelled': False,
                        'color': r['color'], 'location_id': r['location_id'],
                        'description': r['description'] or '', 'priority': None,
                        'scheduled_change': False})

    yday = (day - timedelta(days=1)).isoformat()
    add(day.weekday(), date_str, 0)
    add((day.weekday() - 1) % 7, yday, -1440)
    add_day_blocks(date_str, 0)
    add_day_blocks(yday, -1440)
    # A DAY'S PLAN REPLACES THAT DAY'S BLOCKS (2026-11-20, Quentin's design
    # "Calendar To-dos" 9a, reversing 2026-10-28's "a plan takes only the
    # hours it names"): on a date with a plan, the week's blocks and the
    # one-offs that START on it are not in force at all, and last night's
    # tail of a planned yesterday is that plan's, not the week's.
    # `plan=False` is the day as it would be with no plan — what the calendar
    # shows beside a plan while it is being written (`beneath`), and nothing
    # else: it is never the day in force.
    if plan:
        planned = _planned_dates(conn, (date_str, yday))
        out = [s for s in out if s['date'] not in planned]
        out += _plan_segments(conn, date_str, 0)
        out += _plan_segments(conn, yday, -1440)
    conn.close()
    out = [s for s in _under_day_blocks(out) if not s.get('crossed')]
    out.sort(key=lambda r: r['start'])
    return out


# A BLOCK FOR ONE DATE TAKES ITS HOURS FROM THE WEEK (2026-10-05, Quentin's
# instruction: the one-offs must not intersect the weeklys). A one-off is the
# day's own statement about those hours, so a weekly block it overlaps is in
# force only around it — trimmed here, in the one resolution, so the calendar,
# Engage, the NOW panel and the domain in force all get the same answer. Only
# the DAY is touched: the weekly row and its overrides are untouched, and
# deleting the one-off gives the hours straight back. A sliver under 5 minutes
# is dropped rather than drawn. A trimmed piece keeps its block_id (its
# menu still acts on that weekly block for the day) and says `trimmed`.
#
# A DAY'S PLAN IS ONE LAYER HIGHER (2026-10-28, Quentin's instruction: a plan
# takes only the hours it covers). It trims the one-offs AND the week the same
# way, and nothing trims it — it is the latest thing said about those hours.
def _layer(s):
    return 2 if s.get('plan_date') else 1 if s.get('day_block_id') else 0


def _under_day_blocks(segs):
    if not any(_layer(s) for s in segs):
        return segs
    out = []
    for s in segs:
        cuts = [(c['start'], c['end']) for c in segs if _layer(c) > _layer(s)]
        if not cuts or s['cancelled']:
            out.append(s)
            continue
        pieces = [(s['start'], s['end'])]
        for a, b in cuts:
            nxt = []
            for x, y in pieces:
                if b <= x or a >= y:
                    nxt.append((x, y))
                    continue
                nxt += [p for p in ((x, min(y, a)), (max(x, b), y)) if p[1] - p[0] >= 5]
            pieces = nxt
        for x, y in pieces:
            out.append(s if (x, y) == (s['start'], s['end'])
                       else dict(s, start=x, end=y, trimmed=True))
    return out


# ── A day's plan (the day_plan table): read as text, drawn as blocks ──

# The dates whose plan REPLACES the day (`day_plan.replaces`); a plan
# without it only takes the hours it names (_under_day_blocks, layer 2).
def _planned_dates(conn, dates):
    marks = ', '.join('?' * len(dates))
    return {r['date'] for r in conn.execute(
        f'SELECT date FROM day_plan WHERE replaces = 1 AND date IN ({marks})', tuple(dates))}


# THE COLOUR OF A NAME (2026-11-20, Quentin's design "Calendar To-dos": a plan
# category and an @ frame's name). Ignore @ # :, split into words, skip the
# filler ones; a name whose word is in a block category or an area's name
# wears that colour, else one in a calendar's name, else a pastel of its own
# from a hash of it, so the same name is the same colour every day. No
# category at all is neutral grey. An exact name wins over a shared word.
PLAN_NO_CATEGORY = '#8c9298'
NAME_STOP_WORDS = {'the', 'of', 'and', 'a', 'an', 'to', 'at', 'on', 'for', 'in', 'schedule', 'events'}


def _name_words(s):
    return {w for w in re.split(r'[^a-z0-9]+', re.sub(r'[@#:]', ' ', (s or '').lower()))
            if len(w) > 1 and w not in NAME_STOP_WORDS}


# djb2 over the lowercased name, the hue its remainder, at hsl(h, 45%, 62%).
def _hash_color(key):
    x = 5381
    for ch in key.lower():
        x = ((x * 33) ^ ord(ch)) & 0xffffffff
    h, s, light = x % 360, 0.45, 0.62
    a = s * min(light, 1 - light)

    def f(n):
        k = (n + h / 30) % 12
        return round((light - a * max(-1, min(k - 3, 9 - k, 1))) * 255)
    return '#%02x%02x%02x' % (f(0), f(8), f(4))


def _name_color(groups, name):
    key = re.sub(r'[@#:]', '', name or '').strip()
    if not key:
        return PLAN_NO_CATEGORY
    words = _name_words(key)
    for group in groups:
        for n, c in group:
            if n.strip().lower() == key.lower() and c:
                return c
        for n, c in group:
            if c and words & _name_words(n):
                return c
    return _hash_color(key)


def _plan_names(conn):
    areas = {r['name'].strip().lower(): (r['id'], r['domain_id']) for r in conn.execute(
        'SELECT id, name, domain_id FROM area WHERE active = 1 ORDER BY id DESC')}
    places = {r['name'].strip().lower(): r['id'] for r in conn.execute(
        'SELECT id, name FROM location ORDER BY id DESC')}
    # A BLOCK CATEGORY IS ITS LABEL, and an area's colour is its blocks': the
    # first group. The calendars are the second.
    first = [(r['label'], r['color']) for r in conn.execute(
        'SELECT label, color FROM recurring_block UNION ALL SELECT label, color FROM day_block')]
    first += [(r['name'], r['color']) for r in conn.execute(
        'SELECT a.name, b.color FROM area a JOIN recurring_block b ON b.area_id = a.id '
        'WHERE a.active = 1 ORDER BY b.id')]
    cals = [(r['name'], r['color']) for r in conn.execute(
        'SELECT name, color FROM calendar_source WHERE active = 1 ORDER BY id')]
    return areas, places, (first, cals)


def _plan_tasks(it):
    return [{'id': t['id'], 'text': t['text'], 'struck': t['struck'], 'line': t['line']} for t in it['tasks']]


# One plan line as a block, its nested lines inside it (`kids`, to any
# depth, the crossed-out ones left out) and its tasks with it.
def _plan_block(names, it, offset):
    areas, places, groups = names
    area_id, domain_id = areas.get(it['cat'].lower(), (None, None)) if it['cat'] else (None, None)
    loc_id = places.get(it['loc'].lower()) if it['loc'] else None
    label = day_plan.label_of(it)
    if it['loc'] and not loc_id:
        label += f" @ {it['loc']}"       # a place with no location row stays words
    return {'label': label, 'title': it['title'], 'start': it['start'] + offset,
            'end': it['end'] + offset, 'color': _name_color(groups, it['cat']),
            'area_id': area_id, 'domain_id': domain_id, 'location_id': loc_id,
            'notes': it['notes'], 'tasks': _plan_tasks(it), 'category': it['cat'],
            'line': it['line'], 'gate': it['gate'],
            'kids': [_plan_block(names, k, offset) for k in it['kids'] if not k['struck']]}


# The plan's blocks, shaped like every other segment so each surface that
# draws a day draws them. `block_id` and `day_block_id` are None on purpose —
# nothing weekly or one-off may match one; the plan's TEXT is its only editor.
# A nested block rides inside its parent (`kids`) rather than as a segment of
# its own, so a day's segments still never overlap.
# A CROSSED-OUT block (`~~ … ~~`, day_plan.py) comes back `crossed`: it still
# trims what is under it and covers the events it overlaps, and
# block_segments_for drops it after trimming, so its hours draw empty. A
# crossed-out child of a block still drawn is a crossed segment of its own.
def _plan_segments(conn, on_date, offset):
    row = conn.execute('SELECT body FROM day_plan WHERE date = ?', (on_date,)).fetchone()
    if not row:
        return []
    names = _plan_names(conn)
    out = []
    for i, it in enumerate(day_plan.parse(row['body'])['items']):
        seg = _plan_block(names, it, offset)
        if seg['end'] <= 0:
            continue
        seg.update({'block_id': None, 'day_block_id': None, 'plan_date': on_date,
                    'plan_index': i, 'date': on_date, 'overridden': False,
                    'cancelled': False, 'description': '', 'priority': None,
                    'scheduled_change': False, 'crossed': it['struck']})
        out.append(seg)
        if not it['struck']:
            for k, parent in day_plan.walk(it['kids'], it):
                if k['struck'] and not parent['struck'] and k['end'] + offset > 0:
                    out.append(dict(seg, **dict(_plan_block(names, k, offset), kids=[]), crossed=True))
    return out


# Every plan from `ymd` on whose text holds a `!!` (a strict photo gate may):
# [(date, body)], read by qr_judge.strict_gates_standing.
def day_plans_with_strict(ymd):
    conn = get_conn()
    rows = conn.execute("SELECT date, body FROM day_plan WHERE date >= ? AND body LIKE '%!!%' "
                        'ORDER BY date', (ymd,)).fetchall()
    conn.close()
    return [(r['date'], r['body']) for r in rows]


# The plan as its sheet and the calendar read it: the text, what could not be
# read, and its @ frames — each with its colour (the name rule) and tasks.
def get_day_plan(ymd):
    conn = get_conn()
    row = conn.execute('SELECT body, replaces FROM day_plan WHERE date = ?', (ymd,)).fetchone()
    body = row['body'] if row else ''
    replaces = bool(row and row['replaces'])
    P = day_plan.parse(body)
    groups = _plan_names(conn)[2] if P['frames'] else None
    conn.close()
    return {'date': ymd, 'body': body, 'replaces': replaces, 'skipped': P['skipped'],
            'frames': [{'start': f['start'], 'end': f['end'], 'label': f['label'],
                        'line': f['line'], 'color': _name_color(groups, f['label']),
                        'tasks': _plan_tasks(f)} for f in P['frames']]}


# AN EMPTY DAY'S PLAN OFFERS ANOTHER AS A START (2026-11-28, Quentin's
# instruction): the same weekday a week back, else the latest plan written
# before this date. Only day_plan.template of it — its blocks and frames,
# no tasks, gates or crossed-out lines. An offer, never written: nothing
# changes until the sheet's "Use it" puts the text in the field.
def plan_suggestion(ymd):
    conn = get_conn()
    week = (date_cls.fromisoformat(ymd) - timedelta(days=7)).isoformat()
    rows = [('week', conn.execute("SELECT date, body FROM day_plan WHERE date = ? AND TRIM(body) != ''",
                                  (week,)).fetchone()),
            ('latest', conn.execute("SELECT date, body FROM day_plan WHERE date < ? AND TRIM(body) != '' "
                                    'ORDER BY date DESC LIMIT 1', (ymd,)).fetchone())]
    conn.close()
    for why, row in rows:
        body = row and day_plan.template(row['body'])
        if body and body.strip():
            return {'date': row['date'], 'body': body, 'why': why}
    return None


# Blank text is no plan: the row goes, and the day's blocks come back. Every
# save keeps the plan's tasks and the to-do items agreeing (_plan_sync), so
# what comes back may differ from what was sent — ids written in, a task done
# elsewhere crossed out, a task placed on the day written under its line —
# and `complete` names the items a crossed-out line still has: the route
# finishes those through the one completion door (a sheet's tick first).
# `base` is the text the writer started from; None means the stored text.
# `guard(stored, merged)` is asked of the text the save would store (the
# photo gates' lock, qr_judge.plan_lock_refusal): a refusal writes nothing —
# no item minted, no placement moved — and comes back as `refused`.
def set_day_plan(ymd, body, base=None, guard=None, nest=False):
    conn = get_conn()
    row = conn.execute('SELECT body FROM day_plan WHERE date = ?', (ymd,)).fetchone()
    stored = row['body'] if row else ''
    base = stored if base is None else base
    # `nest`: the plan's own field, typed in — a new line beside one of its
    # category nests under it (day_plan.nest_typed). Never for an undo or a
    # restore, which put back exactly the text they hold.
    body = day_plan.nest_typed(body or '', base) if nest else (body or '')
    body, complete = _plan_sync(conn, ymd, body, base, stored)
    refusal = guard and guard(stored, body)
    if refusal:
        conn.rollback()
        conn.close()
        return {'refused': refusal}
    _plan_store(conn, ymd, body)
    conn.commit()
    conn.close()
    out = get_day_plan(ymd)
    out['complete'] = complete
    return out


# Switch whether a day's plan replaces the day; False when there is no plan.
def set_day_plan_replaces(ymd, on):
    conn = get_conn()
    n = conn.execute('UPDATE day_plan SET replaces = ? WHERE date = ?', (1 if on else 0, ymd)).rowcount
    conn.commit()
    conn.close()
    return bool(n)


def _plan_store(conn, ymd, body):
    if body.strip():
        conn.execute("INSERT INTO day_plan (date, body) VALUES (?, ?) ON CONFLICT(date) DO "
                     "UPDATE SET body = excluded.body, updated_at = datetime('now','localtime')",
                     (ymd, body))
    else:
        conn.execute('DELETE FROM day_plan WHERE date = ?', (ymd,))


# ── A PLAN'S TASKS ARE THE TO-DO ITEMS (2026-11-20, Quentin's design
# "Calendar To-dos") ──────────────────────────────────────────────────────
# A `*` line carrying `[hex]` IS inbox_item that id, PLACED on the day at its
# line's start (engage_placement, anchor 'plan') — so the to-do list, Engage
# and the undo all see an ordinary placed action, and a task left undone on a
# past day is back on the to-do list by the placement rule that already held.
# The text says which tasks the day holds; this keeps the rows agreeing:
#   - a task line with no id is a new item (active, filed under the area its
#     line's category names), its id written onto the line;
#   - a line's words are its item's words;
#   - a crossed-out line whose item still exists is a completion (`complete`);
#   - a live line whose item is gone was finished elsewhere: crossed out here,
#     unless the writer UNcrossed it (crossed in `base`), which brings the
#     item back under its id;
#   - a line the writer removed takes its placement off the day (the item
#     stays — it goes back to the to-do list);
#   - an action placed on the day some other way (clarify, a card, a block
#     the plan replaced) is written under the plan line over it.
# `base` is what the writer's text started from, `stored` what the server
# holds: an id in stored that the writer never saw was written by the server
# meanwhile, never removed by the writer — the round trip a field being typed
# into is always behind by.
def _plan_sync(conn, ymd, text, base, stored):
    if not text.strip():
        conn.execute("DELETE FROM engage_placement WHERE date = ? AND anchor = 'plan'", (ymd,))
        return text, []
    lines = text.split('\n')
    tasks, P = day_plan.tasks_of(text)
    base_tasks = {t['id']: t for t in day_plan.tasks_of(base)[0] if t['id']}
    stored_tasks = {t['id']: t for t in day_plan.tasks_of(stored)[0] if t['id']}
    present = {t['id'] for t in tasks if t['id']}
    known = present | set(base_tasks) | set(stored_tasks)
    rows = {r['id']: dict(r) for r in conn.execute(
        f"SELECT id, content, status FROM inbox_item WHERE id IN ({', '.join('?' * len(known))})",
        tuple(known))} if known else {}
    # Minted while the writer was still typing: matched back by its words.
    spare = {t['text']: i for i, t in stored_tasks.items()
             if i not in present and i not in base_tasks and i in rows}
    areas = _plan_names(conn)[0]
    complete = []
    for t in tasks:
        owner = t['owner']
        if not t['id']:
            if t['struck'] or len(t['text']) < 2:
                continue
            t['id'] = spare.pop(t['text'], None)
            if t['id'] is None:
                area_id = areas.get((owner.get('cat') or '').lower(), (None, None))[0]
                f = filing_updates(area_id, None)
                t['id'] = conn.execute(
                    "INSERT INTO inbox_item (content, status, area_id, domain_id, defer_until) "
                    "VALUES (?, 'active', ?, ?, ?)",
                    (t['text'], f['area_id'], f['domain_id'],
                     ymd if ymd > date_cls.today().isoformat() else None)).lastrowid
            rows[t['id']] = {'id': t['id'], 'content': t['text'], 'status': 'active'}
            present.add(t['id'])
            lines[t['idx']] = day_plan.with_id(lines[t['idx']], t['id'])
        elif t['id'] not in rows:
            if t['struck']:
                continue
            was = base_tasks.get(t['id'])
            if not (was and was['struck']):
                lines[t['idx']] = day_plan.strike_line(lines[t['idx']])
                continue
            conn.execute("INSERT INTO inbox_item (id, content, status) VALUES (?, ?, 'active')",
                         (t['id'], t['text']))
            rows[t['id']] = {'id': t['id'], 'content': t['text'], 'status': 'active'}
        elif t['struck']:
            complete.append(t['id'])
            continue
        elif t['text'] and rows[t['id']]['content'] != t['text']:
            # The writer left the line as it found it, so the item was
            # reworded elsewhere: its words win. Otherwise the line's do.
            was = base_tasks.get(t['id'])
            if was and was['text'] == t['text'] and rows[t['id']]['content'].strip():
                lines[t['idx']] = day_plan.rename_line(lines[t['idx']], rows[t['id']]['content'].strip())
            else:
                conn.execute('UPDATE inbox_item SET content = ? WHERE id = ?', (t['text'], t['id']))
        conn.execute("INSERT OR REPLACE INTO engage_placement (date, item_id, minute, anchor) "
                     "VALUES (?, ?, ?, 'plan')", (ymd, t['id'], owner['start']))
    for gone in set(base_tasks) - present:
        conn.execute('DELETE FROM engage_placement WHERE date = ? AND item_id = ?', (ymd, gone))
    seen = present | set(base_tasks)
    for p in conn.execute(
            """SELECT p.item_id, p.minute, i.content FROM engage_placement p
                 JOIN inbox_item i ON i.id = p.item_id
                WHERE p.date = ? AND i.status = 'active' ORDER BY p.minute, p.item_id""",
            (ymd,)).fetchall():
        if p['item_id'] not in seen:
            lines = _plan_take(conn, ymd, lines, P, p)
            seen.add(p['item_id'])
    return '\n'.join(lines), complete


# Write an action placed on the day under the plan line over what it was
# placed on: the block starting at its minute (one-off first, then the week's,
# overrides applied) and the line of that block's category over it, else the
# line overlapping it most; with no block there, the line holding the minute.
# No line at all leaves the placement as it was — it is still on the to-do
# list. Inserting moves the lines below it, so the text is parsed afresh.
# Never under a `!` gate's line (_plan_live): an action placed somewhere else
# does not get to become what a photo gate is judged on; the tasks written
# under a gate are the ones written there.
def _plan_take(conn, ymd, lines, P, p):
    m = p['minute']
    span, label = _block_at(conn, ymd, m) or ((m, m + 1), '')
    depth = {}
    for it, parent in day_plan.walk(P['items']):
        depth[id(it)] = depth[id(parent)] + 1 if parent is not None else 0
    cands = [it for it, _ in _plan_live(P['items']) if it['start'] < span[1] and it['end'] > span[0]]
    if not cands:
        return lines
    over = lambda it: min(span[1], it['end']) - max(span[0], it['start'])
    same = [it for it in cands if label and (it['cat'] or '').lower() == label.lower()]
    # A tie goes to the INNERMOST block: a pick on a nested block's start is
    # that block, not the parent it shares the minute with (2026-12-16).
    target = max(same or cands, key=lambda it: (over(it), depth[id(it)], -it['start']))
    after, indent = day_plan.task_insert_at(lines, target)
    lines = lines[:after + 1] + [day_plan.task_line(indent, p['content'], p['item_id'])] + lines[after + 1:]
    conn.execute("UPDATE engage_placement SET minute = ?, anchor = 'plan' WHERE date = ? AND item_id = ?",
                 (target['start'], ymd, p['item_id']))
    P.update(day_plan.parse('\n'.join(lines)))
    return lines


def _plan_live(items):
    gated = set()
    for it, parent in day_plan.walk(items):
        if it['gate'] or (parent is not None and id(parent) in gated):
            gated.add(id(it))
        elif not it['struck']:
            yield it, parent


def _block_at(conn, ymd, minute):
    for r in conn.execute('SELECT start_min, end_min, label FROM day_block WHERE date = ?', (ymd,)):
        if r['start_min'] == minute:
            return (r['start_min'], r['end_min']), r['label']
    dow = date_cls.fromisoformat(ymd).weekday()
    for r in conn.execute('SELECT * FROM recurring_block WHERE active = 1 AND day_of_week = ?', (dow,)):
        ov = conn.execute('SELECT * FROM block_override WHERE block_id = ? AND date = ?',
                          (r['id'], ymd)).fetchone()
        st = ov['start_time'] if ov and ov['start_time'] else r['start_time']
        en = ov['end_time'] if ov and ov['end_time'] else r['end_time']
        if _hhmm_to_min(st) == minute:
            return (minute, _hhmm_to_min(en) + (1440 if en < st else 0)), r['label']
    return None


# THE OTHER DOORS KEEP THE TEXT TOO: an item finished, put back, renamed,
# placed on or taken off a planned day changes the plan's line for it, on the
# caller's connection, so no surface can leave the text saying otherwise.
def _plan_edit_lines(conn, item_id, edit):
    tag = f'%[{day_plan.hex_id(item_id)}]%'
    for r in conn.execute('SELECT date, body FROM day_plan WHERE body LIKE ?', (tag,)).fetchall():
        lines = r['body'].split('\n')
        for t in day_plan.tasks_of(r['body'])[0]:
            if t['id'] == item_id:
                lines[t['idx']] = edit(lines[t['idx']])
        body = '\n'.join(l for l in lines if l is not None)
        if body != r['body']:
            _plan_store(conn, r['date'], body)


def _plan_placed(conn, ymd, item_id):
    row = conn.execute('SELECT body FROM day_plan WHERE date = ?', (ymd,)).fetchone()
    if not row:
        return
    if any(t['id'] == item_id for t in day_plan.tasks_of(row['body'])[0]):
        return
    p = conn.execute("""SELECT p.item_id, p.minute, i.content FROM engage_placement p
                          JOIN inbox_item i ON i.id = p.item_id
                         WHERE p.date = ? AND p.item_id = ? AND i.status = 'active'""",
                     (ymd, item_id)).fetchone()
    if p:
        P = day_plan.parse(row['body'])
        _plan_store(conn, ymd, '\n'.join(_plan_take(conn, ymd, row['body'].split('\n'), P, p)))


def _plan_unplaced(conn, ymd, item_id):
    row = conn.execute('SELECT body FROM day_plan WHERE date = ?', (ymd,)).fetchone()
    if not row:
        return
    drop = {t['idx'] for t in day_plan.tasks_of(row['body'])[0] if t['id'] == item_id}
    if drop:
        _plan_store(conn, ymd, '\n'.join(l for i, l in enumerate(row['body'].split('\n'))
                                         if i not in drop))


# ── Photo gates (plan_gate / plan_gate_proof): the store only ──
# What a row MEANS — committed, met, failed, appealable, owed — is
# qr_judge.plan_gate_state, the one answer. Every write that decides
# anything is guarded in its own WHERE, as qr_commitment's are.

def plan_gates_on(ymd):
    conn = get_conn()
    rows = conn.execute('SELECT * FROM plan_gate WHERE date = ? ORDER BY start_min',
                        (ymd,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def plan_gates_between(from_date, to_date):
    conn = get_conn()
    rows = conn.execute('SELECT * FROM plan_gate WHERE date >= ? AND date <= ? '
                        'ORDER BY date, start_min', (from_date, to_date)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# Not yet judged: the rows the judge's ticks still settle.
def plan_gates_open():
    conn = get_conn()
    rows = conn.execute('SELECT * FROM plan_gate WHERE charge_status IS NULL '
                        'ORDER BY date, start_min').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def plan_gate_get(id):
    conn = get_conn()
    row = conn.execute('SELECT * FROM plan_gate WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def plan_gate_put(ymd, start, end, title, task, staked_cents, checked_at, strict=False):
    conn = get_conn()
    conn.execute(
        '''INSERT INTO plan_gate (date, start_min, end_min, title, task, staked_cents, checked_at, strict)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(date, start_min, end_min) DO UPDATE SET
             title = excluded.title, task = excluded.task, strict = excluded.strict,
             staked_cents = excluded.staked_cents, checked_at = excluded.checked_at
           WHERE plan_gate.sealed_at IS NULL AND plan_gate.charge_status IS NULL''',
        (ymd, start, end, title, task, staked_cents, checked_at, 1 if strict else 0))
    conn.commit()
    conn.close()


def plan_gate_seal(id, sealed_at, staked_cents):
    conn = get_conn()
    conn.execute('UPDATE plan_gate SET sealed_at = ?, staked_cents = ? '
                 'WHERE id = ? AND sealed_at IS NULL AND charge_status IS NULL',
                 (sealed_at, staked_cents, id))
    conn.commit()
    conn.close()


# A line taken out of the plan before its window opened: its provisional
# row goes. Never a sealed one, never a judged one.
def plan_gate_drop(id):
    conn = get_conn()
    conn.execute('DELETE FROM plan_gate WHERE id = ? AND sealed_at IS NULL '
                 'AND charge_status IS NULL', (id,))
    conn.commit()
    conn.close()


def plan_gate_proofs(gate_id):
    conn = get_conn()
    rows = conn.execute('SELECT * FROM plan_gate_proof WHERE gate_id = ? ORDER BY id',
                        (gate_id,)).fetchall()
    conn.close()
    return [dict(r, photos=json.loads(r['photos'])) for r in rows]


def plan_gate_proof_get(id):
    conn = get_conn()
    row = conn.execute('SELECT * FROM plan_gate_proof WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row, photos=json.loads(row['photos'])) if row else None


def plan_gate_add_proof(gate_id, kind, photos, comment):
    conn = get_conn()
    cur = conn.execute('INSERT INTO plan_gate_proof (gate_id, kind, photos, comment) '
                       'VALUES (?,?,?,?)', (gate_id, kind, json.dumps(photos), comment or ''))
    conn.commit()
    id = cur.lastrowid
    conn.close()
    return id


# ONCE: a verdict never changes. Returns whether this call wrote it.
def plan_gate_verdict(proof_id, verdict, reason):
    conn = get_conn()
    cur = conn.execute("UPDATE plan_gate_proof SET verdict = ?, reason = ?, "
                       "judged_at = datetime('now','localtime') "
                       'WHERE id = ? AND verdict IS NULL', (verdict, reason, proof_id))
    conn.commit()
    won = cur.rowcount > 0
    conn.close()
    return won


# THE RESERVATION, qr_reserve_judgment's rule: the gate is judged by
# whichever call sets charge_status first, before anything acts on it.
def plan_gate_reserve(id, failure_reason, charge_status, amount_cents):
    conn = get_conn()
    cur = conn.execute("UPDATE plan_gate SET failure_reason = ?, charge_status = ?, "
                       "amount_cents = ?, judged_at = datetime('now','localtime') "
                       'WHERE id = ? AND charge_status IS NULL',
                       (failure_reason, charge_status, amount_cents, id))
    conn.commit()
    won = cur.rowcount > 0
    conn.close()
    return won


def plan_gate_settle_charge(id, charge_status, charge_id, amount_cents):
    conn = get_conn()
    conn.execute('UPDATE plan_gate SET charge_status = ?, charge_id = ?, amount_cents = ? '
                 'WHERE id = ?', (charge_status, charge_id, amount_cents, id))
    conn.commit()
    conn.close()


def plan_gate_notified(id, key):
    conn = get_conn()
    conn.execute('UPDATE plan_gate SET notified = ? WHERE id = ?', (key, id))
    conn.commit()
    conn.close()


def plan_gate_noticed(id, token):
    conn = get_conn()
    conn.execute("UPDATE plan_gate SET noticed = noticed || ? || ' ' "
                 "WHERE id = ? AND instr(' ' || noticed, ' ' || ? || ' ') = 0", (token, id, token))
    conn.commit()
    conn.close()


def get_engage_day():
    # The whole day as Engage models it, assembled server-side so the NOW
    # panel (a separate document) can render the active section without
    # duplicating the client's build. Rows in semantic minutes; yesterday's
    # overnight blocks continue as negative-start rows.
    today = date_cls.today()
    today_str = today.isoformat()
    conn = get_conn()
    routine_areas = {r['id']: r['name'] for r in conn.execute(
        "SELECT id, name FROM area WHERE type = 'routine'").fetchall()}
    rows = []
    groups = {}

    # One resolution, shared with the panel and the client — see
    # block_segments_for. Routine areas collapse into one group per area.
    for seg in block_segments_for(today_str):
        if seg['area_id'] in routine_areas:
            g = groups.get(seg['area_id'])
            if g:
                g['start'] = min(g['start'], seg['start'])
                g['end'] = max(g['end'], seg['end'])
            else:
                groups[seg['area_id']] = {'kind': 'routine', 'area_id': seg['area_id'],
                                          'label': routine_areas[seg['area_id']],
                                          'start': seg['start'], 'end': seg['end']}
        else:
            rows.append({'kind': 'block', 'label': seg['label'],
                         'start': seg['start'], 'end': seg['end']})
    rows.extend(groups.values())

    # The calendar's own read (get_gcal_events), so the panel's events are the
    # ones the calendar draws: moved where they were moved, only from calendars
    # that are on, and not where the day's plan covers them.
    for e in get_gcal_events():
        span = None if e['allday'] or e['plan_covered'] else _local_span(e['start'], e['end'])
        if not span or span[0] != today_str:
            continue
        rows.append({'kind': 'event', 'label': e['summary'], 'start': span[1], 'end': span[2]})

    routine_items = [dict(r) for r in conn.execute(
        'SELECT * FROM routine_item ORDER BY area_id, position, id').fetchall()]
    placed = [dict(r) for r in conn.execute(
        '''SELECT i.id, i.content, ep.minute FROM engage_placement ep
           JOIN inbox_item i ON i.id = ep.item_id
           WHERE ep.date = ? AND i.status = 'active'
           ORDER BY ep.minute''', (today_str,)).fetchall()]
    conn.close()
    rows.sort(key=lambda r: r['start'])
    return {'date': today_str, 'rows': rows,
            'routine_items': routine_items, 'placed': placed}


def get_routine_items():
    conn = get_conn()
    rows = conn.execute('SELECT * FROM routine_item ORDER BY area_id, position, id').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def create_routine_item(area_id, content):
    conn = get_conn()
    row = conn.execute('SELECT COALESCE(MAX(position), 0) + 1 AS p FROM routine_item WHERE area_id = ?',
                       (area_id,)).fetchone()
    cur = conn.execute('INSERT INTO routine_item (area_id, content, position) VALUES (?, ?, ?)',
                       (area_id, content, row['p']))
    row_id = cur.lastrowid
    conn.commit()
    out = conn.execute('SELECT * FROM routine_item WHERE id = ?', (row_id,)).fetchone()
    conn.close()
    return dict(out)


def update_routine_item(id, content=None, done=None):
    conn = get_conn()
    if content is not None:
        conn.execute('UPDATE routine_item SET content = ? WHERE id = ?', (content, id))
    if done is not None:
        done_date = date_cls.today().isoformat() if done else None
        conn.execute('UPDATE routine_item SET done_date = ? WHERE id = ?', (done_date, id))
    conn.commit()
    row = conn.execute('SELECT * FROM routine_item WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def delete_routine_item(id):
    conn = get_conn()
    conn.execute('DELETE FROM routine_item WHERE id = ?', (id,))
    conn.commit()
    conn.close()


def get_ref_lists():
    # Lists with their items nested — the whole reference inventory is small
    # and the overlay always shows one level or the other, so one payload.
    # A list's items are TO-DOS (inbox_item.list_id, 2026-11-19), served in
    # the pool's own shape, inherited fields included.
    conn = get_conn()
    lists = [dict(r) for r in conn.execute(
        'SELECT * FROM ref_list ORDER BY position, id').fetchall()]
    items = _apply_inherited(conn, [dict(r) for r in conn.execute(
        f'''SELECT i.*, {FILED_DOMAIN_SQL} AS filed_domain_id, a.name AS area_name
            FROM inbox_item i LEFT JOIN area a ON a.id = i.area_id
            WHERE {_IN_A_LIST}
            ORDER BY COALESCE(i.entered_at, i.captured_at), i.id''').fetchall()])
    for l in lists:
        l['items'] = [i for i in items if i['list_id'] == l['id']]
    conn.close()
    return lists


# What a to-do may be filed IN: a list (kind 'list'), and only an action — a
# project's actions would be left on Projects under a parent nobody can see.
def _list_error(conn, list_id, item_id=None):
    owner = conn.execute('SELECT kind FROM ref_list WHERE id = ?', (list_id,)).fetchone()
    if not owner or owner['kind'] != 'list':
        return 'only a list holds items'
    if item_id is not None:
        row = conn.execute('SELECT kind FROM inbox_item WHERE id = ?', (item_id,)).fetchone()
        if row and row['kind'] == 'project':
            return 'a project cannot go in a list'
    return None


# LISTS ARE A FILE SYSTEM (2026-10-08, Quentin's instruction): a ref_list row
# is a DIRECTORY, a LIST (its items are to-dos) or a DOCUMENT (a title and a
# body). Only a directory holds anything — a list holds items and a document
# holds text — and the root, parent_id NULL, is the home directory. These are
# the two refusals that keep it a tree of that shape: a parent that is not a
# directory, and (on a move) a directory filed under itself.
REF_KINDS = ('dir', 'list', 'doc')


def _ref_parent_error(conn, parent_id, moving_id=None):
    if not parent_id:
        return None
    seen = set()
    cur = parent_id
    while cur:
        if cur == moving_id or cur in seen:
            return 'a directory cannot go inside itself'
        seen.add(cur)
        row = conn.execute('SELECT kind, parent_id FROM ref_list WHERE id = ?', (cur,)).fetchone()
        if not row:
            return 'no such directory'
        if cur == parent_id and row['kind'] != 'dir':
            return 'only a directory can hold lists and documents'
        cur = row['parent_id']
    return None


def create_ref_list(name, parent_id=None, kind='list', body=''):
    if kind not in REF_KINDS:
        raise ValueError('kind must be dir, list or doc')
    conn = get_conn()
    err = _ref_parent_error(conn, parent_id)
    if err:
        conn.close()
        raise ValueError(err)
    row = conn.execute('SELECT COALESCE(MAX(position), 0) + 1 AS p FROM ref_list').fetchone()
    cur = conn.execute('INSERT INTO ref_list (name, position, parent_id, kind, body) VALUES (?, ?, ?, ?, ?)',
                       (name, row['p'], parent_id or None, kind, body or ''))
    out = conn.execute('SELECT * FROM ref_list WHERE id = ?', (cur.lastrowid,)).fetchone()
    conn.commit()
    conn.close()
    d = dict(out)
    d['items'] = []
    return d


def update_ref_list(id, name=None, body=None, parent_id=_UNSET):
    conn = get_conn()
    if parent_id is not _UNSET:
        err = _ref_parent_error(conn, parent_id, moving_id=id)
        if err:
            conn.close()
            raise ValueError(err)
        conn.execute('UPDATE ref_list SET parent_id = ? WHERE id = ?', (parent_id or None, id))
    if name is not None:
        conn.execute('UPDATE ref_list SET name = ? WHERE id = ?', (name, id))
    if body is not None:
        conn.execute("UPDATE ref_list SET body = ? WHERE id = ? AND kind = 'doc'", (body, id))
    conn.commit()
    row = conn.execute('SELECT * FROM ref_list WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row) if row else None


# Clarify's Reference exit can add a capture to the END of a document: a
# paragraph of its own, so two filings never run together into one line.
def append_ref_doc(id, text):
    conn = get_conn()
    row = conn.execute('SELECT kind, body FROM ref_list WHERE id = ?', (id,)).fetchone()
    if not row or row['kind'] != 'doc':
        conn.close()
        raise ValueError('only a document can be added to this way')
    prev = (row['body'] or '').rstrip()
    conn.execute('UPDATE ref_list SET body = ? WHERE id = ?',
                 ((prev + '\n\n' if prev else '') + text, id))
    conn.commit()
    out = conn.execute('SELECT * FROM ref_list WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(out)


def delete_ref_list(id):
    conn = get_conn()
    # Children splice up one level rather than vanishing with the parent —
    # deleting a folder-of-lists must not silently take the lists.
    row = conn.execute('SELECT parent_id FROM ref_list WHERE id = ?', (id,)).fetchone()
    conn.execute('UPDATE ref_list SET parent_id = ? WHERE parent_id = ?',
                 (row['parent_id'] if row else None, id))
    # A list's to-dos go with it, as its items always did (the client's undo
    # puts them back by their snapshots, original ids and all).
    for r in conn.execute('SELECT id FROM inbox_item WHERE list_id = ?', (id,)).fetchall():
        delete_inbox_item_conn(conn, r['id'])
    conn.execute('DELETE FROM ref_item WHERE list_id = ?', (id,))
    conn.execute('DELETE FROM ref_list WHERE id = ?', (id,))
    conn.commit()
    conn.close()


def update_inbox_item(id, content=_UNSET, status=_UNSET, area_id=_UNSET, defer_until=_UNSET,
                      project_id=_UNSET, tags=_UNSET, waiting_on=_UNSET, chase_on=_UNSET,
                      notes=_UNSET, pushed=_UNSET, started_at=_UNSET, deadline=_UNSET,
                      after_id=_UNSET, domain_id=_UNSET, on_projects=_UNSET, kind=_UNSET,
                      entered_at=_UNSET, sent_from=_UNSET, list_id=_UNSET, group_id=_UNSET):
    # OUT OF ITS GROUPING (_IN_A_GROUPING): group_id None is the only value;
    # into one is POST /api/groups/<id>/tasks.
    if group_id is None:
        conn = get_conn()
        conn.execute('DELETE FROM block_group_task WHERE item_id = ?', (id,))
        conn.commit()
        conn.close()
    # IN A LIST OR NOT: a to-do in a list is in no project and not sent to
    # Projects, and filing it under a project or onto Projects takes it out of
    # the list — one place, so no door can leave a row in two. A list_id
    # naming a directory, a document or nothing, or a project's, is refused.
    if list_id is not _UNSET and list_id is not None:
        conn = get_conn()
        err = _list_error(conn, list_id, id)
        conn.close()
        if err:
            raise ValueError(err)
        project_id, on_projects = None, 0
    elif (project_id is not _UNSET and project_id is not None) or (on_projects is not _UNSET and on_projects):
        list_id = None
    # Projects nest, so filing must not close a loop: an item can't land under
    # itself or under anything in its own subtree. A cycle-making file is a
    # silent no-op (the client refuses it too; this is the backstop).
    if project_id is not _UNSET and project_id is not None:
        conn = get_conn()
        cur, seen = project_id, set()
        while cur is not None and cur != id and cur not in seen:
            seen.add(cur)
            row = conn.execute('SELECT project_id FROM inbox_item WHERE id = ?', (cur,)).fetchone()
            cur = row['project_id'] if row else None
        conn.close()
        if cur == id:
            project_id = _UNSET
    # A TEMPLATE never changes status. 'occasion' is the only thing keeping it
    # out of the pool, MAP and the review counts, so a stray status in a PATCH
    # would spring it into the inventory as an action nobody wrote — silently,
    # and on every lens at once. The client's template mode doesn't send one;
    # this is the backstop, same policy as the cycle guards above.
    if status is not _UNSET:
        conn = get_conn()
        row = conn.execute('SELECT status FROM inbox_item WHERE id = ?', (id,)).fetchone()
        conn.close()
        if row and row['status'] == 'occasion' and status != 'occasion':
            status = _UNSET
    updates = {}
    if content is not _UNSET:
        updates['content'] = content
    if status is not _UNSET:
        updates['status'] = status
    # ONE filing: an area OR a domain. Naming either clears the other; clearing
    # one alone leaves the other as it was, which is already empty.
    if area_id is not _UNSET and area_id:
        updates.update(filing_updates(area_id=area_id))
    elif domain_id is not _UNSET and domain_id:
        updates.update(filing_updates(domain_id=domain_id))
    else:
        if area_id is not _UNSET:
            updates['area_id'] = None
        if domain_id is not _UNSET:
            updates['domain_id'] = None
    if defer_until is not _UNSET:
        updates['defer_until'] = defer_until
    if tags is not _UNSET:
        updates['tags'] = tags or ''
    if waiting_on is not _UNSET:
        updates['waiting_on'] = waiting_on
    if chase_on is not _UNSET:
        updates['chase_on'] = chase_on
    if notes is not _UNSET:
        updates['notes'] = notes or ''
    if pushed is not _UNSET:
        updates['pushed'] = pushed
    if started_at is not _UNSET:
        updates['started_at'] = started_at
    # 'now' re-enters it (stamped here); any other value is an undo putting
    # the previous one back.
    if entered_at is not _UNSET:
        updates['entered_at'] = (datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                                 if entered_at == 'now' else entered_at)
    if deadline is not _UNSET:
        updates['deadline'] = deadline
    if on_projects is not _UNSET:
        updates['on_projects'] = 1 if on_projects else 0
    if sent_from is not _UNSET:
        updates['sent_from'] = sent_from if sent_from in ('T', 'C') else None
    if list_id is not _UNSET:
        updates['list_id'] = list_id
    # An item can be NAMED a project before it holds anything (2026-10-10).
    # Going back is only for an empty one: an item that holds others is a
    # project, which is the invariant the filing branch below keeps.
    if kind in ('item', 'project'):
        conn = get_conn()
        holds = conn.execute('SELECT 1 FROM inbox_item WHERE project_id = ? LIMIT 1',
                             (id,)).fetchone()
        conn.close()
        if kind == 'project' or not holds:
            updates['kind'] = kind
    if after_id is not _UNSET:
        # A chain may not loop: walking after_id from the target must never
        # reach this item. A loop-making link is a silent no-op — same policy
        # as project cycles (the client refuses it too; this is the backstop).
        ok = True
        if after_id is not None:
            conn = get_conn()
            cur, seen = after_id, set()
            while cur is not None and cur not in seen:
                if cur == id:
                    ok = False
                    break
                seen.add(cur)
                row = conn.execute('SELECT after_id FROM inbox_item WHERE id = ?', (cur,)).fetchone()
                cur = row['after_id'] if row else None
            conn.close()
        if ok:
            updates['after_id'] = after_id
    if project_id is not _UNSET:
        updates['project_id'] = project_id
        # Being filed under an item is what MAKES that item a project. This is
        # the model invariant, so it belongs here rather than in one caller.
        if project_id is not None:
            conn = get_conn()
            conn.execute("UPDATE inbox_item SET kind = 'project' WHERE id = ?", (project_id,))
            conn.commit()
            conn.close()
        # Filing under a project adopts that project's area, ALWAYS — an
        # explicit area_id in the same call does NOT win.
        #
        # It used to, and that was the "items randomly leave their project" bug.
        # A single PATCH carrying both (which is exactly what clarify's filing
        # does) left the item in area A under a project in area B. That breaks
        # the stated invariant that a project and its actions can never disagree
        # about area, and the breakage is SILENT until the next write that
        # touches area alone — which hits the orphan rule below, sees the
        # mismatch, and clears project_id. The item looked fine when filed and
        # fell out of the project later, for no reason visible at the time.
        #
        # Deliberately unconditional: "file it here" is a statement about
        # position, and position decides area. To move an item OUT of a project
        # into another area, send area_id WITHOUT project_id (the orphan rule) or
        # send project_id = None alongside it.
        # (The FILING is adopted whole - area and domain - since a project
        # filed under a domain has no area to adopt.)
        if project_id is not None:
            conn = get_conn()
            row = conn.execute('SELECT area_id, domain_id FROM inbox_item WHERE id = ?',
                               (project_id,)).fetchone()
            conn.close()
            if row:
                updates['area_id'] = row['area_id']
                updates['domain_id'] = row['domain_id']
    elif 'area_id' in updates or 'domain_id' in updates:
        # Moving an item to a different filing orphans it from a project that
        # is filed elsewhere.
        conn = get_conn()
        row = conn.execute(
            '''SELECT i.area_id, i.domain_id, p.area_id AS parent_area,
                      p.domain_id AS parent_domain FROM inbox_item i
               JOIN inbox_item p ON p.id = i.project_id WHERE i.id = ?''', (id,)
        ).fetchone()
        conn.close()
        if row:
            landing = (updates.get('area_id', row['area_id']),
                       updates.get('domain_id', row['domain_id']))
            if landing != (row['parent_area'], row['parent_domain']):
                updates['project_id'] = None
    if not updates:
        conn = get_conn()
        row = conn.execute('SELECT * FROM inbox_item WHERE id = ?', (id,)).fetchone()
        conn.close()
        return dict(row)
    fields = ', '.join(f'{k} = ?' for k in updates)
    values = list(updates.values()) + [id]
    conn = get_conn()
    conn.execute(f'UPDATE inbox_item SET {fields} WHERE id = ?', values)
    # The filing flows down the whole subtree, so a project and everything
    # under it can never disagree about where they are filed.
    if 'area_id' in updates or 'domain_id' in updates:
        conn.execute('''WITH RECURSIVE sub(sid) AS (
                            SELECT id FROM inbox_item WHERE project_id = ?
                            UNION
                            SELECT i.id FROM inbox_item i JOIN sub ON i.project_id = sub.sid
                        )
                        UPDATE inbox_item
                        SET area_id = (SELECT area_id FROM inbox_item WHERE id = ?),
                            domain_id = (SELECT domain_id FROM inbox_item WHERE id = ?)
                        WHERE id IN (SELECT sid FROM sub)''',
                     (id, id, id))
    if 'content' in updates and (content or '').strip():
        _plan_edit_lines(conn, id, lambda line: day_plan.rename_line(line, content.strip()))
    conn.commit()
    row = conn.execute('SELECT * FROM inbox_item WHERE id = ?', (id,)).fetchone()
    conn.close()
    # None when the row is gone — deleted on another device while this one
    # still showed it (distributed_test). The route answers 404.
    return dict(row) if row else None


# Recurring tasks: calendar-anchored chores seeded into active items when due.
# Weekday convention matches the rest of the app: 0=Mon .. 6=Sun.
# 2001-01-01 was a Monday; used as the epoch for week-parity math.

# 2001-01-01 was a Monday — the phase anchor for any rule that has no start
# date of its own.
RRULE_EPOCH = date_cls(2001, 1, 1)


def _recurring_due(task, today):
    rule = task.get('rrule') if hasattr(task, 'get') else None
    if rule:
        anchor = date_cls.fromisoformat(task['anchor_date']) if task.get('anchor_date') else RRULE_EPOCH
        return recurrence.occurs_on(rule, anchor, today)
    anchor = date_cls.fromisoformat(task['anchor_date'])
    if today < anchor:
        return False
    interval = max(1, task['interval'] or 1)
    if task['kind'] == 'every_n_days':
        return (today - anchor).days % interval == 0
    if task['kind'] == 'weekly':
        if str(today.weekday()) not in (task['days_of_week'] or ''):
            return False
        epoch = date_cls(2001, 1, 1)
        weeks = (today - epoch).days // 7 - (anchor - epoch).days // 7
        return weeks % interval == 0
    months = (today.year - anchor.year) * 12 + (today.month - anchor.month)
    if months % interval != 0:
        return False
    if task['kind'] == 'monthly_nth':
        return today.weekday() == task['weekday'] and (today.day - 1) // 7 + 1 == task['nth']
    next_month = date_cls(today.year + (today.month == 12), today.month % 12 + 1, 1)
    last_dom = (next_month - timedelta(days=1)).day
    return today.day == min(anchor.day, last_dom)


# THE WORKED EXAMPLE, seeded once (2026-08-19, Quentin asked for it).
#
# Taxes are the case recurring projects exist for: it comes back every year, it
# is an outcome rather than one action, and the two dates are different --
# the day it is sensible to START (the W-2s and 1099s are all in by 31 January,
# so 1 February) and the day it is DUE (15 April, US tax day). A recurring
# ACTION could only carry one of them.
#
# Yearly is spelled "every 12 months from 1 February" because that is the
# grammar recurring_task already has: kind monthly_date with interval 12 lands
# on the anchor's day-of-month every twelfth month, and _recurring_due is the
# ONE predicate that answers which day. No new kind, no second scheduler.
#
# Once, and recorded -- the review_steps_offered idiom: this is an editable row,
# and one Quentin deletes or rewords must not grow back on the next start.
TAX_PROJECT = {
    'name': 'Pay my taxes',
    'start_md': (2, 1),
    'deadline_md': '04-15',
    'notes': ('Every form should have arrived by 31 January (W-2s, 1099s, '
              '1098-T, brokerage statements). Due 15 April.\n\n'
              'Next action is usually: collect the documents into one place.'),
}


def _seed_tax_project(conn):
    if conn.execute("SELECT 1 FROM setting WHERE key = 'tax_project_seeded'").fetchone():
        return
    month, dom = TAX_PROJECT['start_md']
    today = date_cls.today()
    # The anchor is the FIRST occurrence, never a date already gone by: an
    # anchor in the past would have _recurring_due answering for a February that
    # already happened.
    year = today.year if (today.month, today.day) <= (month, dom) else today.year + 1
    conn.execute(
        '''INSERT INTO recurring_task
             (name, area_id, kind, days_of_week, nth, weekday, interval, anchor_date,
              spawn, deadline_md, notes)
           VALUES (?, NULL, 'monthly_date', NULL, NULL, NULL, 12, ?, 'project', ?, ?)''',
        (TAX_PROJECT['name'], date_cls(year, month, dom).isoformat(),
         TAX_PROJECT['deadline_md'], TAX_PROJECT['notes']))
    conn.execute("INSERT OR REPLACE INTO setting (key, value) VALUES ('tax_project_seeded', ?)",
                 (date_cls(year, month, dom).isoformat(),))
    conn.commit()
    print('recurring: seeded the "%s" project, first %s' % (
        TAX_PROJECT['name'], date_cls(year, month, dom).isoformat()))


# 'MM-DD' -> the next real date on or after `day` falling on it. April 15 read
# on 1 February is this year's tax day; read on 1 May it is next year's, which is
# the only reading that keeps a deadline in the future of the thing it belongs
# to. 29 February is honoured where the year has one and lands on 1 March where
# it does not, rather than refusing to resolve at all.
def _md_on_or_after(md, day):
    if not md:
        return None
    try:
        month, dom = [int(x) for x in str(md).split('-')]
    except ValueError:
        return None
    for year in (day.year, day.year + 1, day.year + 2):
        try:
            d = date_cls(year, month, dom)
        except ValueError:
            try:
                d = date_cls(year, month, dom - 1) + timedelta(days=1)
            except ValueError:
                return None
        if d >= day:
            return d.isoformat()
    return None


# THE DOT IS A STATEMENT ABOUT TODAY (2026-10-08, Quentin's instruction: the
# to-do list resets daily). A started_at stamped before today is cleared, so
# every row comes back undotted in the morning; the row itself stays put. Run
# beside seed_recurring_tasks, on the read that builds the pool, so every
# reader sees the same answer. The client stamps with toISOString (UTC, 'Z'),
# so the day is the stamp's LOCAL date, never its first ten characters — a
# dot set at 21:00 EDT would otherwise read as tomorrow's and survive a day.
def clear_stale_started():
    today = date_cls.today()
    conn = get_conn()
    stale = []
    for r in conn.execute('SELECT id, started_at FROM inbox_item WHERE started_at IS NOT NULL'):
        try:
            stamp = datetime.fromisoformat(r['started_at'])
        except ValueError:
            continue
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone()
        if stamp.date() < today:
            stale.append((r['id'],))
    if stale:
        conn.executemany('UPDATE inbox_item SET started_at = NULL WHERE id = ?', stale)
        conn.commit()
    conn.close()


def seed_recurring_tasks():
    today = date_cls.today()
    today_str = today.isoformat()
    conn = get_conn()
    tasks = [dict(r) for r in conn.execute('SELECT * FROM recurring_task WHERE active = 1').fetchall()]
    for t in tasks:
        if t['last_seeded'] == today_str or not _recurring_due(t, today):
            continue
        live = conn.execute('SELECT 1 FROM inbox_item WHERE recurring_task_id = ?', (t['id'],)).fetchone()
        if not live:
            # Seeded occurrences inherit the task's project, so a recurring
            # chore that belongs to an outcome lands inside its run.
            #
            # spawn = 'project' makes the occurrence an OUTCOME instead: kind
            # 'project', so MAP files it under its own lens and the weekly
            # review asks it for a next action, with its deadline resolved from
            # deadline_md. ONE insert either way -- the two differ in what the
            # row IS, not in how it arrives.
            project = t.get('spawn') == 'project'
            conn.execute(
                '''INSERT INTO inbox_item
                     (content, status, kind, area_id, domain_id, project_id,
                      recurring_task_id, deadline, notes)
                   VALUES (?, 'active', ?, ?, ?, ?, ?, ?, ?)''',
                (t['name'], 'project' if project else 'item', t['area_id'],
                 t['domain_id'], t['project_id'], t['id'],
                 _md_on_or_after(t.get('deadline_md'), today), t.get('notes') or '')
            )
        conn.execute('UPDATE recurring_task SET last_seeded = ? WHERE id = ?', (today_str, t['id']))
    conn.commit()
    conn.close()


def get_recurring_tasks():
    conn = get_conn()
    rows = conn.execute('SELECT * FROM recurring_task ORDER BY active DESC, name').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def create_recurring_task(name, area_id, kind, days_of_week, nth, weekday, interval, anchor_date,
                          project_id=None, spawn='item', deadline_md=None, notes=None,
                          domain_id=None):
    f = filing_updates(area_id, domain_id)
    conn = get_conn()
    cur = conn.execute(
        '''INSERT INTO recurring_task (name, area_id, domain_id, kind, days_of_week, nth,
                                       weekday, interval, anchor_date, project_id, spawn,
                                       deadline_md, notes)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
        (name, f['area_id'], f['domain_id'], kind, days_of_week, nth, weekday, interval,
         anchor_date, project_id,
         'project' if spawn == 'project' else 'item', deadline_md or None, notes or None)
    )
    row_id = cur.lastrowid
    conn.commit()
    row = conn.execute('SELECT * FROM recurring_task WHERE id = ?', (row_id,)).fetchone()
    conn.close()
    return dict(row)


# The editable columns, by name. This took two keyword arguments and ran an
# UPDATE each while Settings could only pause a task and file it under a
# project; a recurring PROJECT is edited in the clarify sheet, which saves its
# wording, its area, its notes, its deadline rule and its schedule in one go.
RECURRING_FIELDS = ('name', 'area_id', 'domain_id', 'kind', 'days_of_week', 'nth', 'weekday',
                    'interval', 'anchor_date', 'project_id', 'spawn', 'deadline_md',
                    'notes', 'active')


def update_recurring_task(id, **fields):
    if fields.get('area_id') or fields.get('domain_id'):
        fields.update(filing_updates(fields.get('area_id'), fields.get('domain_id')))
    sets, params = [], []
    for key in RECURRING_FIELDS:
        if key not in fields:
            continue
        value = fields[key]
        if key == 'active':
            value = 1 if value else 0
        sets.append('%s = ?' % key)
        params.append(value)
    conn = get_conn()
    if sets:
        conn.execute('UPDATE recurring_task SET %s WHERE id = ?' % ', '.join(sets),
                     params + [id])
        conn.commit()
    row = conn.execute('SELECT * FROM recurring_task WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def delete_recurring_task(id):
    conn = get_conn()
    conn.execute('DELETE FROM recurring_task WHERE id = ?', (id,))
    conn.commit()
    conn.close()


def upsert_deadlines(rows):
    conn = get_conn()
    conn.executemany('''
        INSERT INTO deadline (course, name, due_date, due_time)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(course, name, due_date) DO UPDATE SET
            due_time = excluded.due_time
    ''', [(r['course'], r['name'], r['due_date'], r['due_time']) for r in rows])
    conn.commit()
    conn.close()


def get_deadlines():
    conn = get_conn()
    rows = conn.execute(
        'SELECT rowid AS row_index, course, name, due_date, due_time, done FROM deadline WHERE done = 0 ORDER BY due_date, due_time'
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def mark_deadline_done(row_index):
    conn = get_conn()
    conn.execute('UPDATE deadline SET done = 1 WHERE rowid = ?', (row_index,))
    conn.commit()
    conn.close()


# How far back the day view can see. The weekly review's "previous calendar,
# 2-3 weeks back" step needs 21; 30 gives it headroom without turning this
# into an archive query. Retention itself is unbounded (see
# replace_source_events) — this is only the READ window.
GCAL_DAYS_BACK = 30


def get_gcal_events():
    today = date_cls.today()
    window_start = (today - timedelta(days=GCAL_DAYS_BACK)).isoformat()
    window_end = (today + timedelta(days=90)).isoformat()
    conn = get_conn()
    # THE MOVE IS APPLIED HERE, once, so every surface reads the same day:
    # `start`/`end` are where the event actually sits, `orig_start` is the key
    # everything per-occurrence hangs off (dismissals included) and what the
    # feed still says, and `moved` is what the outline draws from. The client
    # renders this; it does not re-resolve it.
    rows = conn.execute(
        '''SELECT e.uid, e.summary,
                  COALESCE(m.new_start, e.start) AS start,
                  COALESCE(m.new_end, e.end)     AS end,
                  e.start AS orig_start,
                  CASE WHEN m.uid IS NULL THEN 0 ELSE 1 END AS moved,
                  e.allday, c.color, e.location, e.description, e.source_id
           FROM gcal_event e
           JOIN calendar_source c ON e.source_id = c.id
           LEFT JOIN gcal_move m ON m.uid = e.uid AND m.start = e.start
           WHERE c.active = 1 AND e.start >= ? AND e.start <= ?
           ORDER BY start''',
        (window_start, window_end)
    ).fetchall()
    events = [dict(r) for r in rows]
    _mark_plan_covered(conn, events)
    conn.close()
    return events


# Where a timed event sits on the local clock: its date, and its start and end
# in minutes from that date's midnight (an end past midnight runs over 1440).
def _local_span(start_iso, end_iso):
    try:
        s = datetime.fromisoformat(start_iso.replace('Z', '+00:00'))
        t = datetime.fromisoformat(end_iso.replace('Z', '+00:00'))
    except (ValueError, AttributeError):
        return None
    if s.tzinfo is not None:
        s, t = s.astimezone(), t.astimezone()
    return (s.date().isoformat(), s.hour * 60 + s.minute,
            t.hour * 60 + t.minute + 1440 * (t.date() - s.date()).days)


# AN EVENT ON A PLANNED DAY IS NOT DRAWN (2026-10-28, Quentin's instruction;
# since 2026-11-20, "Calendar To-dos" 9a: a plan replaces the day's events
# as it replaces its blocks — an @ line is how one is kept). Decided HERE,
# once, and served as `plan_covered` on every event: the calendar and Engage
# render the flag, and the NOW panel's rows skip it (get_engage_day). Covered
# = a timed event starting on a planned date, or one that last night's plan
# tail overlaps; an all-day event never is.
def _mark_plan_covered(conn, events):
    planned = {r['date'] for r in conn.execute('SELECT date FROM day_plan WHERE replaces = 1')}
    tails = {}
    for e in events:
        e['plan_covered'] = False
        if e.get('allday') or not planned:
            continue
        span = _local_span(e['start'], e['end'])
        if not span:
            continue
        d = span[0]
        if d in planned:
            e['plan_covered'] = True
            continue
        prev = (date_cls.fromisoformat(d) - timedelta(days=1)).isoformat()
        if prev not in planned:
            continue
        if prev not in tails:
            tails[prev] = [(p['start'], p['end']) for p in _plan_segments(conn, prev, -1440)]
        e['plan_covered'] = any(span[1] < pe and ps < span[2] for ps, pe in tails[prev])


# The optimistic half of a calendar WRITE: the event just created on Google,
# inserted locally so it renders before the (hours-stale) iCal feed catches
# up. Same uid the feed will publish, so replace_source_events re-asserts it
# rather than duplicating it on the next refresh.
# Where the day actually put a fetched event. INSERT OR REPLACE, so moving the
# same occurrence twice leaves one row and the undo of either is the same
# delete. An all-day event has no time to nudge and never reaches here.
def set_gcal_move(uid, start, new_start, new_end):
    conn = get_conn()
    conn.execute(
        '''INSERT OR REPLACE INTO gcal_move (uid, start, new_start, new_end)
           VALUES (?,?,?,?)''', (uid, start, new_start, new_end))
    conn.commit()
    conn.close()


def clear_gcal_move(uid, start):
    conn = get_conn()
    conn.execute('DELETE FROM gcal_move WHERE uid = ? AND start = ?', (uid, start))
    conn.commit()
    conn.close()


def insert_gcal_event(source_id, uid, summary, start, end):
    conn = get_conn()
    conn.execute(
        '''INSERT OR REPLACE INTO gcal_event (uid, summary, start, end, allday, source_id)
           VALUES (?,?,?,?,0,?)''',
        (uid, summary, start, end, source_id))
    conn.commit()
    conn.close()


def delete_gcal_event_by_uid(source_id, uid):
    conn = get_conn()
    conn.execute('DELETE FROM gcal_event WHERE source_id = ? AND uid = ?',
                 (source_id, uid))
    conn.commit()
    conn.close()


def get_calendar_sources():
    conn = get_conn()
    rows = conn.execute('SELECT * FROM calendar_source ORDER BY id').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def create_calendar_source(name, url, color):
    conn = get_conn()
    cur = conn.execute(
        'INSERT INTO calendar_source (name, url, color) VALUES (?,?,?)',
        (name, url, color)
    )
    row_id = cur.lastrowid
    conn.commit()
    row = conn.execute('SELECT * FROM calendar_source WHERE id = ?', (row_id,)).fetchone()
    conn.close()
    return dict(row)


def update_calendar_source(id, name=_UNSET, color=_UNSET, active=_UNSET):
    updates = {}
    if name is not _UNSET:
        updates['name'] = name
    if color is not _UNSET:
        updates['color'] = color
    if active is not _UNSET:
        updates['active'] = active
    conn = get_conn()
    if updates:
        fields = ', '.join(f'{k} = ?' for k in updates)
        conn.execute(f'UPDATE calendar_source SET {fields} WHERE id = ?', list(updates.values()) + [id])
        conn.commit()
    row = conn.execute('SELECT * FROM calendar_source WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row)


def delete_calendar_source(id):
    conn = get_conn()
    conn.execute('DELETE FROM gcal_event WHERE source_id = ?', (id,))
    conn.execute('DELETE FROM calendar_source WHERE id = ?', (id,))
    conn.commit()
    conn.close()


def replace_source_events(source_id, occurrences, fetched_at):
    # THE PAST BEYOND THE READ WINDOW IS KEPT. This used to delete every row
    # for the source and re-insert whatever the feed returned, and each refresh
    # threw away history the weekly review's "previous calendar, 2-3 weeks
    # back" step needs.
    #
    # INSIDE the read window the FEED IS THE TRUTH (2026-09-29, Quentin's
    # report: events he deleted in Google stayed on the calendar). The rows
    # from GCAL_DAYS_BACK ago forward are replaced by what the feed says now,
    # so an event deleted after it happened leaves the app too. Older rows
    # stay exactly as they were recorded — the feed is not read that far.
    #
    # One guard: a feed that publishes NO past occurrence at all may simply
    # not publish the past (some iCal feeds are a rolling window of the
    # future), and replacing the window from it would wipe the last month. So
    # then only today forward is replaced, as before.
    today_d = date_cls.today()
    today = today_d.isoformat()
    window_start = (today_d - timedelta(days=GCAL_DAYS_BACK)).isoformat()
    publishes_past = any((o.get('start') or '') < today for o in occurrences)
    since = window_start if publishes_past else today
    occurrences = [o for o in occurrences if (o.get('start') or '') >= since]
    conn = get_conn()
    try:
        conn.execute('BEGIN')
        conn.execute('DELETE FROM gcal_event WHERE source_id = ? AND start >= ?',
                     (source_id, since))
        conn.executemany(
            '''INSERT INTO gcal_event (uid, summary, start, end, allday, source_id,
                                       location, description)
               VALUES (?,?,?,?,?,?,?,?)''',
            [(o['uid'], o['summary'], o['start'], o['end'], o['allday'], source_id,
              o.get('location'), o.get('description')) for o in occurrences]
        )
        conn.execute('UPDATE calendar_source SET last_fetched_at = ? WHERE id = ?', (fetched_at, source_id))
        conn.execute('COMMIT')
    except Exception:
        conn.execute('ROLLBACK')
        conn.close()
        raise
    conn.close()


# ANY area can go, completely (2026-09-15). What was filed under it is filed
# under the area's domain instead - the one statement about where it belongs
# that survives - or under nothing when the area had none. It used to be a bare
# DELETE, which left every item pointing at a row that no longer existed and so
# JOINed out of the pool. A routine checklist belongs to its area alone and goes
# with it; a monthly review's status is history and is left as it was.
def delete_area(id):
    conn = get_conn()
    row = conn.execute('SELECT domain_id, parent_id FROM area WHERE id = ?', (id,)).fetchone()
    if row:
        # Its subareas move up a level, into whatever held it.
        conn.execute('UPDATE area SET parent_id = ? WHERE parent_id = ?', (row['parent_id'], id))
        for t in FILED_TABLES:
            conn.execute(f'UPDATE {t} SET domain_id = ?, area_id = NULL WHERE area_id = ?',
                         (row['domain_id'], id))
        conn.execute('DELETE FROM routine_item WHERE area_id = ?', (id,))
        conn.execute('DELETE FROM area WHERE id = ?', (id,))
    conn.commit()
    conn.close()


def set_project_active(id, active):
    conn = get_conn()
    conn.execute('UPDATE area SET active = ? WHERE id = ?', (active, id))
    conn.commit()
    row = conn.execute('SELECT * FROM area WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row)


def set_project_type(id, type):
    conn = get_conn()
    conn.execute('UPDATE area SET type = ? WHERE id = ?', (type, id))
    conn.commit()
    row = conn.execute('SELECT * FROM area WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row)


def get_blocks():
    conn = get_conn()
    apply_due_block_pendings(conn)
    rows = conn.execute('''
        SELECT rb.*, p.name AS project_name, l.name AS location_name
        FROM recurring_block rb
        LEFT JOIN area p ON rb.area_id = p.id
        LEFT JOIN location l ON rb.location_id = l.id
        ORDER BY rb.day_of_week, rb.start_time
    ''').fetchall()
    # What is already dated onto each block travels WITH it: the editor has to
    # be able to say "moves to 07:00 on Wednesday" without a second fetch, and
    # a change you cannot see is one you cannot call off.
    changes = {}
    for c in _block_changes(conn):
        changes.setdefault(c['block_id'], []).append(c)
    conn.close()
    return [dict(r, scheduled_changes=changes.get(r['id'], [])) for r in rows]


def _fetch_block(conn, id):
    return dict(conn.execute(
        'SELECT rb.*, p.name AS project_name, l.name AS location_name FROM recurring_block rb LEFT JOIN area p ON rb.area_id = p.id LEFT JOIN location l ON rb.location_id = l.id WHERE rb.id = ?',
        (id,)
    ).fetchone())


def create_block(label, color, day_of_week, start_time, end_time, area_id, location_id,
                 domain_id=None, description='', priority=None):
    f = filing_updates(area_id, domain_id)
    conn = get_conn()
    cur = conn.execute(
        'INSERT INTO recurring_block (label, color, day_of_week, start_time, end_time, area_id, domain_id, location_id, description, priority) VALUES (?,?,?,?,?,?,?,?,?,?)',
        (label, color, day_of_week, start_time, end_time, f['area_id'], f['domain_id'], location_id,
         description or '', block_priority(priority))
    )
    row_id = cur.lastrowid
    conn.commit()
    result = _fetch_block(conn, row_id)
    conn.close()
    return result


def update_block(id, label, color, day_of_week, start_time, end_time, area_id, location_id,
                 domain_id=None, extra=None):
    f = filing_updates(area_id, domain_id)
    conn = get_conn()
    conn.execute(
        'UPDATE recurring_block SET label=?, color=?, day_of_week=?, start_time=?, end_time=?, area_id=?, domain_id=?, location_id=? WHERE id=?',
        (label, color, day_of_week, start_time, end_time, f['area_id'], f['domain_id'], location_id, id)
    )
    # Description and priority only when the patch SAYS them — a caller that
    # predates them must not blank what is there.
    extra = extra or {}
    if 'description' in extra:
        conn.execute('UPDATE recurring_block SET description = ? WHERE id = ?',
                     (extra['description'] or '', id))
    if 'priority' in extra:
        conn.execute('UPDATE recurring_block SET priority = ? WHERE id = ?',
                     (block_priority(extra['priority']), id))
    conn.commit()
    result = _fetch_block(conn, id)
    conn.close()
    return result


# ── A block change, dated forward ─────────────────────────────
#
# The same store, the same shape and the same cancel path as a gate's — kind
# 'block'. What a block does NOT have is the easing rule: no block is on the
# money path, so a change lands exactly when you said and nothing waits 24h.
# The date is the whole mechanism here.
BLOCK_SCHEDULED_FIELDS = ('label', 'color', 'day_of_week', 'start_time', 'end_time',
                          'area_id', 'domain_id', 'location_id', 'active',
                          'description', 'priority')

BLOCK_PRIORITIES = (1, 2, 3)


# 1, 2 or 3, or None for no priority — whatever shape it arrived in.
def block_priority(value):
    try:
        p = int(value)
    except (TypeError, ValueError):
        return None
    return p if p in BLOCK_PRIORITIES else None

# The pseudo-field a dated removal is filed under, matching the flow half's
# spelling. Not a column, so nothing can UPDATE a block with it.
BLOCK_DELETE_FIELD = 'delete'


def schedule_block_change(id, fields, effective_from):
    conn = get_conn()
    at = datetime.combine(date_cls.fromisoformat(effective_from), datetime.min.time())
    # A date already gone (or today) is not a schedule — it is now, and the
    # caller should have written the row. Landing it immediately keeps the
    # store free of rows that were due before they were written.
    now = datetime.now()
    if at < now:
        at = now
    for field, value in fields.items():
        if field not in BLOCK_SCHEDULED_FIELDS and field != BLOCK_DELETE_FIELD:
            continue
        _unpend_row(conn, 'block', id, field)          # newest intent wins
        _pend_row(conn, 'block', id, field, value, at.isoformat())
    conn.commit()
    out = _block_changes(conn, id)
    conn.close()
    return out


def _block_changes(conn, id=None):
    if id is None:
        rows = conn.execute(
            "SELECT * FROM easing_pending WHERE kind = 'block' ORDER BY effective_date").fetchall()
    else:
        rows = conn.execute(
            """SELECT * FROM easing_pending WHERE kind = 'block' AND row_id = ?
               ORDER BY effective_date""", (id,)).fetchall()
    return [{'block_id': r['row_id'], 'field': r['field'],
             'new_value': _pending_value(r['value']), 'apply_at': r['apply_at'],
             'effective_date': r['effective_date'] or effective_date_for(r['apply_at'])}
            for r in rows]


def block_scheduled_changes(id=None):
    conn = get_conn()
    out = _block_changes(conn, id)
    conn.close()
    return out


def cancel_block_change(id, field):
    conn = get_conn()
    _unpend_row(conn, 'block', id, field)
    conn.commit()
    conn.close()


def apply_due_block_pendings(conn):
    # On READ, the same choke point the routine half uses: block_segments_for
    # and get_blocks are the only ways a block reaches a surface, so there is
    # no scheduler to miss. Until this runs the projection already shows the
    # right thing — this is what makes the ROW agree with it once the day
    # arrives, so the editor stops showing a time that is no longer in force.
    now = datetime.now().isoformat()
    rows = conn.execute(
        """SELECT * FROM easing_pending WHERE kind = 'block' AND apply_at <= ?
           ORDER BY row_id, apply_at""", (now,)).fetchall()
    gone = set()
    for r in rows:
        row_id, field = r['row_id'], r['field']
        if row_id in gone:
            continue
        if field == BLOCK_DELETE_FIELD:
            conn.execute('DELETE FROM recurring_block WHERE id = ?', (row_id,))
            conn.execute("DELETE FROM easing_pending WHERE kind = 'block' AND row_id = ?",
                         (row_id,))
            gone.add(row_id)
            continue
        if field in BLOCK_SCHEDULED_FIELDS:
            conn.execute('UPDATE recurring_block SET ' + field + ' = ? WHERE id = ?',
                         (_pending_value(r['value']), row_id))
        _unpend_row(conn, 'block', row_id, field)
    if rows:
        conn.commit()


def get_todo(date):
    conn = get_conn()
    row = conn.execute('SELECT * FROM daily_todo WHERE date = ?', (date,)).fetchone()
    conn.close()
    return dict(row) if row else None


def create_or_get_todo(date):
    conn = get_conn()
    cur = conn.execute('INSERT OR IGNORE INTO daily_todo (date) VALUES (?)', (date,))
    if cur.rowcount:
        conn.commit()
    row = conn.execute('SELECT * FROM daily_todo WHERE date = ?', (date,)).fetchone()
    conn.close()
    return dict(row)


def update_todo(date, content=None, planning_started_at=None, planning_finished_at=None):
    updates = {}
    if content is not None:
        updates['content'] = content
        updates['updated_at'] = datetime.now(timezone.utc).isoformat()
    if planning_started_at is not None:
        updates['planning_started_at'] = planning_started_at
    if planning_finished_at is not None:
        updates['planning_finished_at'] = planning_finished_at
    if not updates:
        return get_todo(date)
    fields = ', '.join(f'{k} = ?' for k in updates)
    values = list(updates.values()) + [date]
    conn = get_conn()
    conn.execute(f'UPDATE daily_todo SET {fields} WHERE date = ?', values)
    conn.commit()
    row = conn.execute('SELECT * FROM daily_todo WHERE date = ?', (date,)).fetchone()
    conn.close()
    return dict(row)


def mark_todo_unsynced(date):
    conn = get_conn()
    conn.execute('INSERT OR IGNORE INTO todo_sync (date) VALUES (?)', (date,))
    conn.commit()
    conn.close()


def get_unsynced_todos():
    conn = get_conn()
    rows = conn.execute(
        'SELECT t.date, t.content, t.updated_at, t.created_at FROM daily_todo t JOIN todo_sync s ON s.date = t.date'
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def clear_todo_synced(date):
    conn = get_conn()
    conn.execute('DELETE FROM todo_sync WHERE date = ?', (date,))
    conn.commit()
    conn.close()


def apply_remote_todo(date, content, updated_at):
    conn = get_conn()
    conn.execute('INSERT OR IGNORE INTO daily_todo (date) VALUES (?)', (date,))
    conn.execute(
        'UPDATE daily_todo SET content = ?, updated_at = ? WHERE date = ?',
        (content, updated_at, date)
    )
    conn.execute('DELETE FROM todo_sync WHERE date = ?', (date,))
    conn.commit()
    conn.close()


# Inbox cloud sync mirrors the todo design: the unprocessed inbox view is a
# newline blob, LWW by inbox_updated_at, dirty flag inbox_unsynced (settings).

def inbox_content_blob():
    return '\n'.join(i['content'] for i in get_inbox_items())


def get_inbox_sync_state():
    settings = get_settings()
    return {
        'updated_at': settings.get('inbox_updated_at'),
        'unsynced': settings.get('inbox_unsynced') == '1',
    }


def touch_inbox():
    set_setting('inbox_updated_at', datetime.now(timezone.utc).isoformat())
    set_setting('inbox_unsynced', '1')


def mark_inbox_unsynced():
    set_setting('inbox_unsynced', '1')


def clear_inbox_synced():
    set_setting('inbox_unsynced', '0')


def apply_remote_inbox(content, updated_at):
    remote_counts = {}
    for line in (content or '').splitlines():
        line = line.strip()
        if line:
            remote_counts[line] = remote_counts.get(line, 0) + 1
    conn = get_conn()
    # Reconcile only the synced (unprocessed) view; processed items are untouched
    for item in get_inbox_items():
        c = item['content'].strip()
        if remote_counts.get(c):
            remote_counts[c] -= 1
        else:
            conn.execute('DELETE FROM inbox_item WHERE id = ?', (item['id'],))
    for line, count in remote_counts.items():
        for _ in range(count):
            conn.execute('INSERT INTO inbox_item (content) VALUES (?)', (line,))
    conn.commit()
    conn.close()
    set_setting('inbox_updated_at', updated_at)
    set_setting('inbox_unsynced', '0')


# Pending todo-submitted pushes to the QR Worker: queued on planning finish,
# retried until the Worker confirms, dropped once the date has passed (the
# charge window has already been judged by then).

def queue_todo_push(node_id, date):
    conn = get_conn()
    conn.execute('INSERT OR IGNORE INTO qr_todo_push (node_id, date) VALUES (?, ?)', (node_id, date))
    conn.commit()
    conn.close()


def pending_todo_pushes():
    conn = get_conn()
    conn.execute('DELETE FROM qr_todo_push WHERE date < ?', (date_cls.today().isoformat(),))
    conn.commit()
    rows = conn.execute('SELECT node_id, date FROM qr_todo_push').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def clear_todo_push(node_id, date):
    conn = get_conn()
    conn.execute('DELETE FROM qr_todo_push WHERE node_id = ? AND date = ?', (node_id, date))
    conn.commit()
    conn.close()


# Daily db backup: binary snapshot (backups/tracker-<date>.db, local only,
# pruned) + deterministic SQL dump (backups/tracker.sql, git-tracked so git
# history doubles as point-in-time recovery). Restore: copy a snapshot over
# tracker.db, or `sqlite3 tracker.db ".read backups/tracker.sql"` on an
# empty file.

BACKUPS_DIR = 'backups'
BACKUP_KEEP = 14


def backup_db():
    os.makedirs(BACKUPS_DIR, exist_ok=True)
    today = date_cls.today().isoformat()
    src = get_conn()
    dest = sqlite3.connect(os.path.join(BACKUPS_DIR, f'tracker-{today}.db'))
    src.backup(dest)
    dest.close()
    with open(os.path.join(BACKUPS_DIR, 'tracker.sql'), 'w', encoding='utf-8', newline='\n') as f:
        for line in src.iterdump():
            f.write(line + '\n')
    src.close()
    # Plaintext copies of everything: readable by their owner only
    # (backup_test). Windows has no mode bits to set.
    if os.name == 'posix':
        for name in (f'tracker-{today}.db', 'tracker.sql'):
            os.chmod(os.path.join(BACKUPS_DIR, name), 0o600)
    snapshots = sorted(f for f in os.listdir(BACKUPS_DIR)
                       if re.match(r'tracker-\d{4}-\d{2}-\d{2}\.db$', f))
    for old in snapshots[:-BACKUP_KEEP]:
        os.remove(os.path.join(BACKUPS_DIR, old))
    set_setting('last_backup_date', today)


def get_settings():
    conn = get_conn()
    rows = conn.execute('SELECT key, value FROM setting').fetchall()
    conn.close()
    return {r['key']: r['value'] for r in rows}


def set_setting(key, value):
    conn = get_conn()
    if value is None:
        conn.execute('DELETE FROM setting WHERE key = ?', (key,))
    else:
        conn.execute(
            'INSERT INTO setting (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value',
            (key, value)
        )
    conn.commit()
    conn.close()


# THE VISION HORIZON'S PHOTOS (2026-10-07): files in the data dir, not rows —
# the db is dumped into backups/ and a photo is megabytes. The name is the
# order (a stamp first) and the only key; an undo puts a photo back under the
# name it had, so it lands where it was.
VISION_DIR = 'vision'
VISION_TYPES = {'image/jpeg': 'jpg', 'image/png': 'png', 'image/webp': 'webp', 'image/gif': 'gif'}
# The one name a stored photo has. heic/heif only ever reach gate-photos/.
VISION_NAME = re.compile(r'^\d{14}-[0-9a-f]{6}\.(jpg|png|webp|gif|heic|heif)$')
# A gate's proof also takes an iPhone's HEIC as it is: no browser can draw
# one, so the desktop judge converts it for Claude (photo_judge.readable).
GATE_PHOTO_TYPES = dict(VISION_TYPES, **{'image/heic': 'heic', 'image/heif': 'heif'})


def vision_photos():
    if not os.path.isdir(VISION_DIR):
        return []
    return sorted(n for n in os.listdir(VISION_DIR) if VISION_NAME.match(n))


# A photo is a FILE in the data dir, never the db. ONE writer, shared by
# Vision and the photo gates' proofs; None for anything not an image.
def save_photo(folder, data, mime, name=None, types=VISION_TYPES):
    ext = types.get(mime)
    if not ext:
        return None
    if not (name and VISION_NAME.match(name) and name.endswith('.' + ext)
            and not os.path.exists(os.path.join(folder, name))):
        name = '%s-%s.%s' % (datetime.now().strftime('%Y%m%d%H%M%S'), uuid.uuid4().hex[:6], ext)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, name), 'wb') as f:
        f.write(data)
    return name


GATE_PHOTO_DIR = 'gate-photos'
# An image pasted into a markdown document (2026-11-09, Quentin's
# instruction): the document holds `![](/doc-images/<name>)`, the file lives
# here. Never deleted with the text — an undo puts the link back, and the
# file has to still be there to answer it.
DOC_IMAGE_DIR = 'doc-images'


def vision_add(data, mime, name=None):
    name = save_photo(VISION_DIR, data, mime, name)
    if not name:
        return None
    # VISION IS ONE PHOTO (2026-10-19): the new one replaces what was there.
    for old in vision_photos():
        if old != name:
            os.remove(os.path.join(VISION_DIR, old))
    return name


def vision_remove(name):
    path = os.path.join(VISION_DIR, name)
    if not VISION_NAME.match(name) or not os.path.exists(path):
        return False
    os.remove(path)
    return True


def delete_block(id):
    conn = get_conn()
    conn.execute('DELETE FROM recurring_block WHERE id = ?', (id,))
    # A change dated onto a block that no longer exists would sit in the store
    # for ever and re-appear against whatever row later took the id. The gate
    # half does the same in qr_delete_node — every door owes the rule.
    conn.execute("DELETE FROM easing_pending WHERE kind = 'block' AND row_id = ?", (id,))
    conn.commit()
    conn.close()


def get_overrides_for_date(date):
    prev = (date_cls.fromisoformat(date) - timedelta(days=1)).isoformat()
    conn = get_conn()
    rows = conn.execute(
        'SELECT * FROM block_override WHERE date IN (?, ?)', (date, prev)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def upsert_override(block_id, date, **fields):
    conn = get_conn()
    row = conn.execute(
        'SELECT * FROM block_override WHERE block_id = ? AND date = ?', (block_id, date)
    ).fetchone()
    if row:
        sets = ', '.join(f'{k} = ?' for k in fields)
        conn.execute(f'UPDATE block_override SET {sets} WHERE id = ?', list(fields.values()) + [row['id']])
        row_id = row['id']
    else:
        if 'cancelled' not in fields:
            fields['cancelled'] = 0
        cols = ['block_id', 'date'] + list(fields)
        placeholders = ', '.join('?' * len(cols))
        cur = conn.execute(
            f'INSERT INTO block_override ({", ".join(cols)}) VALUES ({placeholders})',
            [block_id, date] + list(fields.values())
        )
        row_id = cur.lastrowid
    conn.commit()
    row = conn.execute('SELECT * FROM block_override WHERE id = ?', (row_id,)).fetchone()
    conn.close()
    return dict(row)


def delete_override(id):
    conn = get_conn()
    conn.execute('DELETE FROM block_override WHERE id = ?', (id,))
    conn.commit()
    conn.close()


# ── Day blocks: the LOCAL half of the schedule (see the day_block table) ──

DAY_BLOCK_FIELDS = ('date', 'start_min', 'end_min', 'label', 'color', 'location_id',
                    'description')


def get_day_blocks(start_ymd, end_ymd):
    conn = get_conn()
    rows = conn.execute('SELECT * FROM day_block WHERE date BETWEEN ? AND ? '
                        'ORDER BY date, start_min, id', (start_ymd, end_ymd)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_day_block(id):
    conn = get_conn()
    row = conn.execute('SELECT * FROM day_block WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def create_day_block(ymd, start_min, end_min, label, color, area_id=None, domain_id=None,
                     location_id=None, description='', id=None):
    f = filing_updates(area_id, domain_id)
    # `id` re-inserts an ORIGINAL id — an undo of a delete, the inbox restore
    # idiom — so anything still holding the old id points at the row again.
    conn = get_conn()
    cur = conn.execute(
        'INSERT INTO day_block (id, date, start_min, end_min, label, color, area_id, domain_id,'
        ' location_id, description) VALUES (?,?,?,?,?,?,?,?,?,?)',
        (id or None, ymd, int(start_min), int(end_min), label, color, f['area_id'],
         f['domain_id'], location_id or None, description or ''))
    conn.commit()
    row_id = id or cur.lastrowid
    conn.close()
    return get_day_block(row_id)


# A BLOCK'S TASKS GO WHERE IT GOES (2026-11-28): a block's tasks are what is
# placed at its START with no event anchor (wkTasksAt), so moving the block
# used to leave them behind at the old minute. They move with it now — same
# date only, since another date is another day's list. A grouping's length
# is its block's, so a block stretched on the calendar keeps that length.
def update_day_block(id, fields):
    updates = {k: fields[k] for k in DAY_BLOCK_FIELDS if k in fields}
    if 'area_id' in fields or 'domain_id' in fields:
        updates.update(filing_updates(fields.get('area_id'), fields.get('domain_id')))
    if updates:
        conn = get_conn()
        before = conn.execute('SELECT * FROM day_block WHERE id = ?', (id,)).fetchone()
        sets = ', '.join(f'{k} = ?' for k in updates)
        conn.execute(f'UPDATE day_block SET {sets} WHERE id = ?', list(updates.values()) + [id])
        if (before and 'start_min' in updates and int(updates['start_min']) != before['start_min']
                and updates.get('date', before['date']) == before['date']):
            conn.execute('UPDATE engage_placement SET minute = ? WHERE date = ? AND minute = ? '
                         'AND anchor IS NULL', (int(updates['start_min']), before['date'],
                                                before['start_min']))
        after = conn.execute('SELECT * FROM day_block WHERE id = ?', (id,)).fetchone()
        if after and after['group_id']:
            conn.execute('UPDATE block_group SET label = ?, dur_min = ? WHERE id = ?',
                         (after['label'], after['end_min'] - after['start_min'], after['group_id']))
        conn.commit()
        conn.close()
    return get_day_block(id)


def delete_day_block(id):
    conn = get_conn()
    conn.execute('DELETE FROM day_block WHERE id = ?', (id,))
    conn.commit()
    conn.close()


# ── GROUPINGS (block_group; see init_db) ──────────────────────────

# A GROUPING READS AS ITS PLAN LINE WOULD (2026-11-28, Quentin's
# instruction: consistent with the plan block's data type). Its name is the
# line's words — `CATEGORY: title @ place` — read by day_plan.split_label
# and resolved by _plan_block, so its category, title, place, colour and
# area are the answers that line gets on a day, and its to-dos are served in
# a plan task's shape. Nothing here (or in the panel) re-reads a label.
def _label_block(names, label, dur_min):
    cat, title, loc = day_plan.split_label(label)
    return _plan_block(names, {'start': 0, 'end': dur_min, 'cat': cat, 'title': title, 'loc': loc,
                               'notes': [], 'tasks': [], 'kids': [], 'line': None, 'gate': False}, 0)


def _group_row(conn, g, names=None):
    b = _label_block(names or _plan_names(conn), g['label'], g['dur_min'])
    tasks = [{'id': r['id'], 'text': r['content'], 'struck': False} for r in conn.execute(
        'SELECT i.id, i.content FROM block_group_task t JOIN inbox_item i ON i.id = t.item_id '
        'WHERE t.group_id = ? ORDER BY t.position, t.rowid', (g['id'],))]
    placed = conn.execute('SELECT id, date, start_min, end_min FROM day_block WHERE group_id = ?',
                          (g['id'],)).fetchone()
    return dict(g, tasks=tasks, color=b['color'], category=b['category'], title=b['title'],
                loc=day_plan.split_label(g['label'])[2], area_id=b['area_id'],
                domain_id=b['domain_id'], location_id=b['location_id'],
                placed=dict(placed) if placed else None)


def get_groups():
    conn = get_conn()
    names = _plan_names(conn)
    rows = [_group_row(conn, g, names) for g in conn.execute(
        'SELECT * FROM block_group ORDER BY position IS NULL, position, id')]
    conn.close()
    return rows


def get_group(id):
    conn = get_conn()
    g = conn.execute('SELECT * FROM block_group WHERE id = ?', (id,)).fetchone()
    row = _group_row(conn, g) if g else None
    conn.close()
    return row


# `id` and `tasks` come only from an undo replaying a delete.
def create_group(label, dur_min, id=None, tasks=(), gate=False):
    conn = get_conn()
    cur = conn.execute('INSERT INTO block_group (id, label, dur_min, gate) VALUES (?, ?, ?, ?)',
                       (id or None, label, int(dur_min), int(gate or 0)))
    gid = id or cur.lastrowid
    for n, item_id in enumerate(tasks):
        conn.execute('INSERT OR IGNORE INTO block_group_task (group_id, item_id, position) VALUES (?, ?, ?)',
                     (gid, item_id, n))
    conn.commit()
    conn.close()
    return get_group(gid)


# `title` renames it inside its own grammar: the category and place stay.
def update_group(id, fields):
    conn = get_conn()
    fields = dict(fields)
    if 'title' in fields:
        g = conn.execute('SELECT label FROM block_group WHERE id = ?', (id,)).fetchone()
        cat, _, loc = day_plan.split_label(g['label'] if g else '')
        label = day_plan.join_label(cat, fields.pop('title'), loc)
        if label:
            fields['label'] = label
    for k in ('label', 'dur_min'):
        if k in fields:
            conn.execute(f'UPDATE block_group SET {k} = ? WHERE id = ?', (fields[k], id))
    # A placed grouping IS its block: a new name or length is the block's too.
    b = conn.execute('SELECT * FROM day_block WHERE group_id = ?', (id,)).fetchone()
    if b and 'label' in fields:
        conn.execute('UPDATE day_block SET label = ? WHERE id = ?', (fields['label'], b['id']))
    if b and 'dur_min' in fields:
        conn.execute('UPDATE day_block SET end_min = ? WHERE id = ?',
                     (b['start_min'] + int(fields['dur_min']), b['id']))
    conn.commit()
    conn.close()
    return get_group(id)


def delete_group(id):
    conn = get_conn()
    conn.execute('DELETE FROM block_group_task WHERE group_id = ?', (id,))
    conn.execute('DELETE FROM block_group WHERE id = ?', (id,))
    conn.commit()
    conn.close()


def group_add_task(id, item_id, position=None):
    conn = get_conn()
    if position is None:
        position = conn.execute('SELECT COALESCE(MAX(position), -1) + 1 FROM block_group_task '
                                'WHERE group_id = ?', (id,)).fetchone()[0]
    conn.execute('INSERT OR REPLACE INTO block_group_task (group_id, item_id, position) VALUES (?, ?, ?)',
                 (id, item_id, position))
    conn.commit()
    conn.close()
    return get_group(id)


def group_remove_task(id, item_id):
    conn = get_conn()
    conn.execute('DELETE FROM block_group_task WHERE group_id = ? AND item_id = ?', (id, item_id))
    conn.commit()
    conn.close()
    return get_group(id)


# A GROUPING IS A PLAN BLOCK (2026-11-28, Quentin's instruction: "groupings
# should be the same datatype as a plan block"). Put down on a day it is a
# LINE in that day's plan, its to-dos the `*` lines under it, and the
# grouping row goes: the text is its one editor from then on. Any plan block
# taken off a day (plan_block_group) becomes a grouping again. These two
# build the text and the row; app.py writes the text through the plan's one
# door (_write_day_plan), so the lock, the to-do sync and the gates' commit
# all apply. Returns (text, line, error).
def group_plan_text(id, ymd, start_min):
    g = get_group(id)
    if not g:
        return None, None, 'no such grouping'
    body = get_day_plan(ymd)['body']
    start = int(start_min)
    text, line = day_plan.insert_block(body, start, start + g['dur_min'], g['label'],
                                       [(t['text'], t['id']) for t in g['tasks']], gate=int(g.get('gate') or 0))
    if text is None:
        return None, None, 'That time cannot be written into the plan without changing its other lines.'
    return text, line, None


# The plan block on `line` (or at `start` with `label`, an undo's address) as
# a grouping's fields, and the plan without it. Returns (text, fields, error).
def plan_block_group(ymd, line=None, start=None, label=None):
    body = get_day_plan(ymd)['body']
    it = day_plan.find_block(body, line=line, start=start, label=label)
    if not it:
        return None, None, 'That block is no longer in the plan.'
    text, err = day_plan.remove_block(body, it)
    if err:
        return None, None, err
    tasks = [t['id'] for t in it['tasks'] if t['id'] and not t['struck']]
    return text, {'label': day_plan.full_label(it), 'dur_min': max(15, it['end'] - it['start']),
                  'tasks': tasks, 'start': it['start'], 'end': it['end'],
                  'gate': 2 if it['strict'] else int(it['gate'])}, None


# The plan block on `line` dropped on a block of its category at `start`:
# the plan with it nested there (day_plan.nest_block). Returns (text, line,
# error); app.py writes the text through the plan's one door.
def plan_block_nest(ymd, line, start):
    body = get_day_plan(ymd)['body']
    it = day_plan.find_block(body, line=line)
    if not it:
        return None, None, 'That block is no longer in the plan.'
    return day_plan.nest_block(body, it, int(start))


# A grouping placed before 2026-11-28 was a day_block (group_id); placing
# one now writes a plan line instead. Kept only so such a block can float.
def place_group(id, ymd, start_min):
    conn = get_conn()
    g = conn.execute('SELECT * FROM block_group WHERE id = ?', (id,)).fetchone()
    if not g:
        conn.close()
        return None
    conn.execute('DELETE FROM day_block WHERE group_id = ?', (id,))
    b = _label_block(_plan_names(conn), g['label'], g['dur_min'])
    f = filing_updates(b['area_id'], None if b['area_id'] else b['domain_id'])
    start = int(start_min)
    conn.execute('INSERT INTO day_block (date, start_min, end_min, label, color, area_id, domain_id, group_id)'
                 ' VALUES (?,?,?,?,?,?,?,?)', (ymd, start, start + g['dur_min'], g['label'],
                                               b['color'], f['area_id'], f['domain_id'], id))
    for t in conn.execute('SELECT item_id FROM block_group_task WHERE group_id = ? ORDER BY position',
                          (id,)).fetchall():
        conn.execute('INSERT OR REPLACE INTO engage_placement (date, item_id, minute, anchor) '
                     'VALUES (?, ?, ?, NULL)', (ymd, t['item_id'], start))
        _plan_placed(conn, ymd, t['item_id'])
    conn.execute('DELETE FROM block_group_task WHERE group_id = ?', (id,))
    conn.commit()
    conn.close()
    return get_group(id)


# BACK TO THE STAGING: what the block carries at its start comes back as the
# grouping's to-dos (a task added on the calendar included), and the block
# goes.
def float_group(id):
    conn = get_conn()
    b = conn.execute('SELECT * FROM day_block WHERE group_id = ?', (id,)).fetchone()
    if b:
        items = [r['item_id'] for r in conn.execute(
            'SELECT item_id FROM engage_placement WHERE date = ? AND minute = ? AND anchor IS NULL',
            (b['date'], b['start_min']))]
        top = conn.execute('SELECT COALESCE(MAX(position), -1) + 1 FROM block_group_task WHERE group_id = ?',
                           (id,)).fetchone()[0]
        for n, item_id in enumerate(items):
            conn.execute('INSERT OR IGNORE INTO block_group_task (group_id, item_id, position) VALUES (?, ?, ?)',
                         (id, item_id, top + n))
            conn.execute('DELETE FROM engage_placement WHERE date = ? AND item_id = ?', (b['date'], item_id))
            _plan_unplaced(conn, b['date'], item_id)
        conn.execute('UPDATE block_group SET dur_min = ?, label = ? WHERE id = ?',
                     (b['end_min'] - b['start_min'], b['label'], id))
        conn.execute('DELETE FROM day_block WHERE id = ?', (b['id'],))
    conn.commit()
    conn.close()
    return get_group(id)


def validate_no_overlap(day_of_week, start_time, end_time, exclude_id=None):
    conn = get_conn()
    query = '''
        SELECT label FROM recurring_block
        WHERE day_of_week = ? AND active = 1
          AND start_time < ? AND end_time > ?
    '''
    params = [day_of_week, end_time, start_time]
    if exclude_id is not None:
        query += ' AND id != ?'
        params.append(exclude_id)
    row = conn.execute(query, params).fetchone()
    conn.close()
    return row['label'] if row else None


def _sheets_key(row):
    # Content, not position: the row number moves whenever a row is inserted
    # above it, and a key that moved would re-seed the same reading as a new
    # item every time the sheet was edited.
    return f"{row['course']}:{row['title']}:{row['due_date']}"


def sheets_area_id(conn, area_name=''):
    """Which area seeded rows are filed under.

    Named rather than numbered: the id of "Academics" is not knowable from
    config on a machine whose db was built somewhere else, and a WRONG id is
    silently the wrong area. An unmatched or unset name files them under no
    area, which is a real filing now: an unfiled action is in every pool.
    """
    name = (area_name or '').strip()
    if name:
        row = conn.execute(
            'SELECT id FROM area WHERE active = 1 AND lower(name) = lower(?) LIMIT 1',
            (name,)).fetchone()
        if row:
            return row['id']
    return None


def _sheets_deadline(due):
    # The sheet writes M/D with no year (1/25, 12/6). deadline is display and
    # sort only - it gates nothing - so a best-effort parse is safe here, and
    # anything unrecognised is left null rather than guessed into a wrong year.
    text = (due or '').strip()
    if not text:
        return None
    parts = text.replace('-', '/').split('/')
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    today = date_cls.today()
    if len(nums) == 2:
        month, day = nums
        year = today.year
        # A month far behind us is next year's, not a date eleven months past.
        if month < today.month - 6:
            year += 1
    elif len(nums) == 3 and nums[0] > 31:
        year, month, day = nums
    elif len(nums) == 3:
        month, day, year = nums
        if year < 100:
            year += 2000
    else:
        return None
    try:
        return date_cls(year, month, day).isoformat()
    except ValueError:
        return None


def delete_inbox_item_conn(conn, id):
    # delete_inbox_item's body against a caller's connection. The seeding pass
    # retracts inside its own transaction, and opening a second connection to
    # the same file mid-write is how a session deadlocks on its own lock.
    conn.execute("""UPDATE inbox_item
                    SET project_id = (SELECT project_id FROM inbox_item WHERE id = ?)
                    WHERE project_id = ?""", (id, id))
    conn.execute("""UPDATE inbox_item
                    SET after_id = (SELECT after_id FROM inbox_item WHERE id = ?)
                    WHERE after_id = ?""", (id, id))
    conn.execute('DELETE FROM inbox_item WHERE id = ?', (id,))
    conn.execute('DELETE FROM engage_placement WHERE item_id = ?', (id,))
    _plan_edit_lines(conn, id, day_plan.strike_line)


def seed_sheets_items(feed, area_name=''):
    """Make the sheet's outstanding rows real items, and retract what it drops.

    The SHEET is the source of truth for which rows exist and whether they are
    done; the app owns everything the sheet has no opinion about (area, tags,
    notes, placement), which is why those survive a refresh untouched.

    Qualifying is the sheet's own rule, unchanged: due_yes AND NOT done - the
    `G||B&&!BLACK` column true, the DONE checkbox false.

    Three cases, and the third is the one worth stating:
      - key is new                 -> seed an item, remember the address
      - key is known, item alive   -> refresh the ADDRESS only (rows move)
      - key is known, item GONE    -> leave it alone. The item was finished or
        trashed by hand; re-seeding it is exactly the loop the ledger exists to
        break. occasion_mint's rule, for the same reason.
    """
    rows = feed.get('rows') or []
    tab = feed.get('tab') or ''
    done_col, title_col = feed.get('done_col'), feed.get('title_col')
    qualifying = [r for r in rows if r.get('due_yes') and not r.get('done')]

    conn = get_conn()
    area_id = sheets_area_id(conn, area_name)

    known = {r['sheets_key']: dict(r) for r in conn.execute(
        'SELECT * FROM sheets_item_seed WHERE tab = ?', (tab,)).fetchall()}
    seen, seeded = set(), 0

    for r in qualifying:
        key = _sheets_key(r)
        seen.add(key)
        if key in known:
            # Address refresh. The row number is re-read every time precisely
            # because it is the one field the sheet can change under us.
            conn.execute(
                """UPDATE sheets_item_seed
                   SET row_number = ?, done_col = ?, title_col = ?, title = ?
                   WHERE sheets_key = ?""",
                (r['row_number'], done_col, title_col, r['title'], key))
            continue
        cur = conn.execute(
            """INSERT INTO inbox_item (content, status, kind, area_id, deadline)
               VALUES (?, 'active', 'item', ?, ?)""",
            (r['title'], area_id, _sheets_deadline(r.get('due_date'))))
        conn.execute(
            """INSERT INTO sheets_item_seed
                 (sheets_key, item_id, tab, row_number, done_col, title_col, title)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (key, cur.lastrowid, tab, r['row_number'], done_col, title_col,
             r['title']))
        seeded += 1

    # RECONCILE. A key the sheet no longer offers has been ticked there, has
    # lost its G||B&&!BLACK, or has been deleted outright - all three mean the
    # same thing here: the sheet is no longer asking for it. The seeded item
    # goes with it, and so does the ledger row, so that a row RESTORED in the
    # sheet seeds afresh instead of being remembered as already done.
    retracted = 0
    for key, prior in known.items():
        if key in seen:
            continue
        if prior['item_id'] is not None:
            delete_inbox_item_conn(conn, prior['item_id'])
        conn.execute('DELETE FROM sheets_item_seed WHERE sheets_key = ?', (key,))
        retracted += 1

    conn.commit()
    conn.close()
    return {'seeded': seeded, 'retracted': retracted, 'area_id': area_id}


def sheets_seed_for_item(item_id):
    """The sheet address of a seeded item, or None if it did not come from one."""
    conn = get_conn()
    row = conn.execute(
        'SELECT * FROM sheets_item_seed WHERE item_id = ?', (item_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_sheets_seeded_ids():
    """item_id -> sheets_key, so a surface can say which rows the sheet owns."""
    conn = get_conn()
    rows = conn.execute(
        'SELECT item_id, sheets_key FROM sheets_item_seed WHERE item_id IS NOT NULL'
    ).fetchall()
    conn.close()
    return {r['item_id']: r['sheets_key'] for r in rows}


def mark_sheets_written_back(item_id, written):
    conn = get_conn()
    conn.execute('UPDATE sheets_item_seed SET written_back = ? WHERE item_id = ?',
                 (1 if written else 0, item_id))
    conn.commit()
    conn.close()


def clear_sheets_seeds(tab):
    """CASCADE: the tab stopped being this app's feed, so its memos are void.

    Pointing the app at a different tab (or clearing the feed) leaves rows
    addressing a sheet nothing reads any more - a stale row_number in a table
    whose whole job is to be an accurate address. The seeded ITEMS are left
    standing: they are real work that was really outstanding, and deleting
    somebody's actions because a config field changed is not a cascade, it is
    data loss.
    """
    conn = get_conn()
    cur = conn.execute('DELETE FROM sheets_item_seed WHERE tab = ?', (tab,))
    conn.commit()
    conn.close()
    return cur.rowcount


# --- Experiments ---


# --- Block Feedback ---

def upsert_block_feedback(block_id, date, positive):
    conn = get_conn()
    cur = conn.execute(
        'INSERT OR REPLACE INTO block_feedback (block_id, date, positive) VALUES (?,?,?)',
        (block_id, date, 1 if positive else 0)
    )
    row_id = cur.lastrowid
    conn.commit()
    row = conn.execute('SELECT * FROM block_feedback WHERE id = ?', (row_id,)).fetchone()
    conn.close()
    return dict(row)


def get_block_hit_rate(area_id=None, since=None, until=None):
    conn = get_conn()
    params = []
    where = []
    if area_id is not None:
        where.append('rb.area_id = ?')
        params.append(area_id)
    if since:
        where.append('bf.date >= ?')
        params.append(since)
    if until:
        where.append('bf.date <= ?')
        params.append(until)
    where_clause = ('WHERE ' + ' AND '.join(where)) if where else ''
    rows = conn.execute(f'''
        SELECT bf.positive FROM block_feedback bf
        JOIN recurring_block rb ON bf.block_id = rb.id
        {where_clause}
    ''', params).fetchall()
    conn.close()
    total = len(rows)
    pos = sum(1 for r in rows if r['positive'])
    if total == 0:
        return {'positive': 0, 'total': 0, 'display': '–'}
    return {'positive': pos, 'total': total, 'display': f'{pos}/{total}'}


# --- Review Status ---

def get_review_status():
    import json as _json
    from datetime import datetime, timedelta
    conn = get_conn()
    rows = conn.execute('''
        SELECT 'yearly' AS cadence, MAX(created_at) AS last_date FROM yearly_review
        UNION ALL
        SELECT 'quarterly', MAX(created_at) FROM (
            SELECT created_at FROM quarterly_review
            UNION ALL SELECT created_at FROM yearly_review
        )
        UNION ALL
        SELECT 'monthly', MAX(created_at) FROM (
            SELECT created_at FROM monthly_review
            UNION ALL SELECT created_at FROM quarterly_review
            UNION ALL SELECT created_at FROM yearly_review
        )
        UNION ALL
        SELECT 'weekly', MAX(created_at) FROM (
            SELECT created_at FROM weekly_review
            UNION ALL SELECT created_at FROM monthly_review
            UNION ALL SELECT created_at FROM quarterly_review
            UNION ALL SELECT created_at FROM yearly_review
        )
    ''').fetchall()
    conn.close()
    dates = {r['cadence']: r['last_date'] for r in rows}
    priority = ['yearly', 'quarterly', 'monthly', 'weekly']
    # Calendar-anchored: each cadence is due from its period start (Sunday /
    # 1st of month / quarter start / Jan 1) until completed within the period,
    # even if the previous one was completed late
    today = date_cls.today()
    period_start = {
        'yearly': today.replace(month=1, day=1),
        'quarterly': today.replace(month=((today.month - 1) // 3) * 3 + 1, day=1),
        'monthly': today.replace(day=1),
        'weekly': today - timedelta(days=(today.weekday() + 1) % 7),
    }
    due = None
    for cadence in priority:
        last = dates.get(cadence)
        if last is None:
            due = cadence
            break
        last_dt = datetime.fromisoformat(last.replace(' ', 'T').split('.')[0])
        last_local = last_dt.replace(tzinfo=timezone.utc).astimezone().date()
        if last_local < period_start[cadence]:
            due = cadence
            break

    def _fmt(d):
        return d[:10] if d else None

    return {
        'due': due,
        'last_weekly': _fmt(dates.get('weekly')),
        'last_monthly': _fmt(dates.get('monthly')),
        'last_quarterly': _fmt(dates.get('quarterly')),
        'last_yearly': _fmt(dates.get('yearly')),
    }


# --- Weekly Reviews ---

def create_weekly_review(data):
    import json as _json
    focuses = data.get('next_focuses')
    if isinstance(focuses, list):
        focuses = _json.dumps(focuses)
    conn = get_conn()
    conn.execute(
        '''INSERT INTO weekly_review (week_start_date, learning_capture, next_focuses, inbox_cleared_at)
           VALUES (?,?,?,?)
           ON CONFLICT(week_start_date) DO UPDATE SET
             learning_capture = excluded.learning_capture,
             next_focuses = excluded.next_focuses,
             inbox_cleared_at = excluded.inbox_cleared_at,
             created_at = datetime('now','localtime')''',
        (data['week_start_date'], data['learning_capture'], focuses,
         data.get('inbox_cleared_at'))
    )
    conn.commit()
    row = conn.execute(
        'SELECT * FROM weekly_review WHERE week_start_date = ?', (data['week_start_date'],)
    ).fetchone()
    conn.close()
    r = dict(row)
    if r.get('next_focuses'):
        r['next_focuses'] = _json.loads(r['next_focuses'])
    return r


def get_weekly_reviews(limit=4):
    import json as _json
    conn = get_conn()
    rows = conn.execute(
        'SELECT * FROM weekly_review ORDER BY week_start_date DESC LIMIT ?', (limit,)
    ).fetchall()
    conn.close()
    result = []
    for row in rows:
        r = dict(row)
        if r.get('next_focuses'):
            r['next_focuses'] = _json.loads(r['next_focuses'])
        result.append(r)
    return result


# --- Journal (daily bottleneck / experiment / rating + weekly habit) ---

def _ts_key(ts):
    if not ts:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(ts).replace('Z', '+00:00').replace(' ', 'T'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)


# ── THE JOURNAL IS METRICS NOW (2026-08-17) ──────────────────
#
# A 1-7 rating IS a scale metric and a nightly prompt IS a text metric, so the
# journal was a second self-monitoring system with its own table, its own
# surface and no history anyone could read — while `metric` / `metric_entry`
# collected answers nightly that NOTHING rendered. One store, one page.
#
# `journal_day` is kept as the MIGRATION SOURCE and never written again, the
# same treatment gtd_review.steps, time_preset and qr_pending_change got.
# habit_mark does NOT come along: a habit's marks are the habit system's
# (`/api/habits/<id>/mark`), and that column was the older way of asking.
#
# (setting key, name, kind, prompt)
JOURNAL_METRICS = (
    ('journal_metric_rating', 'Day rating', 'scale', 'How was today?'),
    ('journal_metric_bottleneck', 'Overreaction',
     'text', 'What interesting way did you subconsciously overreact today?'),
    ('journal_metric_problem', 'Solvable problem',
     'text', 'What is a formulation of a problem you have that you can explicitly solve?'),
    ('journal_metric_experiment', 'Experiment note',
     'text', 'How did the experiment feel today?'),
)

# The WORDING of a journal question is Quentin's to change (Settings -> Metrics
# writes the questions, and these are ordinary metric rows once minted), so the
# seed above only ever reaches a db that does not have the row yet. Rewording an
# EXISTING one therefore takes a migration, and it runs ONCE, recorded -- the
# journal_metrics_migrated idiom, and for the same reason: a rewritten prompt
# looks exactly like a hand-edited one, so re-running would silently undo an
# edit made after this landed. The key is dated so a LATER rewording is its own
# entry rather than a clearing of this one.
#
# (setting key, metric setting key, old prompt it is allowed to replace,
#  new name, new prompt)
JOURNAL_REWORDS = (
    ('journal_prompt_reword_260819', 'journal_metric_bottleneck',
     'What do you want to do better tomorrow?',
     'Overreaction', 'What interesting way did you subconsciously overreact today?'),
)

# The step id these entries are filed under. The nightly journal is a PAGE, not
# a metrics step, so it has no step of its own to name — and 0 is not a
# flow_step id, so it can never collide with a real one. Keeping the column
# honest matters: (date, metric_id, step_id) is what stops the night's answer
# overwriting the morning's, and this is simply a fourth asker.
JOURNAL_STEP_ID = 0


def _journal_metric_ids(conn):
    out = {}
    for key, name, kind, prompt in JOURNAL_METRICS:
        row = conn.execute('SELECT value FROM setting WHERE key = ?', (key,)).fetchone()
        mid = int(row['value']) if row and str(row['value']).isdigit() else None
        if mid is not None:
            if not conn.execute('SELECT 1 FROM metric WHERE id = ?', (mid,)).fetchone():
                mid = None                      # deleted; mint it again below
        if mid is None:
            pos = conn.execute(
                'SELECT COALESCE(MAX(position), 0) + 1 AS p FROM metric').fetchone()['p']
            cur = conn.execute(
                '''INSERT INTO metric (name, kind, prompt, scale_min, scale_max, position)
                   VALUES (?, ?, ?, 1, 7, ?)''', (name, kind, prompt, pos))
            mid = cur.lastrowid
            conn.execute('INSERT OR REPLACE INTO setting (key, value) VALUES (?, ?)',
                         (key, str(mid)))
        out[key] = mid
    return out


def journal_metric_ids():
    conn = get_conn()
    ids = _journal_metric_ids(conn)
    conn.commit()
    conn.close()
    return ids


# API field -> metric. The three original names are also journal_day COLUMNS,
# which is what the migration below reads; a field added later (problem) has no
# column and is skipped there by the `field in r.keys()` guard, because there is
# no history of a question that was never asked.
_JOURNAL_FIELD_KEYS = {'rating': 'journal_metric_rating',
                       'bottleneck': 'journal_metric_bottleneck',
                       'problem': 'journal_metric_problem',
                       'active_experiment': 'journal_metric_experiment'}

# The empty day, in the shape the nightly page and the runner expect. One
# definition, so a new question cannot be added to the read and forgotten in the
# write -- they disagreed about `problem` for exactly as long as it took to
# notice the field vanishing on a day with no answers.
def _empty_journal_day(date):
    return {'date': date, 'bottleneck': '', 'problem': '',
            'active_experiment': '', 'rating': None}


def _migrate_journal_metrics(conn):
    # ONCE, and recorded — a converted row still looks convertible, the same
    # reason setting.utc_stamps_localised exists. Never clear it to "re-run".
    done = conn.execute(
        "SELECT value FROM setting WHERE key = 'journal_metrics_migrated'").fetchone()
    if done:
        return
    try:
        rows = conn.execute('SELECT * FROM journal_day ORDER BY date').fetchall()
    except sqlite3.OperationalError:
        rows = []
    ids = _journal_metric_ids(conn)
    moved = 0
    for r in rows:
        for field, key in _JOURNAL_FIELD_KEYS.items():
            value = r[field] if field in r.keys() else None
            if value in (None, ''):
                continue
            num = float(value) if field == 'rating' else None
            text = None if field == 'rating' else str(value)
            conn.execute(
                '''INSERT OR IGNORE INTO metric_entry
                     (date, metric_id, step_id, value_num, value_text)
                   VALUES (?,?,?,?,?)''',
                (r['date'], ids[key], JOURNAL_STEP_ID, num, text))
            moved += 1
    conn.execute("INSERT OR REPLACE INTO setting (key, value) VALUES ('journal_metrics_migrated', ?)",
                 (str(moved),))
    conn.commit()
    if moved:
        print('journal: %d entries moved into metrics' % moved)


def _migrate_journal_prompts(conn):
    # ONCE per entry, and only where the prompt is still the one being replaced:
    # if it has already been reworded by hand, the hand wins and the marker is
    # still set, so this never asks again.
    for key, metric_key, was, name, prompt in JOURNAL_REWORDS:
        if conn.execute('SELECT 1 FROM setting WHERE key = ?', (key,)).fetchone():
            continue
        row = conn.execute('SELECT value FROM setting WHERE key = ?',
                           (metric_key,)).fetchone()
        mid = int(row['value']) if row and str(row['value']).isdigit() else None
        if mid is not None:
            conn.execute(
                'UPDATE metric SET name = ?, prompt = ? WHERE id = ? AND prompt = ?',
                (name, prompt, mid, was))
        conn.execute('INSERT OR REPLACE INTO setting (key, value) VALUES (?, ?)',
                     (key, prompt))
    conn.commit()


def get_journal_days(since=None, until=None):
    # Read back through the metrics, in the shape the nightly page and the
    # runner already expect: one row per date with the three fields on it.
    conn = get_conn()
    ids = _journal_metric_ids(conn)
    by_key = {v: k for k, v in ids.items()}
    q = ('SELECT date, metric_id, value_num, value_text FROM metric_entry '
         'WHERE metric_id IN (%s)' % ','.join('?' * len(ids)))
    params = list(ids.values())
    if since:
        q += ' AND date >= ?'; params.append(since)
    if until:
        q += ' AND date <= ?'; params.append(until)
    rows = conn.execute(q, params).fetchall()
    conn.commit()
    conn.close()
    days = {}
    field_of = {v: k for k, v in _JOURNAL_FIELD_KEYS.items()}
    for r in rows:
        d = days.setdefault(r['date'], _empty_journal_day(r['date']))
        field = field_of.get(by_key.get(r['metric_id']))
        if field == 'rating':
            d['rating'] = int(r['value_num']) if r['value_num'] is not None else None
        elif field:
            d[field] = r['value_text'] or ''
    return sorted(days.values(), key=lambda d: d['date'], reverse=True)


def get_journal_day(date):
    days = get_journal_days(since=date, until=date)
    return days[0] if days else None


def upsert_journal_day(date, fields, updated_at=None):
    conn = get_conn()
    ids = _journal_metric_ids(conn)
    for field, key in _JOURNAL_FIELD_KEYS.items():
        if field not in fields:
            continue
        value = fields[field]
        # CLEARING DELETES THE ROW. No row means no data, never zero — the
        # tag_day rule, and the one metric_entry already follows.
        if value in (None, ''):
            conn.execute(
                'DELETE FROM metric_entry WHERE date = ? AND metric_id = ? AND step_id = ?',
                (date, ids[key], JOURNAL_STEP_ID))
            continue
        num = float(value) if field == 'rating' else None
        text = None if field == 'rating' else str(value)
        conn.execute(
            '''INSERT INTO metric_entry (date, metric_id, step_id, value_num, value_text)
               VALUES (?,?,?,?,?)
               ON CONFLICT(date, metric_id, step_id) DO UPDATE SET
                 value_num = excluded.value_num, value_text = excluded.value_text''',
            (date, ids[key], JOURNAL_STEP_ID, num, text))
    conn.commit()
    conn.close()
    return get_journal_day(date) or _empty_journal_day(date)


# Last-write-wins merge of Worker-sourced rows (each carries a full row +
# updated_at). A local row is overwritten only when the incoming stamp is newer.
def merge_journal_entries(entries):
    conn = get_conn()
    changed = 0
    for e in entries or []:
        d = e.get('date')
        if not d:
            continue
        ts = e.get('updated_at') or datetime.now(timezone.utc).isoformat()
        existing = conn.execute('SELECT updated_at FROM journal_day WHERE date = ?', (d,)).fetchone()
        if existing and _ts_key(existing['updated_at']) >= _ts_key(ts):
            continue
        conn.execute(
            '''INSERT INTO journal_day (date, bottleneck, active_experiment, rating, habit_mark, updated_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(date) DO UPDATE SET
                 bottleneck = excluded.bottleneck,
                 active_experiment = excluded.active_experiment,
                 rating = excluded.rating,
                 habit_mark = excluded.habit_mark,
                 updated_at = excluded.updated_at''',
            (d, e.get('bottleneck') or '', e.get('active_experiment') or '',
             e.get('rating'), e.get('habit_mark'), ts)
        )
        changed += 1
    conn.commit()
    conn.close()
    return changed


def set_habit_week(week_start_date, habit):
    conn = get_conn()
    conn.execute(
        '''INSERT INTO habit_week (week_start_date, habit) VALUES (?, ?)
           ON CONFLICT(week_start_date) DO UPDATE SET habit = excluded.habit''',
        (week_start_date, habit)
    )
    conn.commit()
    row = conn.execute('SELECT * FROM habit_week WHERE week_start_date = ?', (week_start_date,)).fetchone()
    conn.close()
    return dict(row)


# The habit in force on a given date = the most recent habit_week that started
# on or before it.
def get_habit_week_for(date):
    conn = get_conn()
    row = conn.execute(
        'SELECT * FROM habit_week WHERE week_start_date <= ? ORDER BY week_start_date DESC LIMIT 1',
        (date,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def list_habit_weeks(limit=12):
    conn = get_conn()
    rows = conn.execute(
        'SELECT * FROM habit_week ORDER BY week_start_date DESC LIMIT ?', (limit,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _habit_stats(conn, habit_id, today):
    # Three windows, three questions. Last 14 days of MARKS -> the health
    # spectrum (grey under 5 marks — two data points must not render a
    # confident colour). Last 10 days of EFFORT answers -> graduation (>= 70%
    # ran-on-its-own, and at least 5 answers so 1/1 can't read as 100%).
    # All-time counts -> the review tally.
    d14 = (date_cls.fromisoformat(today) - timedelta(days=14)).isoformat()
    d10 = (date_cls.fromisoformat(today) - timedelta(days=10)).isoformat()
    rows = conn.execute(
        'SELECT date, mark, effort FROM habit_day WHERE habit_id = ?', (habit_id,)).fetchall()
    t = {'ehh': 0, 'good': 0, 'great': 0, 'days': 0}
    recent_n = recent_score = auto = answered = 0
    for r in rows:
        if r['mark']:
            t[r['mark']] += 1
            t['days'] += 1
            if r['date'] > d14:
                recent_n += 1
                recent_score += {'ehh': 0, 'good': 1, 'great': 2}[r['mark']]
        if r['effort'] and r['date'] > d10:
            answered += 1
            auto += 1 if r['effort'] == 'auto' else 0
    t['health'] = None if recent_n < 5 else round(recent_score / (2 * recent_n), 2)
    t['auto_recent'] = auto
    t['effort_answered'] = answered
    return t


def get_habits_overview(today):
    conn = get_conn()
    habits = [dict(r) for r in conn.execute(
        'SELECT * FROM habit ORDER BY started_on DESC, id DESC').fetchall()]
    for h in habits:
        h['tally'] = _habit_stats(conn, h['id'], today)
        t = h['tally']
        age = (date_cls.fromisoformat(today) - date_cls.fromisoformat(h['started_on'])).days
        # Quentin's rule (2026-08-11): habits take a while — ~30 days old, and
        # the last 10 days mostly running on their own. Adherence is NOT a
        # condition here: the spectrum shows behaviour health, the effort probe
        # decides formation, and a deep-green white-knuckle habit is not done.
        h['suggest'] = bool(h['status'] == 'forming' and age >= 30
                            and t['effort_answered'] >= 5
                            and t['auto_recent'] / t['effort_answered'] >= 0.7)
    legacy = [dict(r) for r in conn.execute(
        'SELECT * FROM habit_week ORDER BY week_start_date DESC').fetchall()]
    conn.close()
    return {'forming': [h for h in habits if h['status'] == 'forming'],
            'ledger': [h for h in habits if h['status'] != 'forming'],
            'legacy': legacy}


def create_habit(content, started_on, experiment_id=None):
    conn = get_conn()
    cur = conn.execute(
        'INSERT INTO habit (content, started_on, experiment_id) VALUES (?,?,?)',
        (content, started_on, experiment_id))
    conn.commit()
    row = conn.execute('SELECT * FROM habit WHERE id = ?', (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


def set_habit_status(id, status, verdict=None, today=None):
    conn = get_conn()
    conn.execute(
        'UPDATE habit SET status = ?, verdict = ?, ended_on = ? WHERE id = ?',
        (status, verdict,
         None if status == 'forming' else (today or date_cls.today().isoformat()), id))
    conn.commit()
    row = conn.execute('SELECT * FROM habit WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def mark_habit_day(habit_id, date, mark=_UNSET, effort=_UNSET):
    # Partial upsert: each axis lands independently, and re-tapping overwrites —
    # which is why the nightly marks need no undo entry.
    conn = get_conn()
    conn.execute('INSERT OR IGNORE INTO habit_day (habit_id, date) VALUES (?,?)',
                 (habit_id, date))
    if mark is not _UNSET:
        conn.execute('UPDATE habit_day SET mark = ? WHERE habit_id = ? AND date = ?',
                     (mark, habit_id, date))
    if effort is not _UNSET:
        conn.execute('UPDATE habit_day SET effort = ? WHERE habit_id = ? AND date = ?',
                     (effort, habit_id, date))
    conn.commit()
    row = conn.execute('SELECT * FROM habit_day WHERE habit_id = ? AND date = ?',
                       (habit_id, date)).fetchone()
    conn.close()
    return dict(row)


def habit_marks_for(date):
    conn = get_conn()
    rows = conn.execute('SELECT * FROM habit_day WHERE date = ?', (date,)).fetchall()
    conn.close()
    return {r['habit_id']: dict(r) for r in rows}


def create_habit_experiment(content, started_on):
    # ONE experiment at a time — one variable is what makes it an experiment,
    # and it is what keeps the nightly 1-7 unambiguous. Refusing here is the
    # backstop; the review only offers "start" when nothing is running.
    conn = get_conn()
    if conn.execute("SELECT id FROM habit_experiment WHERE status = 'running'").fetchone():
        conn.close()
        return None
    cur = conn.execute('INSERT INTO habit_experiment (content, started_on) VALUES (?,?)',
                       (content, started_on))
    conn.commit()
    row = conn.execute('SELECT * FROM habit_experiment WHERE id = ?', (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


# A GUARDED WRITE REPORTS THE GUARD, NOT THE ROW (2026-08-19). Both writers
# below only fire while the experiment is 'running', and both used to answer
# with a fresh SELECT of the row — which exists either way, so an UPDATE that
# matched NOTHING came back 200 with the untouched row and every caller read it
# as success: ending one from Tracking and then pressing "End it" on a runner
# page painted before that toasted "waiting for the weekly review" and pushed
# an undo that would reopen something it never ended. `rowcount` is the only
# thing that knows whether the write happened, so it is what decides the
# return. Any future writer guarded on status owes the same shape.
def rename_habit_experiment(id, content):
    # A RUNNING experiment can be reworded: you keep the same variable but say
    # it better than you did last night. Only while running — rewriting one the
    # review is about to judge would change the thing being judged.
    conn = get_conn()
    cur = conn.execute("UPDATE habit_experiment SET content = ? WHERE id = ? AND status = 'running'",
                       (content, id))
    conn.commit()
    if not cur.rowcount:
        conn.close()
        return None
    row = conn.execute('SELECT * FROM habit_experiment WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def resolve_habit_experiment(id, resolution, today=None):
    conn = get_conn()
    cur = conn.execute(
        """UPDATE habit_experiment SET status = 'resolved', resolution = ?, resolved_on = ?
           WHERE id = ? AND status = 'running'""",
        (resolution, today or date_cls.today().isoformat(), id))
    conn.commit()
    if not cur.rowcount:
        conn.close()
        return None
    row = conn.execute('SELECT * FROM habit_experiment WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def evaluate_habit_experiment(id, outcome, today=None):
    # The verb is passed at the WEEKLY REVIEW, never before: a resolved
    # experiment stays awaiting-evaluation however long ago it resolved, and
    # 'wait' is simply not acting. 'habit' is the one outcome with a side
    # effect — the habit starts here — and only ONE promotion per review week
    # (Quentin, 2026-08-11): a week's attention goes to one new habit, and the
    # rest keep waiting. Refused here as well as hidden in the UI, so the rule
    # survives a second surface later.
    today = today or date_cls.today().isoformat()
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM habit_experiment WHERE id = ? AND status = 'resolved'", (id,)).fetchone()
    if not row:
        conn.close()
        return None
    if outcome == 'habit':
        week = _week_start(date_cls.fromisoformat(today))
        taken = conn.execute(
            """SELECT id FROM habit_experiment
               WHERE outcome = 'habit' AND evaluated_on >= ?""", (week,)).fetchone()
        if taken:
            conn.close()
            return {'error': 'promoted'}
    conn.execute(
        """UPDATE habit_experiment SET status = 'evaluated', outcome = ?, evaluated_on = ?
           WHERE id = ?""", (outcome, today, id))
    conn.commit()
    conn.close()
    habit = create_habit(row['content'], today, id) if outcome == 'habit' else None
    return {'experiment': dict(row, status='evaluated', outcome=outcome,
                               evaluated_on=today), 'habit': habit}


def unevaluate_habit_experiment(id):
    # The undo half of evaluate: back to awaiting, and the habit it minted (if
    # any) goes with it — half an undo would strand a habit nothing decided on.
    conn = get_conn()
    conn.execute(
        """UPDATE habit_experiment SET status = 'resolved', outcome = NULL, evaluated_on = NULL
           WHERE id = ?""", (id,))
    conn.execute('DELETE FROM habit WHERE experiment_id = ?', (id,))
    conn.commit()
    conn.close()


def reopen_habit_experiment(id):
    # The undo half of ending one at night, whichever end it was: back to
    # running, with the resolution and any evaluation wiped, and any habit it
    # minted removed. Refused while another is running — one at a time is the
    # invariant, and an undo must not be the way around it.
    conn = get_conn()
    other = conn.execute(
        "SELECT id FROM habit_experiment WHERE status = 'running' AND id != ?", (id,)).fetchone()
    if other:
        conn.close()
        return {'error': 'another experiment is running'}
    conn.execute('DELETE FROM habit WHERE experiment_id = ?', (id,))
    conn.execute(
        """UPDATE habit_experiment SET status = 'running', resolution = NULL,
           resolved_on = NULL, outcome = NULL, evaluated_on = NULL WHERE id = ?""", (id,))
    conn.commit()
    row = conn.execute('SELECT * FROM habit_experiment WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def experiment_on(day):
    # WHICH EXPERIMENT WAS THIS DAY'S — the one function that answers it, and
    # the reason the nightly 1-7 means anything. The rating and the observation
    # are the EXPERIMENT'S instrument, so they have to name the experiment the
    # day was actually lived under; the page used to label them with whatever
    # was `running` when it painted, and ending one and starting tomorrow's is
    # a single act on that same page. The moment you did it, the night you had
    # just written was captioned with an experiment that had not started yet.
    #
    # A day belongs to the experiment that had started by then and had not
    # ended before it. Resolved-on is INCLUSIVE: the night you close one is a
    # night it ran. One-at-a-time means at most two rows can cover one day —
    # the incumbent that ended on it and a replacement that started on it — and
    # the INCUMBENT wins, because the day was lived under that one and the
    # rating is about the day. (Ending one from the runner starts the next on
    # the day AFTER, which is what it is called and what keeps this from being
    # the common case.)
    conn = get_conn()
    row = conn.execute(
        """SELECT * FROM habit_experiment
           WHERE started_on <= ?
             AND (resolved_on IS NULL OR resolved_on >= ?)
           ORDER BY started_on ASC, id ASC LIMIT 1""", (day, day)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_habit_experiments_overview(today):
    d30 = (date_cls.fromisoformat(today) - timedelta(days=30)).isoformat()
    conn = get_conn()
    running = conn.execute("SELECT * FROM habit_experiment WHERE status = 'running'").fetchone()
    awaiting = [dict(r) for r in conn.execute(
        "SELECT * FROM habit_experiment WHERE status = 'resolved' ORDER BY resolved_on").fetchall()]
    evaluated = [dict(r) for r in conn.execute(
        "SELECT * FROM habit_experiment WHERE status = 'evaluated' AND evaluated_on >= ? ORDER BY evaluated_on DESC",
        (d30,)).fetchall()]
    week = _week_start(date_cls.fromisoformat(today))
    promoted = [dict(r) for r in conn.execute(
        """SELECT * FROM habit_experiment
           WHERE outcome = 'habit' AND evaluated_on >= ?""", (week,)).fetchall()]
    conn.close()
    return {'running': dict(running) if running else None,
            'awaiting': awaiting, 'evaluated': evaluated,
            'promoted_this_week': promoted}


# --- Monthly Reviews ---

def create_monthly_review(data):
    import json as _json
    focuses = data.get('next_focuses')
    if isinstance(focuses, list):
        focuses = _json.dumps(focuses)
    conn = get_conn()
    try:
        conn.execute('BEGIN')
        cur = conn.execute(
            'INSERT INTO monthly_review (month, synthesis, next_focuses) VALUES (?,?,?)',
            (data['month'], data['synthesis'], focuses)
        )
        review_id = cur.lastrowid
        for ps in data.get('project_statuses') or []:
            conn.execute(
                '''INSERT INTO monthly_project_status
                   (monthly_review_id, area_id, status, notes) VALUES (?,?,?,?)''',
                (review_id, ps['area_id'], ps['status'], ps.get('notes'))
            )
        conn.execute('COMMIT')
        row = conn.execute('SELECT * FROM monthly_review WHERE id = ?', (review_id,)).fetchone()
        conn.close()
        r = dict(row)
        if r.get('next_focuses'):
            r['next_focuses'] = _json.loads(r['next_focuses'])
        return r
    except Exception:
        conn.execute('ROLLBACK')
        conn.close()
        raise


def get_monthly_reviews(limit=3):
    import json as _json
    conn = get_conn()
    rows = conn.execute(
        'SELECT * FROM monthly_review ORDER BY month DESC LIMIT ?', (limit,)
    ).fetchall()
    conn.close()
    result = []
    for row in rows:
        r = dict(row)
        if r.get('next_focuses'):
            r['next_focuses'] = _json.loads(r['next_focuses'])
        result.append(r)
    return result


def get_monthly_brief(month):
    import json as _json
    from datetime import datetime, timedelta
    conn = get_conn()
    try:
        month_dt = datetime.fromisoformat(month)
    except Exception:
        month_dt = datetime.utcnow().replace(day=1)
    month_start = month_dt.strftime('%Y-%m-01')
    next_month = (month_dt.replace(day=28) + timedelta(days=4)).replace(day=1)
    month_end = (next_month - timedelta(days=1)).strftime('%Y-%m-%d')

    weekly_rows = conn.execute(
        '''SELECT week_start_date, learning_capture, next_focuses FROM weekly_review
           WHERE week_start_date >= ? AND week_start_date <= ?
           ORDER BY week_start_date DESC LIMIT 4''',
        (month_start, month_end)
    ).fetchall()

    project_rows = conn.execute(
        '''SELECT rb.area_id, p.name,
           SUM(bf.positive) as positive, COUNT(bf.id) as total
           FROM block_feedback bf
           JOIN recurring_block rb ON bf.block_id = rb.id
           JOIN area p ON rb.area_id = p.id
           WHERE bf.date >= ? AND bf.date <= ?
           GROUP BY rb.area_id, p.name''',
        (month_start, month_end)
    ).fetchall()

    daily_rows = conn.execute(
        '''SELECT date, synthesis FROM daily_review
           WHERE date >= ? AND date <= ? AND synthesis != ''
           ORDER BY date DESC''',
        (month_start, month_end)
    ).fetchall()

    conn.close()

    weekly_learnings = [
        {'week_start_date': r['week_start_date'], 'learning_capture': r['learning_capture']}
        for r in weekly_rows
    ]
    weekly_focuses = []
    for r in weekly_rows:
        focuses = r['next_focuses']
        if focuses:
            weekly_focuses.append({
                'week_start_date': r['week_start_date'],
                'next_focuses': _json.loads(focuses)
            })

    project_hit_rates = []
    for r in project_rows:
        total = r['total'] or 0
        pos = r['positive'] or 0
        project_hit_rates.append({
            'area_id': r['area_id'],
            'name': r['name'],
            'positive': pos,
            'total': total,
            'display': f'{pos}/{total}' if total else '–'
        })

    return {
        'weekly_learnings': weekly_learnings,
        'weekly_focuses': weekly_focuses,
        'project_hit_rates': project_hit_rates,
        'daily_syntheses': [dict(r) for r in daily_rows]
    }


# --- Daily Reviews ---

def create_daily_review(data):
    conn = get_conn()
    conn.execute(
        '''INSERT INTO daily_review (date, pdsa_study, synthesis, tomorrow_focus)
           VALUES (?,?,?,?)
           ON CONFLICT(date) DO UPDATE SET
               pdsa_study=excluded.pdsa_study,
               synthesis=excluded.synthesis,
               tomorrow_focus=excluded.tomorrow_focus''',
        (data['date'], data.get('pdsa_study', ''),
         data.get('synthesis', ''), data.get('tomorrow_focus', ''))
    )
    conn.commit()
    row = conn.execute('SELECT * FROM daily_review WHERE date = ?', (data['date'],)).fetchone()
    conn.close()
    return dict(row)


def get_daily_reviews(since=None, until=None):
    conn = get_conn()
    params = []
    where = []
    if since:
        where.append('date >= ?')
        params.append(since)
    if until:
        where.append('date <= ?')
        params.append(until)
    where_clause = ('WHERE ' + ' AND '.join(where)) if where else ''
    rows = conn.execute(
        f'SELECT * FROM daily_review {where_clause} ORDER BY date DESC', params
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# --- Quarterly Reviews ---

def create_quarterly_review(data):
    import json as _json
    focuses = data.get('focuses')
    if isinstance(focuses, list):
        focuses = _json.dumps(focuses)
    conn = get_conn()
    try:
        conn.execute('BEGIN')
        cur = conn.execute(
            '''INSERT INTO quarterly_review (quarter, theme, focuses, hamming_insight, paper_notes_path)
               VALUES (?,?,?,?,?)''',
            (data['quarter'], data.get('theme'), focuses,
             data['hamming_insight'], data.get('paper_notes_path'))
        )
        review_id = cur.lastrowid
        for lar in data.get('life_area_ratings') or []:
            conn.execute(
                '''INSERT INTO life_area_rating
                   (quarterly_review_id, life_area, rating, is_bottom_3, notes)
                   VALUES (?,?,?,?,?)''',
                (review_id, lar['life_area'], lar['rating'],
                 1 if lar.get('is_bottom_3') else 0, lar.get('notes'))
            )
        conn.execute('COMMIT')
        row = conn.execute('SELECT * FROM quarterly_review WHERE id = ?', (review_id,)).fetchone()
        conn.close()
        r = dict(row)
        if r.get('focuses'):
            r['focuses'] = _json.loads(r['focuses'])
        return r
    except Exception:
        conn.execute('ROLLBACK')
        conn.close()
        raise


def get_quarterly_reviews(limit=4):
    import json as _json
    conn = get_conn()
    rows = conn.execute(
        'SELECT * FROM quarterly_review ORDER BY created_at DESC LIMIT ?', (limit,)
    ).fetchall()
    conn.close()
    result = []
    for row in rows:
        r = dict(row)
        if r.get('focuses'):
            r['focuses'] = _json.loads(r['focuses'])
        result.append(r)
    return result


def get_quarterly_brief(quarter):
    import json as _json
    conn = get_conn()

    monthly_rows = conn.execute(
        'SELECT month, synthesis, next_focuses FROM monthly_review ORDER BY month DESC LIMIT 3'
    ).fetchall()

    project_rows = conn.execute(
        '''SELECT mps.area_id, p.name, mps.status, mr.month
           FROM monthly_project_status mps
           JOIN area p ON mps.area_id = p.id
           JOIN monthly_review mr ON mps.monthly_review_id = mr.id
           ORDER BY mr.month DESC LIMIT 20'''
    ).fetchall()

    prev_ratings = conn.execute(
        '''SELECT life_area, rating, is_bottom_3
           FROM life_area_rating
           WHERE quarterly_review_id = (
               SELECT id FROM quarterly_review ORDER BY created_at DESC LIMIT 1
           )'''
    ).fetchall()

    yearly = conn.execute(
        'SELECT annual_theme, major_goals FROM yearly_review ORDER BY year DESC LIMIT 1'
    ).fetchone()

    conn.close()

    life_area_labels = {
        'values_purpose': 'Values & Purpose',
        'contribution_impact': 'Contribution & Impact',
        'location_tangibles': 'Location & Tangibles',
        'money_finances': 'Money & Finances',
        'career_work': 'Career & Work',
        'health_fitness': 'Health & Fitness',
        'education_skills': 'Education & Skills',
        'social_relationships': 'Social Relationships',
        'emotions_wellbeing': 'Emotions & Wellbeing',
        'character_identity': 'Character & Identity',
        'productivity_organization': 'Productivity & Organization',
        'adventure_creativity': 'Adventure & Creativity',
    }
    canonical_order = list(life_area_labels.keys())
    ratings_map = {r['life_area']: r for r in prev_ratings}
    previous_ratings = []
    for la in canonical_order:
        r = ratings_map.get(la)
        previous_ratings.append({
            'life_area': la,
            'display': life_area_labels[la],
            'rating': r['rating'] if r else None,
            'is_bottom_3': bool(r['is_bottom_3']) if r else False
        })

    monthly_syntheses = []
    for row in monthly_rows:
        entry = {'month': row['month'], 'synthesis': row['synthesis'], 'next_focuses': []}
        if row['next_focuses']:
            entry['next_focuses'] = _json.loads(row['next_focuses'])
        monthly_syntheses.append(entry)

    annual_theme = None
    major_goals = None
    if yearly:
        annual_theme = yearly['annual_theme']
        if yearly['major_goals']:
            major_goals = _json.loads(yearly['major_goals'])

    return {
        'monthly_syntheses': monthly_syntheses,
        'project_activity': [dict(r) for r in project_rows],
        'previous_life_area_ratings': previous_ratings,
        'annual_theme': annual_theme,
        'major_goals': major_goals
    }


def get_yearly_reviews_current():
    import json as _json
    conn = get_conn()
    row = conn.execute(
        'SELECT * FROM yearly_review ORDER BY year DESC LIMIT 1'
    ).fetchone()
    conn.close()
    if not row:
        return None
    r = dict(row)
    if r.get('major_goals'):
        r['major_goals'] = _json.loads(r['major_goals'])
    return r


# --- Review Context (read-only panel) ---

def get_review_context():
    import json as _json
    conn = get_conn()

    yearly = conn.execute(
        'SELECT annual_theme, major_goals FROM yearly_review ORDER BY year DESC LIMIT 1'
    ).fetchone()

    quarterly = conn.execute(
        'SELECT focuses FROM quarterly_review ORDER BY created_at DESC LIMIT 1'
    ).fetchone()

    conn.close()

    annual_theme = yearly['annual_theme'] if yearly else None
    major_goals = None
    if yearly and yearly['major_goals']:
        major_goals = _json.loads(yearly['major_goals'])

    quarterly_focuses = None
    if quarterly and quarterly['focuses']:
        quarterly_focuses = _json.loads(quarterly['focuses'])

    return {
        'annual_theme': annual_theme,
        'major_goals': major_goals,
        'quarterly_focuses': quarterly_focuses
    }


# --- Observations ---

def create_observation(data):
    conn = get_conn()
    cur = conn.execute(
        'INSERT INTO observation (kind, block_id, note, now_block) VALUES (?,?,?,?)',
        (data['kind'], data.get('block_id'), data.get('note', ''), data.get('now_block'))
    )
    row_id = cur.lastrowid
    conn.commit()
    row = conn.execute('SELECT * FROM observation WHERE id = ?', (row_id,)).fetchone()
    conn.close()
    return dict(row)


def get_observations(since=None):
    conn = get_conn()
    if since:
        rows = conn.execute(
            'SELECT * FROM observation WHERE captured_at >= ? ORDER BY captured_at DESC',
            (since,)
        ).fetchall()
    else:
        rows = conn.execute(
            'SELECT * FROM observation ORDER BY captured_at DESC LIMIT 100'
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_locations():
    conn = get_conn()
    rows = conn.execute('SELECT * FROM location ORDER BY name').fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── ROUTINES BECAME LISTS (2026-10-05, Quentin's instruction: "make routines
# into normal lists and then remove code surrounding dynamic execution") ──
#
# The runner, pawning, the routine-as-task seeder and the routine gate are
# gone. What a routine HELD was a list of things to do, so each one becomes a
# ref_list of the same name: a step is an item, a `header` step opens a child
# list (parent_id) that the following steps fall into until the next header,
# and a checklist step names the list it pointed at. A routine that was also a
# task becomes an ordinary weekly recurring_task, so the weekly review still
# shows up on its Sunday; an action it had already seeded is kept and handed to
# that task (recurring_task_id), so it is neither lost nor seeded twice.
#
# flow / flow_step / flow_run / flow_task_seed stay as they are, DORMANT —
# nothing reads them any more, and the daybook still classifies them.
#
# ONCE, and recorded — the crm_steps_retired idiom. The lists are ordinary
# editable rows; re-running this would grow back a list somebody deleted.
# Never clear `routines_to_lists`.
ROUTINE_KIND_LABELS = {
    'metrics': 'Metrics', 'journal_night': 'Nightly journal',
    'daily_contexts': 'Today’s contexts', 'social_spec': 'Social spec',
    'social_dose': 'Social dose', 'study_plan': 'Plan the hours',
    'study_hours': 'Hours worked', 'checklist': 'Checklist',
}


def _routines_to_lists(conn):
    if conn.execute(
            "SELECT value FROM setting WHERE key = 'routines_to_lists'").fetchone():
        return
    lists = steps = 0
    for f in conn.execute('SELECT * FROM flow ORDER BY position, id').fetchall():
        f = dict(f)
        pos = conn.execute(
            'SELECT COALESCE(MAX(position), 0) + 1 AS p FROM ref_list').fetchone()['p']
        root = conn.execute('INSERT INTO ref_list (name, position) VALUES (?, ?)',
                            (f['name'] or 'Routine', pos)).lastrowid
        lists += 1
        target, item_pos, child_pos = root, 0, 0
        for st in conn.execute(
                'SELECT * FROM flow_step WHERE flow_id = ? ORDER BY position, id',
                (f['id'],)).fetchall():
            st = dict(st)
            kind = st.get('kind') or 'text'
            text = (st.get('content') or '').strip()
            if kind == 'crm_fill':
                continue
            if kind == 'header':
                child_pos += 1
                target = conn.execute(
                    'INSERT INTO ref_list (name, position, parent_id) VALUES (?, ?, ?)',
                    (text or 'Section', child_pos, root)).lastrowid
                lists += 1
                item_pos = 0
                continue
            text = text or ROUTINE_KIND_LABELS.get(kind) or kind
            if st.get('ref_list_id'):
                named = conn.execute('SELECT name FROM ref_list WHERE id = ?',
                                     (st['ref_list_id'],)).fetchone()
                if named:
                    text = '%s (list: %s)' % (text, named['name'])
            item_pos += 1
            conn.execute(
                'INSERT INTO ref_item (list_id, content, done, position) VALUES (?, ?, 0, ?)',
                (target, text, item_pos))
            steps += 1
        if f.get('as_task'):
            fl = filing_updates(f.get('area_id'), f.get('domain_id'))
            task = conn.execute(
                """INSERT INTO recurring_task (name, area_id, domain_id, kind, days_of_week,
                                               interval, anchor_date, spawn)
                   VALUES (?, ?, ?, 'weekly', ?, 1, ?, 'item')""",
                (f['name'] or 'Routine', fl['area_id'], fl['domain_id'],
                 f.get('days_of_week') or '0123456',
                 date_cls.today().isoformat())).lastrowid
            conn.execute(
                """UPDATE inbox_item SET recurring_task_id = ?
                   WHERE flow_id = ? AND recurring_task_id IS NULL""", (task, f['id']))
    # Every seeded action keeps living as an ordinary row; only the door back
    # to a runner that no longer exists is taken off it.
    conn.execute('UPDATE inbox_item SET flow_id = NULL WHERE flow_id IS NOT NULL')
    conn.execute(
        "INSERT OR REPLACE INTO setting (key, value) VALUES ('routines_to_lists', ?)",
        (date_cls.today().isoformat(),))
    conn.commit()
    if lists:
        print('routines: %d list(s), %d item(s) - routines are lists now' % (lists, steps))


# The Horizons' Areas and Goals became MARKDOWN documents (2026-10-19) ONCE,
# recorded in setting.horizon_docs_markdown — never clear it, or a document
# written since that happens to hold a `<` would be read as HTML again. They
# were contenteditable HTML, and the editor only ever made <h3>, <ul><li>, <p>
# / <div>, <br> and <b>/<i>, so each of those has its markdown and anything
# else keeps its text.
HORIZON_DOC_KEYS = ('horizon_areas', 'horizon_goals')


def horizon_html_to_markdown(html):
    from html.parser import HTMLParser
    lines, cur = [], []
    marks = {'b': '**', 'strong': '**', 'i': '*', 'em': '*', 's': '~~', 'strike': '~~', 'del': '~~'}

    def end_line(prefix=''):
        text = ''.join(cur).strip()
        cur.clear()
        if text:
            lines.append(prefix + text)

    class P(HTMLParser):
        in_li = False

        def handle_starttag(self, tag, attrs):
            if tag in ('p', 'div', 'li', 'ul', 'ol') or tag[:1] == 'h' and tag[1:].isdigit():
                end_line('- ' if self.in_li else '')
                self.in_li = tag == 'li'
            elif tag == 'br':
                end_line('- ' if self.in_li else '')
            elif tag in marks:
                cur.append(marks[tag])

        def handle_endtag(self, tag):
            if tag == 'li':
                end_line('- ')
                self.in_li = False
            elif tag[:1] == 'h' and tag[1:].isdigit():
                end_line('#' * int(tag[1:]) + ' ')
            elif tag in ('p', 'div'):
                end_line()
            elif tag in marks:
                cur.append(marks[tag])

        def handle_data(self, data):
            cur.append(data.replace('\xa0', ' '))

    p = P(convert_charrefs=True)
    p.feed(html)
    p.close()
    end_line()
    # A heading starts a section: a blank line before it, as written by hand.
    out = []
    for line in lines:
        if line.startswith('#') and out:
            out.append('')
        out.append(line)
    return '\n'.join(out)


def _horizon_docs_to_markdown(conn):
    if conn.execute("SELECT value FROM setting WHERE key = 'horizon_docs_markdown'").fetchone():
        return
    done = 0
    for key in HORIZON_DOC_KEYS:
        row = conn.execute('SELECT value FROM setting WHERE key = ?', (key,)).fetchone()
        if row and row['value'] and '<' in row['value']:
            conn.execute('UPDATE setting SET value = ? WHERE key = ?',
                         (horizon_html_to_markdown(row['value']), key))
            done += 1
    conn.execute(
        "INSERT OR REPLACE INTO setting (key, value) VALUES ('horizon_docs_markdown', ?)",
        (date_cls.today().isoformat(),))
    conn.commit()
    if done:
        print('horizons: %d document(s) are markdown now' % done)


# Lists became a file system (2026-10-08) ONCE, recorded in
# setting.lists_to_files — never clear it, or a list you later nested by hand
# would be split again. Before, a list could hold both lists and items; now
# only a directory holds anything. A list with lists inside becomes a
# directory, and if it also had items they move to a list of the SAME name
# first inside it, so nothing is lost and nothing changes name.
def _lists_to_files(conn):
    if conn.execute("SELECT value FROM setting WHERE key = 'lists_to_files'").fetchone():
        return
    dirs = moved = 0
    parents = [r['parent_id'] for r in conn.execute(
        'SELECT DISTINCT parent_id FROM ref_list WHERE parent_id IS NOT NULL').fetchall()]
    for pid in parents:
        row = conn.execute('SELECT name FROM ref_list WHERE id = ?', (pid,)).fetchone()
        if not row:
            continue
        conn.execute("UPDATE ref_list SET kind = 'dir' WHERE id = ?", (pid,))
        dirs += 1
        if conn.execute('SELECT 1 FROM ref_item WHERE list_id = ?', (pid,)).fetchone():
            keep = conn.execute(
                "INSERT INTO ref_list (name, position, parent_id, kind) VALUES (?, 0, ?, 'list')",
                (row['name'], pid)).lastrowid
            moved += conn.execute('UPDATE ref_item SET list_id = ? WHERE list_id = ?',
                                  (keep, pid)).rowcount
    conn.execute(
        "INSERT OR REPLACE INTO setting (key, value) VALUES ('lists_to_files', ?)",
        (date_cls.today().isoformat(),))
    conn.commit()
    if dirs:
        print('lists: %d list(s) became directories, %d item(s) moved into a list inside' % (dirs, moved))


# A LIST'S ITEMS BECAME TO-DOS (2026-11-19) ONCE, recorded in
# setting.ref_items_to_todos — never clear it, or a to-do finished since would
# be read back in from ref_item. Each open item is an active inbox_item in its
# list, in the list's order, dated when it was written. A ticked one has no
# to-do to become (completing one deletes it), so it STAYS in ref_item,
# dormant: nothing reads it, and nothing is lost.
def _ref_items_to_todos(conn):
    if conn.execute("SELECT value FROM setting WHERE key = 'ref_items_to_todos'").fetchone():
        return
    rows = conn.execute(
        """SELECT it.* FROM ref_item it JOIN ref_list l ON l.id = it.list_id
           WHERE it.done = 0 AND l.kind = 'list'
           ORDER BY it.list_id, it.position, it.id""").fetchall()
    for r in rows:
        conn.execute(
            """INSERT INTO inbox_item (content, status, list_id, captured_at)
               VALUES (?, 'active', ?, ?)""", (r['content'], r['list_id'], r['created_at']))
        conn.execute('DELETE FROM ref_item WHERE id = ?', (r['id'],))
    conn.execute(
        "INSERT OR REPLACE INTO setting (key, value) VALUES ('ref_items_to_todos', ?)",
        (date_cls.today().isoformat(),))
    conn.commit()
    if rows:
        print('lists: %d item(s) are to-dos now' % len(rows))


def step_due_on(step, day):
    # An RRULE wins where one is set; otherwise the older digit-string
    # weekday grammar. 0=Mon..6=Sun, the app's one weekday convention (see
    # _recurring_due and nodes.days_of_week). Empty/NULL = every day: a step
    # with no opinion about the calendar runs, which is the only safe default
    # for a routine that gates a QR.
    rule = step.get('rrule')
    if rule:
        ds = step.get('dtstart')
        return recurrence.occurs_on(rule, date_cls.fromisoformat(ds) if ds else RRULE_EPOCH, day)
    dow = step.get('days_of_week')
    return not dow or str(day.weekday()) in dow


# MIGRATION ONLY. The one-slot/list blob that flow.pending and
# flow_step.pending used to hold; _migrate_easing_pendings reads it once and
# empties the columns. Nothing writes this shape any more.
def _pendings(raw):
    if not raw:
        return []
    try:
        p = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if isinstance(p, dict) and p.get('field'):
        return [p]
    if isinstance(p, list):
        return [x for x in p if isinstance(x, dict) and x.get('field')]
    return []


# ── The one easing store ─────────────────────────────────────
#
# Every queued easing goes through these, whatever it is easing. The PRIMARY
# KEY (kind, row_id, field) is what makes "per field" structural rather than a
# convention someone has to remember — the one-slot blob it replaced deleted
# whatever was already queued.
def _pending_value(raw):
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return raw            # a pre-migration raw string


# THE DAY A PENDING CHANGE STARTS COUNTING, from the moment it lands.
#
# A change that lands at 16:24 has NOT been in force for that day's 07:00
# window, so the first day it can be said to govern is the next one — unless it
# lands exactly at midnight, which is what a change dated to a day does. The
# rule rounds UP for that reason: overstating a loosening would show a gate as
# already relaxed on a day it will still be judged on, which is the one error
# on this path that costs money.
#
# Stored rather than re-derived at read time: "is this a dated change or a 24h
# easing" would otherwise be answered by inspecting whether apply_at happens to
# be midnight, which is a rule two places would have to agree about forever.
def effective_date_for(apply_at, governs_min=None):
    """The first DAY a change landing at `apply_at` is allowed to govern.

    `governs_min` is the minute of that day the change would actually decide —
    a gate's window OPENING. Given it, the change governs the same day whenever
    it lands at or before that minute, which is the honest answer: a change
    landing 03:00 on the 3rd is in force long before the 3rd's 06:00 gate opens.

    Without it the answer stays conservative — any time at all rounds up to the
    next day (2026-09-02: it used to round up ALWAYS, so a change made a clear
    day and a half before a gate was told it governed from the day AFTER the
    one it could plainly have governed). The conservative branch is kept for
    callers with nothing to govern a time against; it is never the wrong
    answer, only a late one, and this is the money path.
    """
    dt = datetime.fromisoformat(apply_at) if isinstance(apply_at, str) else apply_at
    day = dt.date()
    if governs_min is None:
        if dt.hour or dt.minute or dt.second or dt.microsecond:
            day = day + timedelta(days=1)
        return day.isoformat()
    # A landing inside the minute the gate opens is still too late for it.
    landed = dt.hour * 60 + dt.minute + (1 if dt.second or dt.microsecond else 0)
    if landed > governs_min:
        day = day + timedelta(days=1)
    return day.isoformat()


def _pend_row(conn, kind, row_id, field, value, apply_at=None, effective_date=None):
    apply_at = apply_at or (datetime.now() + timedelta(hours=24)).isoformat()
    effective_date = effective_date or effective_date_for(apply_at)
    conn.execute(
        '''INSERT INTO easing_pending (kind, row_id, field, value, apply_at, effective_date)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(kind, row_id, field) DO UPDATE
             SET value = excluded.value, apply_at = excluded.apply_at,
                 effective_date = excluded.effective_date''',
        (kind, row_id, field, json.dumps(value), apply_at, effective_date))


def _unpend_row(conn, kind, row_id, field):
    # Only THIS field's easing. Tightening one field must not cancel another
    # field's countdown, which a blanket `pending = NULL` did.
    conn.execute(
        'DELETE FROM easing_pending WHERE kind = ? AND row_id = ? AND field = ?',
        (kind, row_id, field))


def _pendings_for(conn, kind, row_id):
    return [{'field': r['field'], 'value': _pending_value(r['value']),
             'apply_at': r['apply_at']}
            for r in conn.execute(
                '''SELECT * FROM easing_pending WHERE kind = ? AND row_id = ?
                   ORDER BY apply_at''', (kind, row_id)).fetchall()]


# ── The row as it will be on a day ────────────────────────────
#
# ONE ANSWER to "what does this gate/block look like on Wednesday", used by
# every surface that draws a future day. Without it a scheduled change was
# invisible until the moment it landed: the calendar for Wednesday drew
# Tuesday's rules and then silently redrew itself, which is the same shape as
# every bug the abstractions exist to prevent — a rule held in one place and
# re-derived (here, ignored) in another.
#
# PAST AND TODAY ARE UNCHANGED BY CONSTRUCTION, which is why this is safe on
# the money path: anything effective on or before today has an apply_at that
# has already passed, so it is already written into the row and there is
# nothing left to layer. The projection only ever differs for days that have
# not happened.
#
# `revisions` is passed in rather than read here so a 17-day loop is one query.
def revisions_for(kind, row_id, conn=None):
    own = conn is None
    conn = conn or get_conn()
    rows = conn.execute(
        '''SELECT field, value, apply_at, effective_date FROM easing_pending
           WHERE kind = ? AND row_id = ? ORDER BY effective_date, apply_at''',
        (kind, row_id)).fetchall()
    if own:
        conn.close()
    return [{'field': r['field'], 'value': _pending_value(r['value']),
             'apply_at': r['apply_at'],
             # Legacy rows (written before the column existed) date themselves
             # from when they land, by the same rounding rule.
             'effective_date': r['effective_date'] or effective_date_for(r['apply_at'])}
            for r in rows]


# Every row of one kind, in one query — what a 17-day loop or a whole week of
# blocks needs so that drawing a calendar is not one SELECT per row per day.
def _revisions_by_row(conn, kind):
    out = {}
    for r in conn.execute(
            '''SELECT row_id, field, value, apply_at, effective_date FROM easing_pending
               WHERE kind = ? ORDER BY effective_date, apply_at''', (kind,)).fetchall():
        out.setdefault(r['row_id'], []).append(
            {'field': r['field'], 'value': _pending_value(r['value']),
             'apply_at': r['apply_at'],
             'effective_date': r['effective_date'] or effective_date_for(r['apply_at'])})
    return out


# THE ONE TEST for a flag that arrives as a string. '0' is a true string in
# Python, and these values come from JSON, from a form and from the pending
# store (where they are whatever the door wrote), so "is this switched off"
# has exactly one answer here. qr_judge._falsy is this function.
def falsy(v):
    return v in (None, '', 0, False, '0', 'false', 'False')


# The deletion pseudo-fields, per kind. A row that is scheduled to GO does not
# resolve to a modified row on that day — it resolves to nothing, and the
# caller draws no gate and no block.
_DELETE_FIELDS = ('__delete__', 'delete')


# Record what a field USED TO hold, from the day the new value starts. Called
# at the door that changes the field, with the value read BEFORE the write —
# the same discipline undoablePatch keeps on the client.
#
# `effective_date` is the first day the NEW value governs; every day before it
# resolves to `old_value`. A change made now governs from TODAY, which is why
# that is the default: today is a day you are still living, and re-deciding it
# is a decision, where re-deciding last Tuesday is a lie about it.
def record_revision(conn, kind, row_id, field, old_value, effective_date=None):
    # JSON, like easing_pending: a restored offset must come back an INT, or it
    # reaches timedelta() as a string and the day it describes cannot be built.
    old_value = None if old_value is None else json.dumps(old_value)
    conn.execute(
        '''INSERT INTO row_revision (kind, row_id, field, old_value, effective_date)
           VALUES (?,?,?,?,?)''',
        (kind, row_id, field, old_value,
         effective_date or date_cls.today().isoformat()))


def _past_revisions(conn, kind, row_id=None):
    if row_id is None:
        rows = conn.execute(
            '''SELECT row_id, field, old_value, effective_date FROM row_revision
               WHERE kind = ? ORDER BY effective_date, id''', (kind,)).fetchall()
    else:
        rows = conn.execute(
            '''SELECT row_id, field, old_value, effective_date FROM row_revision
               WHERE kind = ? AND row_id = ? ORDER BY effective_date, id''',
            (kind, row_id)).fetchall()
    return [{'field': r['field'], 'old_value': _pending_value(r['old_value']),
             'effective_date': r['effective_date'], 'past': True} for r in rows]


def row_as_of(row, revisions, ymd):
    """What this row said on `ymd` — the FUTURE half and the PAST half.

    A queued change (easing_pending) carries the value it will take and the
    day it starts: it applies from that day forward. A recorded revision
    (row_revision) carries the value the field HELD before that day: it
    applies to every day before it, and the earliest such change is the one
    that says what the field held on the day being asked about.

    Both are the same question — what did this row say then — which is why
    they are answered in one place rather than by each caller remembering to
    ask twice.
    """
    if not row:
        return None
    out = dict(row)
    restored = set()
    for r in revisions:
        if r.get('past'):
            # Only changes that had NOT happened yet on that day, and only the
            # first one per field: its old_value is what the field held then.
            if r['effective_date'] > ymd and r['field'] not in restored:
                out[r['field']] = r['old_value']
                restored.add(r['field'])
            continue
        if r['effective_date'] > ymd:
            continue
        if r['field'] in _DELETE_FIELDS:
            return None
        out[r['field']] = r['value']
    return out


def get_inbox_items_like(pattern, deadline):
    # The social-spec item's dedupe lookup: active auto-minted rows for a date.
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, content FROM inbox_item WHERE content LIKE ? AND deadline = ?"
        " AND status = 'active' ORDER BY id",
        (pattern, deadline)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# Each spec'd interaction is also a NEXT ACTION: it mints a pool item
# ("Social plan: …", tag 5m — the message is already drafted — due today), so
# the plan shows up where the day is worked and not only in the Social tab. One
# item PER SPEC; the set is reconciled against the day's specs on every spec
# write, so add and remove cannot drift from what is planned.
#
# RECONCILED, not rebuilt (2026-08-16). It used to delete every row and
# re-create it, which made this the only writer in the app that churns record
# ids — and an id is a promise here: undoableDelete replays the ORIGINAL id
# through /api/inbox/restore precisely because children and placements point at
# it. Rewording in place keeps the promise; only a genuine surplus is deleted.
# It lives here rather than in app.py for the same reason all the other SQL
# does: it is an inventory write, not a route.
# THE SOCIAL SURFACE IS DISABLED (2026-09-07, Quentin's instruction). One
# constant, the CHARGING_DISABLED shape: the tables and every row in them stay,
# nothing is dropped or migrated, and flipping this back to True is the whole of
# turning it on again.
#
# It is applied where the feature could still DECIDE something:
#   * sync_social_spec_items reconciles the day's "Social plan:" pool items
#     against an EMPTY plan, so the minted actions retire by the road that
#     already retires them instead of being orphaned in the pool.
#   * app.py refuses the /api/social writes and ships social_enabled to the
#     client, which hides the hub entry and stops offering the two step kinds.
# The People CRM sat next to this and was a different feature; it is a
# different APP now (ef-crm, 2026-09-08), taking its five tables and its
# nightly fill with it.
SOCIAL_ENABLED = False

SOCIAL_ITEM_PREFIX = 'Social plan: '


def sync_social_spec_items(date):
    existing = get_inbox_items_like(SOCIAL_ITEM_PREFIX + '%', date)
    labels = []
    # Disabled: reconcile against an EMPTY plan, so the loop below retires the
    # minted rows by the road that already retires them. Deleting them here
    # would be a second writer of the same inventory.
    for spec in (get_social_day(date)['specs'] if SOCIAL_ENABLED else []):
        who = spec.get('person') or ''
        opener = (spec.get('opener') or '').strip()
        labels.append((SOCIAL_ITEM_PREFIX
                       + (', '.join(x for x in [who, opener] if x) or 'run the spec'))[:120])
    for row, label in zip(existing, labels):
        if row['content'] != label:
            update_inbox_item(row['id'], content=label)
    for label in labels[len(existing):]:
        item = create_inbox_item(label, 'active', None, None, '5m')
        update_inbox_item(item['id'], deadline=date)
    for row in existing[len(labels):]:
        delete_inbox_item(row['id'])


def get_tag_locations():
    conn = get_conn()
    rows = conn.execute('SELECT tag, location_id FROM tag_location').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def set_tag_location(tag, location_id):
    conn = get_conn()
    conn.execute('INSERT OR REPLACE INTO tag_location (tag, location_id) VALUES (?, ?)',
                 (tag, location_id))
    conn.commit()
    conn.close()


def delete_tag_location(tag):
    conn = get_conn()
    conn.execute('DELETE FROM tag_location WHERE tag = ?', (tag,))
    conn.commit()
    conn.close()


def create_location(name, lat, lng, radius_m, active=1):
    # `active = 0` at CREATION is the one-off place (2026-08-17): an address you
    # geocoded for a single errand still needs a row, because coordinates live
    # nowhere else, but it should never join the picker. That is exactly what
    # pausing already means here — "stop offering it", never a deletion and
    # never a change to anything already pointing at it — so a one-off is a
    # paused location rather than a second concept, and un-pausing later
    # promotes it into a real preset.
    conn = get_conn()
    cur = conn.execute(
        'INSERT INTO location (name, lat, lng, radius_m, active) VALUES (?, ?, ?, ?, ?)',
        (name, lat, lng, radius_m, 1 if active else 0)
    )
    conn.commit()
    row = conn.execute('SELECT * FROM location WHERE id = ?', (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


def update_location(id, name=None, active=None):
    # Name and state only. The COORDINATES stay immutable on purpose: they are
    # what gates and context tags were pinned against, and editing them in place
    # would silently redefine every geofence that quoted them.
    conn = get_conn()
    if name is not None:
        conn.execute('UPDATE location SET name = ? WHERE id = ?', (name, id))
    if active is not None:
        conn.execute('UPDATE location SET active = ? WHERE id = ?', (1 if active else 0, id))
    conn.commit()
    row = conn.execute('SELECT * FROM location WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def set_block_active(id, active):
    conn = get_conn()
    conn.execute('UPDATE recurring_block SET active = ? WHERE id = ?',
                 (1 if active else 0, id))
    conn.commit()
    row = _fetch_block(conn, id)
    conn.close()
    return row


def delete_location(id):
    conn = get_conn()
    conn.execute('DELETE FROM location WHERE id = ?', (id,))
    conn.commit()
    conn.close()


def get_timeline_dismissals():
    conn = get_conn()
    rows = conn.execute(
        'SELECT type, key FROM timeline_dismissal ORDER BY created_at, rowid'
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def add_timeline_dismissal(type, key):
    conn = get_conn()
    conn.execute(
        'INSERT OR IGNORE INTO timeline_dismissal (type, key) VALUES (?, ?)', (type, key)
    )
    conn.commit()
    conn.close()


def remove_timeline_dismissal(type, key):
    conn = get_conn()
    conn.execute(
        'DELETE FROM timeline_dismissal WHERE type = ? AND key = ?', (type, key)
    )
    conn.commit()
    conn.close()


# --- Social gamification (points for social interactions) ---

# (label, category, value, effort, structural, initiation, once_per_day).
# points are computed. once_per_day marks a daily habit rather than a countable
# interaction: it scores at most once per date no matter how often it is tapped.
SOCIAL_ACTIONS = [
    ('Responding/processing texts/comms the moment I receive them', 'responsive', 5, 2, 0, 0, 1),
    ('Meaningful reply to a post/story', 'responsive', 2, 2, 0, 0, 0),
    ("Replying to someone's story", 'responsive', 3, 2, 0, 0, 0),
    ("Replying to someone's post", 'responsive', 3, 2, 0, 0, 0),
    ('Attend an event you were invited to', 'responsive', 4, 2, 0, 0, 0),
    ('Say yes to a spontaneous invite', 'responsive', 4, 3, 0, 0, 0),
    ('"Thought of you" meme/link', 'initiating', 2, 3, 0, 1, 0),
    ('Check-in text to a friend', 'initiating', 3, 3, 0, 1, 0),
    ('Voice memo (you start it)', 'initiating', 3, 3, 0, 1, 0),
    ('Call/video you initiate', 'initiating', 3, 3, 0, 1, 0),
    ('Follow up with someone new you met', 'initiating', 4, 4, 0, 1, 0),
    ('Suggest a specific plan', 'initiating', 4, 4, 0, 1, 0),
    ('Introduce yourself to a new person', 'initiating', 4, 4, 0, 1, 0),
    ('Reschedule instead of canceling', 'initiating', 4, 4, 0, 1, 0),
    ('Ask for help or a favor', 'initiating', 4, 4, 0, 1, 0),
    ('Ask an acquaintance to hang 1:1', 'initiating', 4, 5, 0, 1, 0),
    ('Reach out to a lapsed friend', 'initiating', 5, 5, 0, 1, 0),
    ('Tell someone they matter to you', 'depth', 4, 4, 0, 1, 0),
    ('Share something genuinely vulnerable', 'depth', 5, 4, 0, 0, 0),
    ("Have the honest conversation you've avoided", 'depth', 5, 5, 0, 1, 0),
    ('Introduce two people to each other', 'structural', 4, 3, 1, 1, 0),
    ('Return to a recurring thing', 'structural', 5, 2, 1, 0, 0),
    ('Join a recurring group/class/club', 'structural', 5, 4, 1, 1, 0),
    ('Organize a group outing (one-off)', 'structural', 5, 5, 0, 1, 0),
    ('Host a small gathering (one-off)', 'structural', 5, 5, 0, 1, 0),
    ('Start/host a standing (recurring) hangout', 'structural', 5, 5, 1, 1, 0),
    # Broadcast: one-to-many, so initiation stays 0 -- that flag means you
    # reached out to a person. Effort tracks EXPOSURE, so the order is by
    # audience size: a story reaches more people than close friends does.
    ('Repost a reel to your story', 'broadcast', 2, 2, 0, 0, 0),
    ('Post on your close friends story', 'broadcast', 3, 3, 0, 0, 0),
    ('Post on your story', 'broadcast', 3, 4, 0, 0, 0),
    ('Post a feed post', 'broadcast', 5, 5, 0, 0, 0),
]


def _social_points(value, effort, structural):
    p = max(1, value * effort)
    if structural:
        p = round(p * 1.5)
    return int(p)


def _seed_social_actions(conn):
    for i, (label, cat, val, eff, struct, init, once) in enumerate(SOCIAL_ACTIONS):
        conn.execute(
            '''INSERT OR IGNORE INTO social_action
               (label, category, value, effort, structural, initiation, once_per_day,
                points, sort_order)
               VALUES (?,?,?,?,?,?,?,?,?)''',
            (label, cat, val, eff, struct, init, once,
             _social_points(val, eff, struct), i)
        )
    # Existing rows predate once_per_day, so INSERT OR IGNORE above leaves their
    # flag at the 0 default -- set it from the catalog.
    for label, _c, _v, _e, _s, _i, once in SOCIAL_ACTIONS:
        if once:
            conn.execute('UPDATE social_action SET once_per_day = 1 WHERE label = ?', (label,))


def get_social_actions(include_inactive=False):
    conn = get_conn()
    q = 'SELECT * FROM social_action'
    if not include_inactive:
        q += ' WHERE active = 1'
    q += ' ORDER BY sort_order'
    rows = conn.execute(q).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def log_social_interaction(data):
    conn = get_conn()
    action = conn.execute(
        'SELECT points, once_per_day FROM social_action WHERE id = ?', (data['action_id'],)
    ).fetchone()
    if not action:
        conn.close()
        return None
    # A once-per-day habit is idempotent: a second tap (or a duplicate phone
    # capture op) returns the existing entry instead of scoring again.
    if action['once_per_day']:
        dupe = conn.execute(
            'SELECT * FROM social_log WHERE action_id = ? AND date = ?',
            (data['action_id'], data['date'])
        ).fetchone()
        if dupe:
            conn.close()
            return dict(dupe)
    cur = conn.execute(
        '''INSERT INTO social_log (action_id, date, points, person_id, note, source)
           VALUES (?,?,?,?,?,?)''',
        (data['action_id'], data['date'], action['points'], data.get('person_id'),
         data.get('note', ''), data.get('source', 'desktop'))
    )
    lid = cur.lastrowid
    conn.commit()
    row = conn.execute('SELECT * FROM social_log WHERE id = ?', (lid,)).fetchone()
    conn.close()
    return dict(row)


def social_points_for_date(date):
    conn = get_conn()
    row = conn.execute(
        'SELECT COALESCE(SUM(points), 0) AS total FROM social_log WHERE date = ?', (date,)
    ).fetchone()
    conn.close()
    return row['total']


def get_social_log(date):
    conn = get_conn()
    rows = conn.execute(
        '''SELECT sl.*, sa.label, sa.category FROM social_log sl
           JOIN social_action sa ON sa.id = sl.action_id
           WHERE sl.date = ? ORDER BY sl.created_at''', (date,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def delete_social_log(id):
    conn = get_conn()
    conn.execute('DELETE FROM social_log WHERE id = ?', (id,))
    conn.commit()
    conn.close()


def update_social_action(id, data):
    conn = get_conn()
    row = conn.execute('SELECT * FROM social_action WHERE id = ?', (id,)).fetchone()
    if not row:
        conn.close()
        return None
    a = dict(row)
    val = data.get('value', a['value'])
    eff = data.get('effort', a['effort'])
    struct = data.get('structural', a['structural'])
    active = data.get('active', a['active'])
    conn.execute(
        'UPDATE social_action SET value=?, effort=?, structural=?, active=?, points=? WHERE id=?',
        (val, eff, struct, active, _social_points(val, eff, struct), id)
    )
    conn.commit()
    row = conn.execute('SELECT * FROM social_action WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row)


def social_bank(floor):
    # cumulative, monotonic: sum of each day's surplus over the floor. A day
    # under the floor contributes 0 (never drains the bank).
    conn = get_conn()
    row = conn.execute(
        '''SELECT COALESCE(SUM(surplus), 0) AS bank FROM (
               SELECT MAX(0, SUM(points) - ?) AS surplus
               FROM social_log GROUP BY date
           )''', (floor,)
    ).fetchone()
    conn.close()
    return row['bank']


def social_history(since):
    conn = get_conn()
    rows = conn.execute(
        'SELECT date, SUM(points) AS total FROM social_log WHERE date >= ? GROUP BY date',
        (since,)
    ).fetchall()
    conn.close()
    return {r['date']: r['total'] for r in rows}


# --- Self-monitoring: metrics asked on a routine step (2026-08-16) ---

# A 'tags' metric asks a MULTI-SELECT from a vocabulary it owns: the answer is
# which of a known set applied, not a number and not free prose. It exists
# because comparing interventions needs the same spelling every night, and free
# text does not give that — one typo silently splits a group in two.
#
# The vocabulary lives in `metric.options`, space-separated, and the answer in
# `metric_entry.value_text`, also space-separated. No new table: the entry
# columns already say "value_text carries text", and a set of chosen tokens is
# text. Adding a tag from the runner appends to `options`, so the vocabulary
# grows where it is used rather than only in Settings.
#
# 'none' is a REAL answer and must stay selectable: no row means no data, so
# "nothing applied last night" needs something to record, or a hard metrics
# step could never be cleared on an ordinary night.
METRIC_KINDS = ('scale', 'count', 'yesno', 'text', 'tags')


def _metric_row(r):
    m = dict(r)
    m['active'] = bool(m.get('active', 1))
    return m


# A metric's days in the app's one weekday grammar. Accepts the list the picker
# sends or the string the column holds; '' and a full week both become NULL,
# which is what "no opinion about the calendar" is stored as everywhere else
# (step_due_on reads NULL as every day).
def _norm_tags(v):
    # Accepts the list the picker sends or the string the column holds. Order is
    # kept as given (it is the order the chips draw in) and duplicates dropped,
    # because two spellings of one tag is the exact failure this kind exists to
    # prevent.
    if v is None:
        return ''
    parts = v.split() if isinstance(v, str) else [str(x) for x in v]
    seen, out = set(), []
    for t in parts:
        t = t.strip()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return ' '.join(out)


def _norm_days(v):
    if v is None:
        return None
    if isinstance(v, (list, tuple, set)):
        v = ''.join(sorted(str(int(d)) for d in v))
    v = ''.join(sorted(set(ch for ch in str(v) if ch in '0123456')))
    # Every day and no opinion are the same statement, so they get the same
    # storage. Two spellings of one meaning is how a predicate starts
    # disagreeing with the row that renders it.
    return None if v in ('', '0123456') else v


def get_metrics(include_paused=True):
    conn = get_conn()
    where = '' if include_paused else 'WHERE active = 1'
    rows = conn.execute(f'SELECT * FROM metric {where} ORDER BY position, id').fetchall()
    out = [_metric_row(r) for r in rows]
    # Which steps ask it, so the settings row can say where it is asked without
    # a second request. NAMED, not just counted: "asked on 2 steps" tells you
    # nothing you can act on, and the whole point of the join is that the
    # morning step and the night step are different questions about one day.
    for m in out:
        rows2 = conn.execute(
            '''SELECT ms.step_id, s.content, f.name AS flow_name
               FROM metric_step ms
               JOIN flow_step s ON s.id = ms.step_id
               JOIN flow f ON f.id = s.flow_id
               WHERE ms.metric_id = ? ORDER BY f.position, f.id, s.position, s.id''',
            (m['id'],)).fetchall()
        m['steps'] = [dict(r) for r in rows2]
        m['step_ids'] = [r['step_id'] for r in rows2]
    conn.close()
    return out


def create_metric(data):
    kind = data.get('kind') if data.get('kind') in METRIC_KINDS else 'scale'
    conn = get_conn()
    pos = conn.execute('SELECT COALESCE(MAX(position), 0) + 1 AS p FROM metric').fetchone()['p']
    cur = conn.execute(
        '''INSERT INTO metric (name, kind, prompt, scale_min, scale_max, unit, position,
                               days_of_week, options)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
        ((data.get('name') or '').strip(), kind, (data.get('prompt') or '').strip(),
         int(data.get('scale_min') or 1), int(data.get('scale_max') or 7),
         (data.get('unit') or '').strip(), pos, _norm_days(data.get('days_of_week')),
         _norm_tags(data.get('options'))))
    mid = cur.lastrowid
    conn.commit()
    conn.close()
    if 'step_ids' in data:
        set_metric_steps(mid, data.get('step_ids') or [])
    return get_metric(mid)


def get_metric(id):
    conn = get_conn()
    row = conn.execute('SELECT * FROM metric WHERE id = ?', (id,)).fetchone()
    out = _metric_row(row) if row else None
    if out:
        out['step_ids'] = [x['step_id'] for x in conn.execute(
            'SELECT step_id FROM metric_step WHERE metric_id = ? ORDER BY step_id',
            (id,)).fetchall()]
    conn.close()
    return out


def update_metric(id, data):
    fields = {}
    for c in ('name', 'prompt', 'unit'):
        if c in data:
            fields[c] = (data[c] or '').strip()
    if data.get('kind') in METRIC_KINDS:
        fields['kind'] = data['kind']
    for c in ('scale_min', 'scale_max', 'position'):
        if c in data and data[c] is not None:
            fields[c] = int(data[c])
    if 'days_of_week' in data:
        fields['days_of_week'] = _norm_days(data['days_of_week'])
    if 'options' in data:
        fields['options'] = _norm_tags(data['options'])
    # PAUSING never deletes and never touches entries already recorded: a paused
    # metric stops being ASKED and stops being offered, and its history stands.
    if 'active' in data:
        fields['active'] = 1 if data['active'] else 0
    conn = get_conn()
    if fields:
        sets = ', '.join(f'{k} = ?' for k in fields)
        conn.execute(f'UPDATE metric SET {sets} WHERE id = ?', list(fields.values()) + [id])
        conn.commit()
    conn.close()
    if 'step_ids' in data:
        set_metric_steps(id, data.get('step_ids') or [])
    return get_metric(id)


def set_metric_steps(metric_id, step_ids):
    conn = get_conn()
    conn.execute('DELETE FROM metric_step WHERE metric_id = ?', (metric_id,))
    for sid in step_ids or []:
        conn.execute('INSERT OR IGNORE INTO metric_step (metric_id, step_id) VALUES (?, ?)',
                     (metric_id, int(sid)))
    conn.commit()
    conn.close()


# Deleting the QUESTION deletes its answers with it: a metric_entry whose metric
# is gone is an unreadable number, not history — nothing can say what it meant.
# Pausing is the verb that keeps the history.
def delete_metric(id):
    conn = get_conn()
    conn.execute('DELETE FROM metric_entry WHERE metric_id = ?', (id,))
    conn.execute('DELETE FROM metric_step WHERE metric_id = ?', (id,))
    conn.execute('DELETE FROM metric WHERE id = ?', (id,))
    conn.commit()
    conn.close()


# What a step asks, with the answers it already has for that date. PAUSED
# metrics are not asked — but an answer already recorded for the day still
# comes back, so pausing mid-day never blanks something you already said.
def metrics_for_step(step_id, ymd):
    conn = get_conn()
    rows = conn.execute(
        '''SELECT m.* FROM metric m
           JOIN metric_step ms ON ms.metric_id = m.id
           WHERE ms.step_id = ? AND m.active = 1
           ORDER BY m.position, m.id''', (step_id,)).fetchall()
    day = date_cls.fromisoformat(ymd)
    out = []
    for r in rows:
        m = _metric_row(r)
        e = conn.execute(
            'SELECT * FROM metric_entry WHERE date = ? AND metric_id = ? AND step_id = ?',
            (ymd, m['id'], step_id)).fetchone()
        m['entry'] = dict(e) if e else None
        # NOT DUE TODAY drops out — but an answer already recorded still comes
        # back, exactly as it does for a paused metric: narrowing the days
        # mid-day must never blank something you already said.
        if not step_due_on(m, day) and not m['entry']:
            continue
        out.append(m)
    conn.close()
    return out


# The active metrics BOUND to a step, whatever day it is. Only the completeness
# rule needs this — see the note there.
# Counts BINDINGS, not active metrics — deliberately unfiltered. Its one job is
# to tell "nothing was ever bound here" (a mistake) from "bound, but nothing to
# ask today" (fine). Pausing is the second: the Settings hint promises pause
# keeps the history and stops the asking, so pausing the last active metric on
# a hard step must degrade to nothing-due, not to unsatisfiable-forever. With
# the active filter here it read as never-bound, the step could never be
# credited, and a gate behind it charged every night.
def metrics_linked_to_step(step_id):
    conn = get_conn()
    n = conn.execute(
        'SELECT COUNT(*) n FROM metric_step WHERE step_id = ?',
        (step_id,)).fetchone()['n']
    conn.close()
    return n


# One answer. Upsert on (date, metric, step) — the step is in the key because a
# metric may be asked morning AND night, and those are two different answers
# about the same day. Passing None CLEARS it: no row means no data, which is
# not the same as a zero.
def set_metric_entry(ymd, metric_id, step_id, value):
    conn = get_conn()
    row = conn.execute('SELECT kind FROM metric WHERE id = ?', (metric_id,)).fetchone()
    kind = row['kind'] if row else 'scale'
    if value is None or (isinstance(value, str) and not value.strip()):
        conn.execute('DELETE FROM metric_entry WHERE date = ? AND metric_id = ? AND step_id = ?',
                     (ymd, metric_id, step_id))
        conn.commit()
        conn.close()
        return None
    num, text = None, None
    if kind in ('text', 'tags'):
        # 'tags' rides value_text: a chosen SET is text, normalised through the
        # same function that owns the vocabulary so an answer can never hold a
        # spelling the options do not, or the same tag twice.
        text = _norm_tags(value) if kind == 'tags' else str(value)
        if not text:
            conn.execute('DELETE FROM metric_entry WHERE date = ? AND metric_id = ? '
                         'AND step_id = ?', (ymd, metric_id, step_id))
            conn.commit()
            conn.close()
            return None
    elif kind == 'yesno':
        num = 1 if value in (True, 1, '1', 'yes', 'true') else 0
    else:
        try:
            num = float(value)
        except (TypeError, ValueError):
            conn.close()
            return None
    conn.execute(
        '''INSERT INTO metric_entry (date, metric_id, step_id, value_num, value_text)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(date, metric_id, step_id)
           DO UPDATE SET value_num = excluded.value_num, value_text = excluded.value_text,
                         created_at = datetime('now','localtime')''',
        (ymd, metric_id, step_id, num, text))
    conn.commit()
    out = conn.execute(
        'SELECT * FROM metric_entry WHERE date = ? AND metric_id = ? AND step_id = ?',
        (ymd, metric_id, step_id)).fetchone()
    conn.close()
    return dict(out) if out else None


# Is every metric this step asks answered for the date? A HARD metrics step is
# credited on this, exactly as a hard checklist demands every item and refuses
# to credit an empty or unlinked one. A step that asks NOTHING cannot be
# satisfied by asking nothing — same refusal.
def metrics_step_complete(step_id, ymd):
    # A step that asks NOTHING is not satisfied — that guards a hard step whose
    # metrics were never bound, which would otherwise credit itself for free.
    #
    # But "asks nothing" has two causes now, and only one of them is a mistake.
    # A step with metrics bound, none of which fall on today, has genuinely
    # nothing to ask and IS complete. Reading the empty list as unsatisfiable
    # would make a Mon-only metric on a hard daily step impossible to clear for
    # six days a week — and a hard step can gate a QR, so that is real money.
    if not metrics_linked_to_step(step_id):
        return False
    return all(m['entry'] for m in metrics_for_step(step_id, ymd))


# EVERY metric with its recent answers, in one read. The page is a list of
# metrics and each one wants its own history — asking per metric would be N
# round trips for a screen that is one glance, and the entries are a handful of
# numbers each.
#
# Entries are grouped by DATE with the askers alongside: a metric asked morning
# AND night has two answers for one day, and flattening them into a single
# series would draw a sawtooth that means nothing.
def metrics_overview(start, end, include_paused=False):
    conn = get_conn()
    where = '' if include_paused else 'WHERE active = 1'
    metrics = [_metric_row(r) for r in conn.execute(
        f'SELECT * FROM metric {where} ORDER BY position, id').fetchall()]
    rows = conn.execute(
        '''SELECT metric_id, date, step_id, value_num, value_text FROM metric_entry
           WHERE date >= ? AND date <= ? ORDER BY date, step_id''', (start, end)).fetchall()
    conn.close()
    by_metric = {}
    for r in rows:
        by_metric.setdefault(r['metric_id'], []).append(dict(r))
    # `due` is asked of the window's LAST day through the one weekday predicate
    # (step_due_on), so Settings → Today renders the server's answer to "is
    # this asked today" rather than re-reading days_of_week (2026-10-05: with
    # the routines gone, Today is where metrics are answered).
    last_day = date_cls.fromisoformat(end)
    for m in metrics:
        entries = by_metric.get(m['id'], [])
        m['entries'] = entries
        m['answered'] = len({e['date'] for e in entries})
        m['last'] = entries[-1] if entries else None
        m['due'] = step_due_on(m, last_day)
    return metrics


def metric_history(metric_id, start, end):
    conn = get_conn()
    rows = conn.execute(
        '''SELECT date, step_id, value_num, value_text FROM metric_entry
           WHERE metric_id = ? AND date >= ? AND date <= ?
           ORDER BY date, step_id''', (metric_id, start, end)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# --- Social exposure v1 (the grid, prices, spec + dose lines) ---

# The axes. A directed rep is warmth+medium+ask; a broadcast rep is
# audience+disclosure; a micro rep is one level whose rating IS its price.
# Ratings are NULL until the calibration sitting fills them (0-10 anticipatory
# pressure) — nothing prices until then.
SOCIAL_AXES = {
    'warmth': ['warm — spoke <14d ago', 'cool — 14–90d', 'cold — 90d+ / never'],
    'medium': ['text / DM', 'voice memo', 'call', 'in person'],
    'ask': ['no ask — share / thought-of-you', 'check-in / question',
            'favor / help ask', 'concrete plan proposal', '1:1 hang ask'],
    'audience': ['close friends', 'story', 'feed post', 'public / unfamiliar'],
    'disclosure': ['repost / meme', 'original opinion', 'personal / vulnerable'],
    'micro': ['say hi (acquaintance)', 'start a conversation', 'stay past role end'],
}

SOCIAL_FAMILY_AXES = {
    'directed': ['warmth', 'medium', 'ask'],
    'broadcast': ['audience', 'disclosure'],
    'micro': ['micro'],
}


def _seed_social_axes(conn):
    for axis, labels in SOCIAL_AXES.items():
        for i, label in enumerate(labels):
            conn.execute(
                'INSERT OR IGNORE INTO social_axis_level (axis, label, position) VALUES (?, ?, ?)',
                (axis, label, i))


def get_social_levels():
    conn = get_conn()
    rows = conn.execute(
        'SELECT * FROM social_axis_level ORDER BY axis, position').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def set_social_level_rating(id, rating):
    conn = get_conn()
    conn.execute('UPDATE social_axis_level SET rating = ? WHERE id = ?', (rating, id))
    conn.commit()
    row = conn.execute('SELECT * FROM social_axis_level WHERE id = ?', (id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def social_price(family, levels):
    # MIRRORED client-side by socialFormPrice (app.js) for the form's live
    # preview. This is the authority: every stored price comes from here.
    # levels: {axis: level_id}. None (unpriceable) when a required axis is
    # missing or any chosen level is uncalibrated — the caller refuses the rep.
    axes = SOCIAL_FAMILY_AXES.get(family)
    if not axes:
        return None
    conn = get_conn()
    total = 0
    for axis in axes:
        lid = (levels or {}).get(axis)
        if not lid:
            conn.close()
            return None
        row = conn.execute(
            'SELECT rating FROM social_axis_level WHERE id = ? AND axis = ?',
            (lid, axis)).fetchone()
        if not row or row['rating'] is None:
            conn.close()
            return None
        total += row['rating']
    conn.close()
    return total


def get_social_anchor():
    raw = get_settings().get('social_anchor')
    try:
        anchor = json.loads(raw) if raw else None
    except ValueError:
        anchor = None
    return anchor if isinstance(anchor, dict) else None


def get_social_d():
    # D IS the anchor cell's price — never a free number (one-action-deep by
    # construction). Anchor is a directed cell.
    anchor = get_social_anchor()
    if not anchor:
        return None
    return social_price('directed', anchor)


def get_social_day(date):
    conn = get_conn()
    specs = [dict(r) for r in conn.execute(
        'SELECT * FROM social_spec WHERE date = ? ORDER BY id', (date,)).fetchall()]
    reps = [dict(r) for r in conn.execute(
        'SELECT * FROM social_rep WHERE date = ? ORDER BY id', (date,)).fetchall()]
    conn.close()
    for s in specs:
        s['levels'] = json.loads(s['levels'] or '{}')
    for r in reps:
        r['levels'] = json.loads(r['levels'] or '{}')
    d = get_social_d()
    total = sum(r['price'] for r in reps)
    spec_total = sum(s['price'] for s in specs)
    return {
        'date': date, 'd': d, 'specs': specs, 'reps': reps, 'total': total,
        'specTotal': spec_total,
        # The two lines, and they are now the SAME arithmetic (2026-08-15,
        # reversing the 2026-08-11 rule that the morning line had to be carried
        # by one rep hard enough on its own). specOk = the day's PLAN sums to D;
        # doseCleared = the day's stamped prices sum to D. A plan of three
        # medium interactions is a real plan, and refusing it pushed the day
        # into one big rep or nothing. Dryrun ✓/✗ only — no charge.
        'specOk': d is not None and spec_total >= d,
        'doseCleared': d is not None and total >= d,
    }


def add_social_spec(date, family, levels, person, opener, id=None, price=None):
    # An explicit id+price replays an undo verbatim, same pattern as
    # add_social_rep — a recalibration between delete and undo must not
    # reprice the plan.
    if price is None:
        price = social_price(family, levels)
    if price is None:
        return None
    conn = get_conn()
    cur = conn.execute('''INSERT INTO social_spec
                          (id, date, family, levels, person, opener, price)
                          VALUES (?, ?, ?, ?, ?, ?, ?)''',
                       (id, date, family, json.dumps(levels), person or '',
                        opener or '', price))
    conn.commit()
    row = conn.execute('SELECT * FROM social_spec WHERE id = ?',
                       (cur.lastrowid,)).fetchone()
    conn.close()
    out = dict(row)
    out['levels'] = json.loads(out['levels'] or '{}')
    return out


def delete_social_spec(id):
    # Returns the deleted row's date so the caller can rebuild that day's
    # pool items without a second query.
    conn = get_conn()
    row = conn.execute('SELECT date FROM social_spec WHERE id = ?', (id,)).fetchone()
    conn.execute('DELETE FROM social_spec WHERE id = ?', (id,))
    conn.commit()
    conn.close()
    return row['date'] if row else None


def add_social_rep(data):
    # Price is STAMPED at log time (you earn the cell's current price), so a
    # later recalibration never rewrites history. An explicit id+price replays
    # an undo verbatim, same pattern as restore_routine_item.
    price = data.get('price')
    if price is None:
        price = social_price(data['family'], data.get('levels'))
    if price is None:
        return None
    conn = get_conn()
    if data.get('id'):
        conn.execute('''INSERT OR REPLACE INTO social_rep
                        (id, date, family, levels, price, planned, person, pre_rating)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                     (data['id'], data['date'], data['family'],
                      json.dumps(data.get('levels') or {}), price,
                      1 if data.get('planned') else 0, data.get('person') or '',
                      data.get('pre_rating')))
        rep_id = data['id']
    else:
        cur = conn.execute('''INSERT INTO social_rep
                              (date, family, levels, price, planned, person, pre_rating)
                              VALUES (?, ?, ?, ?, ?, ?, ?)''',
                           (data['date'], data['family'],
                            json.dumps(data.get('levels') or {}), price,
                            1 if data.get('planned') else 0, data.get('person') or '',
                            data.get('pre_rating')))
        rep_id = cur.lastrowid
    conn.commit()
    row = conn.execute('SELECT * FROM social_rep WHERE id = ?', (rep_id,)).fetchone()
    conn.close()
    out = dict(row)
    out['levels'] = json.loads(out['levels'] or '{}')
    return out


def delete_social_rep(id):
    conn = get_conn()
    conn.execute('DELETE FROM social_rep WHERE id = ?', (id,))
    conn.commit()
    conn.close()


# ── QR accountability ─────────────────────────────────────────────────────
#
# Was a Cloudflare Worker + D1 (2026-08-08). Moving it here collapsed ~20
# authenticated HTTP round trips into function calls: the app and the judge
# now share this database, so only the SCAN itself still needs to be a route
# (the phone hits it from anywhere, so it is the one public surface).
#
# Windows resolve the same way everywhere, and this is the ONLY place that
# rule lives now: date override > weekly window > node defaults.

def qr_get_nodes(active_only=False):
    conn = get_conn()
    q = 'SELECT * FROM qr_node'
    if active_only:
        q += ' WHERE active = 1'
    rows = conn.execute(q + ' ORDER BY id').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def qr_get_node_by_token(token):
    conn = get_conn()
    row = conn.execute(
        'SELECT * FROM qr_node WHERE token = ? AND active = 1', (token,)).fetchone()
    conn.close()
    return dict(row) if row else None


def qr_create_node(label, token, window_start, window_end, offset_days=0,
                   lat=None, lng=None, radius=None, days='0123456', weekly=None,
                   created_at=None):
    # created_at is the ROUTE's stamp (POST /api/accountability/nodes). NULL is
    # a gate with no birth day, which runs on every day its schedule names.
    conn = get_conn()
    cur = conn.execute(
        '''INSERT INTO qr_node (label, token, window_start, window_end,
                                window_end_offset_days, geofence_lat, geofence_lng,
                                geofence_radius_m, days_of_week, weekly_windows,
                                created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
        (label, token, window_start, window_end, offset_days, lat, lng, radius,
         days, weekly, created_at))
    conn.commit()
    node_id = cur.lastrowid
    conn.close()
    return node_id


QR_NODE_FIELDS = ('label', 'window_start', 'window_end', 'window_end_offset_days',
                  'geofence_lat', 'geofence_lng', 'geofence_radius_m', 'active',
                  'days_of_week', 'weekly_windows', 'charge_cents', 'source_uid',
                  'proof_mode', 'target_minutes', 'all_day')

# The pseudo-field a queued DELETION is filed under: deliberately not a column,
# so nothing can ever UPDATE a node with it (qr_apply_due_pending_changes reads
# it before the column branch, and qr_update_node's whitelist rejects it).
QR_DELETE_FIELD = '__delete__'


def qr_update_node(node_id, fields):
    sets = [(k, v) for k, v in fields.items() if k in QR_NODE_FIELDS]
    if not sets:
        return
    conn = get_conn()
    conn.execute('UPDATE qr_node SET ' + ', '.join(k + ' = ?' for k, _ in sets) +
                 ' WHERE id = ?', [v for _, v in sets] + [node_id])
    conn.commit()
    conn.close()


def qr_delete_node(node_id):
    conn = get_conn()
    for t in ('qr_scan', 'qr_override', 'qr_charge_log', 'qr_commitment'):
        conn.execute('DELETE FROM ' + t + ' WHERE node_id = ?', (node_id,))
    conn.execute("DELETE FROM easing_pending WHERE kind = 'gate' AND row_id = ?",
                 (node_id,))
    # Its tag ASSIGNMENTS go with it, and what was queued on them
    # (qr_delete_tag's rule). The tag itself stays in the registry, keys and
    # all: it is its own configuration, and may be on another gate.
    for (tag_id,) in conn.execute('SELECT id FROM qr_gate_tag WHERE node_id = ?', (node_id,)).fetchall():
        _unpend_row(conn, 'gate_tag', tag_id, 'active')
        _unpend_row(conn, 'gate_tag', tag_id, 'days_of_week')
    conn.execute('DELETE FROM qr_gate_tag WHERE node_id = ?', (node_id,))
    conn.execute('DELETE FROM qr_node WHERE id = ?', (node_id,))
    conn.commit()
    conn.close()


def qr_log_scan(node_id, scanned_at, lat, lng, geofence_pass, accuracy=None,
                proof='link', tag_id=None):
    conn = get_conn()
    cur = conn.execute(
        '''INSERT INTO qr_scan (node_id, scanned_at, lat, lng, geofence_pass, accuracy_m,
                                proof, tag_id)
           VALUES (?,?,?,?,?,?,?,?)''',
        (node_id, scanned_at, lat, lng, geofence_pass, accuracy, proof, tag_id))
    conn.commit()
    scan_id = cur.lastrowid
    conn.close()
    return scan_id


# HOW MANY REFUSALS ARE KEPT. /t is a PUBLIC route, so anyone who finds the
# host can make rows here; the cap is what stops a diagnostic log becoming an
# unbounded write into a db that gets dumped into backups/ and pushed. A few
# hundred covers months of real tapping, and a flood is legible AS a flood.
TAP_ATTEMPT_KEEP = 500


def qr_log_tap(tapped_at, ok, reason=None, node_id=None, tag_id=None,
               uid=None, counter=None):
    """Record one tap of /t, however it ended.

    LOCAL time, unlike qr_scan.scanned_at beside it. That column is UTC by
    design because the judge matches scans against UTC window bounds; nothing
    judges this table, so it follows the app's ordinary rule and is stamped in
    local — which is also the only way it dates correctly in the daybook.
    """
    conn = get_conn()
    conn.execute(
        '''INSERT INTO qr_tap_attempt (tapped_at, node_id, tag_id, uid, counter, ok, reason)
           VALUES (?,?,?,?,?,?,?)''',
        (tapped_at, node_id, tag_id, uid, counter, 1 if ok else 0, reason))
    conn.execute(
        '''DELETE FROM qr_tap_attempt WHERE id <= COALESCE(
             (SELECT MAX(id) FROM qr_tap_attempt) - ?, -1)''',
        (TAP_ATTEMPT_KEEP,))
    conn.commit()
    conn.close()


def qr_recent_taps(node_id, limit=8):
    """The last taps this gate could have been cleared by.

    Its own tags' taps AND the ones that belong to nobody. An unattributable
    tap is not noise here: a tag whose keys are wrong decrypts to nothing, so
    it names no gate, and filtering by node_id alone would hide the single
    failure this read-out exists to show. They are marked, not merged —
    `orphan` says the app could not tell whose tap it was.
    """
    conn = get_conn()
    rows = conn.execute(
        '''SELECT a.*, t.label AS tag_label
             FROM qr_tap_attempt a
             LEFT JOIN qr_gate_tag g ON g.id = a.tag_id
             LEFT JOIN nfc_tag t ON t.id = g.tag_id
            WHERE a.node_id = ? OR a.node_id IS NULL
            ORDER BY a.id DESC LIMIT ?''',
        (node_id, limit)).fetchall()
    conn.close()
    return [dict(r, orphan=r['node_id'] is None) for r in rows]


# ── Tags: the registry, and what each gate is assigned ───────────────────
#
# A TAG IS ITS OWN CONFIGURATION (2026-11-12, Quentin's instruction). `nfc_tag`
# is the physical tag — name, UID, read counter — set up once, on no gate.
# `qr_gate_tag` assigns it to a gate's schedule: the days it clears there, its
# pause there and its 24h wait there. A gate may have several (two doors into
# one room, or a weekday tag and a weekend tag) and one tag may be on several
# gates (the dorm tag clears Sleep and Mindful); a tap clears exactly the gates
# whose assignment is live. The AES keys are in config.json keyed by UID, not
# here — the db is dumped into backups.
#
# The assignment reads below carry the TAG's fields beside their own (label,
# uid, last_counter, last_tap_at, and tag_id), so a reader asks one question.
_ASSIGNED = """g.*, t.label, t.uid, t.last_counter, t.last_tap_at
           FROM qr_gate_tag g JOIN nfc_tag t ON t.id = g.tag_id"""


def nfc_tags():
    conn = get_conn()
    rows = conn.execute('SELECT * FROM nfc_tag ORDER BY label COLLATE NOCASE, id').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def nfc_tag(tag_id):
    conn = get_conn()
    row = conn.execute('SELECT * FROM nfc_tag WHERE id = ?', (tag_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def nfc_tag_by_uid(uid):
    conn = get_conn()
    row = conn.execute('SELECT * FROM nfc_tag WHERE uid = ?', ((uid or '').upper(),)).fetchone()
    conn.close()
    return dict(row) if row else None


def nfc_add_tag(label, uid):
    conn = get_conn()
    try:
        cur = conn.execute('INSERT INTO nfc_tag (label, uid) VALUES (?,?)',
                           (label, (uid or '').upper()))
    except sqlite3.IntegrityError:
        conn.close()
        return None                     # that UID is already a tag
    conn.commit()
    row = conn.execute('SELECT * FROM nfc_tag WHERE id = ?', (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


def nfc_rename_tag(tag_id, label):
    conn = get_conn()
    conn.execute('UPDATE nfc_tag SET label = ? WHERE id = ?', (label, tag_id))
    conn.commit()
    row = conn.execute('SELECT * FROM nfc_tag WHERE id = ?', (tag_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def nfc_delete_tag(tag_id):
    """The tag and every assignment of it, with what was queued on them."""
    conn = get_conn()
    for (aid,) in conn.execute('SELECT id FROM qr_gate_tag WHERE tag_id = ?', (tag_id,)).fetchall():
        _unpend_row(conn, 'gate_tag', aid, 'active')
        _unpend_row(conn, 'gate_tag', aid, 'days_of_week')
    conn.execute('DELETE FROM qr_gate_tag WHERE tag_id = ?', (tag_id,))
    cur = conn.execute('DELETE FROM nfc_tag WHERE id = ?', (tag_id,))
    conn.commit()
    gone = bool(cur.rowcount)
    conn.close()
    return gone


def qr_tags_for_node(node_id, active_only=False):
    conn = get_conn()
    apply_due_tag_pendings(conn)
    rows = conn.execute(
        'SELECT ' + _ASSIGNED + ' WHERE g.node_id = ?'
        + (' AND g.active = 1' if active_only else '') + ' ORDER BY g.id',
        (node_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def qr_all_tags():
    """Every assignment, with its gate's name and proof."""
    conn = get_conn()
    apply_due_tag_pendings(conn)
    rows = conn.execute(
        'SELECT n.label AS node_label, n.proof_mode, ' + _ASSIGNED
        + ' JOIN qr_node n ON g.node_id = n.id ORDER BY g.node_id, g.id').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def qr_tags_by_uid(uid):
    """Every gate's assignment of this physical tag — what one tap is asked about."""
    conn = get_conn()
    apply_due_tag_pendings(conn)
    rows = conn.execute(
        'SELECT n.label AS node_label, n.active AS node_active, ' + _ASSIGNED
        + ' JOIN qr_node n ON g.node_id = n.id WHERE t.uid = ? ORDER BY g.id',
        ((uid or '').upper(),)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def qr_assign_tag(node_id, tag_id, days_of_week=None, active=1):
    conn = get_conn()
    try:
        cur = conn.execute(
            'INSERT INTO qr_gate_tag (node_id, tag_id, days_of_week, active) VALUES (?,?,?,?)',
            (node_id, tag_id, days_of_week, 1 if active else 0))
    except sqlite3.IntegrityError:
        conn.close()
        return None                     # that tag is already on this gate
    conn.commit()
    row = conn.execute('SELECT ' + _ASSIGNED + ' WHERE g.id = ?', (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


QR_TAG_FIELDS = ('active', 'days_of_week')


def qr_update_tag(assign_id, fields):
    sets = [(k, v) for k, v in fields.items() if k in QR_TAG_FIELDS]
    if not sets:
        return None
    conn = get_conn()
    conn.execute('UPDATE qr_gate_tag SET ' + ', '.join(k + ' = ?' for k, _ in sets)
                 + ' WHERE id = ?', [v for _, v in sets] + [assign_id])
    conn.commit()
    row = conn.execute('SELECT ' + _ASSIGNED + ' WHERE g.id = ?', (assign_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def qr_delete_tag(assign_id):
    """Take a tag off a gate. The tag itself stays in the registry."""
    conn = get_conn()
    # The SCANS it proved stay: a tap that cleared a day is history, and the
    # judgment for that day was written against it. tag_id simply dangles,
    # exactly as a completed item's after_id does.
    cur = conn.execute('DELETE FROM qr_gate_tag WHERE id = ?', (assign_id,))
    _unpend_row(conn, 'gate_tag', assign_id, 'active')
    _unpend_row(conn, 'gate_tag', assign_id, 'days_of_week')
    conn.commit()
    gone = bool(cur.rowcount)
    conn.close()
    return gone


# THE TAG KIND of easing_pending. A new tag on a HARD gate is a new way to
# clear it — stick one by the desk and the gym gate is satisfied from the desk
# — so it waits 24h like every other loosening, in the one store, keyed
# (kind='gate_tag', row_id=the ASSIGNMENT's id, field='active'). Pausing or deleting a tag
# is tightening and lands at once.
#
# Applied ON READ from both choke points (qr_tags_by_uid, which is what a tap
# asks, and qr_tags_for_node, which is what the settings sheet draws), the same
# arrangement every on-read applier has — so the judge and the tap never wait
# for a UI read to make a queued tag live.
def apply_due_tag_pendings(conn):
    now = datetime.now().isoformat()
    rows = conn.execute(
        """SELECT * FROM easing_pending WHERE kind = 'gate_tag' AND apply_at <= ?
           ORDER BY row_id, apply_at""", (now,)).fetchall()
    for r in rows:
        if r['field'] in QR_TAG_FIELDS:
            conn.execute('UPDATE qr_gate_tag SET ' + r['field'] + ' = ? WHERE id = ?',
                         (_pending_value(r['value']), r['row_id']))
        conn.execute(
            "DELETE FROM easing_pending WHERE kind = 'gate_tag' AND row_id = ? AND field = ?",
            (r['row_id'], r['field']))
    if rows:
        conn.commit()


def qr_pend_tag_live(tag_id):
    """Queue a tag to start counting in 24h, and say when that is."""
    conn = get_conn()
    _pend_row(conn, 'gate_tag', tag_id, 'active', 1)
    conn.commit()
    row = conn.execute(
        """SELECT apply_at FROM easing_pending
           WHERE kind = 'gate_tag' AND row_id = ? AND field = 'active'""",
        (tag_id,)).fetchone()
    conn.close()
    return row['apply_at'] if row else None


def qr_tag_pending(tag_id):
    conn = get_conn()
    row = conn.execute(
        """SELECT apply_at FROM easing_pending
           WHERE kind = 'gate_tag' AND row_id = ? AND field = 'active'""",
        (tag_id,)).fetchone()
    conn.close()
    return row['apply_at'] if row else None


def qr_pend_tag_days(tag_id, days):
    """Queue more days for a tag (an easing, 24h), and say when it lands."""
    conn = get_conn()
    _pend_row(conn, 'gate_tag', tag_id, 'days_of_week', days)
    conn.commit()
    row = conn.execute(
        """SELECT apply_at FROM easing_pending
           WHERE kind = 'gate_tag' AND row_id = ? AND field = 'days_of_week'""",
        (tag_id,)).fetchone()
    conn.close()
    return row['apply_at'] if row else None


def qr_tag_days_pending(tag_id):
    """(days, apply_at) queued for this tag, or None."""
    conn = get_conn()
    row = conn.execute(
        """SELECT value, apply_at FROM easing_pending
           WHERE kind = 'gate_tag' AND row_id = ? AND field = 'days_of_week'""",
        (tag_id,)).fetchone()
    conn.close()
    return (_pending_value(row['value']), row['apply_at']) if row else None


def qr_unpend_tag_days(tag_id):
    conn = get_conn()
    _unpend_row(conn, 'gate_tag', tag_id, 'days_of_week')
    conn.commit()
    conn.close()


def qr_unpend_tag(tag_id):
    conn = get_conn()
    _unpend_row(conn, 'gate_tag', tag_id, 'active')
    conn.commit()
    conn.close()


def nfc_accept_tap(uid, counter, when):
    """Claim a read counter for this physical tag, or refuse it as already seen.

    THE REPLAY GUARD, and it is one statement on purpose: two processes write
    scans (the app and the public scan server), so a read-then-write would let
    the same captured URL through twice if both landed at once. The UPDATE's
    own WHERE decides, and rowcount is the answer — the same rule the
    experiment writers follow. ONE counter per tag (2026-11-12): a tap is spent
    once, whichever gates it clears and whether or not each is live — a gate
    paused or waiting its 24h must not later accept the URL as new.
    """
    conn = get_conn()
    cur = conn.execute(
        """UPDATE nfc_tag SET last_counter = ?, last_tap_at = ?
           WHERE uid = ? AND last_counter < ?""",
        (counter, when, (uid or '').upper(), counter))
    conn.commit()
    accepted = bool(cur.rowcount)
    conn.close()
    return accepted


# A scan carries its TAG'S DAYS (tag_days), read at the moment of judging, and
# any tag easing that has come due is applied first — the judge must never read
# a tag as tighter than it has become.
# Its tag's NAME rides along so a refusal can say which tag was tapped.
_SCAN_COLS = '''s.*, t.days_of_week AS tag_days, nt.label AS tag_label
           FROM qr_scan s LEFT JOIN qr_gate_tag t ON t.id = s.tag_id
                          LEFT JOIN nfc_tag nt ON nt.id = t.tag_id'''


def qr_get_scan(scan_id):
    # One scan in the judge's own shape — what the tap page asks the judge about.
    conn = get_conn()
    apply_due_tag_pendings(conn)
    row = conn.execute('SELECT ' + _SCAN_COLS + ' WHERE s.id = ?', (scan_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def qr_scans_in_window(node_id, open_iso, close_iso):
    conn = get_conn()
    apply_due_tag_pendings(conn)
    rows = conn.execute(
        'SELECT ' + _SCAN_COLS + '''
           WHERE s.node_id = ? AND s.scanned_at >= ? AND s.scanned_at <= ?
           ORDER BY s.scanned_at DESC''', (node_id, open_iso, close_iso)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def qr_recent_scans(limit=100):
    conn = get_conn()
    rows = conn.execute(
        '''SELECT s.*, n.label, n.geofence_lat, n.geofence_lng, n.geofence_radius_m
           FROM qr_scan s JOIN qr_node n ON n.id = s.node_id
           ORDER BY s.scanned_at DESC LIMIT ?''', (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def qr_node_day_state(node_id, date):
    # What actually HAPPENED at this gate on a date: the last scan, and the
    # judgment if the window has closed. The list showed configuration only,
    # which is the one thing you don't need to check — a gate you can't see
    # working is a gate you don't trust.
    conn = get_conn()
    scan = conn.execute(
        '''SELECT scanned_at, geofence_pass FROM qr_scan
           WHERE node_id = ? AND substr(scanned_at, 1, 10) = ?
           ORDER BY scanned_at DESC LIMIT 1''', (node_id, date)).fetchone()
    judged = None
    try:
        judged = conn.execute(
            '''SELECT failure_reason, charge_status, amount_cents, credit_pct,
                      req_minutes, minutes_logged, bucket_after_minutes
               FROM qr_charge_log
               WHERE node_id = ? AND date = ?''', (node_id, date)).fetchone()
    except sqlite3.OperationalError:
        pass                              # pre-charge-columns db
    conn.close()
    return {'scan': dict(scan) if scan else None,
            'judged': dict(judged) if judged else None}


def qr_get_override(node_id, date):
    def read():
        conn = get_conn()
        row = conn.execute('SELECT * FROM qr_override WHERE node_id = ? AND date = ?',
                           (node_id, date)).fetchone()
        conn.close()
        return dict(row) if row else None
    row = _memo(('qr_override', node_id, date), read)
    return dict(row) if row else None


# `skipped=None` means the caller is saying nothing about the day being off —
# dragging a window must not quietly re-commit a day that was called off, and
# calling a day off must not disturb the window it resolved to. Two questions,
# one row, so each write only answers its own. `hidden` is the same: None
# leaves it alone.
def qr_set_override(node_id, date, window_start, window_end, offset_days=0,
                    skipped=None, hidden=None):
    skipped = None if skipped is None else int(bool(skipped))
    hidden = None if hidden is None else int(bool(hidden))
    conn = get_conn()
    conn.execute(
        '''INSERT INTO qr_override (node_id, date, window_start, window_end,
                                    window_end_offset_days, skipped, hidden)
           VALUES (?,?,?,?,?,COALESCE(?,0),COALESCE(?,0))
           ON CONFLICT(node_id, date) DO UPDATE SET
             window_start = excluded.window_start,
             window_end = excluded.window_end,
             window_end_offset_days = excluded.window_end_offset_days,
             skipped = COALESCE(?, qr_override.skipped),
             hidden = COALESCE(?, qr_override.hidden)''',
        (node_id, date, window_start, window_end, offset_days,
         skipped, hidden, skipped, hidden))
    conn.commit()
    conn.close()


def qr_delete_override(node_id, date):
    conn = get_conn()
    conn.execute('DELETE FROM qr_override WHERE node_id = ? AND date = ?',
                 (node_id, date))
    conn.commit()
    conn.close()


# The gate half of easing_pending. The response shape is unchanged
# (node_id / field / new_value / apply_at) because the Gates panel and the
# timeline pill are built around it.
def qr_add_pending_change(node_id, field, new_value, apply_at, effective_date=None):
    conn = get_conn()
    _pend_row(conn, 'gate', node_id, field, new_value, apply_at, effective_date)
    conn.commit()
    conn.close()


def _gate_pending_shape(r):
    # effective_date is the DAY the change governs; apply_at is the moment the
    # row itself is rewritten. They differ for a plain 24h easing, and the
    # sheet says the day — "from Wednesday" is what a person schedules.
    apply_at = r['apply_at']
    keys = r.keys() if hasattr(r, 'keys') else r
    effective = r['effective_date'] if 'effective_date' in keys else None
    return {'node_id': r['row_id'], 'field': r['field'],
            'new_value': _pending_value(r['value']), 'apply_at': apply_at,
            'effective_date': effective or effective_date_for(apply_at)}


def qr_get_pending_changes(node_id=None):
    conn = get_conn()
    if node_id is None:
        rows = conn.execute(
            "SELECT * FROM easing_pending WHERE kind = 'gate' ORDER BY apply_at").fetchall()
    else:
        rows = conn.execute(
            """SELECT * FROM easing_pending WHERE kind = 'gate' AND row_id = ?
               ORDER BY apply_at""", (node_id,)).fetchall()
    conn.close()
    return [_gate_pending_shape(r) for r in rows]


def qr_cancel_pending_change(node_id, field):
    conn = get_conn()
    _unpend_row(conn, 'gate', node_id, field)
    conn.commit()
    conn.close()


def qr_apply_due_pending_changes(now_iso):
    # Loosening a constraint is 24h-gated; this is where the delay elapses.
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM easing_pending WHERE kind = 'gate' AND apply_at <= ?",
        (now_iso,)).fetchall()
    applied = []
    for r in rows:
        value = _pending_value(r['value'])
        # QR_DELETE_FIELD is not a column — it is the whole gate going away, the
        # loosest change there is, so it takes the same 24h road as every other
        # easing rather than a separate one. Rows for the node are cleared here
        # rather than through qr_delete_node because that opens its own
        # connection and this one is mid-transaction.
        if r['field'] == QR_DELETE_FIELD:
            for t in ('qr_scan', 'qr_override', 'qr_charge_log', 'qr_commitment'):
                conn.execute('DELETE FROM ' + t + ' WHERE node_id = ?', (r['row_id'],))
            conn.execute("DELETE FROM easing_pending WHERE kind = 'gate' AND row_id = ?",
                         (r['row_id'],))
            conn.execute('DELETE FROM qr_node WHERE id = ?', (r['row_id'],))
            applied.append(_gate_pending_shape(r))
            continue
        if r['field'] in QR_NODE_FIELDS:
            conn.execute('UPDATE qr_node SET ' + r['field'] + ' = ? WHERE id = ?',
                         (value, r['row_id']))
            applied.append(_gate_pending_shape(r))
        conn.execute(
            "DELETE FROM easing_pending WHERE kind = 'gate' AND row_id = ? AND field = ?",
            (r['row_id'], r['field']))
    conn.commit()
    conn.close()
    return applied


# ── The commitment store (see qr_commitment in init_db) ──────────────────
# Written only by qr_judge.judge. A SEALED row is never rewritten or dropped
# by anything but the gate's own deletion; every write below is guarded on
# sealed_at IS NULL in its own WHERE, so two processes cannot disagree.

def qr_get_commitment(node_id, date):
    conn = get_conn()
    row = conn.execute('SELECT * FROM qr_commitment WHERE node_id = ? AND date = ?',
                       (node_id, date)).fetchone()
    conn.close()
    return dict(row) if row else None


def qr_put_commitment(node_id, date, window, terms, staked_cents, checked_at):
    ws, we, off = window
    conn = get_conn()
    conn.execute(
        '''INSERT INTO qr_commitment
             (node_id, date, window_start, window_end, offset_days, terms,
              staked_cents, checked_at)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(node_id, date) DO UPDATE SET
             window_start = excluded.window_start, window_end = excluded.window_end,
             offset_days = excluded.offset_days, terms = excluded.terms,
             staked_cents = excluded.staked_cents, checked_at = excluded.checked_at
           WHERE qr_commitment.sealed_at IS NULL''',
        (node_id, date, ws, we, int(off or 0), terms, staked_cents, checked_at))
    conn.commit()
    conn.close()


def qr_seal_commitment(node_id, date, sealed_at, staked_cents):
    conn = get_conn()
    conn.execute(
        '''UPDATE qr_commitment SET sealed_at = ?, staked_cents = ?
           WHERE node_id = ? AND date = ? AND sealed_at IS NULL''',
        (sealed_at, staked_cents, node_id, date))
    conn.commit()
    conn.close()


def qr_drop_commitment(node_id, date):
    conn = get_conn()
    conn.execute('DELETE FROM qr_commitment WHERE node_id = ? AND date = ? '
                 'AND sealed_at IS NULL', (node_id, date))
    conn.commit()
    conn.close()


def qr_sealed_window(node_id, date):
    def read():
        conn = get_conn()
        row = conn.execute(
            '''SELECT window_start, window_end, offset_days FROM qr_commitment
               WHERE node_id = ? AND date = ? AND sealed_at IS NOT NULL''',
            (node_id, date)).fetchone()
        conn.close()
        return (row['window_start'], row['window_end'], row['offset_days'] or 0) if row else None
    return _memo(('qr_sealed', node_id, date), read)


def qr_commitments_between(from_date, to_date):
    conn = get_conn()
    rows = conn.execute(
        '''SELECT node_id, date, window_start, window_end, offset_days,
                  staked_cents, checked_at, sealed_at
           FROM qr_commitment WHERE date >= ? AND date <= ?
           ORDER BY date, node_id''', (from_date, to_date)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def qr_judgment_exists(node_id, date):
    conn = get_conn()
    row = conn.execute('SELECT 1 FROM qr_charge_log WHERE node_id = ? AND date = ?',
                       (node_id, date)).fetchone()
    conn.close()
    return row is not None


def qr_ensure_charge_columns():
    # Lazy ALTERs, same pattern as everywhere else. charge_id holds Beeminder's
    # id; charge_cents on the NODE is the per-gate stake, NULL meaning "use the
    # global default" so an unset value can never mean "free".
    conn = get_conn()
    # window_start/end/offset_days are the FREEZE (2026-08-17): the judgment
    # stamps the window it was made against, so a closed day can be read back
    # instead of re-resolved under whatever the config says later.
    # credit_pct is the SPLIT (2026-08-22): what share of the stake the day
    # earned back — 100 both halves on time, 50 one of them, 0 neither. Stored
    # rather than inferred from the amount, because the amount is only written
    # when money actually moves: in dry run or under the cap there is no figure
    # to read back, and a half-met day would be indistinguishable from a lost
    # one on every surface. NULL on rows written before the split, which is
    # exactly what those rows meant — the whole stake.
    # req_minutes / minutes_logged / bucket_after_minutes are the HOURS LADDER
    # (2026-09-02), stamped for the same reason credit_pct is: the bucket a day
    # was judged against is not re-derivable later. It is a running total of
    # every prior day, so re-deriving it would let a correction to last Tuesday
    # silently rewrite what Wednesday's charge was owed against. The chain is
    # read back off these columns and never recomputed.
    for table, col, decl in (('qr_charge_log', 'charge_id', 'TEXT'),
                             ('qr_charge_log', 'window_start', 'TEXT'),
                             ('qr_charge_log', 'window_end', 'TEXT'),
                             ('qr_charge_log', 'offset_days', 'INTEGER'),
                             ('qr_charge_log', 'credit_pct', 'INTEGER'),
                             ('qr_charge_log', 'req_minutes', 'INTEGER'),
                             ('qr_charge_log', 'minutes_logged', 'INTEGER'),
                             ('qr_charge_log', 'bucket_after_minutes', 'INTEGER'),
                             ('qr_node', 'charge_cents', 'INTEGER'),
                             ('qr_node', 'target_minutes', 'INTEGER')):
        try:
            conn.execute(f'SELECT {col} FROM {table} LIMIT 1')
        except Exception:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN {col} {decl}')
            conn.commit()
    conn.close()


def qr_reserve_judgment(node_id, date, failure_reason, charge_status, amount_cents=None,
                        window=None, credit_pct=None, hours=None):
    # Returns True only if THIS call created the row. The insert is the
    # reservation: it happens before anything acts on the judgment, so a
    # concurrent or repeated tick backs off here instead of duplicating.
    #
    # A row NO LONGER MEANS FAILED (2026-08-17). failure_reason NULL with
    # charge_status 'ok' is a judged SUCCESS — the freeze. Everything that used
    # to read mere presence as a failure now asks for failure_reason: this
    # function's callers, qr_charges_between, qr_charge_rows_between and the
    # charge-log surface. `window` is (start, end, offset) as resolved at
    # judgment time, so the day can be read back rather than re-resolved.
    qr_ensure_charge_columns()
    ws, we, off = window or (None, None, None)
    # (required, logged, bucket_after) in minutes for an hours gate; None for
    # every other kind, which is what makes the bucket chain skip a day this
    # gate did not run rather than reset it (see qr_bucket_before).
    req, logged, bucket = hours or (None, None, None)
    conn = get_conn()
    cur = conn.execute(
        '''INSERT OR IGNORE INTO qr_charge_log
             (node_id, date, failure_reason, charge_status, amount_cents,
              window_start, window_end, offset_days, credit_pct,
              req_minutes, minutes_logged, bucket_after_minutes)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
        (node_id, date, failure_reason, charge_status, amount_cents, ws, we, off,
         credit_pct, req, logged, bucket))
    conn.commit()
    won = cur.rowcount > 0
    conn.close()
    return won


# The last day this gate was judged at all — success or failure. The judge
# walks back from here so a tick missed for three days still judges those days
# (bounded, and beyond the normal reach it judges without money; see judge()).
def qr_last_judged_date(node_id):
    conn = get_conn()
    row = conn.execute(
        'SELECT MAX(date) d FROM qr_charge_log WHERE node_id = ?',
        (node_id,)).fetchone()
    conn.close()
    return row['d'] if row and row['d'] else None


# ── The hours gate's store (2026-09-02) ─────────────────────────────────
#
# Three functions, and the judge reads all three. Nothing here decides
# anything: the arithmetic is qr_judge.hours_satisfies, which is the ONE place
# that answers "did this day pass", asked by judge() and outcomes() alike.

def study_entry_minutes(node_id, ymd):
    # No row means ZERO, deliberately — not "unknown", not "skip the day". A
    # night that was never entered is a night that did not count, which is what
    # makes a silent lapse cost the same as an honest short day.
    qr_ensure_charge_columns()
    conn = get_conn()
    row = conn.execute(
        'SELECT minutes FROM study_entry WHERE node_id = ? AND date = ?',
        (node_id, ymd)).fetchone()
    conn.close()
    return int(row['minutes']) if row else 0


def put_study_entry(node_id, ymd, minutes):
    # UPSERT: the number is revisable all evening. Work more, say so again.
    conn = get_conn()
    conn.execute(
        '''INSERT INTO study_entry (node_id, date, minutes) VALUES (?,?,?)
           ON CONFLICT(node_id, date) DO UPDATE
             SET minutes = excluded.minutes,
                 entered_at = datetime('now','localtime')''',
        (node_id, ymd, int(minutes)))
    conn.commit()
    conn.close()


def qr_bucket_before(node_id, ymd):
    # The bucket this day INHERITS: read off the last judged day that carried
    # one, strictly before this date. Rows with a NULL bucket — a day the gate
    # did not run ('n/a'), or any row written before this ladder existed — are
    # skipped rather than treated as zero, so a day off carries the bucket
    # across instead of wiping it.
    qr_ensure_charge_columns()
    conn = get_conn()
    row = conn.execute(
        '''SELECT bucket_after_minutes b FROM qr_charge_log
           WHERE node_id = ? AND date < ? AND bucket_after_minutes IS NOT NULL
           ORDER BY date DESC LIMIT 1''',
        (node_id, ymd)).fetchone()
    conn.close()
    return int(row['b']) if row else 0


# ── Gate charging: the money half, ported from the Worker 2026-08-11 ─────
#
# Transcribed rather than rewritten. The Worker's rails were audited and are
# reproduced exactly; each one exists because of a specific way money left
# unexpectedly in 2026-08:
#
#   · qr_reserve_judgment is the LOCK (INSERT OR IGNORE + rowcount), so only
#     the tick that created the row may charge. It already existed.
#   · the row is written BEFORE the API call, as 'charging'.
#   · a lost response is 'unknown': terminal, never retried, and COUNTED
#     against the cap. Retrying a charge that actually went through is how you
#     get billed repeatedly.
#   · the cap counts succeeded + charging + unknown — every state where money
#     might have left, not just confirmed ones.
#   · a charge that would breach the cap is skipped WHOLE, never partially.

def qr_settle_charge(node_id, date, charge_status, charge_id, amount_cents):
    conn = get_conn()
    conn.execute(
        '''UPDATE qr_charge_log
           SET charge_status = ?, charge_id = ?, amount_cents = ?
           WHERE node_id = ? AND date = ?''',
        (charge_status, charge_id, amount_cents, node_id, date))
    conn.commit()
    conn.close()


def qr_weekly_spent_cents(through_date):
    # A rolling 7 local days ending on through_date.
    since = (date_cls.fromisoformat(through_date) - timedelta(days=6)).isoformat()
    conn = get_conn()
    # THE CAP IS GLOBAL: a photo gate's charges count against it beside the
    # gates', and theirs against a photo gate's.
    rows = conn.execute(
        '''SELECT amount_cents FROM qr_charge_log
           WHERE date >= ? AND date <= ?
             AND charge_status IN ('succeeded', 'charging', 'unknown')
           UNION ALL
           SELECT amount_cents FROM plan_gate
           WHERE date >= ? AND date <= ?
             AND charge_status IN ('succeeded', 'charging', 'unknown')''',
        (since, through_date, since, through_date)).fetchall()
    conn.close()
    return sum(int(r['amount_cents'] or 0) for r in rows)


# THE MISS STREAK (2026-12-13, Quentin's instruction): every gate missed in a
# row raises the next one's stake, and any gate met resets it. ONE streak
# across gates and photo gates, in the order their verdicts LANDED — the
# judge prices a day when it seals it, so what it can count is what had been
# judged by then. A miss is any judged failure, charged or not (capped, stale,
# would_fire, unknown alike: the gate was missed); 'n/a' (it did not run) is
# neither. Only verdicts since gate_streak_since count.
def gate_miss_streak():
    conn = get_conn()
    since = conn.execute("SELECT value FROM setting WHERE key = 'gate_streak_since'").fetchone()
    if not since:
        conn.close()
        return 0
    rows = conn.execute(
        # Ties (one tick settles several gates in a second) break in the
        # order the judge wrote them: gates by id, then photo gates.
        '''SELECT created_at AS at, 0 AS src, id, failure_reason FROM qr_charge_log
           WHERE created_at >= ? AND charge_status IS NOT NULL AND charge_status != 'n/a'
           UNION ALL
           SELECT judged_at, 1, id, failure_reason FROM plan_gate
           WHERE judged_at >= ? AND charge_status IS NOT NULL AND charge_status != 'n/a'
           ORDER BY at DESC, src DESC, id DESC''',
        (since[0], since[0])).fetchall()
    conn.close()
    n = 0
    for r in rows:
        if r['failure_reason'] is None:
            break
        n += 1
    return n


def qr_charge_rows_between(from_date, to_date):
    conn = get_conn()
    rows = conn.execute(
        '''SELECT node_id, date, failure_reason, charge_status, amount_cents, charge_id,
                  credit_pct
           FROM qr_charge_log WHERE date >= ? AND date <= ?
             AND failure_reason IS NOT NULL
           ORDER BY date DESC, node_id''',
        (from_date, to_date)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def log_assistant_change(method, path, body, reason, status):
    conn = get_conn()
    conn.execute('''INSERT INTO assistant_change (method, path, body, reason, status)
                    VALUES (?, ?, ?, ?, ?)''', (method, path, body, reason, status))
    conn.commit()
    conn.close()


def get_assistant_changes(limit=200):
    conn = get_conn()
    rows = conn.execute('SELECT * FROM assistant_change ORDER BY id DESC LIMIT ?',
                        (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def qr_ledger_between(from_date, to_date):
    # EVERY judged row for EVERY gate, with every column the row froze — the
    # dashboard's ledger. The failure-only read above is the billing panel's;
    # this one is the whole record, successes and called-off days included.
    qr_ensure_charge_columns()
    conn = get_conn()
    rows = conn.execute(
        '''SELECT * FROM qr_charge_log WHERE date >= ? AND date <= ?
           ORDER BY date DESC, node_id''',
        (from_date, to_date)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def qr_judged_rows_for_node(node_id, from_date, to_date):
    # EVERY judged day for one gate, successes and called-off days included.
    # qr_charge_rows_between is the FAILURE read (it filters failure_reason IS
    # NOT NULL, which is right for the billing panel and wrong here): a record
    # that showed only the days you missed would answer a different question
    # from the one "how is this gate going" asks. The verdict is not decided
    # here - callers ask qr_judge.judged_outcome, the one authority - so this
    # returns the columns that answer it and nothing more.
    #
    # credit_pct and the rest are LAZY ALTERs, so a reader of them ensures them
    # first (qr_judgments_between's idiom). Without this the gate read-out -
    # a public route - raised 'no such column: credit_pct' on any db where the
    # migration had not been triggered by some other call yet.
    qr_ensure_charge_columns()
    conn = get_conn()
    rows = conn.execute(
        """SELECT date, failure_reason, charge_status, amount_cents, credit_pct
           FROM qr_charge_log
           WHERE node_id = ? AND date >= ? AND date <= ?
           ORDER BY date""",
        (node_id, from_date, to_date)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def qr_get_charge_log(limit=200):
    conn = get_conn()
    rows = conn.execute(
        '''SELECT c.*, n.label FROM qr_charge_log c
           JOIN qr_node n ON n.id = c.node_id
           WHERE c.failure_reason IS NOT NULL
           ORDER BY c.date DESC, c.id DESC LIMIT ?''', (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def qr_charges_between(from_date, to_date):
    # FAILURES only — success rows live in the same table now.
    conn = get_conn()
    rows = conn.execute(
        '''SELECT node_id, date FROM qr_charge_log
           WHERE date >= ? AND date <= ? AND failure_reason IS NOT NULL''',
        (from_date, to_date)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# Every judgment in the range, success included — what outcomes() reads a
# CLOSED day back from instead of re-deriving it under today's configuration.
def qr_judgments_between(from_date, to_date):
    qr_ensure_charge_columns()
    conn = get_conn()
    rows = conn.execute(
        '''SELECT node_id, date, failure_reason, charge_status, credit_pct
           FROM qr_charge_log WHERE date >= ? AND date <= ?''',
        (from_date, to_date)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def qr_overrides_between(from_date, to_date):
    conn = get_conn()
    rows = conn.execute(
        'SELECT * FROM qr_override WHERE date >= ? AND date <= ?',
        (from_date, to_date)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def qr_scans_between(from_iso, to_iso):
    # The whole scan, proof and tag included: scan_satisfies asks both, and
    # reading only (node_id, scanned_at, geofence_pass) painted every unjudged
    # tapped day of a tag-only gate as failed.
    conn = get_conn()
    apply_due_tag_pendings(conn)
    rows = conn.execute(
        'SELECT ' + _SCAN_COLS + '''
           WHERE s.scanned_at >= ? AND s.scanned_at <= ?''', (from_iso, to_iso)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── Context bindings: what a tag is gated by ─────────────────
#
# Three axes, one shape each: tag → location (geofence), tag → device
# (hardware), tag → schedule source (a named period). All three GATE THE POOL
# only, and all three are evaluated CLIENT-SIDE — the server just stores the
# binding, because "am I there / on that / in that window right now" is a
# question only the device can answer.

# ── The schedule store ───────────────────────────────────────
#
# One table, three constructors, and the reach every row states in Settings →
# Times. All SQL for schedules lives here; the semantics (what a source yields)
# live in schedule.py, which is pure and takes `resolve` as an argument — that
# split is what keeps a recursive model out of the database layer.

_SOURCE_COLS = ('uid', 'kind', 'title', 'start', 'duration', 'recurrence_rules',
                'overrides', 'entries', 'follows', 'ends', 'used_at', 'created_at')


def _row_to_source(row):
    """DB row → the JSCalendar-shaped dict schedule.py reads."""
    if row is None:
        return None
    r = dict(row)
    src = {
        '@type': 'Group' if r['kind'] == 'schedule' else 'Event',
        'uid': r['uid'],
        'sf:kind': r['kind'],
        'title': r['title'],
        'start': r['start'],
        'timeZone': None,               # floating, always — see schedule.py
        'duration': r['duration'],
        'recurrenceRules': json.loads(r['recurrence_rules'] or 'null') or [],
        'recurrenceOverrides': json.loads(r['overrides'] or 'null') or {},
        'entries': json.loads(r['entries'] or 'null') or [],
        'sf:follows': json.loads(r['follows'] or 'null'),
        'sf:ends': json.loads(r['ends'] or 'null'),
        'used_at': r['used_at'],
    }
    return src


def _all_sources(conn):
    rows = conn.execute('SELECT * FROM schedule_source').fetchall()
    return {r['uid']: _row_to_source(r) for r in rows}


def get_schedule_source(uid):
    conn = get_conn()
    row = conn.execute('SELECT * FROM schedule_source WHERE uid = ?', (uid,)).fetchone()
    conn.close()
    return _row_to_source(row)


def schedule_resolver():
    """A `resolve` for schedule.py backed by one read of the table. Callers
    that expand more than one source should reuse it rather than paying a query
    per member."""
    def read():
        conn = get_conn()
        store = _all_sources(conn)
        conn.close()
        return store
    store = _memo(('schedule_sources',), read)
    return store.get, store


# What HOLDS a source. Each entry is (label, table, column) and is counted for
# the reach line in Settings → Times. Consumers gain their column as they are
# converted (blocks, gates and recurring tasks still carry their own fields
# today) — adding one here is what makes it counted, so this list is the whole
# migration checklist.
_SOURCE_HOLDERS = (
    ('tag', 'tag_time', 'source_uid'),
    ('gate', 'qr_node', 'source_uid'),
)


def _reach(store, holders_by_uid, uid):
    """Who would be affected by editing this source: the schedules it is a
    member of, the derived sources following it, and every consumer holding it.
    Unused says so plainly rather than hiding, which is how the list stays
    cleanable."""
    in_schedules = [s for s in store.values()
                    if s['sf:kind'] == 'schedule' and uid in (s['entries'] or [])]
    followed_by = [s for s in store.values()
                   if (s.get('sf:follows') or {}).get('source') == uid]
    holders = holders_by_uid.get(uid, [])
    return {
        'in_schedules': [{'uid': s['uid'], 'title': s['title']} for s in in_schedules],
        'followed_by': [{'uid': s['uid'], 'title': s['title']} for s in followed_by],
        'holders': holders,
        'total': len(in_schedules) + len(followed_by) + len(holders),
    }


def _holders_by_uid(conn):
    out = {}
    for label, table, column in _SOURCE_HOLDERS:
        try:
            rows = conn.execute(f'SELECT * FROM {table}').fetchall()
        except sqlite3.OperationalError:
            continue
        for r in rows:
            uid = r[column]
            if not uid:
                continue
            name = r['tag'] if 'tag' in r.keys() else (
                r['label'] if 'label' in r.keys() else r['name'] if 'name' in r.keys() else '')
            out.setdefault(uid, []).append({'kind': label, 'name': name})
    return out


def get_schedule_sources(date=None, include_unnamed=False):
    """Every named source, newest-used first within its kind, each with the
    sentence that describes it, its reach, and — when a date is given — the
    wall-clock intervals it covers that day. The intervals are the half a phone
    can answer for itself, which is why the client is never handed a rule."""
    conn = get_conn()
    store = _all_sources(conn)
    holders = _holders_by_uid(conn)
    conn.close()
    resolve = store.get
    day = date_cls.fromisoformat(date) if date else None

    out = []
    for src in store.values():
        if not include_unnamed and not src['title']:
            continue
        row = {
            'uid': src['uid'],
            'kind': src['sf:kind'],
            'title': src['title'],
            'start': src['start'],
            'duration': src['duration'],
            'recurrenceRules': src['recurrenceRules'],
            'entries': src['entries'],
            'follows': src['sf:follows'],
            'ends': src['sf:ends'],
            'overrides': src['recurrenceOverrides'],
            'used_at': src['used_at'],
            'reach': _reach(store, holders, src['uid']),
        }
        try:
            row['label'] = schedule.describe(src, resolve)
            row['intervals'] = schedule.day_intervals(src, resolve, day) if day else []
        except schedule.Cycle:
            # A cycle can only arrive from hand-edited data — save refuses it —
            # but a list that dies is worse than a row that admits it.
            row['label'] = 'broken: this schedule refers to itself'
            row['intervals'] = []
        row['due'] = bool(row['intervals']) if day else None
        out.append(row)
    out.sort(key=lambda r: (r['kind'] != 'schedule', r['used_at'] or ''), reverse=False)
    out.sort(key=lambda r: r['used_at'] or '', reverse=True)
    out.sort(key=lambda r: r['kind'] != 'schedule')
    return out


def create_schedule_source(kind, **fields):
    if kind not in schedule.KINDS:
        raise ValueError('kind must be rule, schedule or derived')
    uid = _new_uid(kind)
    conn = get_conn()
    conn.execute(
        'INSERT INTO schedule_source (uid, kind, title, start, duration,'
        ' recurrence_rules, overrides, entries, follows, ends) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (uid, kind, fields.get('title') or None, fields.get('start') or None,
         fields.get('duration') or None,
         _dump(fields.get('recurrenceRules')), _dump(fields.get('overrides')),
         _dump(fields.get('entries')), _dump(fields.get('follows')),
         _dump(fields.get('ends'))))
    conn.commit()
    conn.close()
    _check_acyclic_or_raise(uid)
    return get_schedule_source(uid)


_SOURCE_WRITABLE = {
    'title': 'title', 'start': 'start', 'duration': 'duration',
    'recurrenceRules': 'recurrence_rules', 'overrides': 'overrides',
    'entries': 'entries', 'follows': 'follows', 'ends': 'ends',
}
_SOURCE_JSON = {'recurrenceRules', 'overrides', 'entries', 'follows', 'ends'}


def update_schedule_source(uid, **fields):
    conn = get_conn()
    for key, column in _SOURCE_WRITABLE.items():
        if key not in fields:
            continue
        value = _dump(fields[key]) if key in _SOURCE_JSON else (fields[key] or None)
        conn.execute(f'UPDATE schedule_source SET {column} = ? WHERE uid = ?', (value, uid))
    if 'kind' in fields and fields['kind'] in schedule.KINDS:
        # The picker's two branches change what a source IS — adding a
        # variation makes a rule into a schedule, choosing a target makes it
        # derived — so kind is writable, and both directions are reversible.
        conn.execute('UPDATE schedule_source SET kind = ? WHERE uid = ?',
                     (fields['kind'], uid))
    conn.execute("UPDATE schedule_source SET used_at = datetime('now','localtime') WHERE uid = ?", (uid,))
    conn.commit()
    conn.close()
    _check_acyclic_or_raise(uid)
    return get_schedule_source(uid)


def touch_schedule_source(uid):
    """Most-recently-used ordering in Times, which is the only ordering five to
    fifteen entries need."""
    conn = get_conn()
    conn.execute("UPDATE schedule_source SET used_at = datetime('now','localtime') WHERE uid = ?", (uid,))
    conn.commit()
    conn.close()


def _check_acyclic_or_raise(uid):
    resolve, store = schedule_resolver()
    src = store.get(uid)
    if src:
        schedule.check_acyclic(uid, src, resolve)


def _dump(value):
    if value is None:
        return None
    return json.dumps(value)


def delete_schedule_source(uid):
    """Deleting a NAME never takes anyone's hours away: every holder keeps an
    unnamed copy of what it had, so deletion is only ever un-sharing. That is
    what makes deleting always allowed — the panel never has to refuse.

    A schedule's members are left in Times; they are sources in their own right
    and deleting them is a separate decision.
    """
    conn = get_conn()
    row = conn.execute('SELECT * FROM schedule_source WHERE uid = ?', (uid,)).fetchone()
    if row is None:
        conn.close()
        return
    store = _all_sources(conn)
    holders = _holders_by_uid(conn)
    reach = _reach(store, holders, uid)

    # One unnamed copy per holder, so they stop changing together rather than
    # stop happening. Members of a copied schedule are shared by the copies —
    # only the NAME was private to this row.
    copies = {}

    def private_copy():
        new_uid = _new_uid(row['kind'])
        conn.execute(
            'INSERT INTO schedule_source (uid, kind, title, start, duration,'
            ' recurrence_rules, overrides, entries, follows, ends)'
            ' SELECT ?, kind, NULL, start, duration, recurrence_rules, overrides,'
            ' entries, follows, ends FROM schedule_source WHERE uid = ?',
            (new_uid, uid))
        return new_uid

    for label, table, column in _SOURCE_HOLDERS:
        try:
            rows = conn.execute(
                f'SELECT rowid FROM {table} WHERE {column} = ?', (uid,)).fetchall()
        except sqlite3.OperationalError:
            continue
        for r in rows:
            copies[(table, r['rowid'])] = private_copy()
            conn.execute(f'UPDATE {table} SET {column} = ? WHERE rowid = ?',
                         (copies[(table, r['rowid'])], r['rowid']))

    # A schedule that held this source keeps the hours too: its entry is
    # swapped for that schedule's own copy.
    for s in reach['in_schedules']:
        entries = [private_copy() if e == uid else e
                   for e in (store[s['uid']]['entries'] or [])]
        conn.execute('UPDATE schedule_source SET entries = ? WHERE uid = ?',
                     (json.dumps(entries), s['uid']))
    # A derived source that followed it keeps following the same hours.
    for s in reach['followed_by']:
        follows = dict(store[s['uid']]['sf:follows'] or {})
        follows['source'] = private_copy()
        conn.execute('UPDATE schedule_source SET follows = ? WHERE uid = ?',
                     (json.dumps(follows), s['uid']))

    conn.execute('DELETE FROM schedule_source WHERE uid = ?', (uid,))
    conn.commit()
    conn.close()


def get_tag_times():
    conn = get_conn()
    rows = conn.execute('SELECT tag, source_uid FROM tag_time').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def set_tag_time(tag, source_uid):
    conn = get_conn()
    conn.execute('INSERT OR REPLACE INTO tag_time (tag, source_uid) VALUES (?, ?)',
                 (tag, source_uid))
    conn.commit()
    conn.close()
    touch_schedule_source(source_uid)


def delete_tag_time(tag):
    conn = get_conn()
    conn.execute('DELETE FROM tag_time WHERE tag = ?', (tag,))
    conn.commit()
    conn.close()


def get_tag_daily():
    conn = get_conn()
    rows = [r['tag'] for r in conn.execute('SELECT tag FROM tag_daily ORDER BY tag').fetchall()]
    conn.close()
    return rows


def tag_daily_live():
    # WHICH ASKED-ABOUT TAGS ARE ACTUALLY ON THE BOARD (2026-09-05, Quentin's
    # instruction: the morning step must ask about only the tags that are on
    # active items). Answering one hides work or it does nothing, and a tag no
    # available item carries can only ever do nothing — so asking about it is a
    # question with no consequence on the surface that is meant to take ten
    # seconds. It is a DISPLAY filter and nothing else: the answers already
    # given stay, `tag_daily` still holds every tag that is asked about, and
    # the gate itself is unchanged and still fails open.
    #
    # Two rules are borrowed rather than restated, exactly as items_at_location
    # borrows them: AVAILABILITY is `_AVAILABLE` through get_active_items_all,
    # and the tags are the EFFECTIVE ones, so an action under a project tagged
    # @dad keeps its parent's context here like it does everywhere else.
    asked = set(get_tag_daily())
    if not asked:
        return []
    on_board = set()
    for row in get_active_items_all():
        on_board.update((row.get('effective_tags') or '').split())
    return sorted(asked & on_board)


def set_tag_daily(tag, on):
    conn = get_conn()
    if on:
        conn.execute('INSERT OR IGNORE INTO tag_daily (tag) VALUES (?)', (tag,))
    else:
        # Unbinding drops the answers too: a tag nobody asks about must not keep
        # hiding work from rows written when it was still asked.
        conn.execute('DELETE FROM tag_daily WHERE tag = ?', (tag,))
        conn.execute('DELETE FROM tag_day WHERE tag = ?', (tag,))
    conn.commit()
    conn.close()


def get_tag_day(date):
    # {tag: True/False} for the tags answered on this date. Absent = unanswered.
    conn = get_conn()
    rows = conn.execute('SELECT tag, applies FROM tag_day WHERE date = ?', (date,)).fetchall()
    conn.close()
    return {r['tag']: bool(r['applies']) for r in rows}


def set_tag_day(tag, date, applies):
    conn = get_conn()
    if applies is None:
        conn.execute('DELETE FROM tag_day WHERE tag = ? AND date = ?', (tag, date))
    else:
        conn.execute('''INSERT INTO tag_day (tag, date, applies) VALUES (?,?,?)
                        ON CONFLICT(tag, date) DO UPDATE SET applies = excluded.applies''',
                     (tag, date, 1 if applies else 0))
    conn.commit()
    conn.close()
    return get_tag_day(date)


def get_tag_devices():
    conn = get_conn()
    rows = conn.execute('SELECT tag, device FROM tag_device').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def set_tag_device(tag, device):
    conn = get_conn()
    conn.execute('INSERT OR REPLACE INTO tag_device (tag, device) VALUES (?, ?)',
                 (tag, device))
    conn.commit()
    conn.close()


def delete_tag_device(tag):
    conn = get_conn()
    conn.execute('DELETE FROM tag_device WHERE tag = ?', (tag,))
    conn.commit()
    conn.close()
