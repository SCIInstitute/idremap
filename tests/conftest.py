# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def idremap(tmp_path):
    """Run the real command with the given maps, away from any settings of the person testing."""
    def _run(*args, uid=None, gid=None, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("IDREMAP_")}
        # The pretend shared storage of the tests is on the disk of this machine.
        env.update({"PYTHONPATH": str(ROOT), "IDREMAP_VERIFY_LOCAL_TREES": f"{tmp_path}/shared,{tmp_path}/tree", **extra})
        args = [str(a) for a in args]
        for kind, text in (("uid", uid), ("gid", gid)):
            if text is not None:
                (tmp_path / f"{kind}.csv").write_text(text)
                args += [f"--{kind}-map", str(tmp_path / f"{kind}.csv")]
        return subprocess.run([sys.executable, "-m", "idremap", *args], env=env, cwd=tmp_path,
                              capture_output=True, text=True)
    return _run
