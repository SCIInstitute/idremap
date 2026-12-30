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
    # The agents run this as root. Whoever can write to it, or rename a directory above it, would be root too. The jobs
    # use the path as it was given, so a link in it could lead somewhere else by then.
    folder = os.path.abspath(folder)
    _check(folder)
    _make(folder)
    _check(folder)
    here = os.path.join(folder, run)
    os.mkdir(here)
    os.chmod(here, 0o755)
    for name, text in (("idremap-walk.py", script), ("job.json", json.dumps(job))):
        with open(os.path.join(here, name), "x") as f:
            os.fchmod(f.fileno(), 0o644)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())


def _check(folder):
    """The directory and everything above it, as far as it is there."""
    path = folder
    while path != "/":
        if os.path.islink(path):
            raise InstallError(f"{path} is a link. Use the real path, {os.path.realpath(folder)}")
        path = os.path.dirname(path)
    why = unsafe(folder, {0, os.geteuid()}, new_is_fine=True)          # install() looks again when it is made
    if why:
        raise InstallError(f"{why}, and the agents would run a script from it as root")


def unsafe(folder, owners, new_is_fine=False):
    """Why somebody else could put something into this directory or in its place, or None. It doesn't have to exist, but
    in a directory such as /tmp somebody else could make it first. new_is_fine: the caller looks again after making it."""
    path, below = folder, None
    while True:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            below = path
        except OSError as e:                 # such as a private directory on NFS with root squash
            return f"can't look at {path}: {e.strerror}"
        else:
            if st.st_uid not in owners:
                return f"{path} belongs to uid {st.st_uid}"
            # The mode of a link means nothing. Only its owner can replace it, or who can write to the directory it is in.
            if st.st_mode & 0o022 and not stat.S_ISLNK(st.st_mode):
                if not st.st_mode & stat.S_ISVTX or path == folder:
                    return f"others can write to {path}"
                if below and not new_is_fine:
                    return f"somebody else could make {below} first. Make it yourself"
            below = None
        if path == "/":
            return None
        path = os.path.dirname(path)


def _make(folder):
    if not os.path.isdir(folder):
        _make(os.path.dirname(folder))
        os.mkdir(folder)
        os.chmod(folder, 0o755)
