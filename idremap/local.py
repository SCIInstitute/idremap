# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Run the walker (walk.py) or the probe (probe.py) on this host and make sense of what it says."""
import json
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

WALKER = Path(__file__).with_name("walk.py")
PROBE = Path(__file__).with_name("probe.py")
CONTAINERS = Path(__file__).with_name("containers.py")


def scan(job, on_file=None, on_progress=None, script=None, add_up=None):
    """Run one walk, or another script. on_file gets the "file" events as they come: there can be millions."""
    with tempfile.TemporaryFile() as errors:
        # -I: run it exactly as on a remote host, without anything from this Python's surroundings.
        with subprocess.Popen([sys.executable, "-I", str(script or WALKER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=errors, text=True) as walker:
            # Ctrl-C: the walker stops in a safe place and still says what it did.
            before = signal.signal(signal.SIGINT, lambda *_: walker.send_signal(signal.SIGINT))
            try:
                json.dump(job, walker.stdin)
                walker.stdin.close()
            except BrokenPipeError:
                pass                         # it died early: the exit status below tells
            try:
                summary = (add_up or summarize)(events_from(walker.stdout, on_file, on_progress))
            finally:
                signal.signal(signal.SIGINT, before)
        if walker.returncode != 0:
            errors.seek(0)
            message = errors.read().decode(errors="replace").strip().splitlines()
            summary["complete"] = False
            summary["error"] = message[-1] if message else f"the walker stopped with status {walker.returncode}"
    return summary


def events_from(lines, on_file, on_progress=None):
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:                   # cut off or damaged: stop here, so it counts as not complete
            return
        if type(event) is not dict or type(event.get("event")) is not str:
            return
        if event["event"] == "file" and "uses" not in event:
            if on_file:
                on_file(event)
        elif event["event"] == "progress":
            if on_progress:
                on_progress(event)
        else:
            yield _on_one_line(event)


def _on_one_line(value):
    """A name can hold a line break, and then a part of it would look like a line of ours. The lists of files keep names
    as they are."""
    if type(value) is str:
        return value.replace("\n", "\\n")
    if type(value) is list:
        return [_on_one_line(v) for v in value]
    if type(value) is dict:
        return {_on_one_line(k): _on_one_line(v) for k, v in value.items()}
    return value


def summarize(events):
    """Add up the events of one host. Complete only if the walker said so, and nothing had a problem."""
    s = {"host": None, "root": None, "complete": False, "ended": False, "seconds": None,
         "entries": 0, "inodes": 0, "links_not_compared": 0, "too_new": 0,
         "changed": 0, "joined": 0, "acl": False, "uid": {}, "gid": {}, "walked": [], "not_walked": [], "ignored": [], "not_restored": [],
         "error": None}
    for e in events:
        e = dict(e)
        kind = e.pop("event")
        if kind == "start":
            s.update(host=e["host"], root=e["root"], acl=e.get("acl", False))
        elif kind == "ignored":
            s["ignored"].append(e)
        elif kind == "not walked":
            s["not_walked"].append(e)
        elif kind == "not restored":
            s["not_restored"].append(e)
        elif kind == "walked":
            s["walked"].append(e)
            for key in ("entries", "inodes", "links_not_compared", "too_new", "changed", "joined"):
                s[key] += e["match"].get(key, 0)
            for ids in ("uid", "gid"):
                for old, count in e["match"][ids].items():
                    s[ids][old] = s[ids].get(old, 0) + count
        elif kind == "end":
            s.update(ended=True, complete=e["complete"], seconds=e.get("seconds"))
    s["complete"] = s["complete"] and not any(i["problem"] for i in s["ignored"])
    return s


def summarize_probe(events):
    """The same for the probe: who still uses an old id on one host."""
    s = {"host": None, "root": None, "complete": False, "ended": False, "seconds": None, "held": [], "starts": [],
         "not_checked": [], "own_login": [], "error": None}
    for e in events:
        e = dict(e)
        kind = e.pop("event")
        if kind == "start":
            s.update(host=e["host"], root=e["root"])
        elif kind == "own login":
            s["own_login"] = e["names"]
        elif kind in ("held", "starts", "not checked"):
            s[kind.replace(" ", "_")].append(e)
        elif kind == "end":
            s.update(ended=True, complete=e["complete"], seconds=e["seconds"])
    return s


def summarize_containers(events):
    """The same for the containers of one host."""
    s = {"host": None, "root": None, "complete": False, "ended": False, "seconds": None, "looked_at": 0,
         "files_looked_at": 0, "containers": [], "images": [], "files": [], "variables": [], "not_checked": [],
         "error": None}
    for e in events:
        e = dict(e)
        kind = e.pop("event")
        if kind == "start":
            s.update(host=e["host"], root=e["root"])
        elif kind in ("container", "image", "file", "variable"):
            s[kind + "s"].append(e)
        elif kind == "not checked":
            s["not_checked"].append(e)
        elif kind == "end":
            s.update(ended=True, complete=e["complete"], seconds=e["seconds"], looked_at=e["looked_at"],
                     files_looked_at=e["files"])
    return s
