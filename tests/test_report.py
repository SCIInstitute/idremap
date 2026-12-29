# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""One page: what was changed, what is left, and for how long it has been clean."""
import json
import time

import pytest

from test_apply import GID, OTHER, needs_group, tree  # noqa: F401 (tree is a fixture)
from test_sf_apply import apply  # noqa: F401 (a fixture)
from test_starfish import sf  # noqa: F401 (a fixture)

DAYS = ("--days", "1")
OLD, NEW = 30001, 1200001
RESULT = {"root": True, "host": "h", "complete": True, "changed": 0, "joined": 0, "too_new": 0, "acl": False,
          "not_restored": [], "error": None}
DOWN = {"host": None, "complete": False, "error": "unreachable"}
END = {"finished": "2026-01-02T01:05:00+00:00"}


def maps(old=OLD, new=NEW, more=""):
    return {"gid": f"old,new,name\n{old},{new},lab\n{more}", "IDREMAP_VALID_OLD_GIDS": "1000-9999999"}


@pytest.fixture
def record(tmp_path):
    """Write the record of a run as idremap would, for what can't be made to happen here."""
    folder = tmp_path / "idremap-records"

    def _record(*lines, what="local-chown", hour=1, gid=None, cut=""):
        folder.mkdir(exist_ok=True)
        job = {"gid": gid or {str(OLD): [NEW, "lab"]}}
        start = {"started": f"2026-01-02T{hour:02}:00:00+00:00", "command": ["idremap"], "job": job,
                 "hosts": [x["host"] for x in lines if "host" in x]}
        text = "".join(json.dumps(x) + "\n" for x in (start, *lines))
        (folder / f"20260102T{hour:02}0000.000000Z-admin-1-{what}.jsonl").write_text(text + cut)
    return _record


@pytest.fixture
def looked(idremap, tmp_path):
    """verify run on an empty directory, which is always clean."""
    (tmp_path / "shared").mkdir()
    r = idremap("verify", "run", "--trees", tmp_path / "shared", **maps())
    assert r.returncode == 0, r.stdout + r.stderr


def ran(name, **result):
    return {"host": name, "result": {**RESULT, **result}}


@needs_group
def test_the_whole_story(idremap, tree):
    here = maps(GID, OTHER)
    assert idremap("tree", "chown", "--apply", "--roots", tree, **here).returncode == 0
    assert idremap("verify", "run", "--trees", tree, **here).returncode == 0
    r = idremap("report", *DAYS, **here)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "4 entries changed in 1 run" in r.stdout and f"tree chown, {tree}: 4 changed, done" in r.stdout
    assert "1 of 1 place clean on 1 day or more" in r.stdout and "1 of 1 group clear" in r.stdout
    assert "Nothing is left" in r.stdout


@needs_group
def test_what_is_left(idremap, tree):
    idremap("verify", "run", "--trees", tree, **maps(GID, OTHER))
    r = idremap("report", *DAYS, **maps(GID, OTHER))
    assert r.returncode == 1 and f"tree {tree}: 4 entries on old ids" in r.stdout
    assert "Nothing was changed" in r.stdout and "Nothing is left" not in r.stdout


def test_clean_but_not_for_long_enough(idremap, looked):
    r = idremap("report", **maps())
    assert r.returncode == 1 and "0 of 1 place clean on 7 days or more" in r.stdout
    assert "Nothing was found the last time" in r.stdout and "Nothing is left" not in r.stdout


def test_nobody_looked_yet(idremap, record):
    record(ran("a", changed=3), END)
    r = idremap("report", **maps())
    assert r.returncode == 2 and "3 entries changed" in r.stdout
    assert "NOT KNOWN" in r.stdout and "verify run" in r.stdout and "with these maps" in r.stdout


def test_no_gaps_when_nothing_was_changed(idremap, looked):
    assert "\n\n\n" not in idremap("report", **maps()).stdout


def test_without_any_records(idremap):
    r = idremap("report", **maps())
    assert r.returncode == 2 and "idremap-records" in r.stderr and r.stdout == ""


def test_nobody_looked_since_the_last_change(idremap, record, looked):
    assert "nobody has looked since" not in idremap("report", *DAYS, **maps()).stdout
    late = {"finished": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 60))}
    record(ran("a", changed=0), late)
    assert idremap("report", *DAYS, **maps()).returncode == 0
    record(ran("a", changed=1), late)
    r = idremap("report", *DAYS, **maps())
    assert r.returncode == 2 and "NOT KNOWN for host a" in r.stdout and "nobody has looked since" in r.stdout
    # A host that is gone for good can be left out.
    assert idremap("report", *DAYS, "--exclude-hosts", "a", **maps()).returncode == 0
    assert idremap("report", *DAYS, "--exclude-places", "host a", **maps()).returncode == 0


def test_hosts_that_were_not_reached(idremap, record):
    record(ran("a", changed=3), ran("b", **DOWN), ran("c", complete=False, changed=2), END)
    assert "local chown, 3 hosts: 5 changed, 1 of 3 hosts done" in idremap("report", **maps()).stdout
    out = idremap("report", "-v", **maps()).stdout
    assert "PARTLY DONE: c" in out and "NOT DONE: b" in out


def test_a_run_that_was_stopped(idremap, record):
    record(ran("a", changed=3), cut='{"host": "b", "resu')
    out = idremap("report", **maps()).stdout
    assert "at least 3 changed, NOT FINISHED" in out and "At least 3 entries changed" in out


def test_a_damaged_record_is_not_left_out_quietly(idremap, record, looked):
    record(cut='nonsense\n{"finished": "2026-01-02T01:05:00+00:00"}\n')
    r = idremap("report", *DAYS, **maps())
    assert r.returncode == 2 and "CAN'T READ" in r.stdout and "admin-1-local-chown.jsonl" in r.stdout


def test_runs_with_other_ids_do_not_add_up(idremap, record):
    record(ran("a", changed=3), END, hour=1)
    record(ran("a", changed=100), END, hour=2, gid={str(NEW): [OLD, "lab"]})       # somebody went back
    out = idremap("report", **maps()).stdout
    assert "3 entries changed in 1 run" in out
    assert "1 run with other ids" in out and "100 changed" in out


def test_a_run_for_a_few_people_counts(idremap, record):
    record(ran("a", changed=3), END)
    assert "3 entries changed in 1 run" in idremap("report", **maps(more="30077,1200051,quiet\n")).stdout


def test_acls_are_counted_on_their_own(idremap, record):
    record(ran("a", changed=3), END, hour=1)
    record(ran("a", changed=2, acl=True), END, hour=2, what="local-acl")
    out = idremap("report", **maps()).stdout
    assert "3 entries changed in 1 run" in out and "ACLs of 2 entries changed in 1 run" in out


def test_what_was_left_alone_is_said(idremap, record):
    record(ran("a", changed=3, too_new=7, not_restored=[{"path": "/x"}]), END)
    out = idremap("report", **maps()).stdout
    assert "7 left because of their age" in out and "1 lost setuid, setgid or capabilities" in out


@needs_group
def test_starfish_jobs(apply, idremap, tmp_path):
    apply()
    out = idremap("report", "--records", tmp_path / "records", **maps(GID, OTHER)).stdout
    assert "3 entries changed in 1 run" in out and "sf chown, volume data: 3 changed, done" in out


@needs_group
def test_a_failed_starfish_job(apply, idremap, tmp_path):
    apply(job={"state": "failed"})
    out = idremap("report", "--records", tmp_path / "records", **maps(GID, OTHER)).stdout
    assert "PARTLY DONE" in out


def test_hosts_nobody_could_check(tmp_path):
    from idremap.cli import _headline, _place_lines
    down = {f"host h{n}": {"state": "not known", "entries": 0, "looked": 0, "days": 0} for n in range(12)}
    places = {**down, "host up": {"state": "clean", "entries": 0, "looked": 0, "days": 9}}
    lines = _place_lines(places, {"host up"}, 7, short=True)
    assert lines[0].startswith("12 hosts: NOT KNOWN, never found clean: h0 h1 h10 h11 h2") and len(lines) == 2
    text = _headline(places, {"host up"}, [], 7)
    assert text == "NOT KNOWN for 12 of 13 places, which could not be checked the last time. Nothing was found in the rest."


def test_json(idremap, record):
    record(ran("a", changed=3), END)
    r = idremap("report", "--json", **maps())
    out = json.loads(r.stdout)
    assert r.returncode == 2 and out["runs"][0]["changed"] == 3 and out["runs"][0]["what"] == "local chown"
    assert out["places"] == {} and out["other_runs"] == [] and out["unreadable"] == {} and out["enough"] is False


def test_it_only_reads(idremap, record, tmp_path):
    record(ran("a", changed=3), END)
    folder = tmp_path / "idremap-records"
    before = {f: f.read_bytes() for f in folder.iterdir()}
    idremap("report", **maps())
    assert {f: f.read_bytes() for f in folder.iterdir()} == before
