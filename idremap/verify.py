# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Is everything off the old ids, and does it stay that way?

One clean look proves little: a backup that is restored, or a login from before the change, can bring old ids back days
later. So every look is remembered, and what counts is on how many days each place was found clean since the last time
it was not. By place, because in a big fleet some host is always down.
"""
import hashlib
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from itertools import islice

from .walk import missing_mounts, mounts_now, not_mounted

HISTORY = "verify.jsonl"
FSTAB = "/etc/fstab"
CLEAN, FOUND, NOT_KNOWN = "clean", "found", "not known"
EXAMPLES = 20


class VerifyError(Exception):
    pass


def history_key(maps, config):
    """Clean days only add up if they were about the same ids, with the same directories left out."""
    what = [{kind: sorted(found) for kind, found in maps.items()}, *(sorted(x or []) for x in (config.skip, config.tree_skip, config.volume_skip, config.snapshot_dirs)),
            config.skip_missing_disks, *(["acls"] if config.verify_acls else [])]
    return hashlib.sha256(json.dumps(what, sort_keys=True).encode()).hexdigest()[:16]


def remember(folder, key, places, now):
    """places: [{"place", "state", "entries", "seen"}], and "complete", "uid" and "gid" (which old ids) if something was
    found. "seen" is the moment the answer is about, which for a volume is
    the date of its catalog: asking the same catalog on three days is still one day."""
    os.makedirs(folder, exist_ok=True)
    # O_NOFOLLOW: with a link in its place, root would write to some other file.
    fd = os.open(os.path.join(folder, HISTORY), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with open(fd, "a") as f:
        f.write("".join(json.dumps({"key": key, "looked": int(now), **p}) + "\n" for p in places))
        f.flush()
        os.fsync(f.fileno())


def _looks(folder, key):
    """Every remembered look with this key, the oldest first, each with the day it is about."""
    path, looks = os.path.join(folder, HISTORY), []
    try:
        f = open(path)
    except FileNotFoundError:
        return []
    with f:
        for number, line in enumerate(f, 1):
            try:
                look = json.loads(line)
                if look["key"] == key:
                    ids = None
                    if "uid" in look:
                        ids = {(kind, int(old)) for kind in ("uid", "gid") for old in look[kind]}
                    looks.append({"place": look["place"], "state": look["state"], "entries": look["entries"],
                                  "looked": look["looked"], "complete": look.get("complete", False), "ids": ids,
                                  "day": time.strftime("%Y-%m-%d", time.localtime(look["seen"]))})
            except (ValueError, KeyError, TypeError):
                raise VerifyError(f"{path}: can't make sense of line {number}. It may say that something was found, so "
                                  "look at it before you remove it") from None
    return looks


def standing(folder, key):
    """{place: {"state", "entries", "looked": the last time, "known": the last time that gave an answer, "days": clean
    days since something was found}}"""
    places = {}
    for look in _looks(folder, key):
        now = places.setdefault(look["place"], {"days": set(), "known": 0})
        now.update({k: look[k] for k in ("state", "entries", "looked")})
        if look["state"] != NOT_KNOWN:
            now["known"] = look["looked"]
        if look["state"] == CLEAN:
            now["days"].add(look["day"])
        elif look["state"] == FOUND:
            now["days"].clear()
    return {place: {**p, "days": len(p["days"])} for place, p in places.items()}


def ids_standing(folder, key, ids, leave_out=()):
    """{(kind, old id): {"days": clean days in the place that has the fewest, "places": which ones those are}}

    A place where only other ids were found is clean for this one, if that look was complete."""
    everywhere, found = {}, {}               # {place: days without any id}, {place: {id found there: days since}}
    for look in _looks(folder, key):
        place = look["place"]
        if place in leave_out:
            continue
        days, since = everywhere.setdefault(place, set()), found.setdefault(place, {})
        if look["state"] == FOUND and look["ids"] is None:       # from before the ids were remembered: any of them
            days.clear()
            since.clear()
        elif look["state"] == FOUND:
            for one in look["ids"]:
                since[one] = set()
        if look["state"] == CLEAN or (look["state"] == FOUND and look["ids"] is not None and look["complete"]):
            days.add(look["day"])
            for one, its_days in since.items():
                if look["state"] == CLEAN or one not in look["ids"]:
                    its_days.add(look["day"])
    result = {}
    for one in ids:
        count = {place: len(found[place].get(one, days)) for place, days in everywhere.items()}
        fewest = min(count.values(), default=0)
        result[one] = {"days": fewest, "places": sorted(p for p, n in count.items() if n == fewest)}
    return result


def look_at_paths(file, ids, workers=16, local=False):
    """Look at every path of a list on the disk itself. ids: {"uid": old ids, "gid": old ids}.
    local: the list is from a disk of this host, so what isn't there was deleted. Unless nothing is there, or it was on
    a disk that /etc/fstab lists and that isn't mounted."""
    result = {"paths": 0, "looked_at": 0, "on_old_ids": 0, "gone": 0, "examples": [], "gone_examples": [], "errors": {},
              "not_there": []}
    disks = _missing_disks() if local else []
    there, not_there = {}, set()             # {start of the path: [paths, gone]}, and volumes that aren't mounted
    with open(file, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        if not size:
            raise VerifyError(f"{file} is empty")
        f.seek(size - 1)
        if f.read(1) != b"\0":
            raise VerifyError(f"{file} is cut off: every path has to end in a zero byte, as --list-files writes them")
        f.seek(0)
        paths = _split(f)
        with ThreadPoolExecutor(workers) as pool:
            while part := list(islice(paths, 20_000)):
                for path in part:
                    if not path.startswith(b"/"):
                        raise VerifyError(f"{file}: expected a full path, not {os.fsdecode(path)!r}. For files on the "
                                          "disks of other hosts, use verify run --hosts")
                for path, answer in zip(part, pool.map(_look, part, chunksize=500)):
                    _add(result, there, not_there, path, answer, ids, disks if local else None)
    away = {start for start, (paths, gone) in there.items() if paths == gone}
    if local and result["gone"] < result["paths"]:
        away = set()
    result["not_there"] = sorted(away | {p for p in not_there if not any(p.startswith(a + "/") for a in away)})
    return result


def _split(f):
    rest = b""
    while block := f.read(1 << 20):
        *whole, rest = (rest + block).split(b"\0")
        yield from whole


def _look(path):
    try:
        st = os.lstat(path)                  # a link itself, not what it points to
        return st.st_uid, st.st_gid
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as e:
        return e.strerror or str(e)


@lru_cache(maxsize=100_000)
def _place(folder):
    return not_mounted(folder + "/x")


def _missing_disks():
    try:
        with open(FSTAB) as f:
            return [os.fsencode(path.rstrip("/") + "/") for path, _, _ in missing_mounts(f.read(), mounts_now())]
    except FileNotFoundError:
        return []


def _add(result, there, not_there, path, answer, ids, disks=None):
    """disks: for a local list, where disks should be mounted and aren't."""
    name = os.fsdecode(path)
    count = there.setdefault("/".join(name.split("/")[:3]), [0, 0])
    count[0] += 1
    result["paths"] += 1
    if isinstance(answer, str):
        result["errors"].setdefault(answer, [0, name])[0] += 1
        return
    result["looked_at"] += 1
    if answer is None:
        count[1] += 1
        if disks is not None:
            not_there.update(os.fsdecode(d).rstrip("/") for d in disks if path.startswith(d))
        elif place := _place(os.path.dirname(name)):
            not_there.add(place)
        result["gone"] += 1
        if len(result["gone_examples"]) < 3:
            result["gone_examples"].append(name)
    elif answer[0] in ids.get("uid", ()) or answer[1] in ids.get("gid", ()):
        result["on_old_ids"] += 1
        if len(result["examples"]) < EXAMPLES:
            result["examples"].append({"path": name, "uid": answer[0], "gid": answer[1]})
