#!/usr/bin/env python3
"""Write a synthetic `cdm policy` listing, for testing imports at scale.

    synth_listing.py 10000000 /tmp/big.list.raw

Every name is made up, so nothing here comes from a real cluster. The same
count, seed and order always give the same bytes, whatever the machine or the
number of processes, so benchmark results can be compared.

What is modelled, because it changes how hard an import works: directory depth
and size, name lengths, names needing percent-escapes, file sizes and ages,
symlinks, several filesets and pools, and the ORDER of lines. A policy scan
walks inodes, not paths, so files made together sit together but directories
come in no path order. `--order random` scatters every file, the worst case for
the index; `--order path` is the best.

Refuses to write anything not named *.raw, which git ignores.
"""
from __future__ import annotations

import argparse
import os
import random
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cdm import policy  # noqa: E402

ROOT = "/gpfs/synth"
CHUNK = 100_000
FILES_PER_DIR = 20
RUN = 8                              # files made together in one directory
NOW = 1_790_000_000                  # a fixed "today" (2026-09-21), so output is stable
WORDS = ("alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike "
         "november oscar papa quebec romeo sierra tango run sample output model figure "
         "results raw final mesh trace checkpoint config notes").split()
EXTENSIONS = ("dat", "dat", "h5", "h5", "nc", "txt", "log", "csv", "png", "py", "bam",
              "fastq.gz", "json", "out", "tar", "bin")
FILESETS = ("root", "home", "scratch", "projects", "archive", "genomics")
POOLS = ("system", "system", "data1", "data1", "data1", "capacity")


def build_dirs(count: int, seed: int) -> list[str]:
    """`count` directory paths below ROOT, escaped; parents before children."""
    rng = random.Random(f"dirs:{seed}")
    # Named after their fileset at the top, then a tree that favours early
    # parents, so most files sit 5 to 12 levels down however many there are.
    dirs = [f"{ROOT}/{name}" for name in FILESETS[1:]][:count]
    while len(dirs) < count:
        n = len(dirs)
        parent = dirs[int(n * rng.random() ** 2)]
        name = f"{rng.choice(WORDS)}_{n:x}" if rng.random() < 0.97 \
            else f"{rng.choice(WORDS)} {rng.choice(WORDS)} {n:x}"
        dirs.append(f"{parent}/{quote(name)}")
    return dirs


_days: dict[int, str] = {}


def stamp(t: float) -> str:
    """Epoch -> 'YYYY-MM-DD HH:MM:SS.ffffff', percent-escaped as SHOW() is."""
    day, rest = divmod(int(t), 86400)
    if day not in _days:
        _days[day] = time.strftime("%Y-%m-%d", time.gmtime(day * 86400))
    return (f"{_days[day]}%20{rest // 3600:02}%3A{rest // 60 % 60:02}%3A{rest % 60:02}"
            f".{int(t % 1 * 1e6):06}")


def _name(rng: random.Random, i: int) -> str:
    stem = "-".join(rng.choice(WORDS) for _ in range(rng.choice((1, 1, 2, 2, 3, 5))))
    kind = rng.random()
    if kind < 0.02:
        return quote(f"{stem} (copy {i:x}).{rng.choice(EXTENSIONS)}", safe="")
    if kind < 0.025:
        return quote(f"{stem}-é-{i:x}.{rng.choice(EXTENSIONS)}", safe="")
    return f"{stem}-{i:x}.{rng.choice(EXTENSIONS)}"


def _entry(rng, inode: int, path: str, kind: str) -> str:
    # Most files are young-ish, with a long tail; sizes are log-normal.
    mtime = NOW - min(rng.expovariate(1 / 3.5e7), 3e8) - rng.random()
    ctime = min(NOW, mtime + (0 if rng.random() < 0.8 else rng.random() * 1e6))
    atime = (mtime - rng.random() * 1e5 if rng.random() < 0.1
             else min(NOW, mtime + rng.expovariate(1 / 5e6)))
    if kind == "d":
        size, mode = 4096, "drwxr-xr-x"
    elif kind == "l":
        size, mode = rng.randrange(5, 80), "lrwxrwxrwx"
    else:
        size, mode = min(int(rng.lognormvariate(9.5, 3)), 2 ** 44), "-rw-r--r--"
    top = path[len(ROOT) + 1:].partition("/")[0]
    fileset = top if top in FILESETS else "root"
    uid = 10_000 + rng.randrange(400)
    return (f"{inode} {rng.randrange(2 ** 31)} 0  {size}%7C{stamp(mtime)}%7C{stamp(atime)}"
            f"%7C{stamp(ctime)}%7C{uid}%7C{uid // 10}%7C{mode}%7C{fileset}"
            f"%7C{rng.choice(POOLS)}%7C{2 if kind == 'd' else 1} -- {path}\n")


_state: dict = {}


def _setup(count: int, seed: int, order: str) -> None:
    ndirs = min(count, max(1, count // (FILES_PER_DIR + 1)))
    dirs = build_dirs(ndirs, seed)
    _state.update(count=count, seed=seed, order=order, dirs=dirs,
                  by_path=sorted(dirs) if order == "path" else None)


def _chunk(start: int) -> bytes:
    """Lines start .. start + CHUNK. Depends only on the arguments, not on who runs it."""
    count, dirs, order = _state["count"], _state["dirs"], _state["order"]
    rng = random.Random(f"{_state['seed']}:{order}:{start}")
    files = max(1, count - len(dirs))
    out, run_dir = [], dirs[0]
    for i in range(start, min(start + CHUNK, count)):
        if i < len(dirs):
            out.append(_entry(rng, 1000 + i, dirs[i], "d"))
            continue
        if order == "path":
            run_dir = _state["by_path"][(i - len(dirs)) * len(dirs) // files]
        elif order == "random" or i % RUN == 0:
            run_dir = dirs[rng.randrange(len(dirs))]
        kind = "l" if rng.random() < 0.005 else "f"
        out.append(_entry(rng, 1000 + i, f"{run_dir}/{_name(rng, i)}", kind))
    return "".join(out).encode("ascii")


def header() -> str:
    return "\n".join([f"# {policy.FORMAT}", "# device: synth", "# cluster: synthetic.example",
                      "# scope: filesystem", "# suppress_atime: relatime",
                      f"# fields: {'|'.join(policy.FIELDS)}", "# times: utc",
                      f"# generated: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(NOW))}",
                      "# generator: synth_listing.py", ""])


def generate(count: int, path: Path, *, seed: int = 1, order: str = "inode",
             jobs: int | None = None) -> None:
    if path.suffix != ".raw":
        raise ValueError(f"{path}: must be named *.raw, so git ignores it")
    starts = range(0, count, CHUNK)
    jobs = min(jobs or os.cpu_count() or 1, 8, max(1, len(starts)))
    with path.open("wb") as f:
        f.write(header().encode("ascii"))
        if jobs == 1:
            _setup(count, seed, order)
            f.writelines(map(_chunk, starts))
        else:
            with ProcessPoolExecutor(jobs, initializer=_setup,
                                     initargs=(count, seed, order)) as pool:
                f.writelines(pool.map(_chunk, starts))
        f.write(f"{policy.END}{count}\n".encode("ascii"))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Write a synthetic policy listing.")
    p.add_argument("count", type=int, help="entries, directories included")
    p.add_argument("output", type=Path, metavar="FILE.raw")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--order", choices=["inode", "path", "random"], default="inode")
    p.add_argument("--jobs", type=int, help="processes (default: up to 8)")
    args = p.parse_args(argv)
    if args.count < 0:
        p.error("count must not be negative")
    try:
        generate(args.count, args.output, seed=args.seed, order=args.order, jobs=args.jobs)
    except (OSError, ValueError) as exc:
        print(f"synth_listing: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {args.count} entries, {args.output.stat().st_size / 1e6:,.0f} MB",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
