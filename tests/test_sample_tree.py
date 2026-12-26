"""The sample tree: what it promises is what cdm finds."""
from __future__ import annotations

import importlib.util
import os
import time
from pathlib import Path

import pytest

from cdm import cli

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "sample_tree.py"
spec = importlib.util.spec_from_file_location("sample_tree", SCRIPT)
sample = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sample)

MB = sample.MB


@pytest.fixture
def small(monkeypatch):
    """Room to spare, whatever the test machine's disk; and little to write."""
    monkeypatch.setattr(sample.shutil, "disk_usage",
                        lambda _: type("U", (), {"free": 1 << 50})())
    monkeypatch.setattr(sample, "MIN_SIZE", 20 * MB)


def walk(top):
    files, dirs, links = [], [top], []
    for base, ds, fs in os.walk(top):
        dirs += [Path(base) / d for d in ds]
        for f in fs:
            p = Path(base) / f
            (links if p.is_symlink() else files).append(p)
    return files, dirs, links


def test_the_tree_is_what_it_says(tmp_path, small):
    top = tmp_path / "s"
    want = sample.create(top, files=300, size=30 * MB)
    files, dirs, links = walk(top)
    assert (len(files), len(dirs), len(links)) == (want["files"], want["dirs"], want["links"])
    cutoff = time.time() - 180 * sample.DAY
    cold = [p for p in files if max(p.stat().st_mtime, p.stat().st_atime) < cutoff]
    assert len(cold) == want["cold_files"] > 50
    assert sum(p.stat().st_size for p in cold) == want["cold_bytes"]
    assert abs(want["bytes_written"] - 30 * MB) < MB
    # Only the planted files share a size, so hashing never reads a cold one.
    by_size: dict = {}
    for p in files:
        if p.name != "EXPECTED.txt":
            by_size.setdefault(p.stat().st_size, []).append(p)
    shared = [p for ps in by_size.values() if len(ps) > 1 for p in ps]
    assert len(shared) == want["hash_candidates"]
    assert {p.parent.name for p in shared} == {"duplicates"}
    assert (top.stat().st_mode & 0o777) == 0o700


def test_cdm_finds_the_duplicates_and_not_the_trap(tmp_path, small, monkeypatch, capsys):
    monkeypatch.setenv("CDM_DATA_DIR", str(tmp_path / "index"))
    top = tmp_path / "s"
    want = sample.create(top, files=150, size=25 * MB)
    assert cli.main(["scan", str(top)]) == 0
    assert cli.main(["hash", "--root", str(top), "--min-size", "1M"]) == 0
    capsys.readouterr()
    assert cli.main(["dupes", "--min-size", "1M"]) == 0
    assert "not-a-duplicate" in capsys.readouterr().out       # the ends alone look the same
    assert cli.main(["dupes", "--min-size", "1M", "--verify"]) == 0
    out = capsys.readouterr().out
    assert out.count("(verified)") == want["duplicate_groups"]
    assert "not-a-duplicate" not in out
    assert cli.main(["find", "--larger-than", "10G", "-q"]) == 0
    assert capsys.readouterr().out.split() == [str(top / "sparse-11G.img")]


def test_the_same_seed_makes_the_same_tree(tmp_path, small):
    def shape(top, seed):
        sample.create(top, files=120, size=22 * MB, seed=seed, now=1.7e9)
        return {(str(p.relative_to(top)), p.stat().st_size, p.read_bytes()[:64])
                for p in walk(top)[0] if p.name not in ("EXPECTED.txt", "sparse-11G.img")}
    a = shape(tmp_path / "a", 1)
    assert a == shape(tmp_path / "b", 1) != shape(tmp_path / "c", 2)


@pytest.mark.parametrize("make", [
    lambda p: p.mkdir(), lambda p: p.write_text("mine"), lambda p: p.symlink_to("nowhere")])
def test_it_refuses_anything_already_there(tmp_path, small, make, capsys):
    top = tmp_path / "s"
    make(top)
    before = sorted(os.listdir(tmp_path)), os.lstat(top)
    assert sample.main([str(top)]) == 2
    assert "already exists" in capsys.readouterr().err
    assert (sorted(os.listdir(tmp_path)), os.lstat(top)) == before


def test_it_refuses_a_full_disk_or_a_missing_parent(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sample.shutil, "disk_usage",
                        lambda _: type("U", (), {"free": 1024 * MB})())
    assert sample.main([str(tmp_path / "s"), "--size", "300M"]) == 2
    assert sample.main([str(tmp_path / "no" / "s"), "--size", "100M"]) == 2
    err = capsys.readouterr().err
    assert "1,024M free" in err and "is not a directory" in err
    assert list(tmp_path.iterdir()) == []
