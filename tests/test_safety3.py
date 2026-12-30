# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""From the second review of 0.1.0. test_safety.py and test_safety2.py are from the first one."""
import json
import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest
from test_apply import GID, OTHER, needs_group  # noqa: F401
from test_containers import ANN
from test_safety import ROOT, complete, problems
from test_safety2 import place, run_jobs
from test_sf_apply import apply, commands  # noqa: F401 (apply is a fixture)
from test_ssh import ssh  # noqa: F401 (a fixture)
from test_starfish import entry, sf  # noqa: F401 (sf is a fixture)
from test_walk import DAY, NEW, WALK, only, run, tree  # noqa: F401 (run and tree are fixtures)

from idremap import cli, containers, verify, walk
from idremap.local import scan

UIDS = "old,new,name\n30001,70001,alice\n"
on_host_disk = pytest.mark.skipif(os.stat("/").st_dev != os.stat(os.environ.get("TMPDIR", "/tmp")).st_dev,
                                  reason="the temporary directory is not on the disk of /")


# ---- walks ----

def test_a_disk_mounted_on_a_directory_before_it_was_opened(tree):  # noqa: F811
    w = walk.Walk.__new__(walk.Walk)
    w.tree, w.device, w.stop = False, -1, None
    looked, counts = [], walk._empty_counts()
    w._entry = lambda *a: looked.append(a)
    w.enough = lambda: False
    w._directory(str(tree), [], counts)
    assert not looked and counts["errors"] == 1


@pytest.mark.parametrize("kind", ["none", "ext4", "bind"])
def test_a_bind_mount_that_is_not_mounted(run, tree, tmp_path, kind):  # noqa: F811
    source = tmp_path / "source"
    (tmp_path / "etc/fstab").write_text(f"{source} {tree}/a {kind} defaults,bind 0 0\nnone none swap sw 0 0\n")
    for root in (tree, tree / "a/b"):
        for shared in (True, False):
            events = run([root], tree=shared)
            assert not complete(events) and "not mounted" in problems(events)[f"{tree}/a"]


def test_a_bind_mount_only_hides_files_if_its_source_is_missing(tmp_path):
    fstab = f"{tmp_path}/source /srv/www none rbind 0 0\n"
    assert [p for _, _, p in walk.missing_mounts(fstab, ROOT)] == [True]
    (tmp_path / "source").mkdir()                # those files are found there
    assert [(path, p) for path, _, p in walk.missing_mounts(fstab, ROOT)] == [("/srv/www", False)]


def test_skipping_one_name_of_a_filesystem_does_not_skip_the_other():
    table = ROOT + "30 20 8:2 / /backup rw - ext4 /dev/sdb rw\n31 20 8:2 / /data rw - ext4 /dev/sdb rw\n"
    assert walk.plan_mounts(table, [])[0] == ["/", "/backup"]
    assert walk.plan_mounts(table, [], ["/backup"])[0] == ["/", "/data"]
    below = ROOT + "30 20 8:2 / /disk rw - ext4 /dev/sdb rw\n31 20 8:2 /lab /lab rw - ext4 /dev/sdb rw\n"
    assert walk.plan_mounts(below, [])[0] == ["/", "/disk"]
    assert walk.plan_mounts(below, [], ["/disk/lab"])[0] == ["/", "/disk", "/lab"]


def test_the_plan_of_a_host_knows_what_to_skip(run, tmp_path):  # noqa: F811
    for name in ("backup", "data"):
        (tmp_path / name).mkdir()
    (tmp_path / "mounts").write_text("".join(f"3{n} 20 8:2 / {tmp_path}/{name} rw - ext4 /dev/sdb rw\n"
                                             for n, name in enumerate(("backup", "data"))))
    events = run([], mountinfo=str(tmp_path / "mounts"), skip=[f"{tmp_path}/backup"])
    assert only(events, "walked")["path"] == f"{tmp_path}/data" and complete(events)


def test_a_skip_for_another_host_does_not_count_here(tmp_path):
    job = {"roots": [str(tmp_path)], "uid": {"30001": [70001, "x"]}, "host": "web1"}
    assert scan({**job, "skip": ["web2:/no/such/place", "/no/such/place"]})["complete"]


def test_a_worker_with_much_to_say_ends_when_nobody_listens(tmp_path):
    code = textwrap.dedent("""
        import os, signal, sys, time
        from idremap import walk
        empty = walk._empty_counts
        walk._empty_counts = lambda: {**empty(), "much": "x" * 5_000_000}
        w = walk.Walk(sys.argv[1], walk.Rules({}, {}, None, None), set(), 1, 60, False, False, False, (), False)
        print(w.workers[0].pid, flush=True)
        time.sleep(0.5)
        if sys.argv[2] == "sending":
            w.stop.set()
            time.sleep(0.5)
        os.kill(os.getpid(), signal.SIGKILL)
        """)
    for when in ("before", "sending"):
        r = subprocess.Popen([sys.executable, "-c", code, str(tmp_path), when], stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "PYTHONPATH": str(WALK.parent.parent)})
        worker = int(r.stdout.readline())
        r.wait(20)
        until = time.time() + 5
        while time.time() < until and os.path.exists(f"/proc/{worker}"):
            time.sleep(0.05)
        still = os.path.exists(f"/proc/{worker}")
        if still:
            os.kill(worker, signal.SIGKILL)
        assert not still, when


# ---- Starfish jobs ----

@needs_group
def test_a_file_that_is_too_new_does_not_stop_the_rest(apply, tree, tmp_path):  # noqa: F811
    old, entries = time.time() - 200 * DAY, []
    for n in range(150):
        (tree / f"f{n:03}").write_text("x")
        os.utime(tree / f"f{n:03}", (old, old))
        entries.append(entry(f"f{n:03}", gid=GID, mtime=old))
    os.utime(tree / "f000")                      # changed since the scan
    r = apply("--mtime", "+90d", entries=entries)
    assert r.returncode == 1 and len(commands(tmp_path, "job", "start")) == 2, r.stdout
    assert "PROBLEM" not in r.stdout and "  1 left because of its age" in r.stdout and "149 done of 150" in r.stdout
    assert [os.stat(tree / f"f{n:03}").st_gid for n in (0, 1, 149)] == [GID, OTHER, OTHER]


@needs_group
def test_only_files_that_are_too_new(apply, tree):  # noqa: F811
    r = apply("--mtime", "+90d", entries=[entry("a/file", gid=GID, mtime=5)])
    assert r.returncode == 1 and "PROBLEM" not in r.stdout and "1 left because of its age" in r.stdout, r.stdout


def judge(*answers, poll=1, **errors):
    """What idremap makes of a job with 15 failed entries, if Starfish gives these lines of the log, one list each time
    it is asked. The last list stays."""
    from idremap.config import Config
    from idremap.jobs import Jobs
    asked = []

    class Sf:
        host = None

        def ask_list(self, *_):
            asked.append(1)
            return [{"error_message": line} for line in answers[min(len(asked), len(answers)) - 1]]
    jobs = Jobs(Sf(), Config(agent_dir="/agent", poll=poll), "run", lambda *_: None)
    counts = {"fs_entries_total": 150, "fs_entries_done": 135, "fs_entries_failed": 15, "fs_entries_error_stats": errors}
    return jobs._result("n", {"id": 1}, {"name": "done", "is_successful": True}, counts), len(asked)


NO_ANSWER = "Command did not return result for 15 paths (limited: to 10): ['/data/f1', '/data/f2']; "
LEFT = [f"idremap: 15 {walk.TOO_NEW}", f"idremap: {walk.TOO_NEW}: /data/f1"]


def test_the_log_of_an_agent_can_come_after_the_end_of_the_job():
    # Seen with Starfish 6.7: each entry is tried twice, and the lines of one agent came some seconds later.
    result, asked = judge([NO_ANSWER], [NO_ANSWER, NO_ANSWER, *LEFT], [NO_ANSWER, NO_ANSWER, *LEFT, *LEFT], no_output=30)
    assert (result["ok"], result["refused"], result["too_new"], result["failed"], asked) == (True, False, 15, 0, 3)


def test_a_log_that_never_comes_is_a_refusal(monkeypatch):
    monkeypatch.setattr("idremap.jobs.LOG_WAIT", 2)
    began = time.time()
    result, asked = judge([NO_ANSWER, NO_ANSWER, *LEFT], no_output=30)
    assert result["refused"] and not result["ok"] and result["too_new"] == 0 and asked > 1 and time.time() - began < 10


def test_a_real_refusal_is_known_without_waiting():
    lines = ["idremap: 15 Disk quota exceeded", "idremap: Disk quota exceeded: /data/f1"]
    result, asked = judge([NO_ANSWER, NO_ANSWER, *lines, *lines], no_output=30)
    assert result["refused"] and asked == 1 and "over quota" in " ".join(result["problems"])
    assert judge(["path=\"/data/f1\" pre-verification: file mtime changed from 1 to 2"], db_entry_out_of_sync=30)[1] == 1


def test_too_new_next_to_a_real_refusal_still_stops():
    lines = [f"idremap: 7 {walk.TOO_NEW}", "idremap: 8 Operation not permitted", "idremap: Operation not permitted: /data/x"]
    result, asked = judge([*lines, *lines], no_output=30)
    assert result["refused"] and not result["ok"] and not result["too_new"] and asked == 1


@needs_group
def test_several_files_that_are_too_new(apply, tree):  # noqa: F811
    for name in ("one", "two"):
        (tree / name).write_text("x")
    r = apply("--mtime", "+90d", entries=[entry(name, gid=GID, mtime=5) for name in ("one", "two")])
    assert r.returncode == 1 and "  2 left because of their age" in r.stdout, r.stdout


def test_left_files_of_the_small_job_count_once():
    _, r = run_jobs({"done": 5}, {"done": 90, "too_new": 10}, {"done": 600, "too_new": 10})
    assert r["too_new"] == 10 and r["complete"]


# ---- verify, records and settings ----

@on_host_disk
def test_a_tree_on_the_disk_of_the_host_itself_is_not_clean(idremap, tmp_path):
    (tmp_path / "storage").mkdir()
    look = ("verify", "run", "--trees", tmp_path / "storage")
    r = idremap(*look, uid=UIDS)
    assert r.returncode == 2 and "NOT CHECKED" in r.stdout and "Is the shared storage mounted?" in r.stdout
    assert idremap("verify", "status", "--days", "1", uid=UIDS).returncode != 0
    r = idremap(*look, "--local-trees", f"{tmp_path}/storage/", uid=UIDS)
    assert r.returncode == 0 and "Is the shared storage" not in r.stdout, r.stdout
    assert idremap(*look, "--local-trees", tmp_path / "other", uid=UIDS).returncode == 2


@on_host_disk
def test_the_dry_run_says_that_a_tree_is_on_the_disk_of_the_host(idremap, tmp_path):
    (tmp_path / "storage").mkdir()
    r = idremap("tree", "chown", "--dry-run", "--roots", tmp_path / "storage", uid=UIDS)
    assert "Is the shared storage mounted?" in r.stdout


def test_a_pass_that_failed_makes_every_host_incomplete():
    places = {}
    cli._add_places(places, {"host a": place("clean"), "host b": place("found", entries=3, complete=True)})
    cli._add_places(places, {"hosts": place("not known", problems=["no inventory"])})
    assert not places["host b"]["complete"] and places["host b"]["problems"] == ["no inventory"]
    cli._add_places(places, {"tree /x": place("clean")})
    assert places["host b"]["problems"] == ["no inventory"]


@pytest.fixture
def as_root(monkeypatch, tmp_path):
    tmp_path.chmod(0o755)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_UID", str(os.getuid()))


@pytest.mark.parametrize("mode, why", [(0o775, "others can write"), (0o777, "others can write"), (0o755, None)])
@pytest.mark.parametrize("where", ["above", "above/records", "above/new/records"])
def test_a_records_directory_that_others_could_replace(as_root, tmp_path, mode, why, where):
    (tmp_path / "above").mkdir()
    if where == "above/records":
        (tmp_path / where).mkdir()
    folder = tmp_path / ("above/records" if where == "above" else where)
    (tmp_path / ("above/records" if where == "above/records" else "above")).chmod(mode)
    if why:
        with pytest.raises(cli.Stop, match=why):
            cli._records(str(folder))
    else:
        cli._records(str(folder))


def test_a_records_directory_that_is_a_link(as_root, tmp_path):
    (tmp_path / "real").mkdir(mode=0o755)
    (tmp_path / "records").symlink_to(tmp_path / "real")
    with pytest.raises(cli.Stop, match="link"):
        cli._records(str(tmp_path / "records"))
    (tmp_path / "open").mkdir()
    (tmp_path / "open").chmod(0o777)
    (tmp_path / "open/home").symlink_to(tmp_path / "real")          # anybody can point it somewhere else
    with pytest.raises(cli.Stop, match="others can write"):
        cli._records(str(tmp_path / "open/home/records"))


def test_a_deleted_directory_of_a_list_from_a_local_disk(idremap, tmp_path, monkeypatch):
    monkeypatch.setattr(walk, "HOST_DISK", str(tmp_path))
    verify._place.cache_clear()
    (tmp_path / "kept").touch()
    (tmp_path / "list").write_bytes(f"{tmp_path}/kept\0{tmp_path}/deleted/file\0".encode())
    assert verify.look_at_paths(tmp_path / "list", {"uid": set()})["not_there"]
    found = verify.look_at_paths(tmp_path / "list", {"uid": set()}, local=True)
    assert not found["not_there"] and found["gone"] == 1
    assert idremap("verify", "paths", "--local", "--list", tmp_path / "list", uid=UIDS).returncode == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list everything")
def test_a_directory_that_cannot_be_listed_is_no_crash(tmp_path, monkeypatch):
    monkeypatch.setattr(walk, "HOST_DISK", str(tmp_path))
    (tmp_path / "closed").mkdir()
    (tmp_path / "closed").chmod(0o311)
    try:
        assert walk.not_mounted(f"{tmp_path}/closed/lab/file") == f"{tmp_path}/closed"
    finally:
        (tmp_path / "closed").chmod(0o755)


@needs_group
def test_a_skip_that_no_host_has_stops_before_anything_changes(ssh, idremap, tmp_path):  # noqa: F811
    (tmp_path / "tree/keep").mkdir()

    def change(*args):
        return idremap("local", "chown", "--apply", "--via", "ssh", "--become", "no", "--roots", tmp_path / "tree",
                       "--records", tmp_path / "rec", *args, gid=f"old,new,name\n{GID},{OTHER},lab\n",
                       PATH=f"{tmp_path}/bin:{os.environ['PATH']}", IDREMAP_VALID_OLD_GIDS="1-9999999",
                       IDREMAP_VALID_NEW_GIDS="1-9999999")
    typo = f"{tmp_path}/tree/kep"
    r = change("--hosts", "web1,web2", "--skip", typo)
    assert r.returncode == 2 and typo in r.stderr and "nothing was changed" in r.stderr, r.stdout + r.stderr
    assert os.stat(tmp_path / "tree").st_gid == GID and not (tmp_path / "rec").exists()
    r = change("--hosts", "web1", "--skip", f"{tmp_path}/tree/keep")
    assert r.returncode == 0, r.stdout + r.stderr
    assert [os.stat(tmp_path / p).st_gid for p in ("tree", "tree/keep")] == [OTHER, GID]


# ---- containers ----

def look(path, capsys):
    files = containers.Files(containers.Wanted({"uid": {str(ANN): "ann"}}))
    files.look(str(path))
    return files, [json.loads(line) for line in capsys.readouterr().out.splitlines()]


@pytest.mark.parametrize("size", ["LONG", "BIGGEST"])
def test_what_is_too_long_to_look_at_is_not_checked(tmp_path, capsys, monkeypatch, size):
    monkeypatch.setattr(containers, size, 100)
    (tmp_path / "compose.yml").write_text(f'{{"x": "{"y" * 200}", "user": "{ANN}"}}\n')
    files, events = look(tmp_path / "compose.yml", capsys)
    assert not files.complete and any(e["event"] == "not checked" and e["problem"] for e in events)


def test_a_device_is_never_opened(tmp_path, capsys, monkeypatch):
    (tmp_path / "compose.yml").write_text(f"user: {ANN}\n")
    (tmp_path / ".env").symlink_to("/dev/null")
    opened, real = [], os.open

    def watch(path, flags, *a, **k):
        fd = real(path, flags, *a, **k)
        if not flags & os.O_PATH:
            opened.append(os.readlink(f"/proc/self/fd/{fd}"))
        return fd
    monkeypatch.setattr(os, "open", watch)
    files, events = look(tmp_path / "compose.yml", capsys)
    assert "/dev/null" not in opened and not files.complete
    assert any("not a regular file" in e.get("why", "") for e in events)
