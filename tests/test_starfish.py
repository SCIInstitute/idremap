# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
import json
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SF = f"{sys.executable} {Path(__file__).with_name('fake_sf.py')}"
UIDS = "old,new,name\n30001,1200001,alice\n30002,1200002,bob\n"
GIDS = "old,new,name\n30050,1200050,lab\n"
DRY = ("sf", "chown", "--dry-run")
DAY = 86400


def entry(path, type_="f", uid=0, gid=0, **more):
    return {"path": path, "type": type_, "uid": uid, "gid": gid, "mtime": time.time(), "atime": time.time(), **more}


def full_scan(volume, days_ago=0.1, type_="diff", state="done", startpoints=("",)):
    return {"volume": volume, "type": type_, "creation_time": time.time() - days_ago * DAY,
            "crawler_options": {"startpoints": list(startpoints)}, "state": {"name": state}}


def monitor(volume, minutes_ago=15, behind=0, state="monitor_in_progress"):
    seen = datetime.now(timezone(timedelta(hours=-7))) - timedelta(minutes=minutes_ago)
    return {"volume": volume, "type": "monitor_out_of_sync", "state": {"name": state},
            "generated_events": 1000 + behind, "loaded_events": 1000,
            "event_monitor": {"last_snapshot_timestamp": seen.strftime("%Y-%m-%d %H:%M:%S %z MST")}}


ENTRIES = [entry("", "d"), entry("home", "d"), entry("home/alice", "d", 30001, 30050),
           entry("home/alice/a", "f", 30001, 30050), entry("home/alice/b", "f", 30001, 7),
           entry("home/alice/link", "l", 30001, 7), entry("home/alice/socket", "s", 30001, 7),
           entry("home/bob", "d", 30002, 7), entry("lab", "d", 0, 30050), entry("lab/x", "f", 5, 30050)]


@pytest.fixture
def sf(idremap, tmp_path):
    """Run idremap against the pretend Starfish. `data` replaces parts of a healthy one with a single volume."""
    def _sf(*args, data=None, uid=UIDS, gid=GIDS, **env):
        given = {"volumes": {"data": {"entries": ENTRIES}}, "scans": [full_scan("data")], **(data or {})}
        (tmp_path / "sf.json").write_text(json.dumps(given))
        return idremap(*args, uid=uid, gid=gid, **{"IDREMAP_SF_COMMAND": SF, "FAKE_SF": str(tmp_path / "sf.json"),
                                                   **env})
    return _sf


def volumes(result):
    return json.loads(result.stdout)["volumes"]


def test_a_mode_is_required(sf):
    r = sf("sf", "chown")
    assert r.returncode == 2 and "--dry-run" in r.stderr and "--apply" in r.stderr


def test_counts_every_kind_of_entry_once(sf):
    r = sf(*DRY, "--json")
    v = volumes(r)["data"]
    assert (v["complete"], r.returncode) == (True, 1)
    # home/alice and home/alice/a are on an old uid and an old gid. They are still one entry each.
    assert v["entries"] == 8
    assert v["types"] == {"files": 3, "dirs": 3, "links": 1, "other": 1}
    assert v["uid"] == {"30001": 5, "30002": 1} and v["gid"] == {"30050": 4}


def test_shows_which_uid_and_gid_come_together(sf):
    pairs = volumes(sf(*DRY, "--json"))["data"]["pairs"]
    assert {"uid": 30001, "gid": 30050, "entries": 2} in pairs and {"uid": 5, "gid": 30050, "entries": 1} in pairs
    assert sum(p["entries"] for p in pairs) == 8


def test_nothing_on_old_ids_is_success(sf):
    r = sf(*DRY, data={"volumes": {"data": {"entries": [entry("", "d")]}}})
    assert r.returncode == 0 and "1 of 1 volume checked, 0 entries on old ids" in r.stdout


def test_a_failed_query_is_never_a_zero(sf):
    two = {"volumes": {"data": {"entries": ENTRIES}, "bad": {}}, "broken": ["bad"],
           "scans": [full_scan("data"), full_scan("bad")]}
    r = sf(*DRY, data=two)
    assert r.returncode == 2 and "bad: NOT CERTAIN" in r.stdout and "could not connect" in r.stdout
    assert "1 of 2 volumes checked" in r.stdout


@pytest.mark.parametrize("answer", ["", "null", "{}", "[{}]", '[{"uid": 30001, "gid": 7}]', "[{", '["x"]',
                                    '[{"uid": 4, "gid": 4, "count": 1}]'])
def test_an_answer_that_makes_no_sense_is_not_a_zero(answer):
    from idremap.starfish import StarfishError, read_counts
    with pytest.raises(StarfishError):
        read_counts(answer, "uid", {30001})


def test_no_sf_command_here(sf):
    r = sf(*DRY, IDREMAP_SF_COMMAND="no-such-command")
    assert r.returncode == 2 and "no-such-command" in r.stderr


def test_volumes_can_be_chosen_and_the_others_are_named(sf):
    two = {"volumes": {"data": {"entries": ENTRIES}, "copy": {"entries": ENTRIES}}, "scans": [full_scan("data")]}
    r = sf(*DRY, "--volumes", "data", data=two)
    assert r.returncode == 1 and "not looked at: copy" in r.stdout
    assert json.loads(sf(*DRY, "--volumes", "data", "--json", data=two).stdout)["not_looked_at"] == ["copy"]


def test_an_unknown_volume_stops_the_run(sf):
    r = sf(*DRY, "--volumes", "data,dta")
    assert r.returncode == 2 and "dta" in r.stderr and r.stdout == ""


def test_only_some_users(sf):
    r = sf(*DRY, "--users", "bob", "--json")
    v = volumes(r)["data"]
    assert v["entries"] == 1 and v["gid"] == {} and json.loads(r.stdout)["not_checked"] == {"gid": "not asked for"}


def test_age(sf):
    old = time.time() - 100 * DAY
    data = {"volumes": {"data": {"entries": [entry("old", uid=30001, mtime=old), entry("new", uid=30001)]}}}
    assert volumes(sf(*DRY, "--mtime", "+90d", "--json", data=data))["data"]["entries"] == 1
    assert volumes(sf(*DRY, "--mtime=-90d", "--json", data=data))["data"]["entries"] == 1
    assert volumes(sf(*DRY, "--mtime", "+90d", "--atime", "+90d", "--json", data=data))["data"]["entries"] == 0
    r = sf(*DRY, "--mtime", "+90d", data=data)
    assert "only entries last changed more than 90 days ago" in r.stdout


def test_skip_leaves_out_what_is_inside(sf):
    r = sf(*DRY, "--skip", "data:home/alice", "--json")
    v = volumes(r)["data"]
    # A Starfish filter can only leave out what is inside. The directory itself is taken off afterwards.
    assert v["entries"] == 3 and v["complete"] is True and v["skipped"] == ["home/alice"]
    assert v["uid"] == {"30002": 1} and v["types"]["dirs"] == 2
    assert "home/alice: skipped" in sf(*DRY, "--skip", "data:/home/alice/").stdout


def test_a_skipped_directory_inside_another_is_taken_off_once(sf):
    data = {"volumes": {"data": {"entries": [entry("a", "d", 30001), entry("a/b", "d", 30001), entry("c", uid=30001)]}}}
    v = volumes(sf(*DRY, "--skip", "data:a", "data:a/b", "--json", data=data))["data"]
    assert v["entries"] == 1 and v["pairs"] == [{"uid": 30001, "gid": 0, "entries": 1}]


def test_a_skipped_directory_of_the_wrong_age_is_not_taken_off_twice(sf):
    data = {"volumes": {"data": {"entries": [entry("a", "d", 30001), entry("c", uid=30001, mtime=5)]}}}
    assert volumes(sf(*DRY, "--skip", "data:a", "--mtime", "+90d", "--json", data=data))["data"]["entries"] == 1


def test_skip_does_not_match_names_that_only_start_the_same(sf):
    data = {"volumes": {"data": {"entries": [entry("a.b", "d"), entry("a.b/x", uid=30001), entry("a.bc/x", uid=30001),
                                             entry("aXb/x", uid=30001)]}}}
    assert volumes(sf(*DRY, "--skip", "data:/a.b", "--json", data=data))["data"]["entries"] == 2


def test_a_skipped_directory_that_does_not_exist_is_a_problem(sf):
    # Starfish itself gives an empty answer and no error for a misspelled path.
    r = sf(*DRY, "--skip", "data:home/alcie")
    assert r.returncode == 2 and "home/alcie" in r.stdout and "NOT CERTAIN" in r.stdout


@pytest.mark.parametrize("skip", ["home/alice", "data:", "data:/", "nope:home", "data:../x"])
def test_bad_skip_is_refused(sf, skip):
    r = sf(*DRY, "--skip", skip)
    assert r.returncode == 2 and skip in r.stderr and r.stdout == ""


def test_the_catalog_date_of_a_scheduled_volume(sf):
    v = volumes(sf(*DRY, "--json", data={"scans": [full_scan("data", 5), full_scan("data", 2)]}))["data"]
    assert v["catalog"]["kind"] == "scheduled"
    assert 1.9 * DAY < time.time() - datetime.fromisoformat(v["catalog"]["date"]).timestamp() < 2.1 * DAY


@pytest.mark.parametrize("scan", [
    full_scan("data", 30), full_scan("data", type_="mtime"), full_scan("data", state="fail"),
    full_scan("data", startpoints=["home"])], ids=["old", "mtime", "failed", "part"])
def test_an_old_catalog_is_not_complete(sf, scan):
    # An mtime scan doesn't notice a changed owner, and a scan of one directory says nothing about the rest.
    r = sf(*DRY, data={"scans": [scan], "volumes": {"data": {"entries": [entry("", "d")]}}})
    assert r.returncode == 2 and "NOT CERTAIN" in r.stdout and "full scan" in r.stdout


def test_the_age_of_a_catalog_just_over_the_limit_is_clear(sf):
    assert "8.1 days old, and the limit is 8" in sf(*DRY, data={"scans": [full_scan("data", 8.1)]}).stdout


def test_how_old_a_catalog_may_be_is_a_setting(sf):
    assert sf(*DRY, "--max-catalog-age", "40", data={"scans": [full_scan("data", 30)]}).returncode == 1


def test_an_accelerated_volume(sf):
    v = volumes(sf(*DRY, "--json", data={"scans": [], "pending": [monitor("data", behind=12)]}))["data"]
    assert v["complete"] is True and v["catalog"]["kind"] == "accelerated" and v["catalog"]["waiting"] == 12


def test_an_accelerator_that_has_stopped_does_not_count(sf):
    r = sf(*DRY, data={"scans": [], "pending": [monitor("data", state="monitor_failing")]})
    assert r.returncode == 2 and "NOT CERTAIN" in r.stdout
    r = sf(*DRY, data={"scans": [], "pending": [monitor("data", minutes_ago=60 * 24 * 20)]})
    assert r.returncode == 2 and "NOT CERTAIN" in r.stdout


def test_many_ids_are_asked_in_parts(sf, tmp_path):
    uids = "old,new,name\n" + "".join(f"{30000 + n},{1200000 + n},user{n}\n" for n in range(1, 1201))
    entries = [entry(f"f{n}", uid=30000 + n) for n in range(1, 1201)]
    v = volumes(sf(*DRY, "--json", uid=uids, gid=None, data={"volumes": {"data": {"entries": entries}}}))["data"]
    assert v["entries"] == 1200 and len(v["uid"]) == 1200
    asked = [json.loads(line) for line in (tmp_path / "sf.json.log").read_text().splitlines()]
    assert max(a.count("--uid") for a in asked) == 500


def test_only_reads(sf, tmp_path):
    sf(*DRY)
    asked = [json.loads(line)[:2] for line in (tmp_path / "sf.json.log").read_text().splitlines()]
    assert {tuple(a[:1]) if a[0] == "query" else tuple(a) for a in asked} == {
        ("query",), ("volume", "list"), ("scan", "pending"), ("scan", "list")}


def test_output_for_people(sf):
    out = sf(*DRY).stdout
    assert "data: 8 entries on old ids (3 files, 3 directories, 1 link, 1 other)" in out
    assert "uid 30001 -> 1200001 (alice): 5" in out and "gid 30050 -> 1200050 (lab): 4" in out


def test_never_more_questions_at_once_than_asked_for(monkeypatch):
    from idremap import starfish
    from idremap.config import Config
    busy, most, lock = [0], [0], threading.Lock()

    def run(command, **options):
        with lock:
            busy[0] += 1
            most[0] = max(most[0], busy[0])
        time.sleep(0.01)
        with lock:
            busy[0] -= 1
        return subprocess.CompletedProcess(command, 0, "[]", "")
    monkeypatch.setattr(starfish.subprocess, "run", run)
    s = starfish.Starfish(Config(queries=2))
    starfish.count_all(s, [f"v{n}" for n in range(9)], {"uid": {30001}}, {}, {}, 8, time.time(), 0)
    assert most[0] == 2


def test_settings_from_the_file(sf, tmp_path):
    (tmp_path / "idremap.toml").write_text(
        "volumes = ['data']\nvolume_skip = ['data:home']\nmax_catalog_age = 40\nqueries = 2\n")
    two = {"volumes": {"data": {"entries": ENTRIES}, "copy": {}}, "scans": [full_scan("data", 30)]}
    r = sf(*DRY, "--config", tmp_path / "idremap.toml", "--json", data=two)
    assert r.returncode == 1 and json.loads(r.stdout)["not_looked_at"] == ["copy"]
    assert volumes(r)["data"]["entries"] == 2
