#!/usr/bin/env python3
"""Time `cdm import --policy` on a listing, against the Phase 2 target.

    bench_import.py /tmp/big.list.raw [--again] [--dir DIR]

Reports rows per minute, peak memory and index size as JSON. The time covers
the whole import, completeness check included. The index is a throwaway one in
a temporary directory (under --dir if given: use the kind of disk the real index
will live on). `--again` also times re-importing the same listing over itself.
"""
from __future__ import annotations

import argparse
import json
import platform
import resource
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cdm import db, importer  # noqa: E402

TARGET = 1_000_000       # rows per minute (docs/roadmap.md, Phase 2)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Time an import of a policy listing.")
    p.add_argument("listing", type=Path)
    p.add_argument("--again", action="store_true", help="also time a re-import")
    p.add_argument("--dir", type=Path, help="where to put the throwaway index")
    args = p.parse_args(argv)
    result = {"python": platform.python_version(), "machine": platform.machine(),
              "listing_mb": round(args.listing.stat().st_size / 1e6)}
    with tempfile.TemporaryDirectory(dir=args.dir, prefix="cdm-bench-") as tmp:
        index = Path(tmp) / "data" / "index.db"
        conn = db.connect(index)
        for label in ("import", "reimport") if args.again else ("import",):
            start = time.perf_counter()
            stats = importer.import_policy(conn, args.listing)
            secs = time.perf_counter() - start
            result[label] = {"rows": stats.total, "seconds": round(secs, 1),
                             "rows_per_minute": round(stats.total / secs * 60)}
        conn.close()
        result["index_mb"] = round(index.stat().st_size / 1e6)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    result["peak_memory_mb"] = round(peak / (1e6 if sys.platform == "darwin" else 1e3))
    ok = result["import"]["rows_per_minute"] >= TARGET
    result["meets_target"] = ok
    print(json.dumps(result, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
