# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Is everybody in the old and the new group, so that the ids of files can change while they work?

What counts is what a user gets at the next login, so this asks for the groups of each user and not only for the members
of a group: those don't include people who have it as their primary group.
"""
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor

from .live import TIMEOUT, LookupFailed
from .words import plural, progress


def _ask(*command):
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=TIMEOUT,
                              env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired) as e:
        raise LookupFailed(f"{' '.join(command)}: {e}") from None


def groups_of(user):
    """The gids of a user, the primary one first, or None if this host doesn't find the user."""
    r = _ask("id", "-G", "--", user)
    if r.returncode != 0 and "no such user" in r.stderr:
        return None
    gids = r.stdout.split()
    if r.returncode == 0 and gids and all(g.isdecimal() for g in gids):
        return [int(g) for g in gids]
    raise LookupFailed(f"id -G {user}: exit {r.returncode}: {r.stderr.strip() or f'unexpected answer {r.stdout!r}'}")


def members_of(gid):
    """The members that are listed in a group, or None if this host doesn't find it."""
    r = _ask("getent", "group", "--", str(gid))
    if r.returncode == 2:
        return None
    fields = r.stdout.strip().split(":")
    if r.returncode != 0 or len(fields) != 4:
        raise LookupFailed(f"getent group {gid}: exit {r.returncode}: {r.stderr.strip() or 'unexpected answer'}")
    return [m for m in fields[3].split(",") if m]


def look(entries, users):
    """entries: the groups of the map that change. users: names to look at besides the listed members.

    Returns ([a dict for each group], names of `users` that were not found)."""
    with ThreadPoolExecutor(16) as pool:
        gids = sorted({g for e in entries for g in (e.old, e.new)})
        listed = dict(zip(gids, pool.map(members_of, gids)))
        names = sorted({*users, *(m for members in listed.values() for m in members or ())})
        progress(f"asking for the groups of {plural(len(names), 'user')}")
        groups = dict(zip(names, pool.map(groups_of, names)))
    found = {name: has for name, has in groups.items() if has is not None}
    if names and not found:
        raise LookupFailed("none of the users was found: is the directory service working on this host?")

    result = []
    for e in entries:
        old, new = ({n for n, has in found.items() if g in has} for g in (e.old, e.new))
        r = {"name": e.name, "old": e.old, "new": e.new, "both": sorted(old & new), "only_old": sorted(old - new),
             "only_new": sorted(new - old), "primary_old": sorted(n for n in old if found[n][0] == e.old),
             "not_found": sorted({m for g in (e.old, e.new) for m in listed[g] or () if m not in found})}
        exists = [listed[g] is not None for g in (e.old, e.new)]
        if not any(exists) and not old | new:
            r["state"] = "not found"
        elif not exists[0] and not old:
            r["state"] = "finished"
        elif not exists[1] and not new:
            r["state"] = "not started"
        elif not old | new and not r["not_found"]:
            r["state"] = "empty"
        else:
            troubles = r["only_old"] or r["only_new"] or r["primary_old"] or r["not_found"]
            r["state"] = "not ready" if troubles else "ready"
        result.append(r)
    return result, sorted(set(users) - set(found))
