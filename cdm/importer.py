"""`cdm import --policy`: load a Storage Scale policy listing into the index.

The listing comes from the script `cdm policy` prints (see policy.py). Rows are
recorded under a logical host, `<filesystem>@<cluster>`, so listings taken from
any node of a cluster line up, and the root is marked `source = 'policy'` so
every question sees it alongside this machine's own scans (roots.py).

TWO PASSES, on purpose. The first reads the whole listing and proves it is
complete -- header, every line well formed, end marker present and matching
the row count -- before anything is written. A truncated or damaged listing is
refused and the index is not touched. The second pass checks it all again before
committing, in case the file changed in between. Neither pass holds the listing in
memory, so a listing of tens of millions of lines costs two sequential reads.

AN IMPORT IS A SNAPSHOT of its scope. Rows the listing no longer contains are
removed -- which is only safe because pass one already proved the listing
complete. The scope is what the listing actually covers, not just a path:
a fileset listing (FOR FILESET) leaves out other filesets even when they are
linked under its junction, so re-importing fileset `proj` removes only
`proj`'s missing rows, never a nested fileset's. A whole-filesystem listing
covers everything under its root. Rows an older import stored without a
fileset are removed only if this root owns them; nothing is guessed.

ACCESS TIMES follow Phase 1's rules (ADRs 0005, 0006), read from the
filesystem's `mmlsfs -S` setting that the listing's header records:
`relatime` (the default) and `no` keep atimes updated, so ACCESS_TIME is a
last read; `yes` suppresses updates, so it is unknown, and so is any value
not recognised. Where it is a last read, a file whose atime is older than its
mtime has not been opened since it changed, as of when the listing was made.
Files only, as for scans. The policy engine reads no file contents, so there
is no read of cdm's own to discount.

A re-import keeps a file's hash when its size and mtime are unchanged, the same
rule a rescan uses. Not yet, each its own piece of Phase 2: fileset and pool
in find and MCP (#11), hashing (#12).
"""
from __future__ import annotations

import posixpath
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import atime as atime_mod
from . import policy
from . import roots as roots_mod

BATCH = 5000
PROGRESS_EVERY = 50_000
PROGRESS_SECONDS = 1.0

# SQLite's page cache during an import, in KiB; its default is 2 MB. A listing
# comes in inode order, so rows land all over the index's trees, and once those
# outgrow the cache nearly every row costs a read. Measured on 3 million lines:
# 2 MB 129 s, 64 MB 104 s, 256 MB 72 s, 1 GB 64 s. Used only as it is needed.
CACHE_KIB = 256 * 1024

# Keeps an existing hash only while the file it was computed against is
# unchanged (same rule as scan.hash_for); anything else invalidates it.
_ONLY_CDM_READ = ("(files.self_atime IS NOT NULL AND excluded.atime IS NOT NULL "
                  f"AND abs(excluded.atime - files.self_atime) < {policy.TIME_SLACK:.6f})")
_UPSERT = (
    "INSERT INTO files (host, root, path, parent, name, size, mtime, ctime, inode, "
    "                   type, seen_at, fileset, pool, atime, self_atime, "
    "                   unopened_until) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?) "
    "ON CONFLICT(host, path) DO UPDATE SET "
    "  root=excluded.root, parent=excluded.parent, name=excluded.name, "
    "  size=excluded.size, mtime=excluded.mtime, ctime=excluded.ctime, "
    "  inode=excluded.inode, type=excluded.type, seen_at=excluded.seen_at, "
    "  fileset=excluded.fileset, pool=excluded.pool, "
    # cdm's own read (`cdm hash`) is not use: when the listing's atime is the
    # one that read left behind -- as closely as listings report times
    # (policy.TIME_SLACK) -- the earlier last read and "never opened" date stand.
    "  atime=CASE WHEN " + _ONLY_CDM_READ + " THEN files.atime ELSE excluded.atime END, "
    "  unopened_until=CASE WHEN " + _ONLY_CDM_READ + " THEN files.unopened_until "
    "                 ELSE excluded.unopened_until END, "
    "  self_atime=CASE WHEN " + _ONLY_CDM_READ + " THEN files.self_atime END, "
    "  hash=CASE WHEN files.hash_size=excluded.size AND files.hash_mtime=excluded.mtime "
    "            THEN files.hash END, "
    "  hash_kind=CASE WHEN files.hash_size=excluded.size "
    "                  AND files.hash_mtime=excluded.mtime THEN files.hash_kind END, "
    "  hash_size=CASE WHEN files.hash_size=excluded.size "
    "                  AND files.hash_mtime=excluded.mtime THEN files.hash_size END, "
    "  hash_mtime=CASE WHEN files.hash_size=excluded.size "
    "                   AND files.hash_mtime=excluded.mtime THEN files.hash_mtime END"
)


@dataclass
class ImportStats:
    host: str = ""
    root: str = ""
    files: int = 0
    dirs: int = 0
    links: int = 0
    pruned: int = 0          # rows the listing no longer contains
    hashed: int = 0          # the progress line shows hashing when there is any
    hashed_bytes: int = 0
    started: float = 0.0
    elapsed: float = 0.0

    @property
    def total(self) -> int:
        return self.files + self.dirs + self.links

    @property
    def running_for(self) -> float:
        return self.elapsed or (time.time() - self.started if self.started else 0.0)

    def rates(self) -> tuple[float, float]:
        secs = self.running_for
        return (self.total / secs if secs > 0 else 0.0), 0.0


def _open(path: Path):
    # Paths in a listing are percent-encoded ASCII; the header is ASCII. Any
    # stray byte is kept, not guessed at, and rejected by the parser if wrong.
    return path.open(encoding="utf-8", errors="surrogateescape")


def _survey(path: Path) -> tuple[dict[str, str], int, str | None]:
    """Pass one: (header, entries, common directory). Raises ListingError."""
    with _open(path) as f:
        header, entries, state = policy.read_listing(f)
        count, common, only_kind, below = 0, None, None, ""
        for e in entries:
            count += 1
            if common is None:
                common = e.path
            elif not e.path.startswith(below):
                common = posixpath.commonpath([common, e.path])
            else:
                only_kind = None
                continue        # already under it, as nearly every entry is
            below = roots_mod.bounds(common)[0]
            only_kind = e.kind if count == 1 else None
    if not state["complete"]:
        raise policy.ListingError(
            f"{path} has no end marker, so it is incomplete (a run cut short, or "
            f"a partial copy); nothing was imported")
    if common is None:
        return header, 0, None
    if only_kind in ("file", "link"):
        # A listing of one file: its directory is the root. (A common path can
        # only be a file when the file is the only entry.)
        common = posixpath.dirname(common)
    return header, count, common


# `mmlsfs -S` values: whether a listing's ACCESS_TIME is a last read.
_SUPPRESS_ATIME = {"relatime": atime_mod.LAST, "no": atime_mod.LAST,
                   "yes": atime_mod.NONE}


def atime_mode(setting: str) -> str:
    """LAST or NONE for a listing's recorded `-S` value; unknown values are NONE."""
    return _SUPPRESS_ATIME.get(setting.strip().lower(), atime_mod.NONE)


def atime_reason(setting: str | None) -> str:
    """Why an imported root's access times are or are not recorded."""
    if setting is None:
        return "imported before cdm recorded the setting; re-import to record it"
    meaning = {"relatime": "updated on read, at most daily",
               "no": "updated on every read",
               "yes": "access-time updates suppressed"}.get(setting.strip().lower(),
                                                            "not a setting cdm knows")
    return f"Storage Scale -S {setting}: {meaning}"


def _listed_at(header: dict[str, str]) -> float:
    """When the listing was made, from its header; now if it does not say."""
    try:
        return datetime.strptime(header.get("generated", ""), "%Y-%m-%dT%H:%M:%SZ") \
            .replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return time.time()


def _prune(conn, host: str, root_key: str, scope: str, stamp: str) -> int:
    """Remove rows under `root_key` that this complete listing no longer has.

    Only rows the listing would have contained: for `fileset X`, rows of
    fileset X (and rows from an older import with no fileset recorded, if this
    root owns them); for `filesystem`, everything under the root. The root's
    own row is not touched -- a root records its contents, not itself.
    """
    lo, hi = roots_mod.bounds(root_key)
    where = "host = ? AND path >= ? AND path < ? AND seen_at != ?"
    params: list = [host, lo, hi, stamp]
    if scope.startswith("fileset "):
        where += " AND (fileset = ? OR (fileset IS NULL AND root = ?))"
        params += [scope[len("fileset "):], root_key]
    return max(conn.execute(f"DELETE FROM files WHERE {where}", params).rowcount, 0)


def import_policy(conn, path: Path | str, *, root: str | None = None,
                  progress=None) -> ImportStats:
    """Import one complete listing. Raises ListingError, having changed nothing,
    if the listing is incomplete or malformed, or an entry lies outside `root`."""
    path = Path(path)
    stats = ImportStats(started=time.time())
    header, surveyed, common = _survey(path)
    scope = header["scope"]
    if scope != "filesystem" and not scope.startswith("fileset "):
        # Checked before writing: the scope decides what a re-import may remove.
        raise policy.ListingError(f"unknown scope {scope!r}; nothing was imported")
    if root is None and common is None:
        # Complete and empty is a real snapshot -- everything is gone -- but
        # with no paths there is nothing to infer the root from.
        raise policy.ListingError(
            f"{path} is complete but lists nothing; pass --root to say which root "
            f"it covers (everything under it will be removed); nothing was imported")
    root_key = posixpath.normpath(root) if root else common
    if not root_key.startswith("/"):
        raise policy.ListingError(f"root {root_key!r} must be an absolute path")
    host = f"{header['device']}@{header['cluster']}"
    trusted = atime_mode(header["suppress_atime"]) == atime_mod.LAST
    listed_at = _listed_at(header)
    stats.host, stats.root = host, root_key
    stamp = datetime.now().isoformat(timespec="microseconds")
    inner = roots_mod.nested(conn, host, root_key)
    below = roots_mod.bounds(root_key)[0]

    cache = conn.execute("PRAGMA cache_size").fetchone()[0]
    conn.execute(f"PRAGMA cache_size = -{CACHE_KIB}")
    try:
        batch: list[tuple] = []
        last_progress, last_at = 0, time.time()
        with _open(path) as f:
            header_again, entries, state = policy.read_listing(f)
            for e in entries:
                if e.path == root_key:
                    # A root records what is in it, not itself, as a scan does.
                    continue
                if not e.path.startswith(below):
                    raise policy.ListingError(
                        f"{e.path} is outside the root {root_key}; nothing was imported")
                parent, name = posixpath.split(e.path)
                owner = roots_mod.owner(parent, root_key, inner)
                last_read = e.atime if trusted and e.kind == "file" else None
                unopened = (listed_at if last_read is not None and e.atime < e.mtime
                            else None)
                batch.append((host, owner, e.path, parent, name, e.size, e.mtime, e.ctime,
                              e.inode, e.kind, stamp, e.fileset, e.pool, last_read, unopened))
                if e.kind == "dir":
                    stats.dirs += 1
                elif e.kind == "link":
                    stats.links += 1
                else:
                    stats.files += 1
                if len(batch) >= BATCH:
                    conn.executemany(_UPSERT, batch)
                    batch.clear()
                if progress is not None and (
                        stats.total - last_progress >= PROGRESS_EVERY
                        or time.time() - last_at >= PROGRESS_SECONDS):
                    last_progress, last_at = stats.total, time.time()
                    progress(stats)
        if batch:
            conn.executemany(_UPSERT, batch)
        # Pass one proved the listing complete; this pass must have read the same
        # one. A listing cut short in between would otherwise import what was left
        # and prune the rest.
        if not state["complete"] or state["rows"] != surveyed or header_again != header:
            raise policy.ListingError(f"{path} changed while it was being imported; "
                                      f"nothing was imported")
        stats.pruned = _prune(conn, host, root_key, scope, stamp)
        conn.execute(
            "INSERT INTO roots (host, path, added_at, last_scan, source, atime_setting, scope) "
            "VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(host, path) DO UPDATE SET last_scan=excluded.last_scan, "
            "source=excluded.source, atime_setting=excluded.atime_setting, "
            "scope=excluded.scope",
            (host, root_key, stamp, stamp, roots_mod.POLICY, header["suppress_atime"], scope))
        # One transaction: an import interrupted part way leaves the index as it
        # was, not half-updated.
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.execute(f"PRAGMA cache_size = {cache}")
    stats.elapsed = time.time() - stats.started
    return stats
