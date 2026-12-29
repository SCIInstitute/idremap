# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Putting the script and the maps where the Starfish agents find them. They run it as root, so nobody else may write."""
import json
import os

import pytest

from idremap.install import InstallError, install

JOB = {"uid": {"30001": [1200001, "alice"]}, "gid": {}}


@pytest.fixture
def folder(tmp_path):
    tmp_path.chmod(0o755)
    return tmp_path / "agent/idremap"


def test_writes_the_script_and_the_job(folder):
    install(str(folder), "run1", "print('x')", JOB)
    assert (folder / "run1/idremap-walk.py").read_text() == "print('x')"
    assert json.loads((folder / "run1/job.json").read_text()) == JOB
    assert os.stat(folder / "run1").st_mode & 0o777 == 0o755
    assert os.stat(folder / "run1/job.json").st_mode & 0o777 == 0o644


def test_the_modes_do_not_depend_on_the_umask(folder):
    before = os.umask(0o077)
    try:
        install(str(folder), "run1", "", JOB)
    finally:
        os.umask(before)
    assert os.stat(folder).st_mode & 0o777 == 0o755 and os.stat(folder / "run1/job.json").st_mode & 0o777 == 0o644


def test_never_replaces_an_earlier_run(folder):
    # A job may still be using it.
    install(str(folder), "run1", "", JOB)
    with pytest.raises(FileExistsError):
        install(str(folder), "run1", "", JOB)


@pytest.mark.parametrize("mode", [0o775, 0o757])
def test_refuses_a_place_where_others_can_write(folder, mode):
    folder.mkdir(parents=True)
    folder.parent.chmod(mode)
    with pytest.raises(InstallError, match="others can write"):
        install(str(folder), "run1", "", JOB)


def test_a_sticky_directory_above_is_fine(folder):
    folder.parent.mkdir()
    folder.parent.chmod(0o1777)
    install(str(folder), "run1", "", JOB)


def test_a_symlink_is_followed_before_checking(folder, tmp_path):
    (tmp_path / "open").mkdir()
    (tmp_path / "open").chmod(0o777)
    folder.parent.mkdir()
    folder.symlink_to(tmp_path / "open")
    with pytest.raises(InstallError, match="others can write"):
        install(str(folder), "run1", "", JOB)
