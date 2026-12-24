"""The synthetic listing generator and the import benchmark."""
from __future__ import annotations

import importlib.util
import json
from contextlib import closing
from pathlib import Path

import pytest

from cdm import db, importer, policy

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


synth = load("synth_listing")
bench = load("bench_import")


@pytest.fixture(autouse=True)
def small_chunks(monkeypatch):
    monkeypatch.setattr(synth, "CHUNK", 500)


def entries(path):
    with path.open() as f:
        _, found, state = policy.read_listing(f)
        found = list(found)
    assert state["complete"]
    return found


@pytest.mark.parametrize("order", ["inode", "path", "random"])
def test_a_listing_is_complete_and_every_parent_is_listed(tmp_path, order):
    out = tmp_path / "x.raw"
    synth.generate(2000, out, order=order, jobs=1)
    found = entries(out)
    assert len({e.path for e in found}) == len(found) == 2000
    dirs = {e.path for e in found if e.kind == "dir"} | {synth.ROOT}
    assert all(e.path.rpartition("/")[0] in dirs for e in found)
    assert {e.kind for e in found} == {"file", "dir", "link"}
    assert len({e.pool for e in found}) > 1 and len({e.fileset for e in found}) > 1
    assert any(" " in e.path for e in found) and any("é" in e.path for e in found)


def test_the_same_arguments_give_the_same_bytes(tmp_path):
    a, b, c = (tmp_path / f"{n}.raw" for n in "abc")
    synth.generate(1200, a, seed=7, jobs=1)
    synth.generate(1200, b, seed=7, jobs=1)
    synth.generate(1200, c, seed=8, jobs=1)
    assert a.read_bytes() == b.read_bytes() != c.read_bytes()


@pytest.mark.parametrize("count", [0, 1, 501])
def test_edge_counts(tmp_path, count):
    out = tmp_path / "x.raw"
    synth.generate(count, out, jobs=1)
    assert len(entries(out)) == count


def test_the_output_must_be_a_name_git_ignores(tmp_path, capsys):
    assert synth.main(["5", str(tmp_path / "x.list")]) == 1
    assert "*.raw" in capsys.readouterr().err
    assert not (tmp_path / "x.list").exists()


def test_a_synthetic_listing_imports(tmp_path):
    out = tmp_path / "x.raw"
    synth.generate(1000, out, jobs=1)
    with closing(db.connect(tmp_path / "index.db")) as conn:
        stats = importer.import_policy(conn, out)
        assert (stats.total, stats.host) == (1000, "synth@synthetic.example")
        assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1000


def test_the_benchmark_reports_and_cleans_up(tmp_path, capsys, monkeypatch):
    out = tmp_path / "x.raw"
    synth.generate(600, out, jobs=1)
    monkeypatch.setattr(bench, "TARGET", 1)
    assert bench.main([str(out), "--again", "--dir", str(tmp_path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["import"]["rows"] == result["reimport"]["rows"] == 600
    assert result["meets_target"] and result["index_mb"] >= 0 and result["peak_memory_mb"] > 0
    assert [p.name for p in tmp_path.iterdir()] == ["x.raw"]
    monkeypatch.setattr(bench, "TARGET", 10 ** 12)
    assert bench.main([str(out)]) == 1
