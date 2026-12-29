# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""How many workers a disk gets, and which filesystems may be walked at the same time."""
import json
import os
import subprocess
import sys

import pytest

from idremap import walk


@pytest.fixture
def sys_tree(tmp_path):
    """Two spinning disks and an SSD, as in /sys: sda1 plain, dm-0 (LVM) on sda2, md0 (RAID) on sdb1 and sdc."""
    devices = tmp_path / "devices"
    for disk, spins in (("sda", 1), ("sdb", 1), ("sdc", 0)):
        (devices / disk / "queue").mkdir(parents=True)
        (devices / disk / "queue/rotational").write_text(f"{spins}\n")
    for part in ("sda/sda1", "sda/sda2", "sdb/sdb1"):
        (devices / part).mkdir()
    for name, parts in (("dm-0", ["sda/sda2"]), ("md0", ["sdb/sdb1", "sdc"]), ("dm-1", ["md0"])):
        (devices / name / "slaves").mkdir(parents=True)
        (devices / name / "queue").mkdir()
        (devices / name / "queue/rotational").write_text("0\n")
        for part in parts:
            (devices / name / "slaves" / os.path.basename(part)).symlink_to(devices / part)
    return devices


def test_a_partition_is_its_whole_disk(sys_tree):
    assert walk.disks_under(str(sys_tree / "sda/sda1")) == {"sda": True}


def test_lvm_and_raid_are_the_real_disks_below_them(sys_tree):
    assert walk.disks_under(str(sys_tree / "dm-0")) == {"sda": True}
    assert walk.disks_under(str(sys_tree / "dm-1")) == {"sdb": True, "sdc": False}


def test_a_disk_that_cannot_be_found_is_unknown(tmp_path):
    assert walk.disks_under(str(tmp_path / "nothing")) == {}


@pytest.mark.parametrize("disks, vm, kind", [
    ({"sda": False}, False, "SSD"),
    ({"sda": True}, False, "spinning"),
    ({"sda": False, "sdb": True}, False, "spinning"),
    ({"sda": True}, True, "virtual"),        # a virtual disk often claims to spin
    ({}, True, "virtual"),
    ({}, False, "unknown"),
])
def test_kind_of_disk(disks, vm, kind):
    assert walk.disk_kind(disks, vm) == kind


def test_only_spinning_and_unknown_disks_get_few_workers():
    job = {"jobs": 20, "disk_jobs": 3}
    assert [walk.workers_for(k, job) for k in ("SSD", "virtual", "spinning", "unknown")] == [20, 20, 3, 3]


@pytest.mark.parametrize("cores, workers", [(2, 8), (16, 16), (128, 32)])
def test_default_workers_follow_the_cores(monkeypatch, cores, workers):
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: set(range(cores)))
    assert walk.workers_for("SSD", {}) == workers and walk.workers_for("spinning", {}) == 4


MOUNTS = """\
30 1 8:1 / / rw - ext4 /dev/sda1 rw
31 30 0:40 / /tank rw - zfs tank rw
32 30 0:41 / /tank/home rw - zfs tank/home rw
33 30 0:42 /@ /pool rw - btrfs /dev/sdb1 rw
"""


def test_the_mount_that_holds_a_path():
    assert walk.mount_of("/tank/home/alice", MOUNTS) == ("zfs", "tank/home")
    assert walk.mount_of("/tankard", MOUNTS) == ("ext4", "/dev/sda1")
    assert walk.mount_of("/pool", MOUNTS) == ("btrfs", "/dev/sdb1")


def test_filesystems_that_share_a_disk_wait_for_each_other():
    waiting = [("/", {"sda"}), ("/boot", {"sda"}), ("/raid", {"sda", "sdb"}), ("/data", {"sdb"}), ("/fast", {"sdc"})]
    assert walk.can_start(waiting, [], 8) == [("/", {"sda"}), ("/data", {"sdb"}), ("/fast", {"sdc"})]
    assert walk.can_start(waiting[1:], [{"sda"}], 8) == [("/data", {"sdb"}), ("/fast", {"sdc"})]


def test_no_more_disks_at_once_than_allowed():
    waiting = [(f"/d{n}", {f"sd{n}"}) for n in range(5)]
    assert len(walk.can_start(waiting, [], 2)) == 2
    assert walk.can_start(waiting, [{"x"}, {"y"}], 2) == []


def test_the_walk_says_which_disk_and_how_many_workers(tmp_path):
    (tmp_path / "t").mkdir()
    job = {"roots": [str(tmp_path / "t")], "jobs": 3, "disk_jobs": 3}
    r = subprocess.run([sys.executable, "-I", walk.__file__], input=json.dumps(job), capture_output=True, text=True)
    w = next(e for e in map(json.loads, r.stdout.splitlines()) if e["event"] == "walked")
    assert w["jobs"] == 3 and w["disks"] and w["kind"] in ("SSD", "spinning", "virtual", "unknown")
