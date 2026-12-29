# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GOOD = "old,new,name\n30001,1200001,alice\n30002,1200002,bob\n"

# Stands in for getent. Accounts are in $FAKE_ACCOUNTS as "service database name id" lines.
FAKE_GETENT = """#!/bin/sh
service=any
if [ "$1" = -s ]; then service=$2; shift 2; fi
[ "$2" = -- ] || exit 1
if [ -n "$FAKE_EXIT" ]; then echo "getent is broken" >&2; exit "$FAKE_EXIT"; fi
while read -r s db name id; do
    if [ "$s/$db/$name" = "$service/$1/$3" ]; then echo "$name:x:$id:1:::"; exit 0; fi
done < "$FAKE_ACCOUNTS"
exit 2
"""


@pytest.fixture
def run(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    getent = bin_dir / "getent"
    getent.write_text(FAKE_GETENT)
    getent.chmod(0o755)
    accounts = tmp_path / "accounts"

    def _run(*args, uid=None, gid=None, live="", **extra):
        accounts.write_text(live)
        env = {k: v for k, v in os.environ.items() if not k.startswith("IDREMAP_")}
        env.update(PATH=f"{bin_dir}:{env['PATH']}", PYTHONPATH=str(ROOT), FAKE_ACCOUNTS=str(accounts), **extra)
        args = list(args)
        for kind, text in (("uid", uid), ("gid", gid)):
            if text is not None:
                (tmp_path / f"{kind}.csv").write_text(text)
                args += [f"--{kind}-map", str(tmp_path / f"{kind}.csv")]
        return subprocess.run([sys.executable, "-m", "idremap", *args], env=env, cwd=tmp_path,
                              capture_output=True, text=True)
    return _run


def test_check_passes_a_good_map(run):
    r = run("map", "check", uid=GOOD)
    assert r.returncode == 0, r.stderr
    assert "2 entries" in r.stdout


def test_check_says_which_map_was_not_given(run):
    assert "gid map: not given" in run("map", "check", uid=GOOD).stdout


def test_check_reports_problems_in_both_maps(run):
    r = run("map", "check", uid="old,new,name\nx,1200001,alice\n", gid="old,new,name\n30001,5,lab\n")
    assert r.returncode == 1
    assert "line 2: old id 'x'" in r.stdout and "line 2: new id 5" in r.stdout


def test_check_with_no_map_is_not_a_pass(run):
    r = run("map", "check")
    assert r.returncode == 2 and "--uid-map" in r.stderr


def test_missing_map_file_is_could_not_check(run):
    r = run("map", "check", "--uid-map", "nowhere.csv")
    assert r.returncode == 2 and "nowhere.csv" in r.stderr


def test_bad_setting_is_could_not_check(run):
    r = run("map", "check", uid=GOOD, IDREMAP_VALID_OLD_UIDS="x")
    assert r.returncode == 2 and "IDREMAP_VALID_OLD_UIDS" in r.stderr


def test_check_uses_valid_ids_and_allow_merge(run):
    text = "old,new,name\n501,1200001,alice\n502,1200001,alice\n"
    assert run("map", "check", uid=text).returncode == 1
    assert run("map", "check", "--valid-old-uids", "500-600", "--allow-merge", uid=text).returncode == 0


def test_check_json(run):
    r = run("map", "check", "--json", uid=GOOD, gid="old,new,name\n30001,5,lab\n")
    out = json.loads(r.stdout)
    assert out["ok"] is False
    assert out["uid"]["entries"] == 2 and out["uid"]["problems"] == []
    assert len(out["gid"]["problems"]) == 1


CHANGED = "any passwd alice 1200001\nany passwd bob 1200002\n"


def test_verify_passes_when_every_live_id_is_the_new_one(run):
    r = run("map", "verify", uid=GOOD, live=CHANGED)
    assert r.returncode == 0, r.stdout + r.stderr


def test_verify_looks_groups_up_as_groups(run):
    gid = "old,new,name\n30001,1200001,lab\n"
    assert run("map", "verify", gid=gid, live="any group lab 1200001\n").returncode == 0
    assert run("map", "verify", gid=gid, live="any passwd lab 1200001\n").returncode == 1


def test_verify_tells_old_wrong_and_not_found_apart(run):
    text = GOOD + "30003,1200003,carol\n"
    r = run("map", "verify", "--json", uid=text, live="any passwd alice 30001\nany passwd bob 777\n")
    assert r.returncode == 1
    got = {x["name"]: (x["status"], x["live"]) for x in json.loads(r.stdout)["uid"]["results"]}
    assert got == {"alice": ("old", 30001), "bob": ("different", 777), "carol": ("not found", None)}


def test_verify_knows_every_old_id_of_a_merged_account(run):
    text = "old,new,name\n30001,1200001,alice\n30002,1200001,alice\n"
    r = run("map", "verify", "--json", "--allow-merge", uid=text, live="any passwd alice 30001\n")
    results = json.loads(r.stdout)["uid"]["results"]
    assert [(x["name"], x["status"]) for x in results] == [("alice", "old")]


def test_verify_warns_when_nothing_at_all_resolves(run):
    r = run("map", "verify", uid=GOOD)
    assert r.returncode == 1 and "none of the names" in r.stdout


def test_verify_stops_when_getent_itself_fails(run):
    r = run("map", "verify", uid=GOOD, live=CHANGED, FAKE_EXIT="1")
    assert r.returncode == 2 and "getent is broken" in r.stderr


def test_verify_can_ask_one_service(run):
    live = "any passwd alice 30001\nsss passwd alice 1200001\n"
    args = ("map", "verify", "--users", "alice")
    assert run(*args, uid=GOOD, live=live).returncode == 1
    assert run(*args, "--service", "sss", uid=GOOD, live=live).returncode == 0


def test_verify_only_the_named_users(run):
    r = run("map", "verify", "--json", "--users", "alice", uid=GOOD, live=CHANGED)
    assert [x["name"] for x in json.loads(r.stdout)["uid"]["results"]] == ["alice"]


def test_naming_only_users_leaves_groups_out(run):
    r = run("map", "verify", "--users", "alice", uid=GOOD, gid="old,new,name\n30001,1200001,lab\n", live=CHANGED)
    assert r.returncode == 0, r.stdout


def test_named_user_missing_from_the_map_is_an_error(run):
    r = run("map", "verify", "--users", "alice,zed", uid=GOOD, live=CHANGED)
    assert r.returncode == 2 and "zed" in r.stderr


def test_naming_groups_without_a_gid_map_is_an_error(run):
    r = run("map", "verify", "--groups", "lab", uid=GOOD, live=CHANGED)
    assert r.returncode == 2 and "--gid-map" in r.stderr


def test_verify_refuses_a_bad_map(run):
    r = run("map", "verify", uid="old,new,name\n30001,30002,alice\n30002,1200002,bob\n", live=CHANGED)
    assert r.returncode == 2 and "chain" in r.stderr


def test_real_getent_understands_how_we_call_it():
    from idremap.live import live_id
    assert live_id("passwd", "root") == 0
    assert live_id("group", "root", service="files") == 0
    assert live_id("passwd", "no-such-user-here", service="files") is None


def test_example_maps_are_valid(run):
    r = run("map", "check", "--config", str(ROOT / "examples/idremap.toml"))
    assert r.returncode == 0, r.stdout + r.stderr


def test_user_and_group_settings_are_separate(run):
    text = "old,new,name\n65535,1200001,scans\n"
    allow = ("--valid-old-gids", "1000-65533,65535")
    assert run("map", "check", *allow, gid=text).returncode == 0
    assert run("map", "check", *allow, uid=text).returncode == 1
    assert run("map", "check", "--protected-uids", "30001", gid=GOOD).returncode == 0
    assert run("map", "check", "--protected-uids", "30001", uid=GOOD).returncode == 1


def test_check_shows_the_id_range_actually_used(run):
    out = run("map", "check", uid=GOOD).stdout
    assert "old 30001-30002" in out and "new 1200001-1200002" in out


def test_it_is_a_program(tmp_path):
    """bin/idremap works from any directory and through a link, such as one in /usr/local/bin."""
    program = Path(__file__).resolve().parent.parent / "bin/idremap"
    (tmp_path / "idremap").symlink_to(program)
    for command in (program, tmp_path / "idremap"):
        r = subprocess.run([command, "--version"], cwd=tmp_path, capture_output=True, text=True,
                           env={"PATH": os.environ["PATH"]})
        assert r.returncode == 0 and r.stdout.startswith("idremap "), r.stderr
