#!/usr/bin/env python3
"""Fill a NEW directory with made-up files, to try cdm on a real filesystem.

    sample_tree.py /gpfs/fs1/scratch/cdm-sample
    sample_tree.py /gpfs/fs1/scratch/cdm-sample --files 20000 --size 10G

For a cluster whose filesystem is empty or whose own data should stay out of a
check (docs/runbook.md, "Check a release on a real cluster"). Every name and byte is
made up. It prints what cdm should find, and keeps a copy in EXPECTED.txt.

- Cold files: about a third have not been modified or read for 200 to 900 days.
- Duplicates: known groups, all recent. One more pair is a trap: same size and
  same first and last 64 KiB, different middle, so only `--verify` tells them
  apart. No other two files share a size, so `cdm hash` reads only these and
  leaves the access times of the cold files alone.
- One recent 11 GiB file that takes up almost no space (it is sparse), so
  `cdm find --larger-than 10G` has something to find.
- Names with spaces, percent signs, quotes and accents; links; an empty file.

It refuses a directory that already exists, and writes nowhere else. It deletes
nothing: remove the directory yourself when done. Which storage pool the files
land in is up to the filesystem's placement policy.
"""
from __future__ import annotations

import argparse
import os
import random
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cdm.hashing import WINDOW  # noqa: E402
from cdm.query import parse_size  # noqa: E402

DAY = 86400
COLD_DAYS = (200, 900)     # clear of the 180-day default on both sides
RECENT_DAYS = (1, 90)
COPIES = (2, 2, 3, 4)      # files in each duplicate group
MB = 1024 * 1024
SPARSE = 11 * 1024 * MB
BLOCK = 8 * MB
WORDS = ("alpha", "basalt", "cedar", "delta", "ember", "fjord", "garnet", "harbor")
SUFFIXES = (".dat", ".h5", ".csv", ".log", ".tar", ".nc")
ODD_NAMES = ("two words.dat", "100% done.csv", "it's \"quoted\".log", "résumé.dat", "a#b.dat")
MIN_FILES = 100
MIN_SIZE = 64 * MB


class SampleError(Exception):
    pass


def write(path: Path, size: int, rng: random.Random, days: float, now: float) -> None:
    with path.open("xb") as f:
        left = size
        while left:
            n = min(left, BLOCK)
            f.write(rng.randbytes(n))
            left -= n
    stamp(path, days, now)


def stamp(path: Path, days: float, now: float) -> None:
    os.utime(path, (now - days * DAY, now - days * DAY))


def sizes(count: int, budget: int, taken: set[int], rng: random.Random) -> list[int]:
    """`count` different sizes, mostly small with a few large, adding up to about `budget`."""
    raw = [rng.lognormvariate(0, 2) for _ in range(count)]
    scale = budget / sum(raw)
    out = []
    for r in raw:
        n = max(1, int(r * scale))
        while n in taken:
            n += 1
        taken.add(n)
        out.append(n)
    return out


def create(top: Path, *, files: int = 2000, size: int = 1024 * MB, seed: int = 1,
           now: float | None = None) -> dict:
    """Make `top` and fill it. Returns what cdm should find there."""
    if files < MIN_FILES or size < MIN_SIZE:
        raise SampleError(f"needs at least {MIN_FILES} files and {MIN_SIZE // MB}M")
    if os.path.lexists(top):
        raise SampleError(f"{top} already exists; choose a new name. Nothing was written")
    if not top.parent.is_dir():
        raise SampleError(f"{top.parent} is not a directory. Nothing was written")
    free = shutil.disk_usage(top.parent).free
    if free < 4 * size:       # room for replicas, and never the one to fill it
        raise SampleError(f"{free // MB:,}M free, and this wants 4 times the {size // MB:,}M "
                          f"it writes. Nothing was written")
    now = time.time() if now is None else now
    rng = random.Random(seed)
    os.mkdir(top, 0o700)

    dirs = [top]
    for i in range(max(8, files // 40)):
        parent = rng.choice(dirs[-12:])
        d = parent / f"{rng.choice(WORDS)}_{i}"
        d.mkdir()
        dirs.append(d)

    # Duplicates first: their sizes are then taken, so nothing else shares one.
    dup_dir = top / "duplicates"
    dup_dir.mkdir()
    dirs.append(dup_dir)
    taken = {0, SPARSE}
    made = reclaimable = used = 0
    for g, copies in enumerate(COPIES):
        n = MB + (g + 1) * 100_003
        taken.add(n)
        data = rng.randbytes(n)
        for c in range(copies):
            p = dup_dir / f"group{g + 1}-copy{c + 1}.bin"
            p.write_bytes(data)
            stamp(p, rng.uniform(*RECENT_DAYS), now)
        made += copies
        used += n * copies
        reclaimable += n * (copies - 1)
    n = MB + 7
    taken.add(n)
    head, tail = rng.randbytes(WINDOW), rng.randbytes(WINDOW)
    for which in ("a", "b"):
        p = dup_dir / f"not-a-duplicate-{which}.bin"
        p.write_bytes(head + rng.randbytes(n - 2 * WINDOW) + tail)
        stamp(p, rng.uniform(*RECENT_DAYS), now)
    made += 2
    used += 2 * n

    big = top / "sparse-11G.img"
    with big.open("xb") as f:
        f.truncate(SPARSE)
    stamp(big, 2, now)
    (top / "empty.dat").touch()
    made += 2

    ordinary = files - made - 1                     # one more: EXPECTED.txt
    cold = cold_bytes = 0
    for i, n in enumerate(sizes(ordinary, size - used, taken, rng)):
        is_cold = i % 3 == 0
        name = ODD_NAMES[i] if i < len(ODD_NAMES) else (
            f"{rng.choice(WORDS)}-{i:06d}{rng.choice(SUFFIXES)}")
        write(rng.choice(dirs[:-1]) / name, n, rng,
              rng.uniform(*(COLD_DAYS if is_cold else RECENT_DAYS)), now)
        used += n
        if is_cold:
            cold += 1
            cold_bytes += n

    links = 3
    for i in range(links):
        (top / f"link{i + 1}").symlink_to(f"duplicates/group{i + 1}-copy1.bin")

    want = {
        "files": files, "dirs": len(dirs), "links": links, "bytes_written": used,
        "cold_files": cold, "cold_bytes": cold_bytes,
        "hash_candidates": sum(COPIES) + 2,
        "duplicate_groups": len(COPIES), "reclaimable": reclaimable,
    }
    # No byte total here: this file is counted among the files, but not the bytes.
    (top / "EXPECTED.txt").write_text(expected(top, want, seed), encoding="utf-8")
    os.sync()                 # a policy scan may not see what is still in memory
    return want


def expected(top: Path, w: dict, seed: int) -> str:
    return f"""Made-up files from cdm's scripts/sample_tree.py (seed {seed}). Safe to delete.

What cdm should find under this directory:
  entries       {w['files']:,} files, {w['dirs']:,} directories, {w['links']} links
  data written  {w['bytes_written'] / MB:,.0f} MiB, plus one sparse file that reads as 11 GiB
  cold          {w['cold_files']:,} files, {w['cold_bytes'] / MB:,.1f} MiB, not modified or read \
for {COLD_DAYS[0]}+ days
  cdm hash      {w['hash_candidates']} files to read, or more if other indexed files share a size
  cdm dupes     {w['duplicate_groups']} verified groups, {w['reclaimable'] / MB:,.1f} MiB \
reclaimable; the not-a-duplicate pair
                must NOT be reported as verified

Run `cdm suggest` before anything reads the cold files: reading one makes it
recent. A backup or indexer counts.

To remove it all: rm -r '{top}'
"""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Fill a NEW directory with made-up files, to try cdm on.")
    ap.add_argument("directory", type=Path, help="must not exist yet; its parent must")
    ap.add_argument("--files", type=int, default=2000, help="default 2000")
    ap.add_argument("--size", default="1G", help="data to write, such as 10G (default 1G)")
    ap.add_argument("--seed", type=int, default=1, help="same seed, same tree")
    args = ap.parse_args(argv)
    top = Path(os.path.abspath(args.directory))
    try:
        want = create(top, files=args.files, size=parse_size(args.size), seed=args.seed)
    except (SampleError, ValueError) as exc:
        print(f"sample_tree: {exc}", file=sys.stderr)
        return 2
    except (OSError, KeyboardInterrupt) as exc:
        print(f"sample_tree: stopped: {exc or 'interrupted'}. {top} may be incomplete: "
              f"check it, remove it and start again", file=sys.stderr)
        return 1
    print(expected(top, want, args.seed), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
