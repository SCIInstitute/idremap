# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""map bridge: does everybody have the old and the new group? id and getent are pretend ones."""
import json
import os

import pytest

UIDS = "old,new,name\n30001,1200001,ann\n30002,1200002,bob\n"
GIDS = "old,new,name\n30050,1200050,lab\n"
BRIDGE = ("map", "bridge")

ID = """#!/bin/bash
name=${@: -1}
line=$(grep "^$name:" "$FAKE/users") || { echo "id: '$name': no such user" >&2; exit 1; }
[ "$line" = "$name:broken" ] && { echo "id: cannot get groups" >&2; exit 1; }
echo "${line#*:}"
"""
GETENT = """#!/bin/bash
[ -e "$FAKE/down" ] && exit 3
grep -E "^[^:]*:[^:]*:${@: -1}:" "$FAKE/groups" || exit 2
"""


@pytest.fixture
def bridge(idremap, tmp_path):
    """users: {name: its groups, the primary one first}. groups: {gid: (name, members)}"""
    (tmp_path / "bin").mkdir()
    for name, text in (("id", ID), ("getent", GETENT)):
        (tmp_path / "bin" / name).write_text(text)
        (tmp_path / "bin" / name).chmod(0o755)

    def _bridge(*args, users, groups=None, uid=UIDS, gid=GIDS):
        groups = {30050: ("lab-old", ""), 1200050: ("lab", "")} if groups is None else groups
        (tmp_path / "users").write_text("".join(f"{n}:{g}\n" for n, g in users.items()))
        (tmp_path / "groups").write_text("".join(f"{n}:*:{g}:{m}\n" for g, (n, m) in groups.items()))
        return idremap(*BRIDGE, *args, uid=uid, gid=gid, FAKE=str(tmp_path),
                       PATH=f"{tmp_path}/bin:{os.environ['PATH']}")
    return _bridge


def test_everybody_has_both(bridge):
    r = bridge(users={"ann": "100 30050 1200050", "bob": "1200050 30050"})
    assert r.returncode == 0 and "lab (30050 -> 1200050): ready, 2 users have both" in r.stdout, r.stdout + r.stderr


def test_who_would_lose_access(bridge):
    r = bridge(users={"ann": "100 30050 1200050", "bob": "100 30050"})
    assert r.returncode == 1 and "lab (30050 -> 1200050): NOT READY" in r.stdout
    assert "1 user has only the old one, and would lose access: bob" in r.stdout


def test_who_cannot_reach_files_that_have_not_moved(bridge):
    # Easily forgotten: somebody who had the group only as the primary one.
    r = bridge(users={"ann": "100 30050 1200050", "bob": "1200050"})
    assert r.returncode == 1 and "1 user has only the new one" in r.stdout and "bob" in r.stdout


def test_who_still_makes_files_on_the_old_group(bridge):
    r = bridge(users={"ann": "30050 1200050", "bob": "100"})
    assert r.returncode == 1 and "1 user still has the old one as the primary group" in r.stdout and "ann" in r.stdout


def test_a_bridge_that_has_not_begun(bridge):
    r = bridge(users={"ann": "100 30050", "bob": "100 30050"}, groups={30050: ("lab", "ann,bob")})
    assert r.returncode == 1 and "lab (30050 -> 1200050): NOT STARTED, 2 users have only the old one" in r.stdout


def test_a_group_that_is_finished(bridge):
    r = bridge(users={"ann": "100 1200050", "bob": "100"}, groups={1200050: ("lab", "ann")})
    assert r.returncode == 0 and "lab (30050 -> 1200050): finished" in r.stdout


def test_members_that_are_not_in_the_uid_map_count_too(bridge):
    r = bridge(users={"ann": "100 30050 1200050", "carl": "100 30050"},
               groups={30050: ("lab-old", "carl"), 1200050: ("lab", "")})
    assert r.returncode == 1 and "would lose access: carl" in r.stdout


def test_without_a_uid_map_it_warns_about_primary_groups(bridge):
    r = bridge(users={"ann": "100 30050 1200050"}, groups={30050: ("lab-old", "ann"), 1200050: ("lab", "ann")}, uid=None)
    assert r.returncode == 0 and "--uid-map" in r.stdout


def test_a_member_that_is_not_found_is_a_problem(bridge):
    r = bridge(users={"ann": "100 30050 1200050"}, groups={30050: ("lab-old", "ghost"), 1200050: ("lab", "")})
    assert r.returncode == 2 and "ghost" in r.stdout


def test_users_of_the_map_that_are_gone_are_only_mentioned(bridge):
    r = bridge(users={"ann": "100 30050 1200050"})
    assert r.returncode == 0 and "1 user of the uid map was not found" in r.stdout


def test_nobody_found_is_not_ready(bridge):
    r = bridge(users={})
    assert r.returncode == 2 and "directory service" in r.stderr


def test_an_answer_that_fails_is_not_no_groups(bridge, tmp_path):
    r = bridge(users={"ann": "100 30050 1200050", "bob": "broken"})
    assert r.returncode == 2 and "cannot get groups" in r.stderr
    (tmp_path / "down").touch()
    r = bridge(users={"ann": "100 30050 1200050"})
    assert r.returncode == 2 and "exit 3" in r.stderr


def test_a_group_that_nobody_knows(bridge):
    r = bridge(users={"ann": "100"}, groups={})
    assert r.returncode == 1 and "lab (30050 -> 1200050): NOT FOUND" in r.stdout


def test_an_empty_group_is_fine(bridge):
    r = bridge(users={"ann": "100"})
    assert r.returncode == 0 and "lab (30050 -> 1200050): nobody is in it" in r.stdout


def test_only_some_groups_and_json(bridge):
    gid = GIDS + "30051,1200051,other\n"
    r = bridge("--groups", "lab", "--json", users={"ann": "100 30050 1200050"}, gid=gid)
    out = json.loads(r.stdout)
    assert [g["name"] for g in out["groups"]] == ["lab"] and out["groups"][0]["both"] == ["ann"]


def test_it_needs_a_gid_map(idremap):
    r = idremap(*BRIDGE, uid=UIDS)
    assert r.returncode == 2 and "--gid-map" in r.stderr
