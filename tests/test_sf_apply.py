# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""sf chown --apply. The pretend Starfish runs the real command of each job, on real files in a temporary directory."""
import json
import os
import shutil

import pytest
from idremap.jobs import explain, reasons
from test_apply import GID, OTHER, needs_group, tree  # noqa: F401 (tree is a fixture)
from test_starfish import entry, full_scan, monitor, sf  # noqa: F401 (sf is a fixture)

pytestmark = needs_group
APPLY = ("sf", "chown", "--apply")
needs_ansible = pytest.mark.skipif(not shutil.which("ansible"), reason="needs Ansible")


@pytest.fixture
def apply(sf, tree, tmp_path):
    def _apply(*args, new=OTHER, job=None, mode=APPLY, entries=None, **env):
        found = entries or [entry(str(p.relative_to(tree)).replace(".", ""), "d" if p.is_dir() else "f", 0,
                                  p.lstat().st_gid) for p in [tree, *sorted(tree.rglob("*"))] if not p.is_symlink()]
        data = {"volumes": {"data": {"entries": found, "mount": str(tree)}}, "job": job or {},
                "scans": [full_scan("data")]}
        return sf(*mode, *args, uid=None, gid=f"old,new,name\n{GID},{new},lab\n", data=data,
                  **{"IDREMAP_VALID_OLD_GIDS": "1000-9999999", "IDREMAP_AGENT_DIR": str(tmp_path / "agent"),
                     "IDREMAP_POLL": "1", "IDREMAP_RECORDS": str(tmp_path / "records"), **env})
    return _apply


def groups(tree):
    return {p.lstat().st_gid for p in [tree, *tree.rglob("*")] if not p.is_symlink()}


def commands(tmp_path, *kind):
    lines = [json.loads(line) for line in (tmp_path / "sf.json.log").read_text().splitlines()]
    return [c for c in lines if c[:2] == list(kind)]


def test_everything_moves(apply, tree, tmp_path):
    r = apply()
    assert r.returncode == 0, r.stdout + r.stderr
    assert groups(tree) == {OTHER} and "data: 3 done of 3 entries on old ids" in r.stdout
    assert apply(mode=("sf", "chown", "--dry-run")).returncode == 0


def test_the_dry_run_starts_no_job_and_writes_nothing(apply, tree, tmp_path):
    assert apply(mode=("sf", "chown", "--dry-run")).returncode == 1
    assert commands(tmp_path, "job", "start") == [] and groups(tree) == {GID}
    assert not (tmp_path / "agent").exists() and not (tmp_path / "records").exists()


def test_how_a_job_is_started(apply, tmp_path):
    apply("--workers-per-agent", "3")
    [start] = commands(tmp_path, "job", "start")
    # --yes: it can ask for confirmation. --no-prescan: that would scan the whole volume first.
    for word in ("--yes", "--no-prescan", "--paths-via-stdin", "--no-post-verification", "--gid", str(GID)):
        assert word in start
    assert start[start.index("--workers-per-agent") + 1] == "3" and "--wait" not in start


def test_every_run_has_its_own_job_name(apply, tmp_path):
    # Starfish skips entries that a job with the same name already did.
    apply(new=54321)
    apply(new=54321)
    names = [c[c.index("--job-name") + 1] for c in commands(tmp_path, "job", "start")]
    assert len(names) == 2 and len(set(names)) == 2


def test_workers_for_one_volume(apply, tmp_path):
    apply("--volume-workers", "data=9")
    [start] = commands(tmp_path, "job", "start")
    assert start[start.index("--workers-per-agent") + 1] == "9"


@pytest.mark.parametrize("text", ["data", "data=0", "data=x", "=3", "dta=3"])
def test_bad_workers_are_refused(apply, tree, text):
    r = apply("--volume-workers", text)
    assert r.returncode == 2 and text in r.stderr and groups(tree) == {GID}


def test_a_small_job_goes_first(apply, tree, tmp_path):
    for n in range(150):
        (tree / f"f{n}").write_text("x")
    assert apply().returncode == 0 and groups(tree) == {OTHER}
    first, second = commands(tmp_path, "job", "start")
    assert first[first.index("--limit") + 1] == "100" and "--limit" not in second


def test_if_the_small_job_fails_nothing_else_starts(apply, tree, tmp_path):
    for n in range(150):
        (tree / f"f{n}").write_text("x")
    r = apply(new=54321)
    assert r.returncode == 2 and len(commands(tmp_path, "job", "start")) == 1 and groups(tree) == {GID}
    assert "data: NOT DONE" in r.stdout and "Operation not permitted" in r.stdout and "root squash" in r.stdout


def test_a_file_somebody_used_does_not_stop_the_rest(apply, tree, tmp_path):
    for n in range(150):
        (tree / f"f{n}").write_text("x")
    r = apply(job={"changed": ["f0"]})               # sorted, so it is in the small job
    assert r.returncode == 2 and len(commands(tmp_path, "job", "start")) == 2
    assert os.stat(tree / "f0").st_gid == GID and os.stat(tree / "f149").st_gid == OTHER


def test_a_failed_job_is_not_success(apply):
    r = apply(new=54321)
    assert r.returncode == 2 and "3 failed" in r.stdout and "0 of 1 volume done" in r.stdout


def test_entries_that_changed_since_the_scan_are_named_as_such(apply, tree):
    r = apply(job={"changed": ["sub/file"]})
    assert r.returncode == 2 and os.stat(tree / "sub/file").st_gid == GID and os.stat(tree / "sub").st_gid == OTHER
    assert "changed since the catalog was made" in r.stdout and "1 failed" in r.stdout


def test_a_job_that_did_not_start(apply, tree):
    r = apply(job={"refuse": True})
    assert r.returncode == 2 and "too many jobs" in r.stdout and groups(tree) == {GID}


def test_a_connection_lost_while_starting_does_not_start_it_twice(apply, tree, tmp_path):
    r = apply(job={"lost": True})
    assert r.returncode == 0 and len(commands(tmp_path, "job", "start")) == 1 and groups(tree) == {OTHER}


def test_a_job_that_was_stopped_is_not_success(apply):
    r = apply(job={"state": "stopped"})
    assert r.returncode == 2 and "stopped" in r.stdout


def test_no_jobs_on_an_old_catalog(apply, tree, tmp_path, sf):
    r = apply("--max-catalog-age", "1", entries=[entry("sub", "d", 0, GID)])
    assert r.returncode == 0
    data = {"volumes": {"data": {"entries": [entry("sub", "d", 0, 30050)], "mount": str(tree)}},
            "scans": [full_scan("data", 30)]}
    r = sf(*APPLY, data=data, IDREMAP_AGENT_DIR=str(tmp_path / "agent"), IDREMAP_RECORDS=str(tmp_path / "records"))
    assert r.returncode == 2 and "nothing was started" in r.stdout
    assert len(commands(tmp_path, "job", "start")) == 1


def test_a_skipped_directory_itself_stays(apply, tree):
    assert apply("--skip", "data:sub").returncode == 0
    assert os.stat(tree / "sub").st_gid == GID and os.stat(tree / "sub/file").st_gid == GID
    assert os.stat(tree).st_gid == OTHER


def test_the_record(apply, tmp_path):
    r = apply()
    [name] = (tmp_path / "records").iterdir()
    lines = [json.loads(line) for line in name.read_text().splitlines()]
    assert f"record: {name}" in r.stdout and "started" in lines[0] and lines[0]["maps"]["gid"][str(GID)] == [OTHER, "lab"]
    assert lines[1]["before"]["entries"] == 3 and lines[1]["volume"] == "data"
    assert lines[2]["job"]["done"] == 3 and "finished" in lines[-1]


def test_agent_dir_is_needed(apply, tree):
    r = apply(IDREMAP_AGENT_DIR="")
    assert r.returncode == 2 and groups(tree) == {GID}


@pytest.mark.parametrize("folder", ["relative/dir", "/with space", "/x;id", "/x/../y"])
def test_bad_agent_dir(apply, folder):
    r = apply("--agent-dir", folder)
    assert r.returncode == 2 and "agent-dir" in r.stderr


def test_an_agent_dir_where_others_can_write(apply, tree, tmp_path):
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent").chmod(0o777)
    r = apply()
    assert r.returncode == 2 and "others can write" in r.stderr and groups(tree) == {GID}


def test_nothing_to_do_needs_no_agents(apply, tmp_path):
    r = apply(entries=[entry("", "d")])
    assert r.returncode == 0 and not (tmp_path / "agent").exists()


def test_an_accelerated_catalog_is_mentioned(apply):
    assert "catalog does not know about these changes yet" in apply().stdout


def test_json(apply):
    out = json.loads(apply("--json").stdout)
    v = out["volumes"]["data"]
    assert out["complete"] is True and v["done"] == 3 and v["jobs"][0]["failed"] == 0 and v["jobs"][0]["name"]


def test_uids_first_then_the_gids_that_are_left():
    from idremap.jobs import parts
    pairs = [{"uid": 1, "gid": 5, "entries": 2}, {"uid": 1, "gid": 9, "entries": 1}, {"uid": 7, "gid": 5, "entries": 4},
             {"uid": 7, "gid": 6, "entries": 3}, {"uid": 2, "gid": 6, "entries": 1}]
    found = parts(pairs, {"uid": {1, 2}, "gid": {5, 6}}, 1000)
    assert found == [(["--uid", "1", "--uid", "2"], 4),
                     (["--gid", "5", "--gid", "6", "--not", "--uid", "1", "--not", "--uid", "2"], 7)]
    assert [n for _, n in parts(pairs, {"uid": {1, 2}, "gid": {5, 6}}, 1)] == [3, 1, 4, 3]


@needs_ansible
def test_agents_through_ansible(apply, tree, tmp_path):
    (tmp_path / "ansible.cfg").write_text("[defaults]\n")
    (tmp_path / "inventory").write_text("agent.example.org ansible_connection=local\n"
                                        "gone ansible_host=127.0.0.1 ansible_port=1 ansible_connection=ssh\n")
    ansible = {"ANSIBLE_CONFIG": str(tmp_path / "ansible.cfg"), "ANSIBLE_REMOTE_TMP": str(tmp_path / "remote")}
    r = apply("--agent-hosts", "agent.example.org,gone", "--inventory", tmp_path / "inventory", "--become", "no", **ansible)
    assert r.returncode == 2 and "gone" in r.stderr and groups(tree) == {GID}
    r = apply("--agent-hosts", "agent.example.org", "--inventory", tmp_path / "inventory", "--become", "no", **ansible)
    assert r.returncode == 0, r.stdout + r.stderr
    assert groups(tree) == {OTHER}


def test_an_agent_without_the_script_is_explained():
    # What Starfish 6.7 really says when the script is not there.
    lost = "Command did not return result for 100 paths (limited: to 10): ['/data/a/f45', '/data/a/f134', '/da"
    found = reasons([{"error_message": "/usr/bin/python3: can't open file '/opt/x/idremap-walk.py': [Errno 2] No such "
                      "file or directory"}, {"error_message": lost}])
    script, silent = [explain(why, example) for why, example in found.items()]
    assert script.endswith("No such file or directory (that agent can't see --agent-dir: use a shared directory or "
                           "--agent-hosts)")
    assert silent == "no answer for 100 paths, for example /data/a/f45"


def test_a_reason_with_a_hint_and_an_example():
    [(why, example)] = reasons([{"error_message": "idremap: Disk quota exceeded: /data/f1"}]).items()
    assert explain(why, example) == ("Disk quota exceeded (the new owner is over quota: raise it and run this again), "
                                     "for example /data/f1")


@needs_ansible
def test_a_temp_folder_that_ansible_cannot_use(apply, tree, tmp_path):
    (tmp_path / "ansible.cfg").write_text("[defaults]\n")
    (tmp_path / "inventory").write_text("".join(f"agent{n}.example.org ansible_connection=local\n" for n in (1, 2)))
    (tmp_path / "remote").write_text("a file, so no directory can be made here")
    r = apply("--agent-hosts", "all", "--inventory", tmp_path / "inventory", "--become", "no",
              ANSIBLE_CONFIG=str(tmp_path / "ansible.cfg"), ANSIBLE_REMOTE_TMP=str(tmp_path / "remote"))
    assert r.returncode == 2 and groups(tree) == {GID}
    last = r.stderr.splitlines()[-1]
    assert "agent1.example.org, agent2.example.org: " in last and last.count("ANSIBLE_REMOTE_TMP") == 1
    assert str(tmp_path / "remote") in last and "mkdir" not in last


def test_many_files_that_somebody_used_are_one_line(apply, tree):
    for n in range(8):
        (tree / f"f{n}").write_text("x")
    r = apply(job={"changed": [f"f{n}" for n in range(8)]})
    assert r.returncode == 2 and "8 failed" in r.stdout and r.stdout.count("mtime changed") == 1
    assert f"Starfish checked first: file mtime changed, for example {tree}/f" in r.stdout


def test_a_refusal_among_files_that_somebody_used_still_stops_the_rest(apply, tree, tmp_path):
    for n in range(150):
        (tree / f"f{n}").write_text("x")
    r = apply(new=54321, job={"changed": ["f0"], "state": "done"})
    assert r.returncode == 2 and len(commands(tmp_path, "job", "start")) == 1


def test_a_file_that_failed_in_both_jobs_is_one_failure(apply, tree):
    for n in range(150):
        (tree / f"f{n}").write_text("x")
    v = json.loads(apply("--json", job={"changed": ["f0"]}).stdout)["volumes"]["data"]
    assert [j["failed"] for j in v["jobs"]] == [1, 1]
    assert v["failed"] == 1 and v["done"] == v["entries"] - 1


def test_the_second_name_of_a_file_is_explained():
    # Changing the first name of a hard link gives the file a new ctime, so Starfish refuses its other names.
    [(why, example)] = reasons([{"error_message": 'path="/data/b" pre-verification: file ctime changed from 1 to 2'}]).items()
    assert "several names" in explain(why, example) and "verify paths" in explain(why, example)


def test_too_many_ids_for_ssh_are_noticed_before_anything_starts(tmp_path):
    from idremap.config import Config
    from idremap.jobs import Jobs

    class Sf:
        host = "server"

        def ask(self, *args):
            raise AssertionError("nothing may be started")
    old = range(1_000_000, 1_008_000)
    pairs = [{"uid": u, "gid": 7, "entries": 1} for u in old] + [{"uid": 5, "gid": 30050, "entries": 1}]
    r = {"pairs": pairs, "entries": len(pairs), "problems": [], "left_alone": 0, "jobs": [], "done": 0, "failed": 0}
    Jobs(Sf(), Config(agent_dir="/x"), "run", None).run_all({"data": r}, {"uid": set(old), "gid": {30050}}, {}, {}, 0)
    assert r["complete"] is False and "--users" in r["problems"][0] and "server" in r["problems"][0]
