# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from idremap import walk

WALK = Path(walk.__file__)
UID, GID = os.getuid(), os.getgid()
NEW = 1200001
DAY = 86400


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "tree"
    (root / "a/b").mkdir(parents=True)
    (root / "a/file").write_text("x")
    (root / "a/b/.hidden").write_text("x")
    (root / "link").symlink_to("/etc/passwd")
    return root        # 6 entries: the root itself, a, a/b, a/file, a/b/.hidden, link


@pytest.fixture
def run(tmp_path):
    """Run the walker the way it runs on a remote host: alone, with the job on stdin."""
    etc = tmp_path / "etc"
    etc.mkdir()

    def _run(roots, passwd="root:x:0:0::/:\n", group="root:x:0:\n", **job):
        (etc / "passwd").write_text(passwd)
        (etc / "group").write_text(group)
        job = {"uid": {str(UID): [NEW, "alice"]}, "etc": str(etc), "roots": [str(r) for r in roots], "jobs": 3, **job}
        r = subprocess.run([sys.executable, "-I", str(WALK)], input=json.dumps(job), capture_output=True, text=True)
        assert r.stderr == "" and r.returncode == 0, r.stderr
        return [json.loads(line) for line in r.stdout.splitlines()]
    return _run


def only(events, kind):
    found = [e for e in events if e["event"] == kind]
    assert len(found) == 1, events
    return found[0]


def test_counts_everything_including_the_root_hidden_files_and_links(run, tree):
    events = run([tree])
    w = only(events, "walked")
    assert (w["status"], w["entries"], w["match"]["entries"]) == ("complete", 6, 6)
    assert w["match"]["uid"] == {str(UID): 6}
    assert events[-1]["event"] == "end" and events[-1]["complete"] is True and events[-1]["seconds"] >= 0


def test_does_not_follow_symlinks(run, tmp_path):
    root = tmp_path / "t"
    root.mkdir()
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside/file").write_text("x")
    (root / "link").symlink_to(tmp_path / "outside")
    assert only(run([root]), "walked")["entries"] == 2


def test_reports_every_owner_not_only_the_ones_in_the_map(run, tree):
    w = only(run([tree], uid={"30001": [NEW, "alice"]}), "walked")
    assert w["match"]["entries"] == 0
    assert w["owners"]["uid"] == {str(UID): 6}


def test_an_entry_matching_on_both_ids_is_one_entry(run, tree):
    m = only(run([tree], gid={str(GID): [NEW, "lab"]}), "walked")["match"]
    assert m["entries"] == 6 and m["uid"] == {str(UID): 6} and sum(m["gid"].values()) == 6


def test_hard_links_are_many_entries_but_one_inode(run, tree):
    for n in range(3):
        os.link(tree / "a/file", tree / f"a/b/copy{n}")
    m = only(run([tree]), "walked")["match"]
    assert (m["entries"], m["inodes"]) == (9, 6)


def test_age_gate_skips_new_entries_but_still_looks_inside_new_directories(run, tree):
    old = time.time() - 100 * DAY
    os.utime(tree / "a/b/.hidden", (old, old))
    events = run([tree], mtime="+90d", list=True)
    m = only(events, "walked")["match"]
    assert (m["entries"], m["too_new"]) == (1, 5)
    assert only(events, "file")["path"] == str(tree / "a/b/.hidden")


def test_both_age_gates_must_agree(run, tree):
    old = time.time() - 100 * DAY
    os.utime(tree / "a/file", (time.time(), old))       # read just now, written long ago
    assert only(run([tree], mtime="+90d", atime="+90d"), "walked")["match"]["entries"] == 0


@pytest.mark.parametrize("bad", ["90d", "90", "+90h", "+", "old"])
def test_age_needs_a_sign_and_days(bad):
    with pytest.raises(ValueError):
        walk.parse_age(bad)


def test_unreadable_directory_makes_the_walk_incomplete(run, tree):
    if UID == 0:
        pytest.skip("root can read everything")
    (tree / "a/b").chmod(0)
    try:
        events = run([tree])
    finally:
        (tree / "a/b").chmod(0o755)
    w = only(events, "walked")
    assert w["status"] == "errors" and w["errors"] == 1 and "a/b" in w["error_examples"][0]
    assert events[-1]["complete"] is False


def test_running_out_of_time_is_not_complete(run, tree):
    events = run([tree], timeout=0)
    assert only(events, "walked")["status"] == "timed out"
    assert events[-1]["complete"] is False


def test_a_root_that_does_not_exist_is_not_complete(run, tmp_path):
    events = run([tmp_path / "nowhere"])
    assert "nowhere" in only(events, "not walked")["path"]
    assert events[-1]["complete"] is False


def test_skipped_directories_are_reported_and_left_alone(run, tree):
    events = run([tree], skip=[str(tree / "a/b")])
    assert only(events, "walked")["entries"] == 4
    assert only(events, "not walked") == {"event": "not walked", "path": str(tree / "a/b"),
                                          "why": "skipped as asked", "problem": False}


def test_a_different_local_account_on_the_old_id_is_left_alone(run, tree):
    events = run([tree], passwd=f"minio:x:{UID}:1::/:\n")
    i = only(events, "ignored")
    assert (i["old"], i["local"], i["problem"]) == (UID, "minio", False)
    assert only(events, "walked")["match"]["entries"] == 0


def test_the_same_local_account_is_migrated(run, tree):
    assert only(run([tree], passwd=f"alice:x:{UID}:1::/:\n"), "walked")["match"]["entries"] == 6


def test_a_local_line_without_a_name_is_left_alone_and_flagged(run, tree):
    i = only(run([tree], passwd=f":x:{UID}:1::/:\n"), "ignored")
    assert i["problem"] is True and "no name" in i["why"]


def test_a_different_local_account_on_the_new_id_is_refused(run, tree):
    i = only(run([tree], passwd=f"backup:x:{NEW}:1::/:\n"), "ignored")
    assert i["problem"] is True and "new id" in i["why"]


def test_unreadable_local_accounts_stop_the_walk(tmp_path, tree):
    job = {"uid": {str(UID): [NEW, "alice"]}, "etc": str(tmp_path / "none"), "roots": [str(tree)]}
    r = subprocess.run([sys.executable, "-I", str(WALK)], input=json.dumps(job), capture_output=True, text=True)
    assert r.returncode != 0 and '"end"' not in r.stdout


MOUNTS = """\
22 1 8:2 / / rw - ext4 /dev/sda2 rw
23 22 0:5 / /proc rw - proc proc rw
24 22 0:6 / /dev/shm rw - tmpfs tmpfs rw
25 22 8:3 / /var rw - xfs /dev/sda3 rw
26 22 8:17 / /scratch\\040one rw - ext4 /dev/sdb1 rw
27 22 8:17 /home /home rw - ext4 /dev/sdb1 rw
28 22 0:40 / /shared rw - nfs4 server:/x rw
29 22 8:1 / /boot/efi rw - vfat /dev/sda1 rw
30 22 0:50 / /odd rw - newfs /dev/sdz rw
31 25 0:60 / /var/lib/docker/overlay2/x/merged rw - overlay overlay rw
32 25 8:33 / /var/lib/docker/volumes rw - ext4 /dev/sdc1 rw
33 22 0:70 / /ro shared:5 ro - btrfs /dev/sdd rw
"""


def test_which_mounts_are_walked():
    walked, left = walk.plan_mounts(MOUNTS, ["/var/lib/docker"])
    assert walked == ["/", "/var", "/scratch one", "/ro"]
    why = {path: (reason, problem) for path, reason, problem in left}
    assert "same files as /scratch one" in why["/home"][0]
    assert why["/shared"] == ("network filesystem (nfs4)", False)
    assert why["/boot/efi"] == ("no owners on this filesystem (vfat)", False)
    assert why["/odd"][1] is True and "newfs" in why["/odd"][0]
    assert why["/var/lib/docker/volumes"] == ("container storage", False)
    assert "/proc" not in why and why["/dev/shm"] == ("kept in memory (tmpfs)", False)


def test_a_directory_mounted_onto_itself_is_walked():
    # As batch systems do for each job. The walk of / stops at every mount, so nothing else would look in there.
    mounts = ("30 1 8:1 / / rw - ext4 /dev/sda1 rw\n"
              "31 30 8:1 /jobs/7 /jobs/7 rw - ext4 /dev/sda1 rw\n"
              "32 30 8:1 /srv/data /export rw - ext4 /dev/sda1 rw\n")
    walked, left = walk.plan_mounts(mounts, [])
    assert walked == ["/", "/jobs/7"]
    assert [(path, why) for path, why, _ in left] == [("/export", "same files as /")]


def test_a_bind_mount_whose_original_is_covered_is_walked():
    mounts = ("30 1 8:1 / / rw - ext4 /dev/sda1 rw\n"
              "31 30 8:2 / /srv rw - ext4 /dev/sda2 rw\n"
              "32 30 8:1 /srv/data /export rw - ext4 /dev/sda1 rw\n")
    assert walk.plan_mounts(mounts, [])[0] == ["/", "/srv", "/export"]


def test_workers_are_never_started_next_to_a_thread(tree):
    # A process copied while another thread holds a lock can hang forever. Python warns about it.
    (tree / "z").mkdir()
    job = {"roots": [str(tree / "a"), str(tree / "z")], "jobs": 3, "disk_jobs": 3}
    r = subprocess.run([sys.executable, "-W", "always::DeprecationWarning", str(WALK)], input=json.dumps(job),
                       capture_output=True, text=True)
    assert r.stderr == "" and json.loads(r.stdout.splitlines()[-1])["complete"] is True


def test_a_mount_that_goes_away_before_its_turn_does_not_stop_the_rest(monkeypatch, capsys, tmp_path):
    (tmp_path / "stays").mkdir()
    gone, stays = str(tmp_path / "gone"), str(tmp_path / "stays")
    monkeypatch.setattr(walk, "plan_mounts", lambda *_: ([gone, stays], []))
    monkeypatch.setattr(walk, "set_priority", lambda job: None)
    for name in ("passwd", "group"):
        (tmp_path / name).write_text("")
    job = {"jobs": 1, "disk_jobs": 1, "etc": str(tmp_path)}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(job)))
    walk.main()
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert only(events, "walked")["path"] == stays and events[-1]["complete"] is True
    assert [e["problem"] for e in events if e["event"] == "not walked" and e["path"] == gone] == [False]


FSTAB = """\
# a comment
UUID=1 / ext4 defaults 0 1
UUID=2 /data xfs defaults 0 2
UUID=3 /with\\040space ext4 defaults,nofail 0 2
UUID=4 /usb ext4 noauto,user 0 0
UUID=5 /stick auto defaults 0 0
UUID=6 none swap sw 0 0
server:/x /shared nfs defaults 0 0
/data/a /a none bind 0 0
UUID=7 /waiting/ ext4 x-systemd.automount 0 0
"""


def test_local_disks_that_should_be_mounted_and_are_not():
    mounts = "30 1 8:1 / / rw - ext4 /dev/sda1 rw\n31 30 0:9 / /waiting rw - autofs systemd-1 rw\n"
    missing = walk.missing_mounts(FSTAB, mounts)
    assert {path: problem for path, _, problem in missing} == {
        "/data": True, "/with space": True, "/usb": False, "/stick": True, "/waiting": True,
        "/a": True}                          # a bind mount of something that isn't there either
    everything = mounts + "32 30 8:2 / /data rw - xfs /dev/sdb1 rw\n"
    assert "/data" not in [path for path, _, _ in walk.missing_mounts(FSTAB, everything)]


@pytest.fixture
def lost_disk(run, tree, tmp_path):
    (tmp_path / "etc/fstab").write_text(f"UUID=2 {tree}/a xfs defaults 0 2\n")
    return tree


def test_a_missing_disk_makes_the_scan_incomplete(run, lost_disk):
    for root in (lost_disk, lost_disk / "a", lost_disk / "a/b"):
        events = run([root])
        left = only(events, "not walked")
        assert left["path"] == str(lost_disk / "a") and "fstab" in left["why"] and left["problem"] is True
        assert events[-1]["complete"] is False


def test_a_missing_disk_elsewhere_does_not_matter(run, lost_disk, tmp_path):
    (tmp_path / "other").mkdir()
    assert run([tmp_path / "other"])[-1]["complete"] is True


def test_a_missing_disk_can_be_skipped(run, lost_disk):
    events = run([lost_disk], skip=[str(lost_disk / "a")])
    assert only(events, "not walked")["why"] == "skipped as asked" and events[-1]["complete"] is True


def test_all_missing_disks_can_be_skipped_and_are_still_named(run, lost_disk):
    events = run([lost_disk], skip_missing_disks=True)
    left = only(events, "not walked")
    assert (left["path"], left["problem"]) == (str(lost_disk / "a"), False)
    assert left["why"] == "in /etc/fstab but not mounted, skipped as asked" and events[-1]["complete"] is True


def test_a_missing_disk_asked_for_by_name_is_never_skipped(run, lost_disk):
    # What is left there is an empty directory. Calling that clean would be wrong.
    for root in (lost_disk / "a", lost_disk / "a/b"):
        events = run([root], skip_missing_disks=True)
        assert only(events, "not walked")["problem"] is True and events[-1]["complete"] is False


def test_overlapping_roots_are_refused(run, tree):
    events = run([tree, tree / "a"])
    assert "inside" in only(events, "not walked")["why"] and events[-1]["complete"] is False


def look_into(tree, monkeypatch, mounted=None, back=False):
    """_directory() on `tree`, in which `a` seems to be on another device. (counts, directories to walk next)"""
    root, sub, real = str(tree), str(tree / "a"), os.lstat(tree / "a")
    w = walk.Walk.__new__(walk.Walk)
    w.tree, w.apply, w.acl, w.list_matches, w.leave_out, w.snapshots = False, False, False, False, set(), ()
    w.device, w.rules, w.stop = real.st_dev, walk.Rules({}, {}), walk.fork.Event()

    class Entry:
        name, path = "a", sub

        def stat(self, follow_symlinks):
            return os.stat_result((real.st_mode, 256, real.st_dev + 1, *real[3:]))

    class Listing(list):
        __enter__, __exit__ = lambda self: self, lambda self, *_: None
    monkeypatch.setattr(os, "scandir", lambda _: Listing([Entry()]))
    if not back:
        monkeypatch.setattr(os, "lstat", lambda _: Entry().stat(False))
    line = f"9 1 0:99 / {sub} rw - {mounted} x rw\n" if mounted else ""
    monkeypatch.setattr(walk, "mounts_now", lambda: "1 0 8:1 / / rw - ext4 /dev/sda1 rw\n" + line)
    counts, stack = walk._empty_counts(), []
    w._directory(root, stack, counts)
    return counts, stack


def test_a_btrfs_subvolume_that_is_not_mounted_is_not_left_out_silently(tree, monkeypatch):
    counts, stack = look_into(tree, monkeypatch)
    assert counts["errors"] == 1 and stack == [] and counts["entries"] == 0
    assert "subvolume" in counts["error_examples"][0] and "--roots" in counts["error_examples"][0]


def test_a_disk_mounted_during_the_walk_is_not_left_out_silently(tree, monkeypatch):
    counts, stack = look_into(tree, monkeypatch, "ext4")
    assert counts["errors"] == 1 and stack == [] and "mounted while" in counts["error_examples"][0]


def test_a_container_that_starts_during_the_walk_is_no_problem(tree, monkeypatch, capsys):
    counts, stack = look_into(tree, monkeypatch, "overlay")
    assert counts["errors"] == 0 and stack == []
    [told] = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert told["path"] == str(tree / "a") and told["problem"] is False and "overlay" in told["why"]


def test_a_mount_that_is_gone_again_is_walked_as_usual(tree, monkeypatch):
    counts, stack = look_into(tree, monkeypatch, back=True)
    assert counts["errors"] == 0 and counts["entries"] == 1 and stack == [str(tree / "a")]


def test_very_many_hard_links_are_not_all_remembered(tree, monkeypatch):
    # Backups made of hard links can have tens of millions, and every worker would keep them all in memory.
    monkeypatch.setattr(walk, "MANY_LINKS", 2)
    w = walk.Walk.__new__(walk.Walk)
    w.rules, w.acl, w.apply, w.list_matches = walk.Rules({UID: NEW}, {}), False, False, False
    counts = walk._empty_counts()
    for n in range(4):
        (tree / f"f{n}").write_text("x")
        os.link(tree / f"f{n}", tree / f"g{n}")
        for name in (f"f{n}", f"g{n}"):
            w._look(str(tree / name), os.lstat(tree / name), counts)
    m = counts["match"]
    assert (m["entries"], m["links"], len(m["linked"]), m["links_not_compared"]) == (8, 8, 2, 4)
