# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""What the records of earlier runs say about what was changed. This only reads."""
import json
import os
import re
from datetime import datetime

NAME = re.compile(r"\d{8}T\d{6}\.\d+Z-.+-(local|tree|sf)-(chown|acl)\.jsonl")
DONE, PARTLY, NOT_DONE, NO_ANSWER = "done", "PARTLY DONE", "NOT DONE", "NOT KNOWN"


def read_runs(folder, maps):
    """(runs with ids from these maps, runs with other ids, {file: why it can't be read}), the oldest first.

    A run for only a few people counts. One that also had other ids doesn't, because its numbers can't be taken apart,
    and neither does one that went back: adding that up would make a mess look like progress."""
    ours = {(kind, old, new) for kind, found in maps.items() for old, new, _ in found}
    runs, others, unreadable = [], [], {}
    for name in sorted(os.listdir(folder)):
        m = NAME.fullmatch(name)
        if not m:
            continue
        try:
            run = _read(os.path.join(folder, name), *m.groups())
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            unreadable[name] = str(e) if isinstance(e, (OSError, ValueError)) else "this is not what idremap writes"
            continue
        ids = run.pop("ids")
        # Did it put anything on one of our old ids?
        run["went_back"] = bool({(k, new) for k, _, new in ids} & {(k, old) for k, old, new in ours if old != new})
        (runs if ids <= ours else others).append({"file": name, **run})
    return runs, others, unreadable


def _read(path, area, action):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    lines, cut = text.splitlines(), not text.endswith("\n")
    if cut and lines:
        lines.pop()                          # the run was stopped while it wrote this line
    if not lines:
        raise ValueError("it is empty")
    data = []
    for number, line in enumerate(lines, 1):
        try:
            data.append(json.loads(line))
        except ValueError:
            raise ValueError(f"line {number} is damaged") from None
    start, end = data[0], data[-1] if "finished" in data[-1] else None
    job = start["job"]
    run = {"what": f"{area} {action}", "started": _seconds(start["started"]),
           "finished": _seconds(end["finished"]) if end else None, "on": None, "where": [], "states": {}, "changed": 0, "touched": [],
           "too_new": 0, "lost": 0,
           "ids": {(kind, int(old), new[0]) for kind in ("uid", "gid") for old, new in job.get(kind, {}).items()}}
    if area == "sf":
        _add_volumes(run, data, end)
        return run
    results = {x["host"]: x["result"] for x in data if "host" in x and "result" in x}
    if area == "tree":
        run["on"] = start["host"]
        result = end["result"] if end else next(iter(results.values()), None)
        run["where"] = job["roots"]
        run["states"] = {root: _state(result) for root in job["roots"]}
        run["touched"] = [f"tree {root}" for root in job["roots"] if not result or result["changed"]
                          or not result["complete"]]
        results = {"": result} if result else {}
    elif start.get("hosts"):
        run["where"] = start["hosts"]
        run["states"] = {host: _state(results.get(host)) for host in start["hosts"]}
    else:
        result = end["result"] if end else None
        where = result and result["host"] or "one host"
        run["where"], run["states"] = [where], {where: _state(result)}
        results = {where: result} if result else {}
    if area == "local":
        run["touched"] = [f"host {h}" for h in run["where"] if not results.get(h) or results[h]["changed"]
                          or not results[h]["complete"]]
    for r in results.values():
        run["changed"] += r["changed"]
        run["too_new"] += r["too_new"]
        run["lost"] += len(r["not_restored"])
    return run


def _add_volumes(run, data, end):
    if end:
        volumes = end["volumes"]
    else:                                    # stopped: only the jobs that had ended by then are known
        volumes = {x["volume"]: {**x["before"], "complete": False, "done": 0} for x in data if "before" in x}
        for x in data:
            if "job" in x and "volume" in x:
                volumes[x["volume"]]["done"] += x["job"]["done"]
        for r in volumes.values():
            r["done"] = max(0, r["done"] - r["left_alone"])
    for volume, r in volumes.items():
        if r["entries"] or not r["complete"]:
            run["where"].append(volume)
            run["states"][volume] = DONE if r["complete"] else PARTLY if r["done"] else NOT_DONE
            run["touched"].append(f"volume {volume}")
        run["changed"] += r["done"]
        run["too_new"] += r.get("too_new", 0)


def _state(result):
    if result is None:
        return NO_ANSWER
    return DONE if result["complete"] else NOT_DONE if result["host"] is None else PARTLY


def _seconds(text):
    return int(datetime.fromisoformat(text).timestamp())
