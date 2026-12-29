#!/usr/bin/env python3
# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""A pretend `sf` for the tests. Reads its volumes, entries and scans from $FAKE_SF, a JSON file.

It copies what the real command (6.7) was seen to do, also where that is surprising: a path that doesn't exist gives an
empty answer and exit status 0, --group-by needs --type, and --type takes one type.
"""
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys


FLAGS = ("--json", "--minify-json", "--root-only", "-H", "--yes", "--no-prescan", "--no-post-verification",
         "--paths-via-stdin", "--agent-fail-fast", "--print0")


def fail(message, status):
    print(f"\nThere was an error while executing the query; output is not complete.\n{message}", file=sys.stderr)
    sys.exit(status)


def options(args):
    """[(name, value, negated)] and the words that aren't options."""
    found, words, negate = [], [], False
    args = iter(args)
    for a in args:
        if a == "--not":
            negate = True
        elif a in FLAGS:
            found.append((a, None, False))
        elif a.startswith("-"):
            name, equals, value = a.partition("=")
            found.append((name, value if equals else next(args), negate))
            negate = False
        else:
            words.append(a)
    return found, words


def matches(entry, found, root):
    parent, _, name = entry["path"].rpartition("/")
    del name
    if root and entry["path"] != root and not entry["path"].startswith(root + "/"):
        return False
    for option in ("--uid", "--gid"):
        wanted = [int(v) for n, v, negated in found if n == option and not negated]
        unwanted = [int(v) for n, v, negated in found if n == option and negated]
        if wanted and entry[option[2:]] not in wanted or entry[option[2:]] in unwanted:
            return False
    for option, value, negated in found:
        if option == "--root-only" and entry["path"] != root:
            return False
        if option == "--type" and (entry["type"] == value) == negated:
            return False
        if option == "--ppath-re" and bool(re.search(value, parent)) == negated:
            return False
        if option in ("--mtime", "--atime"):
            low, high = value.split("-")
            low, high = (float("-inf") if low == "inf" else float(low[:-2]),
                         float("inf") if high == "inf" else float(high[:-2]))
            if not low <= entry.get(option[2:], 0) <= high:
                return False
    return True


def query(data, args):
    found, words = options(args)
    volume, _, root = words[0].partition(":")
    if volume not in data["volumes"]:
        fail(f"Volume '{volume}' not found", 7)
    given = {n: v for n, v, _ in found}
    if volume in data.get("broken", []):
        fail("could not connect to server", 1)
    if len({negated for n, _, negated in found if n == "--type"}) > 1:
        fail("Invalid query: Can not use filter 'type' with positive and negative options (with '-not' and without '-not')"
             " at the same time", 2)
    entries = [e for e in data["volumes"][volume].get("entries", []) if matches(e, found, root.strip("/"))]
    if "--group-by" in given:
        if "--type" not in given:
            fail("Invalid query: Grouping requires type filter to work.", 2)
        counts = {}
        for e in entries:
            key = (e["uid"], e["gid"])
            counts[key] = counts.get(key, 0) + e.get("count", 1)
        print(json.dumps([{"uid": u, "gid": g, "count": n, "size_sum": 0} for (u, g), n in counts.items()]))
    else:
        for e in entries:
            row = {**e, "type": {"d": 0o040000, "f": 0o100000, "l": 0o120000, "s": 0o140000}[e["type"]],
                   "mt": int(e["mtime"]), "at": int(e["atime"])}
            row.update(full_path=e["path"], volume=volume)
            print("\t".join(str(row[f]) for f in given["--format"].split()), end="\0" if "--print0" in given else "\n")


def start_job(data, args):
    """Run the command on this machine for every matching entry, and remember the job. It is over right away."""
    found, words = options(args)
    given = {n: v for n, v, _ in found}
    command, (volume, _, root) = words[0], words[1].partition(":")
    trouble = data.get("job", {})
    if trouble.get("refuse"):
        fail("too many jobs", 1)
    mount = data["volumes"][volume]["mount"]
    chosen = [e["path"] for e in data["volumes"][volume]["entries"] if matches(e, found, root)]
    with jobs() as known:
        before = {p: j["name"] for j in known for p in j["paths"]}
    if given["--rerun-trigger"] == "never":
        chosen = [p for p in chosen if before.get(p) != given["--job-name"]]
    chosen = chosen[:int(given.get("--limit", len(chosen)))]
    changed = [p for p in chosen if p in trouble.get("changed", []) or p in before]    # since the last scan
    paths = [f"{mount}/{p}".rstrip("/") for p in chosen if p not in changed]
    r = subprocess.run(shlex.split(command), input="\0".join(paths), capture_output=True, text=True)
    done = r.stdout.count("\0") // 2
    failed = len(chosen) - done
    worked = [os.path.relpath(p, mount).removeprefix(".") for p in r.stdout.split("\0")[:-1:2]]
    errors = {**({"db_entry_out_of_sync": 2 * len(changed)} if changed else {}),
              **({"no_output": 2 * (failed - len(changed))} if failed > len(changed) else {})}
    state = trouble.get("state") or ("failed" if chosen and not done else "done")
    job = {"name": given["--job-name"], "command": command, "status": state,
           "state": {"name": state, "is_final": state not in ("in_progress",), "is_successful": state == "done"},
           "current_incarnation": {"fs_entries_total": len(chosen), "fs_entries_done": done, "fs_entries_failed": failed,
                                   "fs_entries_error_stats": errors},
           "paths": worked,
           # Like the real one: everything is tried twice, and it says itself for how many there was no answer.
           "issues": [{"error_message": line} for line in 2 * (r.stderr.splitlines() + (
               [f"Command did not return result for {failed - len(changed)} paths (limited: to 10): ['{paths[0]}']; "]
               if failed > len(changed) else []))]
           + [{"error_message": f'path="{mount}/{p}" pre-verification: file mtime changed from 17982{n:05} to 1798276747'}
              for n, p in enumerate(changed)]}
    with jobs() as known:
        job["id"] = len(known) + 1
        known.append(job)
    if trouble.get("lost"):                      # it started, but the connection broke before the answer
        fail("Connection reset by peer", 255)


class jobs:
    def __enter__(self):
        self.f = open(os.environ["FAKE_SF"] + ".jobs", "a+")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        self.f.seek(0)
        self.known = json.loads(self.f.read() or "[]")
        return self.known

    def __exit__(self, *_):
        self.f.truncate(0)
        self.f.write(json.dumps(self.known))
        self.f.close()


def main():
    with open(os.environ["FAKE_SF"]) as f:
        data = json.load(f)
    with open(os.environ["FAKE_SF"] + ".log", "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\n")
    what, args = sys.argv[1:3], sys.argv[3:]
    if what[0] == "query":
        query(data, sys.argv[2:])
    elif what == ["volume", "list"]:
        print(json.dumps([{"vol": name, "agents": "https://agent.example.org:30002",
                           "mounts": {"https://agent.example.org:30002": v.get("mount", "/mnt/" + name)}}
                          for name, v in data["volumes"].items()]))
    elif what == ["scan", "pending"]:
        print(json.dumps(data.get("pending", [])))
    elif what == ["scan", "list"]:
        found, words = options(args)
        given = {n: v for n, v, _ in found}
        scans = [s for s in data.get("scans", []) if s["volume"] + ":" == words[0] and s["type"] == given["--type"]
                 and given["--state"] == s["state"]["name"]]
        print(json.dumps(sorted(scans, key=lambda s: -s["creation_time"])[:int(given["-n"])]))
    elif what == ["job", "start"]:
        start_job(data, args)
    elif what == ["job", "list"]:
        given = {n: v for n, v, _ in options(args)[0]}
        with jobs() as known:
            print(json.dumps([{k: v for k, v in j.items() if k not in ("issues", "paths")} for j in known
                              if j["name"] == given["--name"]]))
    elif what == ["job", "issues"]:
        with jobs() as known:
            print(json.dumps(known[int(args[0]) - 1]["issues"]))
    else:
        fail(f"unexpected command {sys.argv[1:]}", 2)


main()
