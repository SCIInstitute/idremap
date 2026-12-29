# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Settings a site tunes once: they work as flags, in the environment and in the settings file."""
import json
import os

import pytest

from idremap.config import ConfigError, load_config

NUMBERS = ["jobs", "disk_jobs", "max_disks", "timeout"]


@pytest.fixture
def conf(tmp_path):
    def _conf(text):
        path = tmp_path / "idremap.toml"
        path.write_text(text)
        return str(path)
    return _conf


@pytest.mark.parametrize("name", [*NUMBERS, "nice"])
def test_numbers_from_file_environment_and_flag(conf, name):
    path, env = conf(f"{name} = 7\n"), {"IDREMAP_" + name.upper(): "5"}
    assert getattr(load_config({"config": path}, {}), name) == 7
    assert getattr(load_config({"config": path}, env), name) == 5
    assert getattr(load_config({"config": path, name: 6}, env), name) == 6


@pytest.mark.parametrize("name, value", [*[(n, "0") for n in NUMBERS], ("nice", "20"), ("nice", "-1"),
                                         ("jobs", "'8'"), ("jobs", "true"), ("jobs", "1.5")])
def test_bad_numbers_in_the_file_are_refused(conf, name, value):
    with pytest.raises(ConfigError, match=name):
        load_config({"config": conf(f"{name} = {value}\n")}, {})


def test_bad_number_in_the_environment_is_refused():
    with pytest.raises(ConfigError, match="IDREMAP_JOBS"):
        load_config({}, {"IDREMAP_JOBS": "many"})


def test_nice_zero_is_allowed(conf):
    assert load_config({"config": conf("nice = 0\n")}, {}).nice == 0


def test_skip_and_records(conf, tmp_path):
    path = conf("skip = ['/scratch', 'here', 'web1:/data']\nrecords = 'log'\n")
    c = load_config({"config": path}, {})
    assert c.skip == ["/scratch", str(tmp_path / "here"), "web1:/data"] and c.records == str(tmp_path / "log")
    assert load_config({"config": path}, {"IDREMAP_SKIP": "/a,web1:/b"}).skip == ["/a", "web1:/b"]
    assert load_config({"config": path, "skip": ["/c"]}, {"IDREMAP_SKIP": "/a"}).skip == ["/c"]


@pytest.mark.parametrize("value", ["'/scratch'", "[1]", "['']"])
def test_bad_skip_is_refused(conf, value):
    with pytest.raises(ConfigError, match="skip"):
        load_config({"config": conf(f"skip = {value}\n")}, {})


def test_skip_missing_disks_from_file_environment_and_flag(conf):
    path, env = conf("skip_missing_disks = true\n"), {"IDREMAP_SKIP_MISSING_DISKS": "no"}
    assert load_config({}, {}).skip_missing_disks is False
    assert load_config({"config": path}, {}).skip_missing_disks is True
    assert load_config({"config": path}, env).skip_missing_disks is False
    assert load_config({"config": path, "skip_missing_disks": True}, env).skip_missing_disks is True
    with pytest.raises(ConfigError, match="skip_missing_disks"):
        load_config({"config": conf("skip_missing_disks = 'yes'\n")}, {})


@pytest.mark.parametrize("flags, wanted", [([], False), (["--skip-missing-disks"], True)])
def test_skip_missing_disks_reaches_the_scan(monkeypatch, tmp_path, flags, wanted):
    from idremap import cli
    jobs = []

    def scan(job, on_file):
        jobs.append(job)
        raise cli.Stop("seen enough")
    monkeypatch.setattr(cli, "scan", scan)
    (tmp_path / "uid.csv").write_text("old,new,name\n30001,1200001,alice\n")
    cli.main(["local", "chown", "--dry-run", "--uid-map", str(tmp_path / "uid.csv"), *flags])
    assert [job["skip_missing_disks"] for job in jobs] == [wanted]


def test_a_skipped_missing_disk_is_named_in_the_summary_of_many_hosts():
    # A dead disk must not disappear in a count, or behind the directory it would be mounted in.
    from idremap import cli
    why = "in /etc/fstab but not mounted, skipped as asked"
    left = [{"path": "/data", "why": "skipped as asked", "problem": False},
            {"path": "/data/disk", "why": why, "problem": False}]
    hosts = [f"web{n}" for n in range(5)]
    assert cli._skipped({h: {"not_walked": left} for h in hosts}) == [
        "/data: not walked, skipped as asked on 5 hosts",
        f"/data/disk: not walked, {why} on {', '.join(hosts)}"]


@pytest.mark.parametrize("value", ["yes", "env:", "env:A B", "env:$(id)"])
def test_bad_become_is_refused(value):
    with pytest.raises(ConfigError, match="become"):
        load_config({"become": value}, {})


def test_the_scan_uses_the_settings_file(idremap, conf, tmp_path):
    for d in ("tree/a", "tree/b"):
        (tmp_path / d).mkdir(parents=True)
    path = conf(f"jobs = 3\ndisk_jobs = 3\nskip = ['{tmp_path}/tree/b']\n")
    args = ("local", "chown", "--dry-run", "--json", "--config", path, "--roots", tmp_path / "tree")
    text = "old,new,name\n30001,1200001,alice\n"
    s = json.loads(idremap(*args, uid=text).stdout)
    assert s["walked"][0]["jobs"] == 3 and s["walked"][0]["entries"] == 2
    s = json.loads(idremap(*args, "--jobs", "2", "--disk-jobs", "2", uid=text).stdout)
    assert s["walked"][0]["jobs"] == 2


@pytest.mark.skipif(os.nice(0) > 5, reason="already running at a low priority")
def test_nice_is_passed_on(monkeypatch):
    from idremap import walk
    seen = []
    monkeypatch.setattr(os, "nice", seen.append)
    walk.set_priority({"nice": 5})
    walk.set_priority({})
    assert seen == [5, 19]
