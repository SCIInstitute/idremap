# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Put the script and the maps for one run where the Starfish agents find them.

fleet.py also sends this file to the agents and runs it there by itself, so it uses only the standard library and
imports nothing from idremap.
"""
import json
import os
import stat


class InstallError(Exception):
    pass


def install(folder, run, script, job):
    """Write folder/run/idremap-walk.py and job.json. Never replaces an earlier run, which may still be in use."""
    _make(folder)
    # The agents run this as root. Whoever can write to it, or rename a directory above it, would be root too.
    path = os.path.realpath(folder)
    while True:
        st = os.stat(path)
        if st.st_uid not in (0, os.geteuid()):
            raise InstallError(f"{path} belongs to uid {st.st_uid}, and the agents would run a script from it as root")
        if st.st_mode & 0o022 and not (st.st_mode & stat.S_ISVTX and path != os.path.realpath(folder)):
            raise InstallError(f"others can write to {path}, and the agents would run a script from it as root")
        if path == "/":
            break
        path = os.path.dirname(path)

    here = os.path.join(folder, run)
    os.mkdir(here)
    os.chmod(here, 0o755)
    for name, text in (("idremap-walk.py", script), ("job.json", json.dumps(job))):
        with open(os.path.join(here, name), "x") as f:
            os.fchmod(f.fileno(), 0o644)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())


def _make(folder):
    if not os.path.isdir(folder):
        _make(os.path.dirname(folder))
        os.mkdir(folder)
        os.chmod(folder, 0o755)
