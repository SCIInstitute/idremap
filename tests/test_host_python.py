# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""The hosts may have an older Python than the admin host. This can't see calls that are too new for it: to be sure, run
the tests of these scripts with that Python."""
import ast
import sys
from pathlib import Path

import pytest

from idremap import fleet, walk

HERE = Path(walk.__file__).parent
OLD = (3, 6, 8)


@pytest.mark.parametrize("name", ["walk.py", "probe.py", "containers.py", "install.py"])
def test_what_runs_on_hosts_is_understood_by_their_python(name):
    ast.parse((HERE / name).read_text(), feature_version=fleet.HOST_PYTHON)


@pytest.mark.parametrize("script", [
    fleet.SCRIPT.format(job="{}", script="x := 1", name="x"),
    fleet.INSTALL.format(installer="x := 1", folder="", run="", script="", job="{}"),
    (HERE / "walk.py").read_text()])                 # Starfish starts this one by itself
def test_a_python_that_is_too_old_says_so(monkeypatch, script):
    ast.parse(script, feature_version=(3, 7))        # an older one has to get as far as the check
    monkeypatch.setattr(sys, "version_info", OLD)
    monkeypatch.setattr(sys, "argv", ["x", "--batch", "/no/such/job"])
    with pytest.raises(SystemExit) as stopped:
        exec(compile(script, "x", "exec"), {"__name__": "__main__"})
    assert "needs Python 3.9 or newer" in str(stopped.value) and "--python" in str(stopped.value)
