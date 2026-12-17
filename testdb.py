# A clean database for one test case, in the current directory.
#
# Building the schema from nothing costs ~2s (hundreds of DDL statements, each
# its own commit), and a suite that resets per case paid it 30-40 times. So the
# FIRST call builds it for real and keeps a copy; every later call starts from
# that copy and still runs init_db() on it — the path the app takes at every
# launch — so nothing init_db does is skipped, only the rebuild from empty.
# The copy lives for one process: a schema change is never served stale.

import os
import sqlite3
import tempfile

import storage

_template = None


def fresh():
    global _template
    for f in (storage.DB_PATH, storage.DB_PATH + '-wal', storage.DB_PATH + '-shm', 'config.json'):
        if os.path.exists(f):
            os.remove(f)
    if _template:
        _copy(_template, storage.DB_PATH)
    storage.init_db()
    if not _template:
        _template = os.path.join(tempfile.mkdtemp(), 'template.db')
        _copy(storage.DB_PATH, _template)


def _copy(src, dst):
    a = sqlite3.connect(src)
    b = sqlite3.connect(dst)
    a.backup(b)
    b.close()
    a.close()
