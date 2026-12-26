"""End-to-end through the CLI, including the file modes the index promises."""
from __future__ import annotations

import contextlib
import os
import stat

import pytest

from cdm import cli, db, hashing, paths, query


@pytest.fixture(autouse=True)
def isolated_index(tmp_path, monkeypatch):
    """Never touch the real index while testing."""
    monkeypatch.setenv("CDM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CDM_HOST", "testhost")
    yield


@pytest.fixture()
def tree(tmp_path):
    root = tmp_path / "tree"
    root.mkdir()
    (root / "a.txt").write_text("alpha")
    (root / "big.bin").write_bytes(b"x" * 5000)
    return root


def test_help_exits_zero(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0


def test_no_args_prints_help(capsys):
    assert cli.main([]) == 0
    assert "usage" in capsys.readouterr().out.lower()


def test_scan_then_find(tree, capsys):
    assert cli.main(["scan", str(tree)]) == 0
    capsys.readouterr()

    assert cli.main(["find", "--larger-than", "1k", "--quiet"]) == 0
    out = capsys.readouterr().out
    assert "big.bin" in out
    assert "a.txt" not in out


def test_index_is_created_0600(tree):
    cli.main(["scan", str(tree)])
    mode = stat.S_IMODE(os.stat(paths.index_path()).st_mode)
    assert mode == 0o600, f"index is {oct(mode)}, expected 0600"


def test_data_dir_is_0700(tree):
    cli.main(["scan", str(tree)])
    mode = stat.S_IMODE(os.stat(paths.data_dir()).st_mode)
    assert mode == 0o700, f"data dir is {oct(mode)}, expected 0700"


def test_scan_of_a_missing_path_is_an_error(tmp_path, capsys):
    assert cli.main(["scan", str(tmp_path / "nope")]) == 2
    assert "not a directory" in capsys.readouterr().err


def test_quiet_find_prints_only_paths(tree, capsys):
    cli.main(["scan", str(tree)])
    capsys.readouterr()
    cli.main(["find", "--quiet", "--type", "file"])
    out = capsys.readouterr().out.strip().splitlines()
    assert all(line.startswith("/") for line in out)


def test_find_json_is_parseable(tree, capsys):
    import json
    cli.main(["scan", str(tree)])
    capsys.readouterr()
    cli.main(["find", "--json", "--type", "file"])
    rows = json.loads(capsys.readouterr().out)
    assert {r["name"] for r in rows} == {"a.txt", "big.bin"}


def test_bad_size_is_a_usage_error_not_a_traceback(tree, capsys):
    cli.main(["scan", str(tree)])
    capsys.readouterr()
    assert cli.main(["find", "--larger-than", "enormous"]) == 2
    assert "cannot read" in capsys.readouterr().err


def test_roots_lists_what_was_scanned(tree, capsys):
    cli.main(["scan", str(tree)])
    capsys.readouterr()
    cli.main(["roots"])
    assert str(tree) in capsys.readouterr().out


def test_rescan_without_roots_exits_3(capsys):
    assert cli.main(["rescan"]) == 3
    assert "no roots" in capsys.readouterr().err


def test_rescan_all_known_roots(tree, capsys):
    cli.main(["scan", str(tree)])
    capsys.readouterr()
    assert cli.main(["rescan"]) == 0
    assert str(tree) in capsys.readouterr().err


def test_stat_reports_a_known_file(tree, capsys):
    cli.main(["scan", str(tree), "--checksum"])
    capsys.readouterr()
    assert cli.main(["stat", str(tree / "a.txt")]) == 0
    out = capsys.readouterr().out
    assert "hash" in out and hashing.PARTIAL in out


def test_stat_of_an_unknown_file_exits_1(tree, capsys):
    cli.main(["scan", str(tree)])
    capsys.readouterr()
    assert cli.main(["stat", "/nonexistent/path"]) == 1
    assert "not in the index" in capsys.readouterr().err


def test_doctor_without_an_index_exits_1(capsys):
    assert cli.main(["doctor"]) == 1
    assert "no index" in capsys.readouterr().err


def test_doctor_reports_a_healthy_index(tree, capsys):
    cli.main(["scan", str(tree)])
    capsys.readouterr()
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "0o600" in out
    assert "entries" in out


def test_dupes_needs_checksums(tree, capsys):
    cli.main(["scan", str(tree)])
    capsys.readouterr()
    cli.main(["dupes"])
    assert "--checksum" in capsys.readouterr().err


def test_dupes_reports_a_pair(tmp_path, capsys):
    root = tmp_path / "dupes"
    root.mkdir()
    (root / "one.txt").write_text("identical content")
    (root / "two.txt").write_text("identical content")
    cli.main(["scan", str(root), "--checksum"])
    capsys.readouterr()

    assert cli.main(["dupes"]) == 0
    captured = capsys.readouterr()
    assert "one.txt" in captured.out and "two.txt" in captured.out
    assert "reclaimable" in captured.err


@pytest.fixture()
def pair(tmp_path):
    root = tmp_path / "pair"
    root.mkdir()
    for name in ("one.bin", "two.bin"):
        (root / name).write_bytes(b"x" * 5000)
    return root


@pytest.mark.parametrize("kind", ["--checksum", "--full-checksum"])
def test_verify_confirms_a_pair_that_still_matches(pair, capsys, kind):
    cli.main(["scan", kind, str(pair)])
    capsys.readouterr()
    assert cli.main(["dupes", "--verify"]) == 0
    cap = capsys.readouterr()
    assert "(verified)" in cap.out and "one.bin" in cap.out and "two.bin" in cap.out


@pytest.mark.parametrize("kind", ["--checksum", "--full-checksum"])
@pytest.mark.parametrize("content", [b"y" * 5000, b"now shorter"], ids=["same-size", "shorter"])
def test_verify_drops_a_file_changed_since_the_scan(pair, capsys, kind, content):
    cli.main(["scan", kind, str(pair)])
    (pair / "two.bin").write_bytes(content)
    capsys.readouterr()
    assert cli.main(["dupes", "--verify"]) == 0
    cap = capsys.readouterr()
    assert "one.bin" not in cap.out and "reclaimable: 0B" in cap.err


@pytest.mark.parametrize("kind", ["--checksum", "--full-checksum"])
def test_verify_reports_a_file_deleted_since_the_scan(pair, capsys, kind):
    cli.main(["scan", kind, str(pair)])
    (pair / "two.bin").unlink()
    capsys.readouterr()
    assert cli.main(["dupes", "--verify"]) == 1
    cap = capsys.readouterr()
    assert "one.bin" not in cap.out and "reclaimable: 0B" in cap.err
    assert "could not be read" in cap.err and "two.bin" in cap.err


def _swap_for_symlink(root):
    (root / "two.bin").unlink()
    (root / "two.bin").symlink_to("one.bin")


def _swap_for_hard_link(root):
    (root / "two.bin").unlink()
    os.link(root / "one.bin", root / "two.bin")


@pytest.mark.parametrize("kind", ["--checksum", "--full-checksum"])
@pytest.mark.parametrize("swap", [_swap_for_symlink, _swap_for_hard_link])
def test_verify_does_not_call_two_names_for_one_file_duplicates(pair, capsys, kind, swap):
    cli.main(["scan", kind, str(pair)])
    swap(pair)
    capsys.readouterr()
    assert cli.main(["dupes", "--verify"]) == 0
    cap = capsys.readouterr()
    assert cap.out == "" and "reclaimable: 0B" in cap.err


def test_verify_does_not_count_a_directory_swapped_for_a_symlink(tmp_path, capsys):
    root = tmp_path / "root"
    for name in ("a", "b"):
        (root / name).mkdir(parents=True)
        (root / name / "f.bin").write_bytes(b"x" * 5000)
    cli.main(["scan", "--checksum", str(root)])
    (root / "b" / "f.bin").unlink()
    (root / "b").rmdir()
    (root / "b").symlink_to("a")
    capsys.readouterr()
    assert cli.main(["dupes", "--verify"]) == 0
    assert capsys.readouterr().out == ""


def test_verify_counts_a_hard_link_once_beside_a_real_copy(pair, capsys):
    os.link(pair / "one.bin", pair / "link.bin")
    cli.main(["scan", "--checksum", str(pair)])
    capsys.readouterr()
    assert cli.main(["dupes", "--verify"]) == 0
    cap = capsys.readouterr()
    assert "x2  (verified)" in cap.out and "two.bin" in cap.out
    assert "reclaimable: 4.9K" in cap.err


def test_verify_records_its_read_for_every_name_of_a_file(pair):
    """Reading one hard link moves the atime of them all."""
    os.link(pair / "one.bin", pair / "link.bin")
    cli.main(["scan", "--checksum", str(pair)])
    reads = {}
    with contextlib.closing(db.connect()) as conn:
        query.verify_group(query.dupe_groups(conn)[0], reads)
    assert len(reads) == 3
    names = {os.path.basename(p): t for p, t in reads.items()}
    assert names["one.bin"] == names["link.bin"] is not None


@pytest.mark.parametrize("kind", ["--checksum", "--full-checksum"])
def test_verify_never_opens_a_named_pipe(pair, capsys, monkeypatch, kind):
    """Opening one waits for a writer that may never come."""
    cli.main(["scan", kind, str(pair)])
    (pair / "two.bin").unlink()
    os.mkfifo(pair / "two.bin")
    real = hashing.full_hash

    def guarded(path):
        assert path.name != "two.bin", "opened the pipe"
        return real(path)
    monkeypatch.setattr(hashing, "full_hash", guarded)
    capsys.readouterr()
    assert cli.main(["dupes", "--verify"]) == 0
    assert capsys.readouterr().out == ""


def test_verify_does_not_claim_the_old_size_for_files_that_both_changed(pair, capsys):
    cli.main(["scan", "--full-checksum", str(pair)])
    for name in ("one.bin", "two.bin"):
        (pair / name).write_bytes(b"")
    capsys.readouterr()
    cli.main(["dupes", "--verify"])
    assert "reclaimable: 0B" in capsys.readouterr().err


@pytest.mark.parametrize("kind", ["--checksum", "--full-checksum"])
def test_another_machines_path_is_never_verified_here(tree, capsys, kind):
    """Its path may exist here too, as a different file."""
    (tree / "copy.txt").write_text("alpha")
    cli.main(["scan", kind, str(tree)])
    with contextlib.closing(db.connect()) as conn:
        conn.execute("UPDATE files SET host = 'elsewhere'")
        conn.commit()
    capsys.readouterr()
    assert cli.main(["dupes", "--all-hosts", "--verify"]) == 1
    cap = capsys.readouterr()
    assert "(verified)" not in cap.out and "on other machines" in cap.err
    cli.main(["dupes", "--all-hosts"])
    assert f"elsewhere:{tree}" in capsys.readouterr().out
    cli.main(["find", "--all-hosts"])
    assert f"elsewhere:{tree}" in capsys.readouterr().out
