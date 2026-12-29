# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""More from the review of 0.1.0: maps, hosts, Starfish, verify and what is printed. test_safety.py is about walks."""
import json
import os
import shutil
import subprocess
import sys

import pytest
from test_apply import GID, OTHER, needs_group, tree  # noqa: F401 (tree is a fixture)
from test_containers import ANN, LAB, host  # noqa: F401 (a fixture)
from test_report import looked, maps, ran, record  # noqa: F401 (fixtures)
from test_sf_apply import apply, commands, groups  # noqa: F401 (apply is a fixture)
from test_starfish import DRY, ENTRIES, entry, full_scan, monitor, sf, volumes  # noqa: F401 (sf is a fixture)
from test_verify import CLEAN as CLEAN_VOLUME

from idremap import cli, containers, fleet, install, starfish, verify, walk, words
from idremap.config import Config, load_config
from idremap.local import events_from, scan, summarize, summarize_containers
from idremap.ssh import FleetError, host_names

UIDS = "old,new,name\n30001,70001,alice\n"
needs_ansible = pytest.mark.skipif(not shutil.which("ansible"), reason="needs Ansible")


# ---- maps, and the directory of the agents ----

@pytest.mark.parametrize("names, code", [(("alice", "bob"), 1), (("alice", "alice"), 0)])
def test_merging_is_for_one_person_with_two_ids(idremap, names, code):
    rows = f"old,new,name\n30001,70001,{names[0]}\n30002,70001,{names[1]}\n"
    r = idremap("map", "check", "--allow-merge", uid=rows)
    assert r.returncode == code, r.stdout


def test_a_link_in_agent_dir_is_refused(tmp_path):
    tmp_path.chmod(0o755)
    (tmp_path / "real").mkdir(mode=0o755)
    (tmp_path / "link").symlink_to(tmp_path / "real")
    for folder in ("link", "link/below"):
        with pytest.raises(install.InstallError, match="link"):
            install.install(str(tmp_path / folder), "run1", "", {})
    assert not os.listdir(tmp_path / "real")


# ---- hosts ----

def test_a_host_to_leave_out_with_an_exclamation_mark():
    assert host_names("web1,web3", "!web3") == ["web1"]


@pytest.mark.parametrize("line", ["{}", "0", '"text"', "null", "[1]"])
def test_a_line_that_is_no_event_only_ends_that_host(line):
    s = summarize(events_from(['{"event": "start", "host": "h", "root": true}', line,
                               '{"event": "end", "complete": true}'], None))
    assert s["host"] == "h" and not s["complete"]


@pytest.mark.parametrize("answer", ['[1]', '{"stdout": 5}', '{"stdout": "{\\"event\\": \\"start\\"}\\n"}',
                                    '{"stdout": "{\\"event\\": \\"start\\", \\"host\\": \\"h\\", \\"root\\": true}\\n'
                                    '{\\"event\\": \\"walked\\"}\\n"}'])
def test_an_answer_that_makes_no_sense_only_counts_against_its_host(tmp_path, answer):
    (tmp_path / "h").write_text(answer)
    s = fleet.read_result(tmp_path / "h", None)
    assert not s["complete"] and s["error"]


def test_paths_from_a_host_that_could_not_be_real():
    written = []

    class Out:
        write = staticmethod(written.append)
    put = cli._lister(Out, "web1:")
    put({"path": "/a/b"})
    for path in ("/x\0web2:/etc/passwd", "relative"):
        with pytest.raises(ValueError):
            put({"path": path})
    assert written == [b"web1:/a/b\0"]


def test_host_status_that_cannot_be_read_is_not_empty(tmp_path):
    (tmp_path / fleet.STATUS).write_text("{")
    with pytest.raises(FleetError, match="can't read"):
        fleet.done_before(str(tmp_path), "k")
    assert (tmp_path / fleet.STATUS).read_text() == "{"
    assert fleet.done_before(str(tmp_path / "new"), "k") == set()


def test_ansible_is_stopped_after_an_error_here(tmp_path, monkeypatch):
    (tmp_path / "ansible").write_text(f"#!/bin/sh\necho $$ > {tmp_path}/pid\nexec sleep 60\n")
    (tmp_path / "ansible").chmod(0o755)
    (tmp_path / "out").mkdir()
    (tmp_path / "out/one").write_text("{}")
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")

    def full(host, path):
        while not (tmp_path / "pid").exists() or not (tmp_path / "pid").read_text().strip():
            pass
        raise OSError(28, "No space left on device")
    with pytest.raises(OSError):
        fleet._run_script(["one", "two"], "", Config(become="no"), str(tmp_path / "out"), full)
    assert not os.path.exists(f"/proc/{(tmp_path / 'pid').read_text().strip()}")


def test_a_directory_to_skip_that_no_host_has_is_a_problem():
    def host(*missing):
        return {"host": "h", "complete": True, "not_walked": [{"path": p, "why": walk.NO_SUCH_SKIP, "problem": False}
                                                              for p in missing]}
    results = {"a": host("/typo", "/only-on-b"), "b": host("/typo"), "down": {**host(), "host": None, "complete": False}}
    cli._typos(results)
    assert [n["problem"] for n in results["a"]["not_walked"]] == [True, False]
    assert not results["a"]["complete"] and not results["b"]["complete"]
    fine = {"a": host("/only-on-b"), "b": host()}
    cli._typos(fine)
    assert fine["a"]["complete"]


def test_a_directory_to_skip_on_one_host_has_to_be_there(tmp_path):
    job = {"roots": [str(tmp_path)], "uid": {"30001": [70001, "x"]}, "host": "web1"}
    assert scan({**job, "skip": ["/no/such/place"]})["complete"]
    assert not scan({**job, "skip": ["web1:/no/such/place"]})["complete"]
    assert scan({**job, "skip": ["web2:/no/such/place"]})["complete"]


# ---- Starfish ----

def test_the_same_skip_twice_is_taken_off_once(sf):
    data = {"volumes": {"data": {"entries": [*ENTRIES, entry("other", "d", 30001, 30050)]}}}      # looks the same
    once = volumes(sf(*DRY, "--skip", "data:home/alice", "--json", data=data))["data"]
    twice = volumes(sf(*DRY, "--skip", "data:home/alice", "data:home//alice/", "--json", data=data))["data"]
    assert once["entries"] == twice["entries"] and once["types"] == twice["types"]


def test_with_an_age_starfish_gives_no_directories(sf):
    t = volumes(sf(*DRY, "--mtime", "+0d", "--json", data={"volumes": {"data": {"entries": [
        {**e, "mtime": 1} for e in ENTRIES]}}}))["data"]["types"]
    assert t["dirs"] == 0 and t["files"] == 3


def test_a_full_scan_behind_many_small_ones(sf):
    small = [full_scan("data", days_ago=0.01 * n, startpoints=("home",)) for n in range(1, 40)]
    assert sf(*DRY, data={"volumes": CLEAN_VOLUME["volumes"], "scans": [*small, full_scan("data", 2)]}).returncode == 0


def test_a_long_command_for_ansible_is_measured_as_ansible_gets_it():
    # In JSON every quote and backslash takes more room.
    command = ["sf", *(["\\\""] * 16_000)]
    assert starfish.fits(command) != starfish.fits(command, "ansible")


def test_a_big_backlog_is_not_certain(sf):
    data = {**CLEAN_VOLUME, "pending": [monitor("data", behind=50_000)]}
    r = sf(*DRY, data=data)
    assert r.returncode == 2 and "still being loaded" in r.stdout and "--max-backlog" in r.stdout
    assert sf(*DRY, "--max-backlog", "60000", data=data).returncode == 0


def run_jobs(*answers):
    """(the limit of every job that was started, the result) for a volume with a small part and a big one."""
    from idremap.jobs import Jobs

    class Sf:
        host = None
    jobs, limits, left = Jobs(Sf(), Config(agent_dir="/agent"), "run", lambda *_: None), [], list(enumerate(answers, 1))

    def job(volume, name, select, limit, earlier):
        limits.append(limit)
        number, answer = left.pop(0)
        return {"id": number, "failed": 0, "ok": True, "problems": [], "refused": False, "reasons": {}, **answer}
    jobs._job = job
    r = {"pairs": [{"uid": 1001, "gid": 5, "entries": 5}, {"uid": 5, "gid": 2001, "entries": 700}], "jobs": [],
         "failed": 0, "problems": [], "left_alone": 0, "entries": 705}
    jobs._volume("data", r, {"uid": {1001}, "gid": {2001}}, [])
    return limits, r


def test_a_big_job_only_follows_one_that_worked():
    assert run_jobs({"done": 5}, {"done": 700}) == ([None, None], run_jobs({"done": 5}, {"done": 700})[1])
    in_use = {"done": 0, "failed": 5, "ok": False, "problems": ["in use"]}
    assert run_jobs(in_use, {"done": 100}, {"done": 600})[0] == [None, 100, None]
    limits, r = run_jobs({**in_use, "refused": True})
    assert limits == [None] and "nothing more was started" in " ".join(r["problems"])


def test_a_job_that_finds_nothing_although_there_was_something():
    _, r = run_jobs({"done": 5}, {"done": 0})
    assert not r["complete"] and "nothing to work on" in " ".join(r["problems"])


# ---- verify and report ----

def place(state, **more):
    return {"state": state, "complete": state == "clean", "entries": 0, "acls": 0, "uid": {}, "gid": {}, "problems": [],
            "seen": 1_800_000_000, **more}


def test_a_pass_that_failed_counts_for_every_host():
    places = {}
    cli._add_places(places, {"host a": place("clean"), "host b": place("found", entries=3)})
    cli._add_places(places, {"hosts": place("not known", problems=["no inventory"])})
    assert places["host a"]["state"] == "not known" and places["host b"]["state"] == "found"
    first = {}
    cli._add_places(first, {"hosts": place("not known", problems=["no inventory"])})
    cli._add_places(first, {"host a": place("clean")})
    assert first["host a"]["state"] == "not known"


def test_old_ids_on_a_volume_that_is_not_certain_are_found(sf):
    assert sf("verify", "run", "--starfish", data=CLEAN_VOLUME).returncode == 0
    assert sf("verify", "run", "--starfish", data={"scans": [full_scan("data", 20)]}).returncode == 2
    r = sf("verify", "status", "--days", "1")
    assert r.returncode == 1 and "10 entries" not in r.stdout and "on old ids" in r.stdout


def test_a_look_at_one_place_says_nothing_about_another(idremap, looked, record):
    record(ran("web1", changed=5), {"finished": "2026-01-02T01:05:00+00:00"})
    r = idremap("report", "--days", "1", **maps())
    assert r.returncode == 2 and "web1" in r.stdout and "Nothing is left" not in r.stdout


def test_the_order_of_a_map_does_not_matter():
    a, b = [30001, 70001, "a"], [30002, 70002, "b"]
    assert verify.history_key({"uid": [a, b]}, Config()) == verify.history_key({"uid": [b, a]}, Config())


def test_paths_of_one_of_two_volumes_that_is_not_mounted(tmp_path, monkeypatch):
    monkeypatch.setattr(walk, "HOST_DISK", str(tmp_path))
    verify._place.cache_clear()
    (tmp_path / "sf/home").mkdir(parents=True)
    (tmp_path / "sf/home/file").write_text("x")
    paths = [f"{tmp_path}/sf/home/file", *(f"{tmp_path}/sf/projects/lab{n}/file" for n in range(20))]
    (tmp_path / "list").write_bytes(b"".join(p.encode() + b"\0" for p in paths))
    found = verify.look_at_paths(tmp_path / "list", {"uid": set()})
    assert found["not_there"] == [f"{tmp_path}/sf/projects"]
    (tmp_path / "sf/projects").mkdir()           # an empty mount point
    verify._place.cache_clear()
    assert verify.look_at_paths(tmp_path / "list", {"uid": set()})["not_there"] == [f"{tmp_path}/sf/projects"]


def test_one_deleted_directory_among_others_is_not_a_missing_volume(tmp_path, monkeypatch):
    monkeypatch.setattr(walk, "HOST_DISK", "/proc")
    verify._place.cache_clear()
    (tmp_path / "home/a").mkdir(parents=True)
    paths = [*(f"{tmp_path}/home/a/{n}" for n in range(3)), f"{tmp_path}/home/b/gone"]
    for p in paths[:3]:
        open(p, "w").close()
    (tmp_path / "list").write_bytes(b"".join(p.encode() + b"\0" for p in paths))
    assert verify.look_at_paths(tmp_path / "list", {"uid": set()})["not_there"] == []


def test_records_are_private_and_never_written_through_a_link(tmp_path):
    (tmp_path / "victim").write_text("")
    (tmp_path / "records").mkdir()
    (tmp_path / "records" / verify.HISTORY).symlink_to(tmp_path / "victim")
    with pytest.raises(OSError):
        verify.remember(tmp_path / "records", "k", [{"place": "x"}], 0)
    assert (tmp_path / "victim").read_text() == ""


def test_root_does_not_trust_a_records_directory_of_everybody(tmp_path, monkeypatch):
    (tmp_path / "records").mkdir()
    (tmp_path / "records").chmod(0o777)
    monkeypatch.setenv("SUDO_UID", str(os.getuid()))
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with pytest.raises(cli.Stop, match="others can write"):
        cli._records(str(tmp_path / "records"))


def test_what_is_written_is_private(idremap, tree, tmp_path):
    os.umask(0o022)
    idremap("tree", "chown", "--dry-run", "--roots", tree, "--list-files", tmp_path / "list", uid=UIDS)
    assert os.stat(tmp_path / "list").st_mode & 0o077 == 0


def test_the_sudo_password_is_only_asked_for_if_something_needs_it(sf):
    r = sf("verify", "run", "--starfish", data=CLEAN_VOLUME, IDREMAP_VERIFY_TREE_HOST="files1")
    assert r.returncode == 0 and "password" not in r.stderr


# ---- settings and output ----

def test_spaces_in_lists_do_not_count():
    config = load_config({}, {"IDREMAP_SKIP": "/a, /b", "IDREMAP_EXCLUDE_HOSTS": "web1, web2"})
    assert config.skip == ["/a", "/b"]
    assert cli._left_out(config) == {"web1", "web2"}


def test_a_name_that_is_active_on_one_id_is_not_in_the_list_of_the_others(capsys):
    held = {"kind": "uid", "old": 30001, "name": "alice", "processes": 1, "sessions": 0, "members": 0,
            "commands": {"sh": 1}, "by": {}, "members_by": {}, "since": None}
    s = {"host": "h", "complete": True, "error": None, "held": [held], "starts": [], "not_checked": [], "own_login": []}
    cli._report_active({"h": s}, {"uid": {30001: "alice", 30002: "alice", 30003: "bob", 30004: "bob"}}, {}, True)
    assert json.loads(capsys.readouterr().out)["not_active"] == {"uid": ["bob"]}


def test_names_cannot_control_the_terminal(capsys):
    assert words.visible("a\x1b[2K\rb\nc\u202e\udcff") == "a\\x1b[2K\\x0db\nc\\u202e\\xff"
    assert words.visible("Zoë 日本") == "Zoë 日本"


def test_a_directory_with_control_codes_in_its_name(idremap, tmp_path):
    odd = tmp_path / "x\x1b[1A\x1b[2K"
    odd.mkdir()
    r = idremap("tree", "chown", "--dry-run", "--roots", odd, uid=UIDS)
    assert "\x1b" not in r.stdout + r.stderr and "\\x1b" in r.stdout


def test_a_name_that_is_not_utf8_does_not_stop_the_output(idremap, tmp_path):
    odd = os.path.join(os.fsencode(tmp_path), b"x\xff")
    try:
        os.mkdir(odd)
    except OSError:
        pytest.skip("this filesystem only takes names in UTF-8")
    r = idremap("tree", "chown", "--dry-run", "--roots", os.fsdecode(odd), uid=UIDS, PYTHONUTF8="0",
                LC_ALL="C.UTF-8", PYTHONIOENCODING="utf-8:strict")
    assert r.returncode == 0 and "bug" not in r.stderr and "\\xff" in r.stdout


def test_a_root_on_the_disk_of_the_host_itself_is_mentioned(idremap, tree, tmp_path):
    summary = scan({"tree": True, "roots": [str(tree)], "uid": {"30001": [70001, "x"]}})
    assert "host_disk" in summary["walked"][0]


# ---- containers ----

@pytest.mark.parametrize("line, kind", [
    (f"RUN usermod -u {ANN} app", "uid"), (f"RUN usermod --uid={ANN} app", "uid"), (f"RUN groupmod -g {LAB} app", "gid"),
    (f"RUN chgrp -R {LAB} /data", "gid"), (f"RUN chown -R :{LAB} /data", "gid"), (f"COPY --chown=:{LAB} a b", "gid")])
def test_more_ways_to_set_an_id(line, kind):
    wanted = containers.Wanted({"uid": {str(ANN): "ann"}, "gid": {str(LAB): "lab"}})
    assert [u["kind"] for u in containers.in_text(line, wanted)[0]] == [kind]


def test_a_file_that_is_no_file_or_has_a_very_long_line(tmp_path, capsys):
    os.mkfifo(tmp_path / "compose.yml")
    (tmp_path / "compose.yaml").write_text("user: " + " " * 50_000 + f"\nuser: {ANN}\n")
    files = containers.Files(containers.Wanted({"uid": {str(ANN): "ann"}}))
    files.look(str(tmp_path / "compose.yml"))
    files.look(str(tmp_path / "compose.yaml"))
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert "not a regular file" in events[0]["why"] and not files.complete
    assert any("very long" in e.get("why", "") for e in events)
    assert any(e["event"] == "file" and e["uses"][0]["line"] == 2 for e in events)


def test_a_group_by_name_is_looked_up_in_the_container():
    class Engine:
        def accounts(self, container, file):
            return {"staff": ["staff", "x", str(LAB)]} if file == "group" else {}
    assert containers.group_of(Engine(), "c", "staff") == str(LAB) and containers.group_of(Engine(), "c", "7") == "7"
    with pytest.raises(LookupError):
        containers.group_of(Engine(), "c", "nobody-knows")


def test_only_the_real_pause_is_left_out():
    now = {"kubernetes": True, "commands": {"pause"}, "uid": {65535}, "gid": {65535}}
    assert containers.is_pause(now) and not containers.is_pause({**now, "uid": {ANN}})
