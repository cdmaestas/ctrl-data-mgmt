"""`cdm export` and `cdm merge`: complete snapshots only, all or nothing."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta

import pytest

from cdm import cli, db, dump, hashing, importer, query, roots
from cdm.scan import scan_root

CENTRAL = "central"
ROOT = "/data"


@pytest.fixture()
def conn(tmp_path):
    c = db.connect(tmp_path / "central" / "index.db")
    yield c
    c.close()


def at(day, hour=0):
    return f"2026-01-{day:02d}T{hour:02d}:00:00.000000"


def make_index(tmp_path, host, files, *, root=ROOT, scanned=None, nested=(), name=None):
    """An index as `cdm scan` on another machine would leave it."""
    c = db.connect(tmp_path / (name or host) / "index.db")
    c.execute("DELETE FROM files")
    c.execute("DELETE FROM roots")
    for r in (root, *nested):
        c.execute("INSERT INTO roots (host, path, added_at, last_scan) VALUES (?,?,?,?)",
                  (host, r, at(1), scanned or at(2)))
    inner = sorted(nested, key=len, reverse=True)
    for path, size in files.items():
        parent, base = path.rsplit("/", 1)
        c.execute(
            "INSERT INTO files (host, root, path, parent, name, size, mtime, ctime, inode, "
            "type, hash, hash_kind, hash_size, hash_mtime, seen_at, atime) "
            "VALUES (?,?,?,?,?,?,1.1,2.2,7,'file','h',?,?,1.1,?,3.3)",
            (host, roots.owner(parent, root, inner), path, parent, base, size,
             hashing.PARTIAL, size, at(2)))
    c.commit()
    return c


def make_dump(tmp_path, host, files, **kw):
    c = make_index(tmp_path, host, files, **kw)
    out = tmp_path / f"{kw.get('name') or host}-{len(list(tmp_path.iterdir()))}.cdm-export"
    dump.export_file(c, host, out)
    c.close()
    return out


def contents(conn):
    """Everything a merge may touch, for "the index is unchanged"."""
    return ([tuple(r) for r in conn.execute("SELECT * FROM files ORDER BY host, path")],
            [tuple(r) for r in conn.execute("SELECT * FROM roots ORDER BY host, path")])


def paths_of(conn, host):
    return [r[0] for r in conn.execute(
        "SELECT path FROM files WHERE host = ? ORDER BY path", (host,))]


@pytest.fixture()
def merged(conn, tmp_path):
    """A central index that already holds an older snapshot of node1."""
    d = make_dump(tmp_path, "node1", {f"{ROOT}/old": 1}, scanned=at(1), name="first")
    dump.merge(conn, CENTRAL, [d])
    return conn


# --- round trip -----------------------------------------------------------------

def test_a_real_scan_survives_export_and_merge(conn, tmp_path):
    tree = (tmp_path / "tree").resolve()
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "naïve \"q\"\n.txt").write_text("x")
    (tree / "b").write_text("hello")
    (tree / "l").symlink_to("b")
    src = db.connect(tmp_path / "src" / "index.db")
    scan_root(src, "node1", tree, hash_kind=hashing.PARTIAL)
    out = tmp_path / "n.cdm-export"
    _, entries = dump.export_file(src, "node1", out)
    [m] = dump.merge(conn, CENTRAL, [out])
    assert entries == m.snapshot.rows == 4
    cols = ", ".join(["host", "root", "parent", "name", *dump.COLUMNS])
    q = f"SELECT {cols} FROM files ORDER BY path"
    assert [tuple(r) for r in conn.execute(q)] == [tuple(r) for r in src.execute(q)]
    then, now = (c.execute("SELECT last_scan FROM roots").fetchone()[0] for c in (src, conn))
    assert then == now, "the scan's own time must survive, not the time of the merge"
    src.close()


def test_a_dump_file_is_private_and_ascii(tmp_path):
    out = make_dump(tmp_path, "node1", {f"{ROOT}/é": 1})
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert out.read_bytes().isascii()


def test_nested_roots_travel_with_the_root_that_contains_them(conn, tmp_path):
    files = {f"{ROOT}/a": 1, f"{ROOT}/in/b": 2}
    dump.merge(conn, CENTRAL, [make_dump(tmp_path, "node1", files, nested=[f"{ROOT}/in"])])
    assert dict(conn.execute("SELECT path, root FROM files")) == {
        f"{ROOT}/a": ROOT, f"{ROOT}/in/b": f"{ROOT}/in"}
    # The nested root is gone at the source; its files are not.
    dump.merge(conn, CENTRAL, [make_dump(tmp_path, "node1", files, scanned=at(3))])
    assert {r[0] for r in conn.execute("SELECT root FROM files")} == {ROOT}
    assert [r[0] for r in conn.execute("SELECT path FROM roots")] == [ROOT]


def test_scan_times_are_utc_in_the_dump(tmp_path):
    header = json.loads(make_dump(tmp_path, "n", {f"{ROOT}/a": 1}).read_text().splitlines()[0])
    assert header["scanned_at"].endswith("Z")
    assert dump._from_utc(header["scanned_at"]) == at(2)


# --- snapshots ---------------------------------------------------------------------

def test_merging_twice_changes_nothing(conn, tmp_path):
    d = make_dump(tmp_path, "node1", {f"{ROOT}/a": 1, f"{ROOT}/b": 2})
    dump.merge(conn, CENTRAL, [d])
    before = contents(conn)
    dump.merge(conn, CENTRAL, [d])
    assert contents(conn) == before


def test_a_newer_snapshot_removes_what_it_no_longer_has(merged, tmp_path):
    [m] = dump.merge(merged, CENTRAL, [make_dump(tmp_path, "node1", {f"{ROOT}/new": 1})])
    assert paths_of(merged, "node1") == [f"{ROOT}/new"] and m.removed == 1


def test_an_empty_snapshot_empties_the_root(merged, tmp_path):
    dump.merge(merged, CENTRAL, [make_dump(tmp_path, "node1", {})])
    assert paths_of(merged, "node1") == []


def test_two_hosts_with_the_same_path_are_kept_apart(conn, tmp_path):
    a = make_dump(tmp_path, "node1", {f"{ROOT}/x": 1})
    b = make_dump(tmp_path, "node2", {f"{ROOT}/x": 2})
    dump.merge(conn, CENTRAL, [a, b])
    assert dict(conn.execute("SELECT host, size FROM files")) == {"node1": 1, "node2": 2}
    dump.merge(conn, CENTRAL, [make_dump(tmp_path, "node1", {}, scanned=at(3))])
    assert paths_of(conn, "node1") == [] and paths_of(conn, "node2") == [f"{ROOT}/x"]


def test_a_sibling_root_is_not_touched(conn, tmp_path):
    dump.merge(conn, CENTRAL, [make_dump(tmp_path, "n", {"/data-old/x": 1}, root="/data-old")])
    dump.merge(conn, CENTRAL, [make_dump(tmp_path, "n", {f"{ROOT}/y": 1}, name="n2")])
    assert paths_of(conn, "n") == ["/data-old/x", f"{ROOT}/y"]


def test_an_older_snapshot_never_replaces_a_newer_one(conn, tmp_path):
    new = make_dump(tmp_path, "node1", {f"{ROOT}/new": 1}, scanned=at(5))
    old = make_dump(tmp_path, "node1", {f"{ROOT}/old": 1}, scanned=at(4), name="old")
    dump.merge(conn, CENTRAL, [new])
    with pytest.raises(dump.DumpError, match="newer scan"):
        dump.merge(conn, CENTRAL, [old])
    assert paths_of(conn, "node1") == [f"{ROOT}/new"]


def test_a_nested_root_scanned_since_is_not_rolled_back(conn, tmp_path):
    inner = make_dump(tmp_path, "n", {f"{ROOT}/in/new": 1}, root=f"{ROOT}/in", scanned=at(9))
    dump.merge(conn, CENTRAL, [inner])
    with pytest.raises(dump.DumpError, match="newer scan of /data/in"):
        dump.merge(conn, CENTRAL, [make_dump(tmp_path, "n", {}, name="outer")])


# --- damaged input changes nothing ---------------------------------------------------

def cut_mid_line(text):
    return text[:len(text) // 2]


def drop_end(text):
    return "".join(text.splitlines(True)[:-1])


def replace_row(new):
    def change(text):
        lines = text.splitlines(True)
        lines[1] = new(lines[1])
        return "".join(lines)
    return change


def edit_row(index, value):
    def new(line):
        row = json.loads(line)
        row[index] = value
        return json.dumps(row) + "\n"
    return replace_row(new)


DAMAGE = {
    "truncated mid-line": (cut_mid_line, "cut short"),
    "missing end marker": (drop_end, "no end marker"),
    "malformed line": (replace_row(lambda _: "not json\n"), "line 2: not valid JSON"),
    "missing line": (replace_row(lambda _: ""), "end marker says 3 entries but 2"),
    "repeated line": (replace_row(lambda x: x + x), "end marker says 3 entries but 4"),
    "blank line": (replace_row(lambda x: x + "\n"), "not valid JSON"),
    "altered but valid": (edit_row(2, 999), "checksum"),
    "short row": (replace_row(lambda _: "[1]\n"), "1 fields"),
    "outside the root": (edit_row(0, "/etc/passwd"), "outside the snapshot"),
    "dot-dot path": (edit_row(0, f"{ROOT}/../etc"), "malformed path"),
    "NaN time": (replace_row(lambda x: x.replace("1.1", "NaN", 1)), "NaN"),
    "infinite time": (replace_row(lambda x: x.replace("1.1", "1e999", 1)), "malformed entry"),
    "size too big to store": (edit_row(2, 2 ** 63), "malformed entry"),
    "deep nesting": (replace_row(lambda _: "[" * 100_000 + "\n"), "not valid JSON"),
    "empty file": (lambda _: "", "empty"),
    "another format": (lambda t: t.replace('"cdm-export":1', '"cdm-export":2'), "format 2"),
    "not a dump": (lambda _: '{"a":1}\n', "not part of a cdm export"),
}


@pytest.mark.parametrize("name", DAMAGE)
def test_a_damaged_dump_changes_nothing(merged, tmp_path, name):
    damage, message = DAMAGE[name]
    d = make_dump(tmp_path, "node1", {f"{ROOT}/{c}": 5 for c in "abc"})
    text = d.read_text()
    assert damage(text) != text
    d.write_text(damage(text))
    before = contents(merged)
    with pytest.raises(dump.DumpError, match=message):
        dump.merge(merged, CENTRAL, [d])
    assert contents(merged) == before
    assert not merged.in_transaction


def test_one_bad_file_stops_the_whole_merge_and_every_bad_file_is_named(merged, tmp_path):
    good = make_dump(tmp_path, "node1", {f"{ROOT}/new": 1})
    bad = [make_dump(tmp_path, f"bad{i}", {f"{ROOT}/x": 1}) for i in (1, 2)]
    for b in bad:
        b.write_text(drop_end(b.read_text()))
    before = contents(merged)
    with pytest.raises(dump.DumpError) as exc:
        dump.merge(merged, CENTRAL, [good, *bad])
    assert all(str(b) in str(exc.value) for b in bad)
    assert contents(merged) == before


def test_a_failure_mid_merge_rolls_everything_back(merged, tmp_path, monkeypatch):
    monkeypatch.setattr(dump, "BATCH", 1)
    first = make_dump(tmp_path, "node1", {f"{ROOT}/new{i}": 1 for i in range(3)})
    second = make_dump(tmp_path, "node2", {f"{ROOT}/x": 1})
    before = contents(merged)
    real, written = dump._begin_snapshot, []

    def fail_on_second(conn, snap):
        if snap.host == "node2":
            written.extend(paths_of(conn, "node1"))
            raise OSError("disk full")
        return real(conn, snap)

    monkeypatch.setattr(dump, "_begin_snapshot", fail_on_second)
    with pytest.raises(OSError, match="disk full"):
        dump.merge(merged, CENTRAL, [first, second])
    assert f"{ROOT}/new0" in written, "nothing had been written, so this proves nothing"
    assert contents(merged) == before


def test_a_dump_replaced_between_the_two_passes_is_refused(merged, tmp_path, monkeypatch):
    d = make_dump(tmp_path, "node1", {f"{ROOT}/a": 1})
    other = make_dump(tmp_path, "node1", {f"{ROOT}/b": 1}, name="other")
    before, real = contents(merged), dump._survey

    def survey_then_swap(files):
        snaps = real(files)
        os.replace(other, d)
        return snaps

    monkeypatch.setattr(dump, "_survey", survey_then_swap)
    with pytest.raises(dump.DumpError, match="changed while"):
        dump.merge(merged, CENTRAL, [d])
    assert contents(merged) == before


def test_a_path_listed_twice_is_refused(merged, tmp_path):
    d = make_dump(tmp_path, "node1", {f"{ROOT}/a": 1, f"{ROOT}/b": 1})
    lines = d.read_text().splitlines(True)
    body = [lines[0], lines[1], lines[1]]
    digest = dump.hashlib.blake2b("".join(body).encode(), digest_size=16).hexdigest()
    end = json.loads(lines[-1])
    end["end"]["blake2b"] = digest
    d.write_text("".join(body) + json.dumps(end) + "\n")
    before = contents(merged)
    with pytest.raises(dump.DumpError, match="same path twice"):
        dump.merge(merged, CENTRAL, [d])
    assert contents(merged) == before


# --- what merge refuses ----------------------------------------------------------------

def policy_header(d):
    lines = d.read_text().splitlines(True)
    lines[0] = lines[0].replace('"source":"scan"', '"source":"policy"')
    d.write_text("".join(lines))


def test_imported_storage_scale_rows_are_refused(merged, tmp_path):
    d = make_dump(tmp_path, "fs1@cluster", {f"{ROOT}/a": 1})
    policy_header(d)
    before = contents(merged)
    with pytest.raises(dump.DumpError, match="cdm import --policy"):
        dump.merge(merged, CENTRAL, [d])
    assert contents(merged) == before


def test_a_host_that_holds_an_import_is_never_merged_over(conn, tmp_path):
    from test_import import FIXTURE, IMPORTED
    importer.import_policy(conn, FIXTURE)
    before = contents(conn)
    with pytest.raises(dump.DumpError, match="imported Storage Scale"):
        dump.merge(conn, CENTRAL, [make_dump(tmp_path, IMPORTED, {f"{ROOT}/a": 1})])
    assert contents(conn) == before


def test_this_machines_own_rows_are_never_replaced(conn, tmp_path):
    with pytest.raises(dump.DumpError, match="CDM_HOST"):
        dump.merge(conn, CENTRAL, [make_dump(tmp_path, CENTRAL, {f"{ROOT}/a": 1}, name="x")])


def test_two_machines_sharing_a_name_are_refused(conn, tmp_path):
    a = make_dump(tmp_path, "localhost", {f"{ROOT}/a": 1}, name="m1")
    b = make_dump(tmp_path, "localhost", {f"{ROOT}/b": 1}, name="m2")
    with pytest.raises(dump.DumpError, match="appears twice"):
        dump.merge(conn, CENTRAL, [a, b])
    assert contents(conn) == ([], [])


def test_overlapping_snapshots_of_one_host_are_refused(conn, tmp_path):
    a = make_dump(tmp_path, "n", {f"{ROOT}/in/a": 1})
    b = make_dump(tmp_path, "n", {f"{ROOT}/in/b": 1}, root=f"{ROOT}/in", name="b")
    with pytest.raises(dump.DumpError, match="overlap"):
        dump.merge(conn, CENTRAL, [a, b])


# --- pdsh ------------------------------------------------------------------------------

def test_interleaved_pdsh_output_is_separated_by_prefix(conn, tmp_path):
    dumps = [make_dump(tmp_path, f"node{i}.example", {f"{ROOT}/x{j}": i for j in range(4)})
             for i in (1, 2)]
    a, b = ([f"node{i}: {x}" for x in d.read_text().splitlines(True)]
            for i, d in enumerate(dumps, 1))
    mixed = tmp_path / "all.cdm-export"
    mixed.write_text("".join(x for pair in zip(a, b) for x in pair))
    dump.merge(conn, CENTRAL, [mixed])
    assert dict(conn.execute("SELECT host, COUNT(*) FROM files GROUP BY host")) == {
        "node1.example": 4, "node2.example": 4}
    mixed.write_text("".join(a + b[:-1]))
    with pytest.raises(dump.DumpError, match="node2.example:/data has no end marker"):
        dump.merge(conn, CENTRAL, [mixed])


# --- what export refuses -----------------------------------------------------------------

def unfinished(c, root, started):
    c.execute("INSERT INTO scans (host, root, scan_id, started_at) VALUES ('n',?,?,?)",
              (root, started, started))
    c.commit()


@pytest.mark.parametrize("where", [ROOT, f"{ROOT}/in", "/"])
def test_a_root_with_an_unfinished_scan_is_refused(tmp_path, where):
    c = make_index(tmp_path, "n", {f"{ROOT}/a": 1}, scanned=at(2))
    unfinished(c, where, at(3))
    with pytest.raises(dump.DumpError, match="did not finish"):
        dump.plan_export(c, "n")
    c.execute("UPDATE roots SET last_scan = ?", (at(4),))    # completely scanned since
    assert dump.plan_export(c, "n").roots == [ROOT]
    c.close()


def test_a_refused_export_leaves_no_file(tmp_path):
    c = make_index(tmp_path, "n", {f"{ROOT}/a": 1})
    unfinished(c, ROOT, at(3))
    target = tmp_path / "out"
    target.mkdir()
    (target / "x.cdm-export").write_text("last night's")
    with pytest.raises(dump.DumpError):
        dump.export_file(c, "n", target / "x.cdm-export")
    assert [p.name for p in target.iterdir()] == ["x.cdm-export"]
    assert (target / "x.cdm-export").read_text() == "last night's"
    c.close()


def test_imported_and_merged_roots_are_not_exported(merged, tmp_path):
    from test_import import FIXTURE
    from test_import import ROOT as GPFS
    importer.import_policy(merged, FIXTURE)
    with pytest.raises(dump.DumpError, match="nothing to export"):
        dump.plan_export(merged, CENTRAL)
    with pytest.raises(dump.DumpError, match="imported Storage Scale"):
        dump.plan_export(merged, CENTRAL, [GPFS])
    merged.execute("INSERT INTO roots (host, path, added_at, last_scan) VALUES (?,?,?,?)",
                   (CENTRAL, "/home", at(1), at(1)))
    plan = dump.plan_export(merged, CENTRAL)
    assert (plan.roots, plan.skipped) == (["/home"], [GPFS])


# --- the command line ----------------------------------------------------------------------

@pytest.fixture()
def machine(tmp_path, monkeypatch):
    """Become a machine: its own index and host name."""
    def become(name):
        monkeypatch.setenv("CDM_DATA_DIR", str(tmp_path / f"index-{name}"))
        monkeypatch.setenv("CDM_HOST", name)
    return become


def test_cli_two_machines_with_different_files_at_the_same_path(tmp_path, machine, capsys):
    tree = (tmp_path / "tree").resolve()
    tree.mkdir()
    dumps = []
    for host, middle in (("node1", b"a"), ("node2", b"b")):
        # Same size and ends, different middles: equal partial hashes.
        body = b"x" * hashing.WINDOW + middle * hashing.WINDOW + b"x" * hashing.WINDOW
        (tree / "f").write_bytes(body)
        (tree / "g").write_bytes(body)
        machine(host)
        assert cli.main(["scan", "--checksum", str(tree)]) == 0
        dumps.append(str(tmp_path / f"{host}.cdm-export"))
        assert cli.main(["export", "-o", dumps[-1]]) == 0
    machine(CENTRAL)
    capsys.readouterr()
    assert cli.main(["merge", *dumps]) == 0

    assert cli.main(["find"]) == 0
    assert "tree/f" not in capsys.readouterr().out, "merged rows must be asked for"
    cli.main(["find", "--all-hosts"])
    out = capsys.readouterr().out
    assert f"node1:{tree}/f" in out and f"node2:{tree}/f" in out
    cli.main(["roots"])
    assert "(node1, merged)" in capsys.readouterr().out

    # node2's file is what is on this disk now; node1's never was.
    assert cli.main(["dupes", "--all-hosts", "--verify"]) == 1
    cap = capsys.readouterr()
    assert "(verified)" not in cap.out and "4 candidate(s) are on other machines" in cap.err

    (tree / "f").unlink()
    (tree / "g").unlink()
    tree.rmdir()
    assert cli.main(["doctor"]) == 0, "another machine's root is not missing from this disk"
    assert "merged from node1" in capsys.readouterr().out

    assert cli.main(["forget", str(tree)]) == 1
    assert cli.main(["forget", "--host", "node1", str(tree)]) == 0
    capsys.readouterr()
    cli.main(["find", "--all-hosts"])
    out = capsys.readouterr().out
    assert "node1" not in out and "node2" in out


def test_cli_says_nothing_was_merged(tmp_path, machine, capsys):
    machine(CENTRAL)
    d = make_dump(tmp_path, "node1", {f"{ROOT}/a": 1})
    d.write_text(drop_end(d.read_text()))
    assert cli.main(["merge", str(d), str(tmp_path / "absent")]) == 1
    err = capsys.readouterr().err
    assert "no end marker" in err and "absent" in err and "index is unchanged" in err


def test_cli_export_to_stdout_is_only_the_dump(tmp_path, machine, capsys):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "f").write_text("x")
    machine("localhost")
    cli.main(["scan", str(tree)])
    capsys.readouterr()
    assert cli.main(["export"]) == 0
    cap = capsys.readouterr()
    assert [type(json.loads(x)) for x in cap.out.splitlines()] == [dict, list, dict]
    assert "CDM_HOST" in cap.err


def test_cli_export_into_a_closed_pipe_fails_cleanly(tmp_path):
    c = make_index(tmp_path, "n", {f"{ROOT}/{i:05}": 1 for i in range(5000)}, name="d")
    c.close()
    proc = subprocess.Popen([sys.executable, "-m", "cdm", "export"], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True,
                            env=dict(os.environ, CDM_DATA_DIR=str(tmp_path / "d"), CDM_HOST="n"))
    proc.stdout.readline()
    proc.stdout.close()
    err = proc.stderr.read()
    proc.stderr.close()
    assert proc.wait(30) == 1
    assert "incomplete" in err and "Traceback" not in err


def test_times_compare_across_hosts(tmp_path):
    now = datetime(2026, 7, 1, 12, 0, 0, 5)
    for moment in (now, now + timedelta(days=180)):
        text = moment.isoformat(timespec="microseconds")
        assert dump._from_utc(dump._to_utc(text)) == text


def test_merged_files_are_found_by_stat_only_on_their_host(merged):
    assert query.stat_one(merged, f"{ROOT}/old", host="node1") is not None
    assert query.stat_one(merged, f"{ROOT}/old", host=CENTRAL) is None
