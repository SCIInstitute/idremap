# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Is everything really off the old ids, and does it stay that way?"""
import json
import os
import time

import pytest

from idremap.verify import ids_standing, remember, standing
from test_apply import GID, tree  # noqa: F401 (tree is a fixture)
from test_starfish import ENTRIES, UIDS, entry, full_scan, monitor, sf  # noqa: F401 (sf is a fixture)
from test_ssh import OTHER, ssh  # noqa: F401 (ssh is a fixture)

DAY = 86400
NOON = 1_800_000_000 // DAY * DAY + DAY // 2
CLEAN = {"volumes": {"data": {"entries": [entry("", "d")]}}}


# ---- how long has each place been clean ----

@pytest.fixture
def history(tmp_path):
    """Remember a list of (day, place, state) and say how each place stands."""
    def _history(*looks, key="k", now=NOON + 100 * DAY):
        for day, place, state in looks:
            remember(tmp_path, key, [{"place": place, "state": state, "entries": int(state == "found"),
                                      "seen": NOON + day * DAY}], NOON + day * DAY)
        return standing(tmp_path, "k")
    return _history


def test_days_are_counted_for_each_place(history):
    s = history((1, "host a", "clean"), (2, "host a", "clean"), (2, "host b", "clean"))
    assert (s["host a"]["days"], s["host b"]["days"]) == (2, 1)


def test_twice_on_one_day_is_one_day(history):
    assert history((1, "host a", "clean"), (1.1, "host a", "clean"))["host a"]["days"] == 1


def test_something_found_starts_the_count_again(history):
    s = history((1, "host a", "clean"), (2, "host a", "found"), (3, "host a", "clean"))
    assert s["host a"]["days"] == 1 and s["host a"]["state"] == "clean"


def test_a_host_that_is_down_keeps_its_days_but_gets_no_new_one(history):
    s = history((1, "host a", "clean"), (2, "host a", "not known"), (3, "host a", "clean"), (4, "host a", "not known"))
    assert s["host a"]["days"] == 2 and s["host a"]["state"] == "not known"


def test_the_same_catalog_twice_is_one_day(tmp_path):
    for day in (3, 4, 5):                    # three looks at the scan of day 2
        remember(tmp_path, "k", [{"place": "volume a", "state": "clean", "entries": 0, "seen": NOON + 2 * DAY}],
                 NOON + day * DAY)
    assert standing(tmp_path, "k")["volume a"]["days"] == 1


def test_another_map_starts_its_own_count(history):
    history((1, "host a", "clean"), key="other")
    assert history((2, "host a", "clean"))["host a"]["days"] == 1


def test_a_damaged_line_is_an_error_and_not_forgotten(tmp_path, idremap):
    # It could be the one that said "found".
    (tmp_path / "idremap-records").mkdir()
    (tmp_path / "idremap-records/verify.jsonl").write_text('{"key": "k", "pla\n')
    r = idremap("verify", "status", uid=UIDS)
    assert r.returncode == 2 and "verify.jsonl" in r.stderr and "line 1" in r.stderr


# ---- verify run ----

RUN = ("verify", "run")


def test_it_needs_somewhere_to_look(idremap):
    r = idremap(*RUN, uid=UIDS)
    assert r.returncode == 2 and "--hosts" in r.stderr and "--starfish" in r.stderr and "--trees" in r.stderr


def test_a_clean_volume(sf, tmp_path):
    r = sf(*RUN, "--starfish", data=CLEAN)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "volume data: clean, 1 day" in r.stdout and "1 of 1 place clean" in r.stdout
    assert len((tmp_path / "idremap-records/verify.jsonl").read_text().splitlines()) == 1


def test_what_is_left_is_counted_and_named(sf):
    r = sf(*RUN, "--starfish")
    assert r.returncode == 1 and "volume data: 8 entries on old ids" in r.stdout
    assert "alice" in r.stdout and "uid 30001" in r.stdout


def test_a_volume_that_is_not_certain_is_not_clean(sf):
    r = sf(*RUN, "--starfish", data={**CLEAN, "scans": [full_scan("data", days_ago=30)]})
    assert r.returncode == 2 and "volume data: NOT CERTAIN" in r.stdout and "30.0 days old" in r.stdout
    assert "0 of 1 place clean" in r.stdout


def test_hosts_and_trees_in_one_run(ssh, idremap, tmp_path):   # the fixture ssh makes the pretend commands
    (tmp_path / "shared").mkdir()
    # A real scan of this machine's disks would take too long, so let the pretend host have none.
    r = idremap(*RUN, "--via", "ssh", "--become", "no", "--hosts", "one,gone", "--trees", tmp_path / "shared", "--json",
                uid=OTHER, PATH=f"{tmp_path}/bin:{os.environ['PATH']}", FAKE_SCAN="1",
                FAKE_ANSWER="\n".join(json.dumps(e) for e in (
                    {"event": "start", "host": "one", "root": True}, {"event": "end", "complete": True, "seconds": 1})))
    out = json.loads(r.stdout)
    states = {p: s["state"] for p, s in out["places"].items()}
    assert states == {"host one": "clean", "host gone": "not known", f"tree {tmp_path}/shared": "clean"}
    assert r.returncode == 2 and out["complete"] is False


def test_the_places_can_be_in_the_settings_file(sf, tmp_path):
    (tmp_path / "shared").mkdir()
    (tmp_path / "s.toml").write_text('verify_starfish = true\nverify_trees = ["shared"]\n')
    r = sf(*RUN, "--config", tmp_path / "s.toml", "--json", data=CLEAN)
    assert sorted(json.loads(r.stdout)["places"]) == [f"tree {tmp_path}/shared", "volume data"], r.stderr


def test_a_part_that_fails_does_not_hide_the_others(sf, tmp_path):
    (tmp_path / "shared").mkdir()
    r = sf(*RUN, "--starfish", "--trees", tmp_path / "shared", IDREMAP_SF_COMMAND="/no/such/sf")
    assert r.returncode == 2 and "Starfish: NOT CHECKED" in r.stdout and "/no/such/sf" in r.stdout
    assert f"tree {tmp_path}/shared: clean" in r.stdout


def test_quiet_shows_only_what_is_not_clean(sf):
    r = sf(*RUN, "--starfish", "-q", data=CLEAN)
    assert "volume data" not in r.stdout and "1 of 1 place clean" in r.stdout


def test_wait_asks_again_until_the_catalog_has_caught_up(sf, tmp_path):
    import threading

    def catch_up():
        time.sleep(1.5)
        new = {"volumes": {"data": {"entries": []}, "copy": {"entries": []}}, "scans": [full_scan("data")]}
        (tmp_path / "new.json").write_text(json.dumps(new))
        os.replace(tmp_path / "new.json", tmp_path / "sf.json")
    threading.Thread(target=catch_up).start()
    behind = {"volumes": {"data": {"entries": ENTRIES}, "copy": {"entries": []}}, "scans": [full_scan("data")]}
    r = sf(*RUN, "--starfish", "--volumes", "data", "--wait", "1", "--every", "1", data=behind)
    assert r.returncode == 0 and "volume data: clean" in r.stdout, r.stdout + r.stderr
    assert "Asking again" in r.stderr and r.stderr.count("volumes not looked at: copy") == 1, r.stderr


def test_wait_gives_up_when_the_next_question_would_be_too_late(sf):
    r = sf(*RUN, "--starfish", "--wait", "1", "--every", "100")
    assert r.returncode == 1 and "no longer waiting for volume data" in r.stderr


# ---- verify status ----

def looks(tmp_path, *all_looks):
    for day, place, state, *found in all_looks:
        more = {"complete": found[1] if len(found) > 1 else True, "uid": [], "gid": found[0]} if found else {}
        remember(tmp_path, "k", [{"place": place, "state": state, "entries": 1, "seen": NOON + day * DAY, **more}],
                 NOON + day * DAY)


def days(tmp_path, *ids, **more):
    return {old: s["days"] for (_, old), s in ids_standing(tmp_path, "k", [("gid", i) for i in ids], **more).items()}


def test_days_for_each_id(tmp_path):
    """One busy group doesn't hold up the others."""
    looks(tmp_path, (1, "host a", "clean"), (2, "host a", "found", [5]), (3, "host a", "found", [5]),
          (1, "tree b", "clean"), (2, "tree b", "clean"), (3, "tree b", "clean"))
    assert days(tmp_path, 5, 6) == {5: 0, 6: 3}


def test_an_id_is_only_as_clear_as_its_worst_place(tmp_path):
    looks(tmp_path, (1, "host a", "clean"), (2, "host a", "clean"), (2, "host b", "clean"), (2, "host c", "not known"))
    found = ids_standing(tmp_path, "k", [("gid", 6)])
    assert found["gid", 6] == {"days": 0, "places": ["host c"]}
    assert days(tmp_path, 6, leave_out={"host c"}) == {6: 1}


def test_a_look_that_was_not_complete_is_no_clean_day_for_the_others(tmp_path):
    looks(tmp_path, (1, "host a", "clean"), (2, "host a", "found", [5], False))
    assert days(tmp_path, 5, 6) == {5: 0, 6: 1}


def test_an_older_record_does_not_say_which_ids_were_found(tmp_path):
    looks(tmp_path, (1, "host a", "clean"), (2, "host a", "found"), (3, "host a", "clean"))
    assert days(tmp_path, 5, 6) == {5: 1, 6: 1}


def test_a_week_unless_told_otherwise(sf, tmp_path):
    sf(*RUN, "--starfish", data=CLEAN)
    r = sf("verify", "status")
    assert r.returncode == 1 and "0 of 1 place clean on 7 days or more" in r.stdout, r.stdout + r.stderr
    (tmp_path / "s.toml").write_text("verify_days = 1\n")
    assert sf("verify", "status", "--config", tmp_path / "s.toml").returncode == 0
    assert sf("verify", "status", "--config", tmp_path / "s.toml", "--days", "2").returncode == 1


def test_asking_about_one_group(idremap, tree):
    maps = {"gid": f"old,new,name\n{GID},1200050,busy\n30077,1200051,quiet\n", "IDREMAP_VALID_OLD_GIDS": "1000-9999999"}
    idremap("verify", "run", "--trees", tree, **maps)
    quiet = idremap("verify", "status", "--days", "1", "--groups", "quiet", **maps)
    assert quiet.returncode == 0 and "gid 30077 (quiet): clear, 1 day" in quiet.stdout, quiet.stdout + quiet.stderr
    busy = idremap("verify", "status", "--days", "1", "--groups", "busy", **maps)
    assert busy.returncode == 1 and f"gid {GID} (busy): NOT CLEAR, 0 days, because of tree {tree}" in busy.stdout
    both = idremap("verify", "status", "--days", "1", **maps)
    assert both.returncode == 1 and "1 of 2 groups clear on 1 day or more" in both.stdout, both.stdout
    assert idremap("verify", "status", "--groups", "nobody", **maps).returncode == 2


def test_status_says_whether_it_has_been_clean_long_enough(sf):
    sf(*RUN, "--starfish", data=CLEAN)
    r = sf("verify", "status", "--days", "1")
    assert r.returncode == 0 and "volume data: clean, 1 day" in r.stdout
    r = sf("verify", "status", "--days", "3")
    assert r.returncode == 1 and "0 of 1 place clean on 3 days or more" in r.stdout


def test_status_without_any_run(idremap):
    r = idremap("verify", "status", uid=UIDS)
    assert r.returncode == 2 and "verify run" in r.stderr


def test_status_remembers_a_place_that_was_found_dirty(sf):
    sf(*RUN, "--starfish")
    r = sf("verify", "status", "--days", "1")
    assert r.returncode == 1 and "volume data: 8 entries on old ids" in r.stdout


def test_the_two_looks_with_acls_are_told_apart(idremap, tmp_path):
    (tmp_path / "shared").mkdir()
    r = idremap(*RUN, "--acls", "--trees", tmp_path / "shared", uid=OTHER)
    assert "owners and groups first" in r.stderr and "now the ACLs" in r.stderr, r.stderr
    r = idremap(*RUN, "--trees", tmp_path / "shared", uid=OTHER)
    assert "ACLs" not in r.stderr


# ---- verify paths: look at the disk, not the catalog ----

def names(tmp_path, *paths):
    (tmp_path / "list").write_bytes(b"".join(os.fsencode(p) + b"\0" for p in paths))
    return ("verify", "paths", "--list", tmp_path / "list")


def gids(old):
    return {"gid": f"old,new,name\n{old},1200050,lab\n", "IDREMAP_VALID_OLD_GIDS": "1-9999999"}


def test_paths_that_moved(idremap, tree, tmp_path):
    r = idremap(*names(tmp_path, tree, tree / "sub", tree / "link"), **gids(30051))
    assert r.returncode == 0 and "3 of 3 paths looked at, 0 on old ids" in r.stdout, r.stdout + r.stderr


def test_paths_still_on_an_old_id(idremap, tree, tmp_path):
    (tree / "broken").symlink_to("/no/such/place")               # the link itself counts, not where it points
    r = idremap(*names(tmp_path, tree / "broken", tree / "sub/file"), **gids(GID))
    assert r.returncode == 1 and "2 on old ids" in r.stdout and str(tree / "broken") in r.stdout


def test_a_path_that_is_gone_is_mentioned(idremap, tree, tmp_path):
    r = idremap(*names(tmp_path, tree, tree / "gone"), **gids(30051))
    assert r.returncode == 0 and "1 is gone" in r.stdout


def test_all_paths_gone_is_not_clean(idremap, tmp_path):
    # Probably not mounted here.
    r = idremap(*names(tmp_path, "/no/such/a", "/no/such/b"), **gids(30051))
    assert r.returncode == 2 and "mounted" in r.stdout


@pytest.mark.skipif(os.geteuid() == 0, reason="root can look everywhere")
def test_a_path_that_cannot_be_looked_at_is_not_clean(idremap, tree, tmp_path):
    (tree / "sub").chmod(0)
    r = idremap(*names(tmp_path, tree, tree / "sub/file"), **gids(30051))
    (tree / "sub").chmod(0o755)
    assert r.returncode == 2 and "1 of 2 paths looked at" in r.stdout and "Permission denied" in r.stdout


@pytest.mark.parametrize("content, why", [(b"", "empty"), (b"/a\0/b", "cut off"), (b"web1:/a\0", "full path"),
                                          (b"a/b\0", "full path")])
def test_a_list_that_is_wrong(idremap, tmp_path, content, why):
    (tmp_path / "list").write_bytes(content)
    r = idremap("verify", "paths", "--list", tmp_path / "list", **gids(30051))
    assert r.returncode == 2 and why in r.stderr


def test_the_list_comes_from_starfish(sf, tmp_path):
    data = {"volumes": {"data": {"entries": ENTRIES, "mount": "/mnt/data"}}}
    r = sf("sf", "chown", "--dry-run", "--list-files", tmp_path / "out", "--skip", "data:home/bob", data=data)
    assert r.returncode == 1, r.stderr
    listed = (tmp_path / "out").read_bytes().split(b"\0")
    # Each one once, also with both ids old, and not the directory that is skipped.
    assert sorted(listed[:-1]) == sorted(f"/mnt/data/{p}".encode() for p in (
        "home/alice", "home/alice/a", "home/alice/b", "home/alice/link", "home/alice/socket", "lab", "lab/x"))
    assert sf("sf", "chown", "--dry-run", "--list-files", tmp_path / "out").returncode == 2      # never over an old one


def test_a_list_that_came_out_short_is_said(sf, tmp_path):
    data = {"volumes": {"data": {"entries": [{**e, "count": 2} for e in ENTRIES]}}}
    r = sf("sf", "chown", "--dry-run", "--list-files", tmp_path / "out", data=data)
    assert "8 of 16" in r.stderr
