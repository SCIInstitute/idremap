# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Who still has processes or sessions on an old id. Most tests use a pretend /proc."""
import json
import os
import shutil
import subprocess
import sys

import pytest

from idremap import probe
from idremap.cli import _report_active
from idremap.local import scan, summarize_probe

UID, GID = os.getuid(), os.getgid()
ANN, LAB = 30001, 30050
needs_user = pytest.mark.skipif(UID < 1000, reason="needs an ordinary account")
needs_ansible = pytest.mark.skipif(UID < 1000 or not shutil.which("ansible"), reason="needs Ansible")


class Host:
    """A pretend host: a /proc, a loginctl and a /var."""
    def __init__(self, path):
        self.path, self.sessions, self.classes = path, "", {}
        (path / "proc").mkdir()
        (path / "var").mkdir()
        (path / "proc/stat").write_text("cpu 1 2\nbtime 1700000000\n")
        self.process(1, name="systemd")

    def process(self, pid, uid=0, gid=0, groups=(), name="python3", threads=None, parent=1, cgroup="/"):
        """uid and gid: one number, or all four (real, effective, saved, filesystem). threads: {tid: (uid, gid)}"""
        folder = self.path / "proc" / str(pid)
        for tid, (u, g) in {pid: (uid, gid), **(threads or {})}.items():
            (folder / "task" / str(tid)).mkdir(parents=True)
            four = ["\t".join(map(str, x if isinstance(x, tuple) else (x,) * 4)) for x in (u, g)]
            (folder / "task" / str(tid) / "status").write_text(
                f"Name:\t{name}\nUid:\t{four[0]}\nGid:\t{four[1]}\nGroups:\t{' '.join(map(str, groups))} \n")
        (folder / "comm").write_text(name + "\n")
        (folder / "cgroup").write_text(f"0::{cgroup}\n")
        (folder / "stat").write_text(f"{pid} ({name}) S {parent} " + " ".join(["0"] * 17) + f" {pid * 100} 0\n")

    def look(self, uid=((ANN, "ann"),), gid=((LAB, "lab"),), **job):
        loginctl = self.path / "loginctl"
        if not loginctl.exists():
            (self.path / "sessions").write_text(self.sessions)
            classes = "".join(f"{session}) echo {name} ;;\n" for session, name in self.classes.items())
            loginctl.write_text(f"#!/bin/sh\n[ $1 = list-sessions ] && exec cat {self.path}/sessions\n"
                                f"case $2 in\n{classes}*) echo 'No session' >&2; exit 1 ;;\nesac\n")
            loginctl.chmod(0o755)
        return scan({"uid": {str(i): n for i, n in uid}, "gid": {str(i): n for i, n in gid},
                     "proc": str(self.path / "proc"), "var": str(self.path / "var"), "loginctl": str(loginctl),
                     "systemd": str(self.path), **job}, script=probe.__file__, add_up=summarize_probe)


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def held(summary, kind="uid"):
    return [h for h in summary["held"] if h["kind"] == kind]


def test_nobody(host):
    host.process(500, 1200001, 1200050)
    s = host.look()
    assert s["complete"] is True and s["held"] == [] and s["error"] is None


def test_processes_are_counted_with_their_names(host):
    host.process(500, ANN)
    host.process(501, ANN)
    host.process(502, ANN, name="vim (old) x")
    [h] = held(host.look())
    assert (h["old"], h["name"], h["processes"], h["sessions"]) == (ANN, "ann", 3, 0)
    assert h["commands"] == {"python3": 2, "vim (old) x": 1}
    assert h["since"] == 1700000000 + 500 * 100 // os.sysconf("SC_CLK_TCK")


@pytest.mark.parametrize("which", range(4))
def test_any_of_the_four_ids_counts(host, which):
    # New files get the filesystem id, which ps can't show.
    four = tuple(ANN if n == which else 0 for n in range(4))
    group = tuple(LAB if n == which else 0 for n in range(4))
    host.process(500, four, group)
    s = host.look()
    assert held(s)[0]["processes"] == 1 and held(s, "gid")[0]["processes"] == 1


def test_a_single_thread_on_an_old_id_counts_once(host):
    host.process(500, 0, 0, name="smbd", threads={501: (ANN, 0), 502: (ANN, 0)})
    assert held(host.look())[0]["processes"] == 1


def test_an_extra_group_is_told_apart(host):
    host.process(500, 7, LAB, groups=[LAB])
    host.process(501, 7, 8, groups=[5, LAB])
    [h] = held(host.look(), "gid")
    assert (h["processes"], h["members"]) == (1, 1)
    assert sum(h["by"].values()) == sum(h["members_by"].values()) == sum(h["commands"].values()) == 1


def test_a_session_without_processes_counts(host):
    host.sessions = f"  46 {ANN} ann - pts/0 closing no -\n 47 5 other seat0 tty1 active no -\n"
    [h] = held(host.look())
    assert h["sessions"] == 1 and h["processes"] == 0 and h["since"] is None


def test_the_session_of_the_service_manager_is_not_a_login(host):
    # systemd 256 and newer list user@UID.service as a session too. Its processes count by themselves.
    host.sessions = f"46 {ANN} ann - pts/0 active no -\n47 {ANN} ann - - active no -\n"
    host.classes = {46: "user", 47: "manager"}
    [h] = held(host.look())
    assert h["sessions"] == 1


def test_a_session_whose_class_is_not_known_counts(host):
    host.sessions = f"46 {ANN} ann - pts/0 active no -\n"
    [h] = held(host.look())
    assert h["sessions"] == 1


def test_an_account_that_moved_already_is_not_active(host):
    host.sessions = "46 1200001 ann - pts/0 active no -\n"            # by its name it would look active
    host.process(500, 1200001)
    assert host.look()["held"] == []


def test_a_process_with_the_new_group_too_loses_nothing(host):
    # During a bridge people are in both groups. Only those who logged in before that are in the way.
    host.process(500, 5, 7, groups=(LAB, 1200050))
    host.process(501, 5, 7, groups=(LAB,))
    host.process(502, 5, 1200050, groups=(LAB,))
    [h] = held(host.look(new_gid={str(LAB): 1200050}), "gid")
    assert (h["members"], h["processes"]) == (1, 0)


def test_new_files_on_the_old_group_count_also_with_both(host):
    host.process(500, 5, LAB, groups=(1200050,))
    [h] = held(host.look(new_gid={str(LAB): 1200050}), "gid")
    assert h["processes"] == 1


def test_a_loginctl_that_fails_is_not_no_sessions(host):
    (host.path / "loginctl").write_text("#!/bin/sh\necho no bus >&2\nexit 1\n")
    (host.path / "loginctl").chmod(0o755)
    s = host.look()
    assert s["complete"] is False and "no bus" in s["not_checked"][0]["why"]


def test_without_systemd_the_processes_decide(host):
    s = host.look(systemd=str(host.path / "nothing"))
    assert s["complete"] is True and "systemd" in s["not_checked"][0]["why"]


def test_processes_that_are_hidden_from_us_make_it_incomplete(host):
    shutil.rmtree(host.path / "proc/1")                # what /proc looks like with hidepid=2
    s = host.look()
    assert s["complete"] is False and "hidepid" in s["not_checked"][0]["why"]


@needs_user
def test_a_process_that_we_may_not_read(host):
    host.process(500, ANN)
    (host.path / "proc/500/task/500/status").chmod(0)
    assert host.look()["complete"] is False


def test_a_process_that_just_ended_is_no_problem(host):
    (host.path / "proc/600/task").mkdir(parents=True)
    (host.path / "proc/601").mkdir()
    (host.path / "proc/602/task/602").mkdir(parents=True)
    assert host.look()["complete"] is True


def test_what_starts_by_itself(host):
    for name in ("spool/cron/crontabs/ann", "spool/cron/crontabs/other", "lib/systemd/linger/ann"):
        (host.path / "var" / name).parent.mkdir(parents=True, exist_ok=True)
        (host.path / "var" / name).write_text("")
    s = host.look()
    assert sorted(x["what"] for x in s["starts"]) == ["crontab", "lingering services"]
    assert s["held"] == [] and s["complete"] is True


def test_an_at_job_belongs_to_the_owner_of_its_file(host):
    (host.path / "var/spool/at").mkdir(parents=True)
    (host.path / "var/spool/at/a0001").write_text("")
    s = host.look(uid=((UID, "me"),))
    assert [x["what"] for x in s["starts"]] == ["at job"]


def test_cut_off_output_is_not_complete():
    assert summarize_probe([{"event": "start", "host": "h", "root": True}])["complete"] is False
    assert summarize_probe([])["complete"] is False


# ---- the login that the check itself needs on another host ----

@pytest.fixture
def visited(host):
    """Our own login as ann: 1 sshd - 90 sshd (root) - 100 sshd - 101 sh - 102 sudo - 103 the script."""
    for pid, parent, uid, name in ((90, 1, 0, "sshd"), (100, 90, ANN, "sshd"), (101, 100, ANN, "sh"),
                                   (102, 101, (ANN, 0, 0, 0), "sudo"), (103, 102, 0, "python3")):
        host.process(pid, uid, name=name, parent=parent)
    host.process(95, ANN, name="systemd", cgroup=f"/user.slice/user-{ANN}.slice/user@{ANN}.service/init.scope")
    (host.path / "proc/103/cgroup").write_text(f"0::/user.slice/user-{ANN}.slice/session-46.scope\n")
    host.sessions = f"46 {ANN} ann - - active no -\n"
    return host


def test_our_own_login_does_not_count(visited):
    s = visited.look(own_login=True, pid=103)
    assert s["held"] == [] and s["own_login"] == ["ann"] and s["complete"] is True


def test_our_own_login_does_not_count_with_a_new_systemd(visited):
    visited.sessions += f"47 {ANN} ann - - active no -\n"
    visited.classes = {46: "background", 47: "manager"}
    s = visited.look(own_login=True, pid=103)
    assert s["held"] == [] and s["own_login"] == ["ann"] and s["complete"] is True


def test_anything_else_of_the_same_user_does_count(visited):
    visited.sessions += f"47 {ANN} ann - pts/0 active no -\n"
    visited.process(200, ANN, name="vim", parent=100)              # even in the same session
    manager = f"/user.slice/user-{ANN}.slice/user@{ANN}.service/app.slice/x.service"
    visited.process(50, ANN, name="tmux", cgroup=manager)          # started before we came
    [h] = held(visited.look(own_login=True, pid=103))
    assert h["commands"] == {"vim": 1, "tmux": 1} and h["sessions"] == 1


def test_on_this_host_the_shell_you_type_in_counts(visited):
    [h] = held(visited.look(pid=103))
    assert h["processes"] == 4 and h["sessions"] == 1


def test_our_own_login_is_mentioned(capsys):
    hosts = {f"web{n}": {**summary(f"web{n}"), "own_login": ["ann"]} for n in range(7)}
    assert _report_active(hosts, IDS, {}) == 0
    assert "not counted: the login of this check itself, as ann on 7 hosts" in capsys.readouterr().out


# ---- the command ----

def a_map(old, name):
    return f"old,new,name\n{old},1200001,{name}\n"


@needs_user
def test_this_test_is_active(idremap):
    r = idremap("active", "check", uid=a_map(UID, "me"), IDREMAP_VALID_OLD_UIDS="1-9999999")
    assert r.returncode == 1, r.stdout + r.stderr
    assert f"ACTIVE: user me ({UID})" in r.stdout and "1 of 1 user active" in r.stdout and "python" in r.stdout
    assert "groups: NOT CHECKED" in r.stdout


def test_nobody_active_is_0(idremap):
    r = idremap("active", "check", "-v", uid=a_map(ANN, "nobody-here"))
    assert r.returncode == 0 and "0 of 1 user active" in r.stdout and "not active: nobody-here" in r.stdout


def test_an_id_that_stays_the_same_is_left_out(idremap):
    text = a_map(ANN, "nobody-here") + f"{UID},{UID},me\n"
    r = idremap("active", "check", uid=text, IDREMAP_VALID_OLD_UIDS="1-9999999", IDREMAP_VALID_NEW_UIDS="1-9999999")
    assert r.returncode == 0 and "0 of 1 user active" in r.stdout


def test_a_map_is_needed(idremap):
    assert idremap("active", "check").returncode == 2


@needs_ansible
def test_many_hosts(fleet_active):
    r = fleet_active("--hosts", "one,two.example.org", "--json")
    out = json.loads(r.stdout)
    assert r.returncode == 1 and out["complete"] is True and sorted(out["hosts"]) == ["one", "two.example.org"]
    assert out["active"] == {"uid": ["me"]} and out["not_active"] == {"uid": ["nobody-here"]}


@needs_ansible
def test_a_host_that_is_down_means_not_known(fleet_active):
    r = fleet_active("--hosts", "one,gone", "-v")
    assert r.returncode == 2 and "NOT CHECKED: gone" in r.stdout and "gone: NOT CHECKED, unreachable" in r.stdout
    assert "not known: nobody-here" in r.stdout and "not active:" not in r.stdout
    assert json.loads(fleet_active("--hosts", "gone", "--json").stdout)["not_active"] == {}


@pytest.fixture
def fleet_active(tmp_path, idremap):
    (tmp_path / "ansible.cfg").write_text("[defaults]\n")
    (tmp_path / "inventory").write_text(
        "one ansible_connection=local\ntwo.example.org ansible_connection=local\n"
        "gone ansible_host=127.0.0.1 ansible_port=1 ansible_connection=ssh\n")

    def _run(*args):
        return idremap("active", "check", "--become", "no", "--inventory", tmp_path / "inventory", *args,
                       uid=a_map(UID, "me") + f"{ANN},1200002,nobody-here\n", IDREMAP_VALID_OLD_UIDS="1-9999999",
                       ANSIBLE_CONFIG=str(tmp_path / "ansible.cfg"), ANSIBLE_REMOTE_TMP=str(tmp_path / "remote"))
    # Something of ours that isn't the way in: the check leaves out the processes that started it.
    with subprocess.Popen(["sleep", "300"]) as other:
        yield _run
        other.kill()


def test_the_script_runs_without_the_package(tmp_path):
    shutil.copy(probe.__file__, tmp_path / "x.py")
    r = subprocess.run([sys.executable, "-I", tmp_path / "x.py"], input='{"uid": {}, "gid": {}}', text=True,
                       capture_output=True, cwd=tmp_path)
    assert r.returncode == 0 and '"event": "end"' in r.stdout, r.stderr


# ---- what is said about many hosts ----

def summary(host, *found, starts=()):
    return {**summarize_probe([]), "host": host, "root": True, "complete": True, "held": list(found),
            "starts": list(starts)}


def use(old=ANN, name="ann", kind="uid", **more):
    return {"kind": kind, "old": old, "name": name, "processes": 0, "sessions": 0, "members": 0, "commands": {},
            "by": {}, "members_by": {}, "since": None, **more}


IDS = {"uid": {ANN: "ann", 30002: "bob"}, "gid": {LAB: "lab"}}


def test_one_block_for_each_user(capsys):
    hosts = {f"web{n}": summary(f"web{n}", use(processes=2, sessions=1, commands={"vim": 2})) for n in range(1, 9)}
    hosts["db"] = summary("db", use(processes=1, commands={"psql": 1}))
    assert _report_active(hosts, IDS, {}) == 1
    out = capsys.readouterr().out
    assert "ACTIVE: user ann (30001), 17 processes and 8 sessions on 9 hosts" in out
    assert "db: 1 process (psql)" in out and "web1: 2 processes (vim 2), 1 session" in out
    assert "and 4 more hosts" in out and "1 of 2 users and 0 of 1 group active" in out


def test_an_extra_group_alone_is_told_but_does_not_block(capsys):
    hosts = {"web": summary("web", use(LAB, "lab", "gid", members=3, members_by={"ann": 2, "bob": 1}))}
    assert _report_active(hosts, IDS, {}) == 0
    out = capsys.readouterr().out
    assert "group lab (30050) is an extra group of 3 processes" in out and "ann, bob" in out and "log in again" in out


def test_crontabs_are_told_but_do_not_block(capsys):
    hosts = {"web": summary("web", starts=[{"old": ANN, "name": "ann", "what": "crontab"}])}
    assert _report_active(hosts, IDS, {}) == 0
    assert "user ann has a crontab on web" in capsys.readouterr().out


def test_what_was_not_looked_at_is_told_once(capsys):
    skipped = {"what": "crontabs and at jobs", "why": "Permission denied: /var/x", "problem": False}
    hosts = {f"web{n}": {**summary(f"web{n}"), "not_checked": [skipped]} for n in range(7)}
    assert _report_active(hosts, IDS, {}) == 0
    assert "crontabs and at jobs: not looked at on 7 hosts (Permission denied: /var/x)" in capsys.readouterr().out
