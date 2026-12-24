"""The index: schema, connection, migration.

One SQLite file. Two tables.

`files.hash_kind` is the load-bearing column. A partial hash (see hashing.py)
answers "are these probably the same file" for a thousandth of the I/O; a full
hash answers "is this byte-for-byte what I recorded". Storing which kind is in
the row makes it impossible to read one as the other later.

`hash_size` and `hash_mtime` record what the hash was computed *against*. A row
whose current size/mtime differ from those is a stale hash, and stale is a
state you can detect rather than a wrong answer you cannot.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from . import hashing, paths

SCHEMA_VERSION = 9

SCHEMA = """
CREATE TABLE IF NOT EXISTS roots (
    host       TEXT NOT NULL,
    path       TEXT NOT NULL,
    added_at   TEXT NOT NULL,
    last_scan  TEXT,
    -- How the root's rows arrive: 'scan' (NULL in older indexes), 'policy'
    -- (`cdm import --policy`) or 'merge' (`cdm merge`, another machine's scan).
    -- Imported roots live under a logical host, <filesystem>@<cluster>, and are
    -- visible alongside this machine's own; merged ones need --all-hosts.
    source     TEXT,
    -- For an imported listing, the filesystem's `mmlsfs -S` setting as the
    -- listing recorded it: what its access times mean (importer.py).
    atime_setting TEXT,
    -- For an imported listing, its scope: `fileset NAME` or `filesystem`. A
    -- drafted policy rule must not reach beyond what cdm was shown.
    scope      TEXT,
    PRIMARY KEY (host, path)
);

CREATE TABLE IF NOT EXISTS files (
    host       TEXT NOT NULL,
    root       TEXT NOT NULL,
    path       TEXT NOT NULL,
    parent     TEXT NOT NULL,
    name       TEXT NOT NULL,
    size       INTEGER NOT NULL,
    mtime      REAL NOT NULL,
    ctime      REAL NOT NULL,
    inode      INTEGER,
    type       TEXT NOT NULL,
    hash       TEXT,
    hash_kind  TEXT,
    hash_size  INTEGER,
    hash_mtime REAL,
    seen_at    TEXT NOT NULL,
    -- Last access, files only, and only where the filesystem updates it: NULL
    -- means unknown, never "not accessed". See atime.py and docs/adr/0005.
    atime      REAL,
    -- The atime cdm's own read left behind. While the file's atime still
    -- equals it, nobody else has read the file since, so `atime` stands.
    self_atime REAL,
    -- Not opened between its last change and this time. NULL means opened
    -- since, or unknown. Dated because cdm's own first read can use up the
    -- evidence on some filesystems. See docs/adr/0006.
    unopened_until REAL,
    -- Storage Scale fileset and storage pool, from an imported listing; NULL
    -- for scanned rows. A fileset listing covers only its own fileset, even
    -- under its junction, so re-importing it may remove only that fileset's
    -- rows (importer.py).
    fileset    TEXT,
    pool       TEXT,
    PRIMARY KEY (host, path)
);

CREATE INDEX IF NOT EXISTS idx_files_size  ON files(size);
CREATE INDEX IF NOT EXISTS idx_files_mtime ON files(mtime);
CREATE INDEX IF NOT EXISTS idx_files_atime ON files(atime);
CREATE INDEX IF NOT EXISTS idx_files_name  ON files(name);
CREATE INDEX IF NOT EXISTS idx_files_hash  ON files(hash_kind, hash, size);
CREATE INDEX IF NOT EXISTS idx_files_root  ON files(host, root);
-- Resume reads back the directory tree by parent; without this it is a table
-- scan per lookup and resuming costs more than rescanning from scratch.
CREATE INDEX IF NOT EXISTS idx_files_parent ON files(host, root, type, seen_at);

-- Checkpointing, so an interrupted scan can resume instead of restarting.
--
-- A row in scan_dirs means "this directory's entries are committed". It is
-- written in the SAME transaction as those entries, which is the whole point:
-- commit them separately and a crash between the two leaves a directory
-- marked done whose files were never recorded, and the resumed scan skips it
-- forever.
CREATE TABLE IF NOT EXISTS scans (
    host        TEXT NOT NULL,
    root        TEXT NOT NULL,
    scan_id     TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    hash_kind   TEXT,
    PRIMARY KEY (host, root, scan_id)
);

CREATE TABLE IF NOT EXISTS scan_dirs (
    host    TEXT NOT NULL,
    root    TEXT NOT NULL,
    scan_id TEXT NOT NULL,
    path    TEXT NOT NULL,
    PRIMARY KEY (host, root, scan_id, path)
);
"""


def connect(path: Path | None = None) -> sqlite3.Connection:
    """Open (creating if needed) the index, at 0600."""
    db = Path(path) if path else paths.index_path()
    if db.parent != Path("."):
        db.parent.mkdir(parents=True, exist_ok=True)
        paths.warn(paths.enforce_mode(db.parent, paths.DIR_MODE))

    # Create the file ourselves, at 0600, instead of letting sqlite3 create it
    # at the umask default. With umask 022 that default is 0644, and the window
    # between creation and a later chmod is a window where every user on the
    # machine can read the index.
    if not db.exists():
        os.close(os.open(str(db), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    paths.warn(paths.enforce_mode(db, paths.FILE_MODE))

    # ORDER MATTERS AND IS NOT COSMETIC. SQLite copies the main database file's
    # permissions onto -wal and -shm when it creates them, so the mode above
    # must be correct BEFORE journal_mode=WAL runs. Enable WAL first and those
    # two files are created 0644 under a default umask -- holding the same
    # filename data the index exists to protect. Verified by test.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    for sidecar in (db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")):
        if sidecar.exists():
            paths.warn(paths.enforce_mode(sidecar, paths.FILE_MODE))
    _migrate(conn)
    return conn


class IndexUnavailable(Exception):
    """The index cannot be served as-is: missing, or on a different schema."""


def connect_readonly(path: Path | None = None) -> sqlite3.Connection:
    """Open an EXISTING index so that writing through the connection is impossible.

    For front-ends. `mode=ro` makes SQLite itself refuse writes, which is a
    stronger guarantee than a front-end that merely has no code path that
    writes. It also cannot create the file or migrate the schema, so both are
    checked here and reported rather than half-working.

    The URI comes from Path.as_uri(), which percent-encodes; a hand-built
    "file:" + path would break on a directory with a space or a '%' in it.
    """
    db = Path(path) if path else paths.index_path()
    if not db.exists():
        raise IndexUnavailable(f"no index at {db}; run `cdm scan <path>` first")

    conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version != SCHEMA_VERSION:
        conn.close()
        if version > SCHEMA_VERSION:
            raise IndexUnavailable(
                f"index schema {version} is newer than this build understands "
                f"({SCHEMA_VERSION}); upgrade cdm")
        raise IndexUnavailable(
            f"index schema {version} needs upgrading to {SCHEMA_VERSION}, which a "
            f"read-only connection cannot do; run `cdm doctor` once to upgrade it")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise SystemExit(
            f"cdm: index was written by a newer version (schema {version}, "
            f"this build understands {SCHEMA_VERSION}). Upgrade cdm."
        )
    # Columns added after schema 3 must exist before SCHEMA runs, because it
    # indexes them; CREATE TABLE IF NOT EXISTS does not add columns to a table
    # that is already there.
    for table, columns in (("files", (("atime", "REAL"), ("self_atime", "REAL"),
                                      ("unopened_until", "REAL"), ("fileset", "TEXT"),
                                      ("pool", "TEXT"))),
                           ("roots", (("source", "TEXT"), ("atime_setting", "TEXT"),
                                      ("scope", "TEXT")))):
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for column, kind in columns if existing else ():
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    conn.executescript(SCHEMA)
    if 0 < version < 3:
        # Before schema 3, a partial hash of a file between one and two windows
        # read only the head, so files differing past byte 64 KiB collided.
        # Every other size hashes identically now, so only these rows are
        # dropped; the next --checksum scan recomputes them instead of reusing
        # them on unchanged size and mtime.
        conn.execute(
            "UPDATE files SET hash = NULL, hash_kind = NULL, hash_size = NULL, "
            "hash_mtime = NULL WHERE hash_kind = ? AND hash_size > ? AND hash_size <= ?",
            (hashing.PARTIAL, hashing.WINDOW, 2 * hashing.WINDOW))
    if version < SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    conn.commit()
