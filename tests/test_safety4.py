# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""From the review of 0.1.3."""
import os
import time

import pytest
from test_apply import GID, OTHER, needs_group  # noqa: F401
from test_containers import ANN
from test_safety import ROOT
from test_safety2 import run_jobs
from test_safety3 import LEFT, NO_ANSWER, UIDS, as_root, look  # noqa: F401 (as_root is a fixture)
from test_ssh import ssh  # noqa: F401 (a fixture)

from idremap import cli, jobs, verify, walk
from idremap.config import Config


# ---- Starfish jobs ----

def judge(lines, total=150, done=135, failed=15, state="done", **errors):
    class Sf:
        host = None

        def ask_list(self, *_):
            return [{"error_message": line} for line in lines]
    counts = {"fs_entries_total": total, "fs_entries_done": done, "fs_entries_failed": failed,
              "fs_entries_error_stats": errors}
    return jobs.Jobs(Sf(), Config(agent_dir="/agent", poll=1), "run", lambda *_: None)._result(
        "n", {"id": 1}, {"name": state, "is_successful": state == "done"}, counts)


def test_the_full_job_only_replaces_what_its_own_small_job_counted():
    # The first part left 5 because of their age and changed nothing, so the second part starts with a small job.
    _, r = run_jobs({"done": 0, "too_new": 5}, {"done": 90, "too_new": 10}, {"done": 600, "too_new": 10})
    assert r["too_new"] == 15 and r["complete"]
    _, r = run_jobs({"done": 0, "failed": 5, "ok": False, "problems": ["in use"]}, {"done": 99, "failed": 1}, {"done": 601})
    assert r["failed"] == 5


@pytest.mark.parametrize("state", ["done", "failed"])
def test_entries_that_a_job_never_tried_are_not_too_new(state):
    # Seen with Starfish 6.7: a job that was stopped does not count the rest as failed.
    r = judge([f"idremap: 20000 {walk.TOO_NEW}"], total=100_000, done=0, failed=10_000, state=state, no_output=20_000)
    assert r["too_new"] == 10_000 and r["failed"] == 90_000 and not r["ok"] and r["refused"]
    assert "90,000 were never tried" in " ".join(r["problems"])


def test_age_must_be_the_only_reason():
    other = ["idremap: 1 Operation not permitted", "idremap: Operation not permitted: /data/x"]
    r = judge([*LEFT, *LEFT, *other], no_output=30)
    assert r["refused"] and not r["ok"] and not r["too_new"]


def test_rounding_never_hides_a_failure():
    r = judge([f"idremap: 7 {walk.TOO_NEW}", 'path="/d/f" pre-verification: file mtime changed from 1 to 2'],
              total=4, done=0, failed=4, no_output=7, db_entry_out_of_sync=1)
    assert r["failed"] == 1 and r["too_new"] == 3 and not r["ok"]


def test_the_wait_for_the_log_does_not_depend_on_a_short_poll(monkeypatch):
    assert jobs.LOG_WAIT >= 30
    monkeypatch.setattr(jobs, "LOG_WAIT", 2)
    began = time.monotonic()
    r = judge([NO_ANSWER, NO_ANSWER, *LEFT], no_output=30)
    assert time.monotonic() - began >= 2 and r["refused"] and "log may be incomplete" in " ".join(r["problems"])


def test_a_refusal_that_is_known_needs_no_more_of_the_log():
    began = time.monotonic()
    r = judge([NO_ANSWER, "python3: can't open file '/agent/x.py'"], no_output=30)
    assert r["refused"] and time.monotonic() - began < 1 and "incomplete" not in " ".join(r["problems"])


def test_one_path_without_an_answer():
    for word in ("path", "paths"):                   # Starfish 6.7 writes "1 paths"
        assert list(jobs.reasons([{"error_message": f"Command did not return result for 1 {word} (limited: to 10): "
                                                    "['/data/f1']; "}]).items()) == [("no answer for 1 path", "/data/f1")]


# ---- what to skip ----

def change(idremap, tmp_path, *args):
    return idremap("local", "chown", "--apply", "--via", "ssh", "--become", "no", "--roots", tmp_path / "tree",
                   "--records", tmp_path / "rec", *args, gid=f"old,new,name\n{GID},{OTHER},lab\n",
                   PATH=f"{tmp_path}/bin:{os.environ['PATH']}", IDREMAP_VALID_OLD_GIDS="1-9999999",
                   IDREMAP_VALID_NEW_GIDS="1-9999999")


@needs_group
def test_nothing_changes_if_no_host_could_say_what_it_has_to_skip(idremap, tmp_path):
    (tmp_path / "tree").mkdir()
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/ssh").write_text("#!/bin/sh\necho 'no route to host' >&2\nexit 255\n")
    (tmp_path / "bin/ssh").chmod(0o755)
    r = change(idremap, tmp_path, "--hosts", "web1", "--skip", f"{tmp_path}/tree/kep")
    assert r.returncode == 2 and "nothing was changed" in r.stderr and "web1" in r.stderr, r.stdout + r.stderr
    assert not (tmp_path / "rec").exists()


def answer(*missing, host="h", error=None):
    return {"host": host, "complete": not error, "error": error, "entries": 0, "too_new": 0,
            "not_walked": [{"path": p, "why": walk.NO_SUCH_SKIP, "problem": False} for p in missing]}


def test_a_host_that_broke_off_did_not_say_that_it_has_the_directory(monkeypatch):
    monkeypatch.setattr(cli, "_scan_hosts", lambda *_: {"a": answer("/typo"), "b": answer(error="broke off")})
    with pytest.raises(cli.Stop, match="/typo"):
        cli._look_for_skips(["a", "b"], {}, Config(become="no"))
    monkeypatch.setattr(cli, "_scan_hosts", lambda *_: {"b": answer(error="broke off")})
    with pytest.raises(cli.Stop, match="none of the hosts"):
        cli._look_for_skips(["b"], {}, Config(become="no"))


def test_the_later_look_for_typos_knows_the_first_answers():
    late = {"b": answer("/only-on-a")}
    cli._typos(late, {"a": answer(), "b": answer(host=None)})
    assert late["b"]["complete"]
    late = {"b": answer("/typo")}
    cli._typos(late, {"a": answer("/typo"), "b": answer(host=None)})
    assert not late["b"]["complete"]


@needs_group
def test_a_misspelled_host_in_a_skip(ssh, idremap, tmp_path):  # noqa: F811
    (tmp_path / "tree/keep").mkdir()
    r = change(idremap, tmp_path, "--hosts", "web1,web2", "--skip", f"wbe1:{tmp_path}/tree/keep")
    assert r.returncode == 2 and "wbe1" in r.stderr, r.stdout + r.stderr
    assert os.stat(tmp_path / "tree/keep").st_gid == GID and not (tmp_path / "rec").exists()
    r = change(idremap, tmp_path, "--hosts", "web1,web2", "--skip", f"web1:{tmp_path}/tree/keep")
    assert "Is the name misspelled" not in r.stderr


@pytest.mark.parametrize("area", ["local", "tree"])
def test_a_skip_for_another_host_without_hosts(idremap, tmp_path, area):
    for name, status in (("wbe1", 2), (os.uname().nodename, 0)):
        (tmp_path / "keep").mkdir(exist_ok=True)
        r = idremap(area, "chown", "--dry-run", "--roots", tmp_path, "--skip", f"{name}:{tmp_path}/keep", uid=UIDS,
                    **({"IDREMAP_VERIFY_LOCAL_TREES": str(tmp_path)} if area == "tree" else {}))
        assert ("wbe1" in r.stderr) == (status == 2) and (r.returncode == 2 or status == 0), r.stdout + r.stderr


def test_a_skip_for_a_host_of_the_inventory_that_is_not_in_this_run(monkeypatch):
    monkeypatch.setattr(cli, "matching", lambda pattern, config, exclude=True: ["web1", "db1.example.org"])
    cli._skip_hosts(["db1:/data", "/all"], ["web1"], Config())
    with pytest.raises(cli.Stop, match="bd1"):
        cli._skip_hosts(["bd1:/data"], ["web1"], Config())
    with pytest.raises(cli.Stop, match="db1"):           # ssh knows no inventory
        cli._skip_hosts(["db1:/data"], ["web1"], Config(via="ssh"))


# ---- bind mounts and lists ----

def test_the_source_of_a_missing_bind_mount_must_be_walked(tmp_path):
    (tmp_path / "source").mkdir()
    fstab = f"{tmp_path}/source /srv/www none bind 0 0\n"

    def is_problem(table, **more):
        return [p for _, _, p in walk.missing_mounts(fstab, table, **more)]
    assert is_problem(ROOT, walked=["/"]) == [False]
    assert is_problem(ROOT, walked=["/"], skip=[f"{tmp_path}/source"]) == [True]
    assert is_problem(ROOT, walked=["/"], skip=[str(tmp_path)]) == [True]
    assert is_problem(ROOT, walked=[]) == [True]
    disk = ROOT + f"30 20 8:2 / {tmp_path} rw - ext4 /dev/sdb rw\n"
    assert is_problem(disk, walked=["/"]) == [True] and is_problem(disk, walked=["/", str(tmp_path)]) == [False]
    # Files on a network filesystem are for `tree`, under any name.
    assert is_problem(ROOT + f"30 20 0:50 / {tmp_path} rw - nfs srv:/x rw\n", walked=["/"]) == [False]


def test_the_source_of_a_missing_bind_mount_under_another_name(tmp_path):
    for name in ("one", "two/source"):
        (tmp_path / name).mkdir(parents=True)
    fstab = f"{tmp_path}/two/source /srv/www none bind 0 0\n"
    for kind, problem in (("ext4", False), ("btrfs", True)):      # a btrfs subvolume is not walked from the one above it
        table = ROOT + "".join(f"3{n} 20 8:2 {root} {tmp_path}/{name} rw - {kind} /dev/sdb rw\n"
                               for n, (name, root) in enumerate((("one", "/"), ("two", "/sub"))))
        walked = ["/", f"{tmp_path}/one"]
        assert [p for _, _, p in walk.missing_mounts(fstab, table, walked=walked)] == [problem]
        assert [p for _, _, p in walk.missing_mounts(fstab, table, walked=walked, skip=[f"{tmp_path}/one/sub"])] == [True]


def test_a_local_list_of_which_everything_is_gone(idremap, tmp_path):
    (tmp_path / "list").write_bytes(f"{tmp_path}/a\0{tmp_path}/b/c\0".encode())
    r = idremap("verify", "paths", "--local", "--list", tmp_path / "list", uid=UIDS)
    assert r.returncode == 2 and "PROBLEM" in r.stdout, r.stdout


def test_a_local_list_with_paths_on_a_disk_that_is_not_mounted(tmp_path, monkeypatch):
    (tmp_path / "kept").touch()
    (tmp_path / "disk").mkdir()
    (tmp_path / "fstab").write_text(f"/dev/sdq1 {tmp_path}/disk ext4 defaults 0 0\n/dev/sdr1 {tmp_path}/other ext4 defaults 0 0\n")
    monkeypatch.setattr(verify, "FSTAB", str(tmp_path / "fstab"))
    (tmp_path / "list").write_bytes(f"{tmp_path}/kept\0{tmp_path}/disk/file\0".encode())
    assert verify.look_at_paths(tmp_path / "list", {"uid": set()}, local=True)["not_there"] == [f"{tmp_path}/disk"]
    (tmp_path / "list").write_bytes(f"{tmp_path}/kept\0{tmp_path}/deleted\0".encode())
    assert not verify.look_at_paths(tmp_path / "list", {"uid": set()}, local=True)["not_there"]


# ---- records ----

def test_a_slash_does_not_hide_a_link(as_root, tmp_path):  # noqa: F811
    (tmp_path / "real").mkdir(mode=0o755)
    (tmp_path / "records").symlink_to(tmp_path / "real")
    with pytest.raises(cli.Stop, match="link"):
        cli._records(f"{tmp_path}/records/")


def test_a_link_of_somebody_else_in_a_sticky_directory(as_root, tmp_path, monkeypatch):  # noqa: F811
    (tmp_path / "real").mkdir(mode=0o755)
    (tmp_path / "sticky").mkdir()
    (tmp_path / "sticky").chmod(0o1777)
    (tmp_path / "sticky/link").symlink_to(tmp_path / "real")
    (tmp_path / "real/records").mkdir(mode=0o755)
    cli._records(f"{tmp_path}/sticky/link/records")              # our own link: nobody else can replace it there
    real = os.lstat

    def lstat(path, **k):
        st = real(path, **k)
        return os.stat_result([*st[:4], 4242, *st[5:]]) if str(path).endswith("sticky/link") else st
    monkeypatch.setattr(os, "lstat", lstat)
    with pytest.raises(cli.Stop, match="4242"):
        cli._records(f"{tmp_path}/sticky/link/records")


def test_a_directory_that_somebody_else_could_make_first(as_root, tmp_path):  # noqa: F811
    (tmp_path / "sticky").mkdir()
    (tmp_path / "sticky").chmod(0o1777)
    for new in ("records", "new/records"):
        with pytest.raises(cli.Stop, match="could make"):
            cli._records(f"{tmp_path}/sticky/{new}")
    (tmp_path / "sticky/mine").mkdir(mode=0o755)
    cli._records(f"{tmp_path}/sticky/mine/records")


@pytest.mark.skipif(os.geteuid() == 0, reason="root can look everywhere here")
def test_records_where_root_cannot_look(as_root, tmp_path):  # noqa: F811
    # As with a private home directory on NFS with root squash, where the default records directory would be.
    (tmp_path / "home").mkdir()
    (tmp_path / "home").chmod(0)
    try:
        with pytest.raises(cli.Stop, match="can't look at .*Permission denied.*--records"):
            cli._records(f"{tmp_path}/home/me/idremap-records")
    finally:
        (tmp_path / "home").chmod(0o755)


# ---- containers ----

def test_the_compose_file_next_to_an_odd_env_file_is_searched(tmp_path, capsys):
    (tmp_path / "compose.yml").write_text(f"user: {ANN}\n")
    (tmp_path / ".env").mkdir()
    files, events = look(tmp_path / "compose.yml", capsys)
    assert not files.complete and any(e["event"] == "file" and e["path"].endswith("compose.yml") for e in events)
    assert any(e["event"] == "not checked" and e["what"].endswith("/.env") for e in events)
