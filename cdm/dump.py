"""`cdm export` and `cdm merge`: move one host's scanned rows to another index.

For what a policy listing cannot see: node-local disks, workstations, and
network filesystems without a policy engine. Each host scans to its own index
on its own disk, exports, and one central index -- also on local disk, never on
a shared filesystem (docs/multi-host.md) -- merges the dumps.

A DUMP is newline-delimited JSON, pure ASCII. It holds one or more snapshots:

    header   host, root, when it was scanned, nested roots, column names
    rows     one JSON array per entry, in column order
    end      host, root, row count, and a BLAKE2b digest of the lines above it

ONE SNAPSHOT COVERS A ROOT AND EVERYTHING BELOW IT, whichever root owns the
rows, and names the roots nested inside. Exporting only the rows the outer root
owns would make a nested root's files look deleted on the other side.

NOTHING IS WRITTEN UNTIL EVERY FILE IS PROVEN COMPLETE. merge reads every dump
once to check it (every line well formed, end marker present, count and digest
matching), then again to write, in one transaction and re-checking as it goes.
Any failure in either pass leaves the index exactly as it was. The digest is
there because a count cannot see a line that was damaged but still parses.

A MERGE IS A SNAPSHOT TOO: it replaces that host's rows under that root, so
files deleted there disappear here, and touches no other host. It refuses
Storage Scale listings (those go through `cdm import --policy`), this machine's
own rows, and a snapshot older than what the index already holds.

`pdsh` prefixes each line with "host: " and interleaves hosts. Prefixes are
stripped and each prefix is followed as its own stream; the host recorded is
always the header's, never the prefix.

TIMES of scans are UTC in a dump: the index keeps local time, which means
nothing on a host in another time zone. `self_atime` is not exported: it only
helps the host that rescans the file.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import posixpath
import re
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import hashing
from . import roots as roots_mod
from .importer import ImportStats

FORMAT = 1
HEADER_KEY = "cdm-export"
COLUMNS = ["path", "type", "size", "mtime", "ctime", "inode", "hash", "hash_kind",
           "hash_size", "hash_mtime", "atime", "unopened_until"]
BATCH = 5000
PROGRESS_SECONDS = 1.0

# "host: " as pdsh writes it, only ever in front of a JSON line.
_PREFIX = re.compile(r"([A-Za-z0-9._-]+): (?=[\[{])")
_INT_LIMIT = 2 ** 63     # what an SQLite INTEGER holds


class DumpError(Exception):
    """A dump cannot be written or merged. The index has not been changed."""


def _line(value) -> str:
    return json.dumps(value, separators=(",", ":"), allow_nan=False) + "\n"


def _to_utc(local: str) -> str:
    when = datetime.fromisoformat(local).astimezone(timezone.utc)
    return when.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _from_utc(text: str) -> str:
    when = datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    return when.astimezone().replace(tzinfo=None).isoformat(timespec="microseconds")


def _covers(outer: str, inner: str) -> bool:
    return outer == inner or inner.startswith(roots_mod.bounds(outer)[0])


def _last_covered(scans: dict[str, str | None], path: str) -> str | None:
    """When `path` was last wholly scanned: by its own root or an enclosing one.

    UTC, whose fixed-width text sorts by time. None if it never was.
    """
    times = [_to_utc(at) for root, at in scans.items() if at and _covers(root, path)]
    return max(times) if times else None


# --- export ---------------------------------------------------------------------

def _host_roots(conn, host: str) -> dict[str, sqlite3.Row]:
    return {r["path"]: r for r in conn.execute(
        "SELECT path, last_scan, source FROM roots WHERE host = ? ORDER BY path", (host,))}


def _unfinished(conn, host: str, root: str, scans: dict[str, str | None]) -> str | None:
    """A root whose interrupted scan left rows under `root` part old, part new."""
    for r in conn.execute(
            "SELECT root, started_at FROM scans WHERE host = ? AND finished_at IS NULL",
            (host,)):
        if _covers(root, r["root"]):
            region = r["root"]
        elif _covers(r["root"], root):
            region = root
        else:
            continue
        done = _last_covered(scans, region)
        if done is None or done < _to_utc(r["started_at"]):
            return r["root"]
    return None


@dataclass
class Plan:
    """What an export will write, checked before the first byte is written."""
    host: str
    roots: list[str] = field(default_factory=list)
    scans: dict[str, str | None] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)   # imported Storage Scale roots


def plan_export(conn, host: str, wanted: list[str] | None = None) -> Plan:
    """Which roots to export: those named, or every scanned root of this host."""
    known = _host_roots(conn, host)
    imported = [r[0] for r in conn.execute(
        "SELECT path FROM roots WHERE source = ? ORDER BY path", (roots_mod.POLICY,))]
    scanned = {p: r["last_scan"] for p, r in known.items()
               if r["source"] in (None, "scan")}
    plan = Plan(host=host, scans=scanned)
    for root in wanted or []:
        if root in scanned:
            continue
        if root in imported:
            raise DumpError(f"{root} is an imported Storage Scale listing; import the "
                            f"listing on the other machine instead of exporting it")
        raise DumpError(f"not a scanned root of {host}: {root} (`cdm roots` lists them)")
    if not wanted:
        plan.skipped = imported
    chosen = wanted or list(scanned)
    # A root inside another chosen one is already part of its snapshot.
    plan.roots = sorted({r for r in chosen
                         if not any(o != r and _covers(o, r) for o in chosen)})
    if not plan.roots:
        raise DumpError("nothing to export: this machine has no scanned roots")
    for root in plan.roots:
        partial = _unfinished(conn, host, root, scanned)
        if partial is not None:
            raise DumpError(f"the last scan of {partial} did not finish, so {root} is not "
                            f"a complete snapshot; run `cdm scan {partial}` first")
        if _last_covered(scanned, root) is None:
            raise DumpError(f"{root} has never been completely scanned")
    return plan


def export_lines(conn, plan: Plan):
    """Yield the dump, one line at a time."""
    for root in plan.roots:
        nested = [p for p in sorted(plan.scans) if p != root and _covers(root, p)]
        digest = hashlib.blake2b(digest_size=16)
        header = _line({
            HEADER_KEY: FORMAT, "host": plan.host, "root": root, "source": "scan",
            "scanned_at": _last_covered(plan.scans, root),
            "nested": [{"path": p, "scanned_at": _last_covered(plan.scans, p)}
                       for p in nested],
            "columns": COLUMNS})
        digest.update(header.encode("ascii"))
        yield header
        count = 0
        lo, hi = roots_mod.bounds(root)
        for row in conn.execute(
                f"SELECT {', '.join(COLUMNS)} FROM files "
                f"WHERE host = ? AND path >= ? AND path < ? ORDER BY path",
                (plan.host, lo, hi)):
            text = _line(list(row))
            digest.update(text.encode("ascii"))
            count += 1
            yield text
        yield _line({"end": {"host": plan.host, "root": root, "rows": count,
                             "blake2b": digest.hexdigest()}})


def export(conn, host: str, write, wanted: list[str] | None = None) -> tuple[Plan, int]:
    """Write a dump with `write(text)`. Returns (plan, entries written)."""
    # One read transaction, so a scan running meanwhile cannot change the rows
    # half way through: the dump is the index as it was at this moment.
    conn.execute("BEGIN")
    try:
        plan = plan_export(conn, host, wanted)
        lines = 0
        for text in export_lines(conn, plan):
            write(text)
            lines += 1
    finally:
        conn.rollback()
    return plan, lines - 2 * len(plan.roots)


def export_file(conn, host: str, path: Path, wanted: list[str] | None = None
                ) -> tuple[Plan, int]:
    """Export to `path`, mode 0600, which appears only once it is complete."""
    # mkstemp creates the file 0600; a dump names every file on the host.
    fd, temp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="ascii", newline="\n") as f:
            result = export(conn, host, f.write, wanted)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    except BaseException:
        os.unlink(temp)
        raise
    return result


# --- reading a dump ---------------------------------------------------------------

@dataclass
class Snapshot:
    host: str
    root: str
    scanned_at: str                 # UTC
    nested: dict[str, str]          # path -> scanned_at, UTC
    rows: int = 0
    digest: str = ""
    file: Path | None = None
    _hash: object = field(default=None, repr=False)

    @property
    def key(self) -> tuple[str, str]:
        return self.host, self.root


def _reject_constant(name: str):
    raise ValueError(f"{name} is not a number")


def _is_text(value) -> bool:
    if not isinstance(value, str) or not value or "\0" in value:
        return False
    try:
        value.encode("utf-8")       # a lone surrogate cannot be stored
    except UnicodeEncodeError:
        return False
    return True


def _is_path(value) -> bool:
    return (_is_text(value) and value.startswith("/") and not value.startswith("//")
            and posixpath.normpath(value) == value)


def _is_int(value) -> bool:
    return type(value) is int and -_INT_LIMIT <= value < _INT_LIMIT


def _is_time(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _parse_header(data: dict) -> Snapshot:
    if data[HEADER_KEY] != FORMAT:
        raise ValueError(f"dump format {data[HEADER_KEY]!r} is not one this build reads "
                         f"({FORMAT}); use the same cdm version on both machines")
    source = data.get("source")
    if source == roots_mod.POLICY:
        raise ValueError(f"{data.get('root')} is an imported Storage Scale listing; "
                         f"load it with `cdm import --policy`, not merge")
    if source != "scan":
        raise ValueError(f"unknown source {source!r}")
    if data.get("columns") != COLUMNS:
        raise ValueError("unexpected columns")
    host, root, nested = data.get("host"), data.get("root"), data.get("nested")
    if not _is_text(host) or not _is_path(root) or not isinstance(nested, list):
        raise ValueError("malformed header")
    snap = Snapshot(host, root, data.get("scanned_at"), {})
    for entry in nested:
        if not isinstance(entry, dict) or not _is_path(entry.get("path")):
            raise ValueError("malformed header")
        if entry["path"] == root or not _covers(root, entry["path"]):
            raise ValueError(f"nested root {entry['path']} is not inside {root}")
        snap.nested[entry["path"]] = entry.get("scanned_at")
    for at in (snap.scanned_at, *snap.nested.values()):
        if not isinstance(at, str):
            raise ValueError("malformed header")
        _from_utc(at)               # raises ValueError if it is not a time
    snap._hash = hashlib.blake2b(digest_size=16)
    return snap


def _check_row(row: list, below: str) -> None:
    if len(row) != len(COLUMNS):
        raise ValueError(f"{len(row)} fields, expected {len(COLUMNS)}")
    path, kind, size, mtime, ctime, inode, digest, hkind, hsize, hmtime, atime, unopened = row
    if not _is_path(path):
        raise ValueError("malformed path")
    if not path.startswith(below) or path == below:
        raise ValueError(f"{path} is outside the snapshot's root")
    hash_ok = ((digest is hkind is hsize is hmtime is None)
               or (_is_text(digest) and hkind in (hashing.PARTIAL, hashing.FULL)
                   and _is_int(hsize) and _is_time(hmtime)))
    if (kind not in ("file", "dir", "link") or not _is_int(size) or size < 0
            or not _is_time(mtime) or not _is_time(ctime)
            or not (inode is None or _is_int(inode)) or not hash_ok
            or not (atime is None or _is_time(atime))
            or not (unopened is None or _is_time(unopened))):
        raise ValueError(f"malformed entry for {path}")


def _read(path: Path):
    """Yield (snapshot, None) at each header, then (snapshot, row) per entry.

    Raises DumpError, naming the line, unless every snapshot in the file is
    complete. The caller must not act on rows until the generator is exhausted.
    """
    open_: dict[str, Snapshot] = {}         # pdsh prefix -> its current snapshot
    found, number = 0, 0
    try:
        with path.open(encoding="ascii", newline="\n") as f:
            for number, raw in enumerate(f, 1):  # noqa: B007 - named in the errors
                if not raw.endswith("\n"):
                    raise ValueError("the last line is cut short")
                m = _PREFIX.match(raw)
                stream, text = (m[1], raw[m.end():]) if m else ("", raw)
                data = json.loads(text, parse_constant=_reject_constant)
                snap = open_.get(stream)
                if isinstance(data, dict) and HEADER_KEY in data:
                    if snap is not None:
                        raise ValueError(f"{snap.host}:{snap.root} has no end marker before "
                                         f"the next snapshot starts, so it is incomplete")
                    snap = _parse_header(data)
                    snap.file = path
                    snap._hash.update(text.encode("ascii"))
                    open_[stream] = snap
                    found += 1
                    yield snap, None
                elif snap is None:
                    raise ValueError("not part of a cdm export (no header before it)")
                elif isinstance(data, list):
                    _check_row(data, roots_mod.bounds(snap.root)[0])
                    snap._hash.update(text.encode("ascii"))
                    snap.rows += 1
                    yield snap, data
                elif isinstance(data, dict) and isinstance(data.get("end"), dict):
                    snap.digest = snap._hash.hexdigest()
                    want = {"host": snap.host, "root": snap.root, "rows": snap.rows,
                            "blake2b": snap.digest}
                    if data["end"].get("rows") != snap.rows:
                        raise ValueError(f"the end marker says {data['end'].get('rows')} "
                                         f"entries but {snap.rows} were read")
                    if data["end"] != want:
                        raise ValueError("the checksum does not match: a line was damaged")
                    del open_[stream]
                else:
                    raise ValueError("unrecognised line")
    except (ValueError, RecursionError) as exc:
        reason = ("not valid JSON" if isinstance(exc, (json.JSONDecodeError, RecursionError))
                  else "not ASCII" if isinstance(exc, UnicodeDecodeError) else exc)
        where = f"{path}, line {number}" if number else f"{path}"
        raise DumpError(f"{where}: {reason}") from exc
    for snap in open_.values():
        raise DumpError(f"{path}: {snap.host}:{snap.root} has no end marker, so it is "
                        f"incomplete (an export cut short, or a partial copy)")
    if not found:
        raise DumpError(f"{path}: empty, not a cdm export")


# --- merge ------------------------------------------------------------------------

@dataclass
class Merged:
    snapshot: Snapshot
    removed: int = 0                # rows the snapshot replaced


def _survey(files: list[Path]) -> list[Snapshot]:
    """Pass one over every file. Reports every bad file, not just the first."""
    snaps, errors = [], []
    for path in files:
        try:
            snaps.extend(snap for snap, row in _read(path) if row is None)
        except (DumpError, OSError) as exc:
            errors.append(str(exc))
    for i, a in enumerate(snaps):
        for b in snaps[i + 1:]:
            if a.host != b.host or not (_covers(a.root, b.root) or _covers(b.root, a.root)):
                continue
            if a.root == b.root:
                errors.append(f"{a.host}:{a.root} appears twice ({a.file}, {b.file}); if "
                              f"these are different machines, give each its own CDM_HOST")
            else:
                errors.append(f"{a.host}:{a.root} ({a.file}) and {b.host}:{b.root} "
                              f"({b.file}) overlap; merge them separately")
    if errors:
        raise DumpError("\n".join(errors))
    return snaps


def _check_target(conn, this_host: str, snap: Snapshot) -> None:
    name = f"{snap.host}:{snap.root}"
    if snap.host == this_host:
        raise DumpError(f"{name} is this machine's own name; its rows come from `cdm scan`. "
                        f"If the dump is from another machine, scan there with CDM_HOST set")
    known = _host_roots(conn, snap.host)
    if any(r["source"] == roots_mod.POLICY for r in known.values()):
        raise DumpError(f"{snap.host} holds an imported Storage Scale listing; "
                        f"update it with `cdm import --policy`")
    scans = {p: r["last_scan"] for p, r in known.items()}
    for path in [snap.root, *(p for p in known if p != snap.root and _covers(snap.root, p))]:
        have = _last_covered(scans, path)
        # A nested root the snapshot does not name was still read by its scan.
        new = snap.nested.get(path, snap.scanned_at)
        if have is not None and have > new:
            raise DumpError(f"{name}: the index already holds a newer scan of {path} "
                            f"({have}, this one is {new})")


def _begin_snapshot(conn, snap: Snapshot) -> int:
    lo, hi = roots_mod.bounds(snap.root)
    where, params = "host = ? AND path >= ? AND path < ?", (snap.host, lo, hi)
    removed = conn.execute(f"DELETE FROM files WHERE {where}", params).rowcount
    # Nested roots are replaced with the snapshot's, or a root that no longer
    # exists there would keep claiming rows.
    conn.execute(f"DELETE FROM roots WHERE {where}", params)
    now = datetime.now().isoformat(timespec="microseconds")
    for path, at in ((snap.root, snap.scanned_at), *snap.nested.items()):
        conn.execute(
            "INSERT INTO roots (host, path, added_at, last_scan, source) "
            "VALUES (?,?,?,?,?) ON CONFLICT(host, path) DO UPDATE SET "
            "last_scan=excluded.last_scan, source=excluded.source",
            (snap.host, path, now, _from_utc(at), roots_mod.MERGE))
    return max(removed, 0)


_INSERT = (f"INSERT INTO files (host, root, parent, name, seen_at, {', '.join(COLUMNS)}) "
           f"VALUES ({','.join('?' * (5 + len(COLUMNS)))})")


def merge(conn, this_host: str, files: list[Path], progress=None) -> list[Merged]:
    """Merge every snapshot in `files`, or none of them. Raises DumpError."""
    files = [Path(f) for f in files]
    expected = {s.key: s.digest for s in _survey(files)}
    stats = ImportStats(started=time.time())
    done: dict[tuple[str, str], Merged] = {}
    owners: dict[tuple[str, str], tuple[list[str], str]] = {}
    batch: list[tuple] = []
    last_at = time.time()
    # Taken before the checks, so nothing can change between them and the write.
    conn.execute("BEGIN IMMEDIATE")
    try:
        for path in files:
            seen = []
            for snap, row in _read(path):
                if row is None:
                    _check_target(conn, this_host, snap)
                    done[snap.key] = Merged(snap, _begin_snapshot(conn, snap))
                    owners[snap.key] = (sorted(snap.nested, key=len, reverse=True),
                                        _from_utc(snap.scanned_at))
                    seen.append(snap)
                    continue
                inner, stamp = owners[snap.key]
                parent, name = posixpath.split(row[0])
                batch.append((snap.host, roots_mod.owner(parent, snap.root, inner),
                              parent, name, stamp, *row))
                stats.files += 1
                if len(batch) >= BATCH:
                    conn.executemany(_INSERT, batch)
                    batch.clear()
                if progress is not None and time.time() - last_at >= PROGRESS_SECONDS:
                    last_at = time.time()
                    progress(stats)
            # Pass two proved the file complete again; it must also be the file
            # pass one approved, or the checks above were made on something else.
            for snap in seen:
                if expected.pop(snap.key, None) != snap.digest:
                    raise DumpError(f"{path} changed while it was being merged")
        conn.executemany(_INSERT, batch)
        if expected:
            raise DumpError("a dump changed while it was being merged")
        conn.commit()
    except BaseException as exc:
        conn.rollback()
        if isinstance(exc, sqlite3.IntegrityError):
            raise DumpError("a snapshot lists the same path twice") from exc
        raise
    return list(done.values())
