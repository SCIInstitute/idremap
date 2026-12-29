# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Ask this host which id a name has right now, with getent."""
import subprocess

TIMEOUT = 30


class LookupFailed(Exception):
    """getent itself failed, so nothing is known about the name."""


def live_id(database, name, service=None):
    """The current id of a user ("passwd") or group ("group"), or None if this host doesn't find the name.

    None is not proof that the account doesn't exist. getent answers the same way when the directory
    service is down or filters the account out.
    """
    command = ["getent", *(["-s", service] if service else []), database, "--", name]
    try:
        r = subprocess.run(command, capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise LookupFailed(f"{' '.join(command)}: {e}") from None
    if r.returncode == 2:
        return None
    if r.returncode != 0:
        raise LookupFailed(f"{' '.join(command)}: exit {r.returncode}: {r.stderr.strip()}")
    try:
        return int(r.stdout.splitlines()[0].split(":")[2])
    except (IndexError, ValueError):
        raise LookupFailed(f"{' '.join(command)}: unexpected answer {r.stdout!r}") from None
