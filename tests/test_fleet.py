# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Many hosts through Ansible. The hosts are pretend ones: Ansible runs the scan on this machine for each of them."""
import json
import os
import re
import shutil
import subprocess
import tempfile

import pytest

from idremap import walk
from idremap.cli import _silent, _skipped
from idremap.fleet import (FleetError, done_before, host_times, job_key, read_result, remember_done, remember_times,
                           silent_before)

UID = os.getuid()
pytestmark = pytest.mark.skipif(UID < 1000 or not shutil.which("ansible"),
                                reason="needs Ansible and an ordinary account")
OTHER = "old,new,name\n30001,1200001,nobody-here\n"
DRY = ("local", "chown", "--dry-run", "--become", "no")
START = '{"event": "start", "host": "h", "root": true}\n'
END = '{"event": "end", "complete": true}\n'


@pytest.fixture
def fleet(tmp_path, idremap):
    """Run the command with an inventory of two good hosts, one that refuses connections and a group to leave out."""
    (tmp_path / "ansible.cfg").write_text("[defaults]\n")
    (tmp_path / "inventory").write_text(
        "one ansible_connection=local\ntwo.example.org ansible_connection=local\n"
        "gone ansible_host=127.0.0.1 ansible_port=1 ansible_connection=ssh\n"
        "[desktops]\nthree ansible_connection=local\n")
    (tmp_path / "tree/skip").mkdir(parents=True)

    def _fleet(*args, uid=OTHER, **env):
        return idremap(*args, "--inventory", tmp_path / "inventory", "--roots", tmp_path / "tree", uid=uid,
                       ANSIBLE_CONFIG=str(tmp_path / "ansible.cfg"), ANSIBLE_REMOTE_TMP=str(tmp_path / "remote"), **env)
    return _fleet


def test_every_host_is_scanned_and_named(fleet):
    r = fleet(*DRY, "--hosts", "one,two.example.org", "--json")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["complete"] is True and sorted(out["hosts"]) == ["one", "two.example.org"]
    assert all(h["complete"] and h["walked"][0]["entries"] == 2 for h in out["hosts"].values())


def test_an_unreachable_host_makes_the_run_incomplete(fleet):
    r = fleet(*DRY, "--hosts", "one,gone")
    assert r.returncode == 2
    assert "gone: NOT CHECKED, unreachable" in r.stdout and "1 of 2 hosts checked" in r.stdout


def test_nothing_we_use_is_about_to_be_removed_from_ansible(fleet):
    assert "DEPRECATION" not in fleet(*DRY, "--hosts", "one").stderr


def test_nothing_is_left_in_the_temporary_directory(fleet):
    # Not tmp_path: Ansible makes a socket in here, and pytest's long names go over the limit for those.
    with tempfile.TemporaryDirectory() as folder:
        assert fleet(*DRY, "--hosts", "one", TMPDIR=folder).returncode == 0
        assert os.listdir(folder) == []


def test_failures_are_marked_as_failures(fleet, tmp_path):
    fleet("local", "chown", "--apply", "--become", "no", "--hosts", "one", "--python", "/no/such/python3",
          "--records", tmp_path / "rec")
    raw = json.loads(next((tmp_path / "rec").glob("*.hosts/one")).read_text())
    assert raw["failed"] is True


def test_no_matching_host_is_not_success(fleet):
    r = fleet(*DRY, "--hosts", "typo")
    assert r.returncode == 2 and "typo" in r.stderr


def test_left_out_hosts_never_run(fleet):
    r = fleet(*DRY, "--hosts", "one,three", "--exclude-hosts", "desktops", "--json")
    assert list(json.loads(r.stdout)["hosts"]) == ["one"]


def test_leaving_out_one_more_host_keeps_the_others_left_out(fleet, tmp_path):
    # The file names the hosts that must never be touched. A flag for a host that is down must not undo that.
    (tmp_path / "never.toml").write_text('exclude_hosts = "desktops"\n')
    r = fleet(*DRY, "--config", tmp_path / "never.toml", "--hosts", "one,two.example.org,three", "--exclude-hosts",
              "two.example.org", "--json")
    assert list(json.loads(r.stdout)["hosts"]) == ["one"], r.stderr


def test_a_host_can_be_left_out_in_the_pattern(fleet):
    r = fleet(*DRY, "--hosts", "one,two.example.org,!two.example.org", "--json")
    assert list(json.loads(r.stdout)["hosts"]) == ["one"]


def test_a_misspelled_group_to_leave_out_stops_the_run(fleet):
    r = fleet(*DRY, "--hosts", "one,three", "--exclude-hosts", "desktop")
    assert r.returncode == 2 and "desktop" in r.stderr and "one" not in r.stdout


def test_a_missing_python_is_not_clean(fleet):
    r = fleet(*DRY, "--hosts", "one", "--python", "/no/such/python3")
    assert r.returncode == 2 and "one: NOT CHECKED" in r.stdout


def test_a_directory_skipped_on_one_host_only(fleet, tmp_path):
    r = fleet(*DRY, "--hosts", "one,two.example.org", "--skip", f"two:{tmp_path}/tree/skip", "--json")
    hosts = json.loads(r.stdout)["hosts"]
    assert {h: s["walked"][0]["entries"] for h, s in hosts.items()} == {"one": 2, "two.example.org": 1}


def test_a_skipped_directory_is_named_in_the_summary(fleet, tmp_path):
    out = fleet(*DRY, "--hosts", "one", "--skip", f"{tmp_path}/tree/skip").stdout
    assert f"{tmp_path}/tree/skip: not walked, skipped as asked" in out


def test_file_list_names_the_host(fleet, tmp_path):
    mine = f"old,new,name\n{UID},1200001,{os.environ.get('USER', 'me')}\n"
    r = fleet(*DRY, "--hosts", "one", "--list-files", tmp_path / "list", uid=mine)
    assert r.returncode == 1, r.stdout + r.stderr
    assert f"one:{tmp_path}/tree".encode() in (tmp_path / "list").read_bytes().split(b"\0")


def test_an_apply_records_every_host_and_keeps_the_raw_results(fleet, tmp_path):
    r = fleet("local", "chown", "--apply", "--become", "no", "--hosts", "one,gone", "--records", tmp_path / "rec")
    assert r.returncode == 2
    record = next((tmp_path / "rec").glob("*.jsonl"))
    lines = [json.loads(line) for line in record.read_text().splitlines()]
    assert lines[0]["hosts"] == ["one", "gone"]
    done = {line["host"]: line["result"]["complete"] for line in lines if "host" in line}
    assert done == {"one": True, "gone": False}
    assert "finished" in lines[-1]
    assert sorted(p.name for p in record.with_suffix(".hosts").iterdir()) == ["gone", "one"]


def test_a_password_from_the_environment_must_be_there(fleet):
    r = fleet("local", "chown", "--dry-run", "--hosts", "one", "--become", "env:NOT_SET_ANYWHERE")
    assert r.returncode == 2 and "NOT_SET_ANYWHERE" in r.stderr


def test_a_directory_skipped_everywhere_is_one_line(fleet, tmp_path):
    (tmp_path / "tree/skip/inside").mkdir()
    r = fleet(*DRY, "--hosts", "one,two.example.org", "--skip", f"{tmp_path}/tree/skip", f"{tmp_path}/tree/skip/inside")
    lines = [line for line in r.stdout.splitlines() if "skipped as asked" in line]
    assert lines == [f"{tmp_path}/tree/skip: not walked, skipped as asked on one, two.example.org"]


def test_many_hosts_are_counted_and_not_listed():
    skipped = {"not_walked": [{"path": "/a", "why": "skipped as asked", "problem": False}]}
    assert _skipped({f"h{n}": skipped for n in range(5)}) == ["/a: not walked, skipped as asked on 5 hosts"]


def test_a_sudo_that_ansible_does_not_understand_is_explained(tmp_path):
    s = result(tmp_path, unreachable=True, msg="Task failed: Timeout (12s) waiting for privilege escalation prompt: sudo: "
               "preserving the entire environment is not supported, '-E' is ignored")
    assert "ANSIBLE_BECOME_EXE=sudo.ws" in s["error"] and s["complete"] is False


# ---- the slowest hosts first ----

def test_the_slowest_hosts_start_first(fleet, tmp_path):
    (tmp_path / "rec").mkdir()
    times = tmp_path / "rec/host-seconds.json"
    times.write_text('{"one": 5, "three": 900, "elsewhere": 1}')
    r = fleet(*DRY, "--hosts", "one,three,two.example.org", "--forks", "1", "--records", tmp_path / "rec")
    order = [line.split()[3] for line in r.stderr.splitlines() if " of 3: " in line]
    assert order == ["two.example.org", "three", "one"]            # one we know nothing about may be slow too
    assert "slowest first" in r.stderr
    assert "one" in times.read_text() and json.loads(times.read_text())["three"] == 900       # --roots: not a real time


def test_times_are_kept_for_the_next_run(tmp_path):
    folder = tmp_path / "new"
    assert host_times(folder) == {}
    remember_times(folder, {"a": {"seconds": 12.5}, "gone": {"seconds": None}})
    remember_times(folder, {"b": {"seconds": 3}, "a": {"seconds": 10}})
    assert host_times(folder) == {"a": 10, "b": 3}


@pytest.mark.parametrize("text", ["", "[1]", '{"a": "x"}', "{"])
def test_a_damaged_times_file_only_costs_the_order(tmp_path, text):
    (tmp_path / "host-seconds.json").write_text(text)
    assert host_times(tmp_path) == {}


def test_the_summary_says_how_long_it_took(fleet):
    out = fleet(*DRY, "--hosts", "one,two.example.org").stdout
    assert re.search(r"took \d+ seconds?. Slowest: \S+ \d+ seconds?, \S+ \d+ seconds?", out), out


# ---- when many hosts are down ----

CLEAN = {"host": "h", "root": True, "complete": True, "entries": 0, "changed": 0, "too_new": 0, "not_restored": []}


def test_hosts_that_did_not_answer_last_time_start_last(fleet, tmp_path):
    rec = tmp_path / "rec"
    remember_done(rec, "k", {"gone": {**CLEAN, "host": None, "complete": False}, "one": CLEAN}, False)
    assert silent_before(rec) == {"gone"}
    r = fleet(*DRY, "--hosts", "gone,one,two.example.org", "--forks", "1", "--records", rec)
    order = [line.split()[3] for line in r.stderr.splitlines() if " of 3: " in line]
    assert order[-1] == "gone" and r.returncode == 2


def test_a_host_that_answers_again_is_not_last_any_more(tmp_path):
    remember_done(tmp_path, "k", {"a": {**CLEAN, "host": None, "complete": False}}, False)
    remember_done(tmp_path, "k", {"a": CLEAN}, False)
    assert silent_before(tmp_path) == set()


@pytest.mark.parametrize("change, applied, done", [
    ({}, False, True), ({}, True, True), ({"entries": 3, "changed": 3}, True, True),
    ({"entries": 3}, False, False), ({"entries": 3, "changed": 2}, True, False), ({"complete": False}, True, False),
    ({"root": False}, False, False), ({"too_new": 1}, True, False), ({"not_restored": ["x"]}, True, False)])
def test_only_a_host_with_nothing_left_is_done(tmp_path, change, applied, done):
    remember_done(tmp_path, "k", {"a": {**CLEAN, **change}}, applied)
    assert done_before(tmp_path, "k") == ({"a"} if done else set())
    assert done_before(tmp_path, "another map") == set()


def test_done_is_taken_back_when_something_turns_up_but_not_when_the_host_is_down(tmp_path):
    remember_done(tmp_path, "k", {"a": CLEAN, "b": CLEAN}, True)
    remember_done(tmp_path, "k", {"a": {**CLEAN, "entries": 1}, "b": {**CLEAN, "host": None, "complete": False}},
                  False)
    assert done_before(tmp_path, "k") == {"b"}


@pytest.mark.parametrize("text", ["", "[1]", '{"silent": 5, "done": [1]}', '{"done": {"k": 5}}'])
def test_a_damaged_file_is_not_the_same_as_nothing_done(tmp_path, text):
    (tmp_path / "host-status.json").write_text(text)
    with pytest.raises(FleetError, match="damaged"):
        done_before(tmp_path, "k")
    assert silent_before(tmp_path) == set()                       # that only decides the order


def test_the_key_follows_what_is_looked_for_and_not_how():
    job = {"uid": {"1": [2, "a"]}, "gid": {}, "skip": ["/b", "/a"], "roots": None, "mtime": None, "jobs": 8}
    assert job_key(job) == job_key({**job, "skip": ["/a", "/b"], "jobs": 2, "apply": True, "list": True})
    assert len({job_key(job), job_key({**job, "uid": {"1": [3, "a"]}}), job_key({**job, "skip": []}),
                job_key({**job, "roots": ["/x"]}), job_key({**job, "mtime": "+5"})}) == 5


def test_unfinished_leaves_out_what_is_done(fleet, tmp_path):
    rec = tmp_path / "rec"
    apply = ("local", "chown", "--apply", "--become", "no", "--records", rec, "--hosts", "one,two.example.org")
    fleet(*apply)
    [record] = rec.glob("*.jsonl")
    key = job_key(json.loads(record.read_text().splitlines()[0])["job"])
    remember_done(rec, key, {"one": CLEAN}, True)                 # the pretend hosts don't run as root
    r = fleet(*apply, "--unfinished")
    assert "1 host done in earlier runs" in r.stdout and "1 of 1 host done" in r.stdout
    assert "one:" not in r.stdout and "two.example.org: done" in r.stdout
    assert json.loads(fleet(*apply, "--unfinished", "--json").stdout)["done_before"] == ["one"]
    remember_done(rec, key, {"two.example.org": CLEAN}, True)
    r = fleet(*apply, "--unfinished")
    assert r.returncode == 0 and "2 hosts done in earlier runs" in r.stdout and "nothing to do" in r.stdout


def test_unfinished_needs_hosts(fleet):
    r = fleet(*DRY, "--unfinished")
    assert r.returncode == 2 and "--hosts" in r.stderr


def test_hosts_that_are_down_for_the_same_reason_share_a_line():
    no = {"host": None, "complete": False}
    down = {h: {**no, "error": f"unreachable: connect to host {h} port 22: timed out"} for h in ("web1", "web10", "db")}
    down["odd"] = {**no, "error": "unreachable: no route"}
    assert _silent(down, False) == ["odd: NOT CHECKED, unreachable: no route",
                             "3 hosts: NOT CHECKED, unreachable: connect to host HOST port 22: timed out",
                             "    db web1 web10"]


# ---- reading what Ansible left for one host ----

def result(tmp_path, **data):
    path = tmp_path / "host"
    path.write_text(json.dumps(data))
    return read_result(path, None)


def test_noise_before_the_scan_is_ignored(tmp_path):
    assert result(tmp_path, rc=0, stdout="Welcome!\r\n" + START + END)["complete"] is True


@pytest.mark.parametrize("data", [
    {"unreachable": True, "msg": "no route"},
    {"changed": False, "msg": "Task failed: Incorrect sudo password"},      # no "failed" and no "rc"
    {"rc": 0, "stdout": ""},
    {"rc": 0, "stdout": START},
    {"rc": 1, "stdout": START + END, "stderr": "boom"},
    {"rc": 0, "failed": True, "stdout": START + END},
    {"rc": 0, "stdout": START + "something odd\n" + END},
])
def test_anything_unusual_is_not_complete_and_says_why(tmp_path, data):
    s = result(tmp_path, **data)
    assert s["complete"] is False and s["error"]


def test_a_result_that_is_not_there_or_cut_off(tmp_path):
    assert read_result(tmp_path / "none", None)["error"] == "no result from this host"
    (tmp_path / "half").write_text('{"rc": 0, "std')
    assert read_result(tmp_path / "half", None)["complete"] is False


def test_skips_for_one_host():
    skips = ["/all", "web:/a", "web.example.org:/b", "db:/c", "web.other.org:/d"]
    assert walk.skips_for(skips, ["web.example.org"]) == ["/all", "/a", "/b"]
    assert walk.skips_for(skips, ["web"]) == ["/all", "/a", "/b", "/d"]


def test_only_ansible_gets_a_password_that_was_asked_for(tmp_path, monkeypatch):
    from idremap import fleet, ssh
    from idremap.config import Config
    given = []

    class Ansible:
        def __init__(self, command, env, **_):
            helper = command[command.index("--become-password-file") + 1]
            given.append(subprocess.run([helper], env=env, capture_output=True, text=True).stdout)

        def poll(self):
            return 0
        wait = poll
    monkeypatch.setattr(ssh, "asked", "s3cret $pass'")
    monkeypatch.setattr(fleet, "subprocess", type("Fake", (), {"Popen": Ansible}))
    fleet._run_script(["one"], "", Config(become="ask"), str(tmp_path), lambda host, path: None)
    assert given == ["s3cret $pass'\n"] and fleet.ASKED not in os.environ and fleet.ASKED not in fleet._environment()
