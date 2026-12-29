# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Trees on shared storage: "idremap tree chown", and the walker with "tree" in its job."""
import json
import os
import shutil

import pytest
from test_apply import GID, OTHER, groups, needs_group, run, tree  # noqa: F401 (run and tree are fixtures)

from idremap import walk

NFS = "40 1 0:52 / {} rw - nfs4 files.example.org:/export rw\n"


@pytest.fixture
def cli(idremap, tmp_path):
    if GID == 0:
        pytest.skip("root's files are in group 0, and no map may have that")

    def _cli(*args, new=OTHER, **env):
        return idremap("tree", "chown", *args, uid=None, gid=f"old,new,name\n{GID},{new},lab\n",
                       **{"IDREMAP_VALID_OLD_GIDS": "1000-9999999", "IDREMAP_RECORDS": str(tmp_path / "records"),
                          **env})
    return _cli


def problems(events):
    return {e["path"]: e["why"] for e in events if e["event"] == "not walked" and e["problem"]}


def test_a_dry_run_counts_and_writes_nothing(cli, tree):
    before = os.stat(tree).st_mtime_ns
    r = cli("--dry-run", "--roots", tree)
    assert r.returncode == 1 and "4 entries would change" in r.stdout, r.stdout + r.stderr
    assert groups(tree) == {GID} and os.stat(tree).st_mtime_ns == before


@needs_group
def test_apply_moves_everything_and_keeps_a_record(cli, tree, tmp_path):
    before = os.stat(tree).st_mtime_ns
    r = cli("--apply", "--roots", tree)
    assert r.returncode == 0 and "4 changed" in r.stdout, r.stdout + r.stderr
    assert groups(tree) == {OTHER}
    assert os.stat(tree).st_mtime_ns == before
    assert sorted(os.listdir(tree)) == ["link", "sub"]          # the test file is gone
    [record] = (tmp_path / "records").iterdir()
    assert record.name.endswith("-tree-chown.jsonl")
    assert cli("--dry-run", "--roots", tree).returncode == 0


def test_a_mount_where_owners_cannot_be_changed(cli, tree):
    r = cli("--apply", "--roots", tree, new=54321)
    assert r.returncode == 2 and "root squash" in r.stdout and "PARTLY DONE" in r.stdout
    assert groups(tree) == {GID} and sorted(os.listdir(tree)) == ["link", "sub"]


def test_a_server_that_only_pretends_to_change_owners(tree, monkeypatch):
    monkeypatch.setattr(os, "chown", lambda *a, **k: None)
    monkeypatch.setattr(os, "fchown", lambda *a, **k: None)
    assert "gid 54321" in walk.cannot_change(str(tree), {}, {GID: 54321})
    assert sorted(os.listdir(tree)) == ["link", "sub"]


@pytest.mark.parametrize("args", [(), ("--roots", "/")])
def test_it_needs_real_trees(cli, args):
    r = cli("--dry-run", *args)
    assert r.returncode == 2 and "--roots" in r.stderr


def test_skip(cli, tree):
    r = cli("--dry-run", "--roots", tree, "--skip", tree / "sub")
    assert r.returncode == 1 and "2 entries would change" in r.stdout and "skipped as asked" in r.stdout


def test_another_filesystem_inside_is_not_complete(run, tree, tmp_path):
    info = tmp_path / "mountinfo"
    info.write_text(NFS.format(tree) + NFS.format(tree / "sub"))
    events, w = run(tree, apply=False, tree=True, mountinfo=str(info))
    assert "--roots" in problems(events)[str(tree / "sub")] and events[-1]["complete"] is False
    events, w = run(tree, apply=False, tree=True, mountinfo=str(info), skip=[str(tree / "sub")])
    assert problems(events) == {} and events[-1]["complete"] is True


def test_a_filesystem_that_appears_when_it_is_opened(tree, monkeypatch):
    # NFS mounts an export inside another one at the moment somebody looks into it.
    monkeypatch.setattr(os, "fstat", lambda fd: os.stat_result((0, 0, 1, *[0] * 7)))
    w = walk.Walk.__new__(walk.Walk)
    w.tree, w.device, w.leave_out, w.snapshots = True, os.lstat(tree).st_dev, set(), ()
    w.stop = walk.fork.Event()
    counts = walk._empty_counts()
    w._directory(str(tree / "sub"), [], counts)
    assert counts["entries"] == 0 and counts["errors"] == 1 and "another filesystem" in counts["error_examples"][0]


def test_network_storage_is_seen_as_such(run, tree, tmp_path):
    info = tmp_path / "mountinfo"
    info.write_text(NFS.format(tree))
    _, w = run(tree, apply=False, tree=True, mountinfo=str(info), jobs=None)
    assert (w["kind"], w["disks"], w["jobs"]) == ("network", ["files.example.org:/export"], 16)
    assert run(tree, apply=False, tree=True, mountinfo=str(info), jobs=None, tree_jobs=3)[1]["jobs"] == 3


@pytest.mark.parametrize("fstype, left_alone", [("nfs4", False), ("ext4", True)])
def test_local_accounts_only_matter_on_local_disks(run, tree, tmp_path, fstype, left_alone):
    info = tmp_path / "mountinfo"
    info.write_text(NFS.format(tree).replace("nfs4", fstype))
    etc = tmp_path / "etc2"
    etc.mkdir()
    (etc / "passwd").write_text(f"somebody:x:{os.getuid()}:0::/:\n")
    (etc / "group").write_text(f"somebody:x:{GID}:\n")
    events, w = run(tree, apply=False, tree=True, mountinfo=str(info), etc=str(etc),
                    uid={str(os.getuid()): [54321, "someone"]})
    assert [e["kind"] for e in events if e["event"] == "ignored"] == (["uid", "gid"] if left_alone else [])
    assert bool(w["match"]["uid"]) is bool(w["match"]["gid"]) is not left_alone


def test_snapshots_are_left_out_and_named(cli, tree):
    (tree / "sub/snaps").mkdir()        # some servers have a hidden .snapshot everywhere, so not that name
    (tree / "sub/snaps/file").write_text("x")
    # Not a real one, so it is left out, but not without a warning.
    r = cli("--dry-run", "--roots", tree, "--snapshot-dirs", "old,snaps")
    assert "4 entries would change" in r.stdout and "sub/snaps: not walked" in r.stdout
    by_root = os.geteuid() == 0              # then it does look like a real one
    assert r.returncode == (1 if by_root else 2) and ("somebody may have made it" in r.stdout) != by_root
    r = cli("--dry-run", "--roots", tree)
    assert "6 entries would change" in r.stdout


def test_no_time_limit_unless_asked(run, tree):
    assert run(tree, apply=False, tree=True, timeout=None)[1]["status"] == "complete"


def test_progress(run, tree):
    for n in range(300):
        (tree / f"d{n}").mkdir()
    events, w = run(tree, apply=False, tree=True, progress=0.001, jobs=1)
    seen = [e["entries"] for e in events if e["event"] == "progress"]
    assert seen and seen == sorted(seen) and seen[-1] <= w["entries"]


def test_settings(cli, tree, tmp_path):
    r = cli("--dry-run", "--json", "--roots", tree, IDREMAP_TREE_JOBS="2", IDREMAP_TREE_SKIP=str(tree / "sub"))
    out = json.loads(r.stdout)
    assert out["entries"] == 2 and out["complete"] is True


def test_on_another_host(cli, tree, tmp_path):
    if not shutil.which("ansible"):
        pytest.skip("needs Ansible")
    (tmp_path / "ansible.cfg").write_text("[defaults]\n")
    (tmp_path / "inventory").write_text("".join(f"{h}.example.org ansible_connection=local\n" for h in ("one", "two"))
                                        + "gone ansible_host=127.0.0.1 ansible_port=1 ansible_connection=ssh\n")
    ansible = {"ANSIBLE_CONFIG": str(tmp_path / "ansible.cfg"), "ANSIBLE_REMOTE_TMP": str(tmp_path / "remote")}
    more = ("--dry-run", "--roots", tree, "--inventory", tmp_path / "inventory", "--become", "no")
    r = cli("--host", "one.example.org", *more, **ansible)
    assert r.returncode == 1 and "4 entries would change" in r.stdout, r.stdout + r.stderr
    assert "1 host: one.example.org" in r.stderr
    r = cli("--host", "gone", *more, **ansible)
    assert r.returncode == 2 and "gone: the scan did not start" in r.stdout and "running as root" not in r.stdout
    r = cli("--host", "all", *more, **ansible)
    assert r.returncode == 2 and "one host" in r.stderr


def test_one_is_not_many(cli, tmp_path):
    (tmp_path / "small").mkdir()
    out = cli("--dry-run", "--roots", tmp_path / "small").stdout
    assert "1 entry looked at" in out and "1 entry would change" in out
