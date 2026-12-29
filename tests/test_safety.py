# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Files that must not change, runs that must stop, and places that must not look clean. From a review of 0.1.0."""
import json
import os
import signal
import subprocess
import sys
import time

import pytest
from test_apply import GID, OTHER, needs_group
from test_batch import batch  # noqa: F401 (a fixture)
from test_walk import DAY, NEW, UID, WALK, only, run, tree  # noqa: F401 (run and tree are fixtures)

from idremap import walk

ROOT = "20 1 8:1 / / rw - ext4 /dev/sda1 rw\n"


def problems(events):
    return {e["path"]: e["why"] for e in events if e["event"] == "not walked" and e["problem"]}


def complete(events):
    return events[-1]["complete"]


# ---- what to leave out ----

@pytest.mark.parametrize("shared", [True, False])
def test_a_directory_to_skip_that_does_not_exist_is_a_problem(run, tree, shared):
    typo = str(tree / "aa")
    events = run([tree], skip=[typo], tree=shared)
    assert not complete(events) and "typo" in problems(events)[typo]


@needs_group
def test_nothing_is_changed_if_a_directory_to_skip_does_not_exist(run, tree):
    events = run([tree], skip=[str(tree / "aa")], tree=True, uid={}, gid={str(GID): [OTHER, "lab"]}, apply=True)
    assert not complete(events) and {os.lstat(p).st_gid for p in (tree, tree / "a", tree / "a/file")} == {GID}


def test_on_many_hosts_not_each_of_them_needs_to_have_it(run, tree):
    events = run([tree], skip=["/scratch/nowhere"], host="web1")
    assert complete(events) and any(e.get("path") == "/scratch/nowhere" for e in events)


def test_links_above_a_root_or_a_skipped_directory_make_no_difference(run, tree, tmp_path):
    (tmp_path / "alias").symlink_to(tmp_path)
    for root, skip in ((tmp_path / "alias/tree", tree / "a"), (tree, tmp_path / "alias/tree/a")):
        events = run([root], skip=[str(skip)])
        assert complete(events) and only(events, "walked")["entries"] == 2


def test_with_an_age_directories_are_left_for_the_run_without_one(run, tree):
    # Somebody works in "a" every day, but nothing was added to it for a long time.
    old = time.time() - 200 * DAY
    for p in (tree / "a", tree / "a/b", tree / "a/b/.hidden"):
        os.utime(p, (old, old))
    m = only(run([tree], mtime="+90d"), "walked")["match"]
    assert (m["entries"], m["too_new"]) == (1, 5)


def test_looking_does_not_change_when_a_directory_was_read(run, tree):
    old = time.time() - 200 * DAY
    os.utime(tree / "a", (old, old))
    run([tree])
    assert os.stat(tree / "a").st_atime == pytest.approx(old, abs=1)


def test_container_storage_under_its_other_names():
    table = (ROOT + "30 20 8:2 / /data rw - ext4 /dev/sdb rw\n31 20 8:2 /docker /var/lib/docker rw - ext4 /dev/sdb rw\n"
             "32 20 8:2 /docker/volumes/db /srv/db rw - ext4 /dev/sdb rw\n")
    found = walk.container_storage(table, etc="/nowhere")
    assert "/data/docker" in found and "/srv/db" in found
    assert "/srv/db" not in walk.plan_mounts(table, found)[0]


def test_container_storage_that_only_a_running_container_shows():
    name, pod = "0123456789abcdef" * 4, "fedcba9876543210" * 4
    table = ROOT + (f"40 20 0:50 / /big/dock/overlay2/{name}/merged rw - overlay overlay rw,lowerdir=/big/dock/overlay2/l/X,"
                    f"upperdir=/big/dock/overlay2/{name}/diff,workdir=/big/dock/overlay2/{name}/work\n"
                    f"42 20 0:52 / /pods/overlay/{pod}/merged rw - overlay overlay rw,upperdir=/pods/overlay/{pod}/diff\n"
                    "43 20 0:53 / /mnt/mine rw - overlay overlay rw,lowerdir=/,upperdir=/home/overlay/mine/up\n"
                    "41 20 0:51 / /mnt/live rw - overlay overlay rw,lowerdir=/,upperdir=/srv/up,workdir=/srv/work\n")
    found = walk.container_storage(table, etc="/nowhere")
    assert {"/big/dock", "/pods", "/var/lib/rancher"} <= set(found) and not {"/", "/srv", "/srv/up", "/home"} & set(found)


def test_container_storage_from_the_settings_of_containerd(tmp_path):
    (tmp_path / "containerd").mkdir()
    (tmp_path / "containerd/config.toml").write_text('version = 2\nroot = "/big/containerd"\n')
    assert "/big/containerd" in walk.container_storage("", etc=str(tmp_path))


def test_ids_that_somebody_can_use_in_containers(run, tree, tmp_path):
    (tmp_path / "etc/subuid").write_text(f"bob:{NEW - 5}:10\n")
    events = run([tree])
    ignored = only(events, "ignored")
    assert ignored["problem"] and ignored["local"] == "bob" and "subuid" in ignored["why"]
    assert only(events, "walked")["match"]["entries"] == 0


# ---- links and directories that are swapped ----

def test_a_directory_swapped_for_a_link_is_not_followed(tmp_path):
    (tmp_path / "t/d").mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    (tmp_path / "t/d").rmdir()
    (tmp_path / "t/d").symlink_to(tmp_path / "outside")
    (tmp_path / "outside/deep").mkdir()
    for path in ("t/d", "t/d/deep"):
        with pytest.raises(OSError):
            os.close(walk.open_folder(str(tmp_path / path)))


@needs_group
def test_an_agent_does_not_follow_a_link_that_a_user_made(batch, tmp_path):  # noqa: F811
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside/file").write_text("x")
    (tmp_path / "volume").mkdir()
    (tmp_path / "volume/d").symlink_to(tmp_path / "outside")
    answers, err, _ = batch([tmp_path / "volume/d/file"])
    assert not answers and "is a link" in err and os.stat(tmp_path / "outside/file").st_gid == GID


def test_the_test_file_stays_in_the_directory_that_was_asked_for(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    assert "can't open" in walk.cannot_change(str(tmp_path / "link"), {}, {GID: GID})
    assert walk.cannot_change(str(tmp_path / "real"), {}, {GID: GID}) is None and not os.listdir(tmp_path / "real")


def test_a_server_that_says_yes_and_keeps_the_owner(tmp_path, monkeypatch):
    (tmp_path / "file").write_text("x")
    monkeypatch.setattr(os, "chown", lambda *a, **k: None)
    with pytest.raises(OSError, match="kept the old owner"):
        walk.change(str(tmp_path / "file"), os.lstat(tmp_path / "file"), NEW, None)


# ---- stopping ----

@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP, signal.SIGKILL])
def test_the_workers_stop_with_the_main_process(tmp_path, number):
    root = tmp_path / "many"
    for n in range(150):
        (root / str(n)).mkdir(parents=True)
        for k in range(8):
            (root / str(n) / str(k)).touch()
    job = {"uid": {str(UID): [NEW, "alice"]}, "roots": [str(root)], "jobs": 3}
    p = subprocess.Popen([sys.executable, "-I", str(WALK)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    p.stdin.write(json.dumps(job))
    p.stdin.close()
    workers = []
    while not workers and p.poll() is None:
        with open(f"/proc/{p.pid}/task/{p.pid}/children") as f:
            workers = f.read().split()
    # Hold one, so that the walk can't be over before the signal gets there.
    assert workers
    os.kill(int(workers[0]), signal.SIGSTOP)
    p.send_signal(number)
    time.sleep(0.3)
    os.kill(int(workers[0]), signal.SIGCONT)
    try:
        events = [json.loads(line) for line in p.stdout.read().splitlines()]      # ends when nobody can write any more
        p.wait(10)
        if number != signal.SIGKILL:
            assert events[-1]["event"] == "end" and not complete(events)
        until = time.time() + 5
        while time.time() < until and any(os.path.exists(f"/proc/{w}") for w in workers):
            time.sleep(0.05)
        assert not any(os.path.exists(f"/proc/{w}") for w in workers)
    finally:
        for w in workers:
            if os.path.exists(f"/proc/{w}"):
                os.kill(int(w), signal.SIGKILL)


def test_a_walk_started_with_nohup_goes_on_after_logout(tree):
    job = {"uid": {str(UID): [NEW, "alice"]}, "roots": [str(tree)], "jobs": 1}
    p = subprocess.Popen(["nohup", sys.executable, "-I", str(WALK)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True)
    time.sleep(0.3)                          # it waits for its job, and has not set up its signals yet
    p.stdin.write(json.dumps(job))
    p.stdin.close()
    line = p.stdout.readline()
    while p.poll() is None:
        p.send_signal(signal.SIGHUP)
        time.sleep(0.002)
    events = [json.loads(x) for x in [line, *p.stdout.read().splitlines()]]
    assert complete(events)


def test_a_walk_in_the_background_of_a_script_can_be_stopped(tmp_path):
    # A shell starts those with SIGINT ignored, and idremap passes on Ctrl-C with that signal.
    for n in range(300):
        (tmp_path / "many" / str(n)).mkdir(parents=True)
    job = {"uid": {str(UID): [NEW, "alice"]}, "roots": [str(tmp_path / "many")], "jobs": 1}
    p = subprocess.Popen([sys.executable, "-I", str(WALK)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                         preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN))
    p.stdin.write(json.dumps(job))
    p.stdin.close()
    workers = []
    while not workers and p.poll() is None:
        with open(f"/proc/{p.pid}/task/{p.pid}/children") as f:
            workers = f.read().split()
    os.kill(int(workers[0]), signal.SIGSTOP)
    p.send_signal(signal.SIGINT)
    time.sleep(0.3)
    os.kill(int(workers[0]), signal.SIGCONT)
    assert not complete([json.loads(x) for x in p.stdout.read().splitlines()])
    p.wait(10)


# ---- places that must not look clean ----

@pytest.mark.parametrize("kind, options", [("nfs", "defaults"), ("ext4", "noauto"), ("nfs4", "noauto,x-systemd.automount")])
def test_a_directory_whose_filesystem_is_not_mounted(run, tree, tmp_path, kind, options):
    (tmp_path / "etc/fstab").write_text(f"server:/export {tree} {kind} {options} 0 0\n")
    for shared in (True, False):
        events = run([tree / "a"], uid={"30001": [NEW, "x"]}, tree=shared)
        assert not complete(events) and "not mounted" in problems(events)[str(tree)]


def test_a_disk_below_a_local_root_is_named(run, tree, tmp_path):
    (tmp_path / "mounts").write_text(ROOT + f"30 20 8:2 / {tree}/a rw - ext4 /dev/sdb rw\n"
                                     f"31 20 0:40 / {tree}/a/b rw - nfs4 server:/x rw\n")
    events = run([tree], mountinfo=str(tmp_path / "mounts"))
    assert list(problems(events)) == [f"{tree}/a"] and not complete(events)
    assert any(e.get("path") == f"{tree}/a/b" and "nfs4" in e["why"] for e in events)


def test_a_disk_below_a_local_root_can_be_a_root_too(tree):
    assert walk.plan_roots([tree, tree / "a"], {str(tree / "a")}) == ([str(tree), str(tree / "a")], [])


def test_a_mount_is_not_a_copy_of_one_that_is_not_walked():
    table = ROOT + ("30 20 8:1 / /mnt/rootfs rw - ext4 /dev/sda1 rw\n"
                    "31 20 8:1 /srv/data /srv/data rw - ext4 /dev/sda1 rw\n")
    walked, left = walk.plan_mounts(table, [])
    assert walked == ["/", "/srv/data"] and [p for p, _, _ in left] == ["/mnt/rootfs"]


def test_a_disk_without_a_device_file_is_still_walked(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "major", lambda dev: 0)
    assert walk.find_disks(str(tmp_path), "20 1 0:30 / / rw - btrfs /dev/not-here rw\n")[1] in ("unknown", "virtual")


def test_a_host_without_disks_is_complete_and_says_so(run, tmp_path):
    (tmp_path / "mounts").write_text("20 1 0:20 / / rw - tmpfs tmpfs rw\n30 20 0:40 / /home rw - nfs4 server:/home rw\n")
    events = run([], mountinfo=str(tmp_path / "mounts"))
    assert complete(events) and any("no disks of its own" in e.get("why", "") for e in events)


def test_a_host_where_nothing_was_found_is_not_complete(run, tmp_path):
    (tmp_path / "mounts").write_text("20 1 0:20 / /proc rw - proc proc rw\n")
    events = run([], mountinfo=str(tmp_path / "mounts"))
    assert not complete(events) and problems(events)


def test_a_directory_that_goes_away_is_counted(tmp_path):
    counts = walk._empty_counts()
    w = walk.Walk.__new__(walk.Walk)
    w._directory(str(tmp_path / "gone"), [], counts)
    assert counts["vanished_folders"] == 1 and counts["vanished"] == 0


def test_what_looks_like_snapshots_and_isn_t():
    class St:
        def __init__(self, dev, uid, ino):
            self.st_dev, self.st_uid, self.st_ino = dev, uid, ino
    above = St(1, 30001, 10)
    assert walk.real_snapshots(St(2, 30001, 11), above, True)           # another filesystem
    assert walk.real_snapshots(St(1, 0, 11), above, True)
    assert walk.real_snapshots(St(1, 30001, 10), above, True)           # as VAST shows them
    assert walk.real_snapshots(St(1, 30001, 11), above, False)
    assert not walk.real_snapshots(St(1, 30001, 11), above, True)


def test_programs_that_run_as_their_owner_are_named(run, tree):
    os.chmod(tree / "a/file", 0o4755)
    m = only(run([tree]), "walked")["match"]
    assert m["special"] == 1 and m["special_examples"] == [str(tree / "a/file")]


# ---- Starfish jobs ----

@needs_group
def test_an_entry_that_was_read_since_the_scan_is_not_called_done(batch, tree):  # noqa: F811
    answers, err, _ = batch([tree / "a/file"], mtime="+90d")
    assert not answers and "left because of its age" in err and os.stat(tree / "a/file").st_gid == GID


def test_paths_of_a_volume_that_is_not_mounted_are_not_called_gone(batch):  # noqa: F811
    answers, err, _ = batch(["/not-mounted-here/home/alice/file"])
    assert not answers and "Is the volume mounted" in err
