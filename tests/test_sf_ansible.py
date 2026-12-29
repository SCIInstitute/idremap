# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Starfish on another host, through Ansible, which runs everything on this machine here."""
import os
import shutil
import tempfile

import pytest
from test_sf_ssh import odd_names
from test_starfish import DRY, ENTRIES, entry, sf, volumes  # noqa: F401 (sf is a fixture)

HOST = ("--sf-host", "starfish.example.org")


@pytest.fixture
def over_ansible(sf, tmp_path):
    if not shutil.which("ansible"):
        pytest.skip("needs Ansible")
    (tmp_path / "ansible.cfg").write_text("[defaults]\n")
    (tmp_path / "inventory").write_text(
        "starfish.example.org ansible_connection=local\n"
        "gone ansible_host=127.0.0.1 ansible_port=1 ansible_connection=ssh\n[group]\nstarfish.example.org\n")

    def _over_ansible(*args, **more):
        return sf(*args, "--sf-via", "ansible", "--inventory", tmp_path / "inventory",
                  ANSIBLE_CONFIG=str(tmp_path / "ansible.cfg"), ANSIBLE_REMOTE_TMP=str(tmp_path / "remote"), **more)
    return _over_ansible


def test_through_ansible(over_ansible):
    # No shell in between, so these can hold the characters that shells disagree about too.
    args, data = odd_names(["home/it's", "home/back\\slash", "home/bang!"])
    with tempfile.TemporaryDirectory() as folder:
        r = over_ansible(*args, *HOST, data=data, TMPDIR=folder)
        assert os.listdir(folder) == []
    assert r.stderr == "" and volumes(r)["data"]["entries"] == 6 and volumes(r)["data"]["complete"] is True


def test_a_name_that_ansible_would_fill_in_is_refused(over_ansible):
    data = {"volumes": {"data": {"entries": [*ENTRIES, entry("{{ inventory_hostname }}", "d")]}}}
    r = over_ansible(*DRY, "--skip", "data:{{ inventory_hostname }}", *HOST, data=data)
    assert r.returncode == 2 and "run idremap on starfish.example.org" in r.stdout


@pytest.mark.parametrize("host, why", [("gone", "unreachable"), ("nowhere", "nowhere"), ("group", "group")])
def test_no_answer_through_ansible(over_ansible, host, why):
    r = over_ansible(*DRY, "--sf-host", host)
    assert r.returncode == 2 and why in r.stderr and r.stdout == ""


def test_a_failed_query_through_ansible_is_not_a_zero(over_ansible):
    r = over_ansible(*DRY, *HOST, data={"broken": ["data"]})
    assert r.returncode == 2 and "data: NOT CERTAIN" in r.stdout and "could not connect to server" in r.stdout


def test_ansible_needs_to_know_the_host(over_ansible):
    r = over_ansible(*DRY)
    assert r.returncode == 2 and "sf_host" in r.stderr


def test_only_ways_that_exist(sf):
    r = sf(*DRY, *HOST, IDREMAP_SF_VIA="telnet")
    assert r.returncode == 2 and "IDREMAP_SF_VIA" in r.stderr
