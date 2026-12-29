# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""How much is said (-v, -q), and what the exit status is when something goes wrong."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_apply import GID, OTHER, needs_group, tree  # noqa: F401 (tree is a fixture)
from test_fleet import fleet  # noqa: F401 (a fixture)
from test_sf_apply import apply  # noqa: F401 (a fixture)
from test_starfish import DRY as SF_DRY
from test_starfish import sf  # noqa: F401 (a fixture)

import idremap as package
from idremap import cli

SOURCE = str(Path(package.__file__).parent.parent)
NONE = "old,new,name\n30001,1200001,nobody-here\n"
MINE = f"old,new,name\n{GID},{OTHER},lab\n"
IDS = {"IDREMAP_VALID_OLD_GIDS": "1000-9999999"}
FLEET = ("local", "chown", "--dry-run", "--become", "no", "--hosts")
needs_ansible = pytest.mark.skipif(not shutil.which("ansible"), reason="needs Ansible")


@needs_ansible
def test_quiet_hosts(fleet):
    r = fleet(*FLEET, "one,two.example.org", "-q")
    assert r.returncode == 0 and "2 hosts" not in r.stderr and " of 2: " not in r.stderr
    assert r.stdout.splitlines() == ["groups: NOT CHECKED, no gid map given",
                                     "2 of 2 hosts checked, 0 entries on old ids"]


@needs_ansible
def test_quiet_still_names_what_is_wrong(fleet):
    r = fleet(*FLEET, "one,gone", "--quiet")
    assert r.returncode == 2 and "gone: NOT CHECKED, unreachable" in r.stdout and "\none:" not in r.stdout


@needs_ansible
def test_verbose_hosts(fleet, tmp_path):
    r = fleet(*FLEET, "one", "-v")
    assert r.returncode == 0 and f"{tmp_path}/tree: complete, 2 entries looked at" in r.stdout
    assert "running: ansible one " in r.stderr


def test_quiet_and_verbose_scan(idremap, tree):
    args = ("local", "chown", "--dry-run", "--roots", tree)
    quiet, normal = idremap(*args, "-q", gid=MINE, **IDS), idremap(*args, gid=MINE, **IDS)
    assert quiet.returncode == normal.returncode == 1
    assert [line for line in quiet.stdout.splitlines() if "NOT CHECKED" not in line] == [
        "4 entries would change (4 without counting hard links twice)"]
    assert "looked at" in normal.stdout


def test_quiet_scan_names_problems(idremap, tree):
    r = idremap("local", "chown", "--dry-run", "-q", "--roots", tree, tree / "nowhere", uid=NONE)
    assert r.returncode == 2 and "nowhere: not walked" in r.stdout and "PARTLY CHECKED" in r.stdout


def test_quiet_and_verbose_starfish(sf):
    quiet, loud = sf(*SF_DRY, "-q"), sf(*SF_DRY, "-v")
    assert quiet.returncode == loud.returncode == 1
    assert [line.split(",")[0] for line in quiet.stdout.splitlines()] == ["1 of 1 volume checked"]
    assert quiet.stderr == "" and "running: " in loud.stderr and "volume list" in loud.stderr


@needs_group
def test_quiet_and_verbose_jobs(apply):
    r = apply("-v")
    assert r.returncode == 0 and "job 1 (done): 3 done, 0 failed" in r.stdout and "started" in r.stderr
    assert "started" not in apply("-q").stderr


def test_a_job_that_did_not_start_is_not_called_started(apply):
    r = apply(job={"refuse": True})
    assert r.returncode == 2 and ": started" not in r.stderr


def test_verbose_maps(idremap):
    assert "30001 -> 1200001 (nobody-here)" in idremap("map", "check", "-v", uid=NONE).stdout
    assert "30001 ->" not in idremap("map", "check", uid=NONE).stdout


def test_not_both(idremap):
    assert idremap("map", "check", "-q", "-v", uid=NONE).returncode == 2


def test_json_is_the_same_whatever_the_level(idremap, tree):
    assert idremap("map", "check", "--json", "-q", uid=NONE).stdout == idremap("map", "check", "--json", "-v",
                                                                              uid=NONE).stdout


def test_version(idremap):
    r = idremap("--version")
    assert r.returncode == 0 and r.stdout.strip() == f"idremap {package.__version__}"


# ---- exit status ----

def test_a_crash_is_never_taken_for_an_answer(monkeypatch, tmp_path, capsys):
    # Python would exit with 1, and that means "found some".
    (tmp_path / "u.csv").write_text(NONE)
    monkeypatch.setattr(cli, "_load", lambda *a: 1 / 0)
    assert cli.main(["map", "check", "--uid-map", str(tmp_path / "u.csv")]) == 2
    err = capsys.readouterr().err
    assert "ZeroDivisionError" in err and "bug in idremap" in err


def test_interrupted(monkeypatch, tmp_path, capsys):
    def interrupt(*a):
        raise KeyboardInterrupt
    (tmp_path / "u.csv").write_text(NONE)
    monkeypatch.setattr(cli, "_load", interrupt)
    assert cli.main(["map", "check", "--uid-map", str(tmp_path / "u.csv")]) == 130
    assert "interrupted" in capsys.readouterr().err


@pytest.mark.parametrize("where", ["/dev/full", "pipe"])
def test_output_that_could_not_be_written(tmp_path, where):
    (tmp_path / "u.csv").write_text(NONE)
    if where == "pipe":
        read, out = os.pipe()
        os.close(read)
    else:
        out = os.open(where, os.O_WRONLY)
    r = subprocess.run([sys.executable, "-m", "idremap", "map", "check", "--uid-map", "u.csv"], cwd=tmp_path,
                       env={**os.environ, "PYTHONPATH": SOURCE},
                       stdout=out, stderr=subprocess.PIPE, text=True)
    os.close(out)
    assert r.returncode == 2 and "Traceback" not in r.stderr and "Exception ignored" not in r.stderr


@needs_group
def test_ctrl_c_lets_the_workers_finish_and_reports(tmp_path):
    big = tmp_path / "big"
    for n in range(40):
        (big / f"d{n}").mkdir(parents=True)
    (tmp_path / "g.csv").write_text(MINE)
    walker = Path(package.__file__).with_name("walk.py").read_text()          # the real one, only slow
    slow = walker.replace("def _directory(self, path, stack, counts):\n",
                          "def _directory(self, path, stack, counts):\n        time.sleep(0.2)\n")
    assert slow != walker
    (tmp_path / "slow.py").write_text(slow)
    p = subprocess.Popen([sys.executable, "-c", "import sys, pathlib, idremap.local as l, idremap.cli as c\n"
                          "l.WALKER = pathlib.Path('slow.py')\nsys.exit(c.main(sys.argv[1:]))",
                          "local", "chown", "--apply", "--gid-map", "g.csv", "--roots", str(big), "--jobs", "1"],
                         cwd=tmp_path, env={**os.environ, **IDS, "PYTHONPATH": SOURCE}, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    # Not before it is really at work: on a busy machine even the start of Python takes a while.
    until = time.time() + 30
    while time.time() < until and not any(d.stat().st_gid == OTHER for d in big.iterdir()):
        time.sleep(0.05)
    began = time.time()
    p.send_signal(signal.SIGINT)
    out, err = p.communicate(timeout=20)
    assert p.returncode == 2 and "interrupted" in out and "PARTLY DONE" in out and "Traceback" not in err, out + err
    assert time.time() - began < 5
    [record] = (tmp_path / "idremap-records").iterdir()
    result = json.loads(record.read_text().splitlines()[-1])["result"]
    moved = sum(d.stat().st_gid == OTHER for d in [big, *big.iterdir()])
    assert result["changed"] == moved > 0 and result["complete"] is False
