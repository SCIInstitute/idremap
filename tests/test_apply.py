# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Tests that really change files, all of them in pytest's own temporary directories.

Without root a person can only give files to another group they are in, so most tests use that. The ones that need
root are skipped otherwise: sudo python3 -B -m pytest -p no:cacheprovider --basetemp /tmp/NEW tests/test_apply.py
"""
import errno
import grp
import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from idremap import walk

ROOT = os.geteuid() == 0
GID = os.getegid()
OTHERS = [30002] if ROOT else [g for g in os.getgroups() if g != GID and g >= 1000]
needs_group = pytest.mark.skipif(not OTHERS, reason="needs root or an account in two groups")
OTHER = OTHERS[0] if OTHERS else None


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "tree"
    (root / "sub").mkdir(parents=True)
    (root / "sub/file").write_text("x")
    (tmp_path / "outside").write_text("x")
    (root / "link").symlink_to(tmp_path / "outside")
    for p in (root, root / "sub", root / "sub/file", root / "link", tmp_path / "outside"):
        os.lchown(p, -1, GID)
    return root        # 4 entries: the root itself, sub, sub/file, link


@pytest.fixture
def run(tmp_path):
    etc = tmp_path / "etc"
    etc.mkdir()
    (etc / "passwd").write_text("root:x:0:0::/:\n")
    (etc / "group").write_text("daemon:x:1:\n")      # not root's: as root, the test files start in group 0

    def _run(root, **job):
        job = {"gid": {str(GID): [OTHER, "lab"]}, "etc": str(etc), "roots": [str(root)], "jobs": 3, "apply": True,
               **job}
        r = subprocess.run([sys.executable, "-I", walk.__file__], input=json.dumps(job), capture_output=True, text=True)
        assert r.stderr == "" and r.returncode == 0, r.stderr
        events = [json.loads(line) for line in r.stdout.splitlines()]
        return events, next(e for e in events if e["event"] == "walked")
    return _run


def groups(root):
    return {p.lstat().st_gid for p in [root, *root.rglob("*")]}


@needs_group
def test_everything_moves_and_a_second_run_finds_nothing(run, tree):
    events, w = run(tree)
    assert (w["status"], w["match"]["entries"], w["match"]["changed"]) == ("complete", 4, 4)
    assert events[-1]["complete"] is True and groups(tree) == {OTHER}
    assert run(tree)[1]["match"]["entries"] == 0


@needs_group
def test_the_target_of_a_symlink_is_not_touched(run, tree, tmp_path):
    run(tree)
    assert (tmp_path / "outside").stat().st_gid == GID


@needs_group
def test_without_apply_nothing_moves(run, tree):
    _, w = run(tree, apply=False)
    assert (w["match"]["entries"], w["match"]["changed"]) == (4, 0) and groups(tree) == {GID}


@needs_group
def test_setuid_and_setgid_are_put_back(run, tree):
    modes = {tree / "sub/file": 0o6755, tree / "sub": 0o2775}
    for path, mode in modes.items():
        path.chmod(mode)
    events, _ = run(tree)
    assert groups(tree) == {OTHER} and events[-1]["complete"] is True
    assert {p: p.stat().st_mode & 0o7777 for p in modes} == modes


@needs_group
def test_two_names_for_one_file_change_it_once(run, tree):
    os.link(tree / "sub/file", tree / "second")
    events, w = run(tree)
    assert w["match"]["changed"] == 4 and events[-1]["complete"] is True and groups(tree) == {OTHER}


@needs_group
def test_too_new_entries_are_left_alone(run, tree):
    _, w = run(tree, mtime="+90d")
    assert (w["match"]["too_new"], w["match"]["changed"]) == (4, 0) and groups(tree) == {GID}


@pytest.mark.skipif(ROOT, reason="root is allowed to")
def test_a_refused_change_is_an_error_and_not_complete(run, tree):
    events, w = run(tree, gid={}, uid={str(os.getuid()): [1200001, "alice"]})
    assert (w["status"], w["errors"], w["match"]["changed"]) == ("errors", 4, 0)
    assert "not changed" in w["error_examples"][0] and events[-1]["complete"] is False


@needs_group
def test_a_file_replaced_after_it_was_seen_is_left_alone(tree):
    path = tree / "sub/file"
    seen = path.lstat()
    (tree / "other").write_text("someone else's")
    os.lchown(tree / "other", -1, GID)
    os.rename(tree / "other", path)
    with pytest.raises(OSError) as e:
        walk.change(str(path), seen, None, OTHER)
    assert e.value.errno == errno.ESTALE and path.stat().st_gid == GID


@needs_group
def test_a_file_given_to_someone_else_after_it_was_seen_is_left_alone(tree):
    path = tree / "sub/file"
    seen = path.lstat()
    os.lchown(path, -1, OTHER)
    with pytest.raises(OSError):
        walk.change(str(path), seen, None, 30003)
    assert path.stat().st_gid == OTHER


@needs_group
def test_bits_that_do_not_come_back_are_reported(tree, monkeypatch):
    path = tree / "sub/file"
    path.chmod(0o4755)
    monkeypatch.setattr(os, "chmod", lambda *a, **k: None)      # as on a server that accepts it and does nothing
    changed, lost = walk.change(str(path), path.lstat(), None, OTHER)
    assert changed and "setuid" in lost


@pytest.mark.skipif(not (ROOT and shutil.which("setcap")), reason="needs root and setcap")
def test_owner_and_capabilities_as_root(run, tree):
    path = tree / "sub/file"
    os.lchown(path, 30001, 30001)
    path.chmod(0o6755)
    subprocess.run(["setcap", "cap_net_raw=ep", path], check=True)
    before = os.getxattr(path, "security.capability")
    events, w = run(tree, uid={"30001": [1200001, "alice"]}, gid={"30001": [1200002, "lab"]})
    st = path.stat()
    assert (st.st_uid, st.st_gid, st.st_mode & 0o7777) == (1200001, 1200002, 0o6755)
    assert os.getxattr(path, "security.capability") == before
    assert w["match"]["changed"] == 1 and events[-1]["complete"] is True


# ---- the command ----

def local_ids():
    return {int(line.split(":")[2]) for line in Path("/etc/group").read_text().splitlines() if line.count(":") >= 3}


needs_map = pytest.mark.skipif(ROOT or not OTHERS or GID < 1000 or bool({GID, OTHER} & local_ids()),
                               reason="needs an ordinary account in two groups that are not local to this host")
APPLY = ("local", "chown", "--apply")


@pytest.fixture
def lab():
    return f"old,new,name\n{GID},{OTHER},{grp.getgrgid(GID).gr_name}\n"


@needs_map
def test_apply_changes_and_succeeds(idremap, tree, lab):
    r = idremap(*APPLY, "--roots", tree, gid=lab)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "4 changed" in r.stdout and groups(tree) == {OTHER}


@needs_map
def test_apply_with_some_left_too_new_is_not_all_good(idremap, tree, lab):
    r = idremap(*APPLY, "--roots", tree, "--mtime", "+90d", gid=lab)
    assert r.returncode == 1 and groups(tree) == {GID}


@needs_map
def test_every_apply_leaves_its_own_record(idremap, tree, lab, tmp_path):
    for _ in range(2):
        idremap(*APPLY, "--roots", tree, "--records", tmp_path / "records", gid=lab)
    records = sorted((tmp_path / "records").iterdir())
    assert len(records) == 2
    first = [json.loads(line) for line in records[0].read_text().splitlines()]
    assert first[0]["job"]["gid"] == {str(GID): [OTHER, grp.getgrgid(GID).gr_name]}
    assert first[-1]["result"]["changed"] == 4 and first[-1]["result"]["complete"] is True


@needs_map
def test_nothing_changes_when_the_record_cannot_be_written(idremap, tree, lab, tmp_path):
    (tmp_path / "records").write_text("not a directory")
    r = idremap(*APPLY, "--roots", tree, "--records", tmp_path / "records", gid=lab)
    assert r.returncode == 2 and groups(tree) == {GID}


@needs_map
def test_a_dry_run_leaves_no_record(idremap, tree, lab, tmp_path):
    idremap("local", "chown", "--dry-run", "--roots", tree, "--records", tmp_path / "records", gid=lab)
    assert not (tmp_path / "records").exists()


def test_dry_run_and_apply_together_are_refused(idremap, tree):
    r = idremap(*APPLY, "--dry-run", "--roots", tree, uid="old,new,name\n30001,1200001,alice\n")
    assert r.returncode == 2 and "not allowed with" in r.stderr


@needs_group
@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_a_signal_waits_until_setuid_is_back(tree, number):
    file = tree / "sub/file"
    file.chmod(0o4755)
    child = os.fork()
    if not child:
        signal.signal(number, signal.SIG_DFL)
        real = os.chown

        def chown(*args):
            real(*args)
            os.kill(os.getpid(), number)
        os.chown = chown
        walk.change(str(file), os.lstat(file), None, OTHER)
        os._exit(0)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == -number
    st = file.stat()
    assert st.st_gid == OTHER and oct(st.st_mode)[-4:] == "4755"


def test_a_worker_stops_in_the_middle_of_a_big_directory(tree):
    w = walk.Walk.__new__(walk.Walk)
    w.tree, w.device, w.stop = False, os.stat(tree).st_dev, type("Stop", (), {"is_set": lambda self: True})()
    counts = walk._empty_counts()
    w._directory(str(tree), [], counts)
    assert counts["entries"] == 0
