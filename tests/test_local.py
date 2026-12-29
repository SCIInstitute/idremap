# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
import json
import os
import pwd

import pytest

from idremap.local import scan, summarize

UID = os.getuid()
pytestmark = pytest.mark.skipif(UID < 1000, reason="needs an ordinary account")
ME = pwd.getpwuid(UID).pw_name
MINE = f"old,new,name\n{UID},1200001,{ME}\n"
OTHER = "old,new,name\n30001,1200001,nobody-here\n"
DRY = ("local", "chown", "--dry-run")


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "tree"
    (root / "sub").mkdir(parents=True)
    (root / "sub/file").write_text("x")
    return root


def test_a_mode_is_required(idremap, tree):
    r = idremap("local", "chown", "--roots", tree, uid=MINE)
    assert r.returncode == 2 and "--dry-run" in r.stderr


def test_dry_run_counts_and_changes_nothing(idremap, tree):
    r = idremap(*DRY, "--roots", tree, uid=MINE)
    assert r.returncode == 1, r.stderr
    assert "3 entries would change" in r.stdout
    assert (tree / "sub/file").stat().st_uid == UID


def test_nothing_on_old_ids_is_success(idremap, tree):
    r = idremap(*DRY, "--roots", tree, uid=OTHER)
    assert r.returncode == 0 and "nothing on the old ids" in r.stdout


def test_a_map_that_was_not_given_is_said_out_loud(idremap, tree):
    assert "groups: NOT CHECKED" in idremap(*DRY, "--roots", tree, uid=OTHER).stdout


def test_an_unfinished_scan_never_says_nothing_found(idremap, tree):
    r = idremap(*DRY, "--roots", tree, tree / "nowhere", uid=OTHER)
    assert r.returncode == 2
    assert "PARTLY CHECKED" in r.stdout and "nothing on the old ids" not in r.stdout


def test_json(idremap, tree):
    r = idremap(*DRY, "--json", "--roots", tree, uid=MINE)
    out = json.loads(r.stdout)
    assert (out["complete"], out["entries"], out["inodes"]) == (True, 3, 3)


def test_file_list(idremap, tree, tmp_path):
    r = idremap(*DRY, "--roots", tree, "--list-files", tmp_path / "list", uid=MINE)
    assert r.returncode == 1, r.stderr
    assert sorted((tmp_path / "list").read_bytes().split(b"\0")) == sorted(
        [b"", bytes(tree), bytes(tree / "sub"), bytes(tree / "sub/file")])


def test_file_list_survives_strange_names(idremap, tree, tmp_path):
    strange = os.path.join(bytes(tree), b"new\nline \xff")
    try:
        open(strange, "w").close()
    except OSError:                          # some file servers only take names that are valid text
        strange = os.path.join(bytes(tree), b"new\nline")
        open(strange, "w").close()
    r = idremap(*DRY, "--roots", tree, "--list-files", tmp_path / "list", uid=MINE)
    assert r.returncode == 1, r.stderr
    assert strange in (tmp_path / "list").read_bytes().split(b"\0")


def test_an_existing_file_list_is_never_overwritten(idremap, tree, tmp_path):
    (tmp_path / "list").write_text("keep me")
    r = idremap(*DRY, "--roots", tree, "--list-files", tmp_path / "list", uid=MINE)
    assert r.returncode == 2 and (tmp_path / "list").read_text() == "keep me"


def test_only_the_named_users(idremap, tree):
    text = MINE + "30001,1200002,nobody-here\n"
    assert idremap(*DRY, "--roots", tree, "--users", "nobody-here", uid=text).returncode == 0
    assert idremap(*DRY, "--roots", tree, "--users", ME, uid=text).returncode == 1


def test_a_named_user_missing_from_the_map_is_an_error(idremap, tree):
    r = idremap(*DRY, "--roots", tree, "--users", "zed", uid=MINE)
    assert r.returncode == 2 and "zed" in r.stderr


def test_entries_too_new_for_the_age_gate_are_mentioned(idremap, tree):
    r = idremap(*DRY, "--roots", tree, "--mtime", "+90d", uid=MINE)
    assert "3 more are on old ids but too new" in r.stdout and r.returncode == 1


def test_bad_age_is_refused_before_scanning(idremap, tree):
    r = idremap(*DRY, "--roots", tree, "--mtime", "90", uid=MINE)
    assert r.returncode == 2 and "+90d" in r.stderr


@pytest.mark.parametrize("flag", ["--jobs", "--disk-jobs", "--timeout"])
def test_zero_workers_or_time_is_refused(idremap, tree, flag):
    r = idremap(*DRY, "--roots", tree, flag, "0", uid=MINE)
    assert r.returncode == 2 and flag in r.stderr


START = {"event": "start", "host": "h", "root": True}
END = {"event": "end", "complete": True}
WALKED = {"event": "walked", "path": "/", "status": "complete", "seconds": 1, "entries": 5, "errors": 0,
          "error_examples": [], "vanished": 0, "owners": {"uid": {}, "gid": {}},
          "match": {"entries": 0, "inodes": 0, "too_new": 0, "changed": 0, "uid": {}, "gid": {}}}


def test_output_without_the_last_line_is_not_complete():
    assert summarize([START, WALKED, END])["complete"] is True
    assert summarize([START, WALKED])["complete"] is False
    assert summarize([])["complete"] is False


def test_a_walker_killed_in_the_middle_of_a_line_is_not_complete(tmp_path, monkeypatch):
    walker = tmp_path / "walk.py"
    said = json.dumps(START) + '\n{"event": "wal'
    walker.write_text(f"import os\nos.write(1, {said.encode()!r})\nos.kill(os.getpid(), 9)\n")
    monkeypatch.setattr("idremap.local.WALKER", walker)
    summary = scan({})
    assert summary["complete"] is False and summary["host"] == "h" and summary["error"]


def test_an_id_left_alone_because_of_a_problem_is_not_complete():
    ignored = {"event": "ignored", "kind": "uid", "old": 30001, "problem": True}
    assert summarize([START, ignored, WALKED, END])["complete"] is False
    assert summarize([START, {**ignored, "problem": False}, WALKED, END])["complete"] is True
