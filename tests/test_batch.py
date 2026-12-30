# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""The part of walk.py that Starfish jobs run on an agent: paths come in on stdin, and the ones that are fine go out."""
import json
import os
import subprocess
import sys

import pytest
from test_apply import GID, OTHER, needs_group, tree  # noqa: F401 (tree is a fixture)

from idremap import walk


@pytest.fixture
def batch(tmp_path):
    def _batch(paths, **job):
        (tmp_path / "job.json").write_text(json.dumps({"uid": {}, "gid": {str(GID): [OTHER, "lab"]}, **job}))
        r = subprocess.run([sys.executable, "-I", walk.__file__, "--batch", str(tmp_path / "job.json")],
                           input=b"\0".join(os.fsencode(p) for p in paths), capture_output=True)
        words = r.stdout.split(b"\0")
        assert words[-1] == b"" and len(words) % 2 == 1
        return dict(zip(words[:-1:2], (w.decode() for w in words[1::2]))), r.stderr.decode(errors="replace"), r.returncode
    return _batch


@needs_group
def test_changes_what_is_on_an_old_id(batch, tree):
    answers, err, status = batch([tree, tree / "sub/file", tree / "link"])
    assert (err, status) == ("", 0) and set(answers.values()) == {"changed"} and len(answers) == 3
    assert [os.lstat(p).st_gid for p in (tree, tree / "sub/file", tree / "link", tree / "sub")] == [OTHER] * 3 + [GID]
    assert os.stat(tree / "link").st_gid == GID                 # what the link points to


@needs_group
def test_setgid_and_setuid_are_kept(batch, tree):
    os.chmod(tree / "sub/file", 0o6755)
    batch([tree / "sub/file"])
    st = os.stat(tree / "sub/file")
    assert (st.st_gid, st.st_mode & 0o7777) == (OTHER, 0o6755)


@needs_group
def test_an_entry_that_is_not_on_an_old_id_any_more_is_left_alone(batch, tree):
    # The catalog can be behind. What counts is what is on disk now.
    os.chown(tree / "sub/file", -1, OTHER)
    answers, _, _ = batch([tree / "sub/file"])
    assert list(answers.values()) == ["not on an old id"]


@needs_group
def test_a_second_name_of_the_same_file_is_fine(batch, tree):
    os.link(tree / "sub/file", tree / "sub/again")
    answers, err, _ = batch([tree / "sub/file", tree / "sub/again"])
    assert len(answers) == 2 and err == ""


@needs_group
def test_skipped_and_too_new_are_left_alone(batch, tree):
    answers, _, _ = batch([tree / "sub", tree / "sub/file"], skip=[str(tree / "sub")])
    assert set(answers.values()) == {"skipped as asked"} and os.stat(tree / "sub").st_gid == GID
    answers, err, _ = batch([tree / "sub/file"], mtime="+90d")
    assert not answers and "left because of its age" in err and os.stat(tree / "sub/file").st_gid == GID


def test_one_that_is_gone_is_fine(batch, tmp_path):
    answers, err, _ = batch([tmp_path / "gone"])
    assert list(answers.values()) == ["gone"] and err == ""


@pytest.mark.skipif(os.geteuid() == 0, reason="root may do this")
def test_a_failure_is_left_out_of_the_answer_and_explained(batch, tree):
    files = [tree / f"f{n}" for n in range(30)]
    for f in files:
        f.write_text("x")
    answers, err, status = batch(files, gid={str(GID): [54321, "not-mine"]})
    assert answers == {} and status == 0
    lines = err.splitlines()
    assert lines[:2] == ["idremap: 30 Operation not permitted", f"idremap: Operation not permitted: {files[0]}"]
    assert len(lines) == 22 and lines[-1] == "idremap: Operation not permitted: 10 more"


@needs_group
def test_a_lost_setuid_is_a_failure(monkeypatch, capfdbinary, tree):
    monkeypatch.setattr(walk, "change", lambda *args: (True, "setuid"))
    path = str(tree / "sub/file")
    out = walk.batch({"gid": {str(GID): [OTHER, "lab"]}}, path.encode())
    assert out == b"" and b"idremap: changed, but lost setuid (mode was 0o" in capfdbinary.readouterr().err


@needs_group
def test_odd_names(batch, tree):
    names = [os.fsencode(tree) + b"/" + n for n in (b"new\nline", b" space ", b"\xff\xfe", b"tab\t")]
    for n in list(names):
        try:
            open(n, "w").close()
        except OSError:                      # some file servers refuse names that aren't UTF-8
            names.remove(n)
    answers, _, _ = batch([os.fsdecode(n) for n in names])
    assert sorted(answers) == sorted(names)


def test_an_empty_batch(batch):
    assert batch([]) == ({}, "", 0)


def test_a_broken_job_file_fails_everything(tmp_path):
    (tmp_path / "job.json").write_text("{")
    r = subprocess.run([sys.executable, "-I", walk.__file__, "--batch", str(tmp_path / "job.json")], input=b"/x",
                       capture_output=True)
    assert r.returncode != 0 and r.stdout == b""


@needs_group
def test_ages_count_from_the_start_of_the_run(batch, tree):
    # The job may run days after the question was asked, and must select the same entries.
    os.utime(tree / "sub/file", (1_700_000_000, 1_700_000_000))
    answers, _, _ = batch([tree / "sub/file"], mtime="-90d", now=1_700_000_000 + 86400)
    assert list(answers.values()) == ["changed"]
