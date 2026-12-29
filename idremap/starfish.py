# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Ask Starfish what is on old ids. Only reads: volume list, scan list, scan pending and query.

An answer only counts if the command succeeded and its output makes sense. Starfish gives an empty answer and no error
for a path that doesn't exist, so paths are checked first.
"""
import json
import os
import re
import shlex
import stat
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from .fleet import FleetError, matching, run_command
from .walk import parse_age
from .words import detail, plural

TYPES = {"f": "files", "d": "dirs", "l": "links", "s": "other", "p": "other", "b": "other", "c": "other"}
LETTERS = {stat.S_IFREG: "f", stat.S_IFDIR: "d", stat.S_IFLNK: "l", stat.S_IFSOCK: "s", stat.S_IFIFO: "p",
           stat.S_IFBLK: "b", stat.S_IFCHR: "c"}
FULL_SCANS = ("diff", "sync", "initial")     # an mtime scan doesn't notice a changed owner
AT_ONCE = 500                                # ids in one query, so that the command line stays short
DAY = 86400
LONGEST = 120_000                            # Linux allows 128 KiB for the one argument that ssh or Ansible gets
TOO_LONG = "too many old ids for one command: run idremap on {}, or for fewer --users at a time"


class StarfishError(Exception):
    pass


def fits(command, via="ssh"):
    """Ansible gets it as JSON, where quotes take more room."""
    return len(json.dumps({"argv": command}) if via == "ansible" else os.fsencode(shlex.join(command))) < LONGEST


class Starfish:
    """Runs the sf command here, or on config.sf_host over ssh or through Ansible. A few at the same time."""

    def __init__(self, config):
        self.config, self.host = config, config.sf_host
        self.command = shlex.split(config.sf_command)
        self.turn = threading.Semaphore(config.queries)
        if config.sf_via == "ansible":
            if not self.host:
                raise StarfishError("sf_via = 'ansible' needs sf_host")
            if matching(self.host, config, exclude=False, via="ansible") != [self.host]:
                raise StarfishError(f"sf_host has to be a single host, and {self.host} is not")

    def ask(self, *args):
        command = [*self.command, *args]
        with self.turn:
            detail(f"running{f' on {self.host}' if self.host else ''}: {shlex.join(command)}")
            try:
                status, out, err = self._run(command)
            except FleetError as e:
                raise StarfishError(str(e)) from None
            except OSError as e:
                raise StarfishError(f"can't run {e.filename or command[0]}: {e.strerror}") from None
            except subprocess.TimeoutExpired:
                raise StarfishError(f"no answer within {plural(self.config.timeout, 'second')}") from None
        if status != 0:
            lines = [line for line in err.splitlines() if line.strip()]
            where = f" on {self.host}" if self.host else ""
            raise StarfishError(f"sf {args[0]}{where} failed: {lines[-1].strip() if lines else f'status {status}'}")
        return out

    def _run(self, command):
        timeout = self.config.timeout
        if self.host and self.config.sf_via == "ansible":
            if not fits(command, "ansible"):
                raise StarfishError(TOO_LONG.format(self.host))
            return run_command(self.host, command, self.config, timeout)
        if self.host:
            # ssh hands one line to the login shell over there, which can be any. These are what shells disagree
            # about, even inside single quotes.
            if any(re.search(r"['!\n]|\\(\\|$)", word) for word in command):
                raise StarfishError(f"a name with ', !, \\ or a newline can't be sent over ssh: run idremap on "
                                    f"{self.host}, or use --sf-via ansible")
            if not fits(command):
                raise StarfishError(TOO_LONG.format(self.host))
            command = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={self.config.connect_timeout}", "--",
                       self.host, shlex.join(command)]
        r = subprocess.run(command, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout)
        # Not text=True, which would turn a carriage return in a file name into something else.
        return r.returncode, os.fsdecode(r.stdout), os.fsdecode(r.stderr)

    def ask_list(self, *args):
        return _list(self.ask(*args, "--json"))

    def volumes(self):
        """{name: {agent: where it is mounted there}}"""
        try:
            return {v["vol"]: dict(v["mounts"].items()) for v in self.ask_list("volume", "list")}
        except (KeyError, TypeError, AttributeError):
            raise StarfishError("can't make sense of the list of volumes") from None

    def monitors(self):
        """{volume: its running accelerator}"""
        return {m["volume"]: m for m in self.ask_list("scan", "pending")
                if m.get("state", {}).get("name") == "monitor_in_progress" and m.get("volume")}


def _list(text):
    try:
        answer = json.loads(text)
    except ValueError:
        answer = None
    if type(answer) is not list or not all(type(x) is dict for x in answer):
        raise StarfishError("can't make sense of the answer")
    return answer


def read_counts(text, kind, asked):
    """{(uid, gid): count} from a query grouped by uid and gid."""
    counts = {}
    for row in _list(text):
        values = [row.get(k) for k in ("uid", "gid", "count")]
        if not all(type(v) is int for v in values) or row[kind] not in asked:
            raise StarfishError("can't make sense of the answer")
        counts[row["uid"], row["gid"]] = row["count"]
    return counts


def age_filter(ages, now):
    """The same moment for every query of a run, so that they all select the same entries."""
    args = []
    for field, spec in ages.items():
        if spec:
            sign, days = parse_age(spec)
            moment = f"{int(now - days * DAY)}ts"
            args += [f"--{field}", f"inf-{moment}" if sign == "+" else f"{moment}-inf"]
    return args


def selection(skip, ages, now):
    """The filters for ages and skipped directories. Questions and jobs both use this, so they agree. Those that don't
    ask for one type need no_folders() too."""
    args = age_filter(ages, now)
    for path in skip:
        args += ["--not", "--ppath-re", f"^{re.escape(path)}(/|$)"]
    return args


def no_folders(ages):
    """With an age, directories wait for the run without one, as in walk.py: see Rules.age_fits() there."""
    return ["--not", "--type", "d"] if any(ages.values()) else []


def _itself(sf, volume, path, skip, ids, ages, now):
    """(type, (uid, gid)) of a skipped directory if the filters still select it, or None. They only leave out what
    is inside."""
    row = sf.ask("query", f"{volume}:{path}", "--root-only", "-H", "--format", "uid gid type mt at").split()
    if len(row) != 5 or not all(x.isdecimal() for x in row) or int(row[2]) not in LETTERS:
        raise StarfishError(f"{path} is to be skipped, but Starfish doesn't know it")
    uid, gid, kind, *times = map(int, row)
    if uid not in ids.get("uid", ()) and gid not in ids.get("gid", ()):
        return None
    if LETTERS[kind] == "d" and any(ages.values()):
        return None
    if any(path.startswith(other + "/") for other in skip):
        return None                          # inside another one
    for seen, field in zip(times, ("mtime", "atime")):
        if ages.get(field):
            sign, days = parse_age(ages[field])
            moment = int(now - days * DAY)
            if seen > moment if sign == "+" else seen < moment:
                return None
    return LETTERS[kind], (uid, gid)


def catalog_date(sf, volume, monitor):
    """(kind, timestamp, changes waiting to be loaded). The timestamp is None if there never was a full scan."""
    best = ("scheduled", None, None)
    for type_ in FULL_SCANS:
        for scan in sf.ask_list("scan", "list", f"{volume}:", "--type", type_, "--state", "done",
                                "--sort-by=-creation_time", "-n", "5000"):
            try:
                # The start of the scan: what changed after that may have been missed.
                if scan["crawler_options"]["startpoints"] == [""] and (not best[1] or scan["creation_time"] > best[1]):
                    best = ("scheduled", scan["creation_time"], None)
            except (KeyError, TypeError):
                raise StarfishError("can't make sense of the list of scans") from None
    try:
        # "2026-01-31 12:00:00 -0700 MST". Not every kind of accelerator may have this.
        seen = monitor["event_monitor"]["last_snapshot_timestamp"]
        date = datetime.strptime(" ".join(seen.split()[:3]), "%Y-%m-%d %H:%M:%S %z").timestamp()
        if not best[1] or date > best[1]:
            best = ("accelerated", date, monitor["generated_events"] - monitor["loaded_events"])
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    return best


def count(sf, volume, monitor, ids, skip, ages, max_age, pool, now, max_backlog):
    """What one volume has on old ids. ids: {"uid": set, "gid": set}. pool runs the queries."""
    result = {"complete": False, "problems": [], "catalog": None, "skipped": [], "entries": 0,
              "types": dict.fromkeys(TYPES.values(), 0), "uid": {}, "gid": {}, "pairs": [],
              "left_alone": 0}
    problems = result["problems"]
    try:
        kind, date, waiting = catalog_date(sf, volume, monitor)
        result["catalog"] = {"kind": kind, "date": date and datetime.fromtimestamp(date).astimezone().isoformat(),
                             "waiting": waiting}
        if date is None:
            problems.append("no full scan of this volume found, so its catalog may miss files")
        elif now - date > max_age * DAY:
            problems.append(f"the last full scan is {(now - date) / DAY:.1f} days old, and the limit is {max_age} "
                            "(--max-catalog-age)")
        if waiting and waiting > max_backlog:
            problems.append(f"{plural(waiting, 'change')} still being loaded into its catalog, and the limit is "
                            f"{max_backlog:,} (--max-backlog)")

        take_off = []
        for path in skip:
            try:
                take_off.append(_itself(sf, volume, path, skip, ids, ages, now))
                result["skipped"].append(path)
            except StarfishError as e:
                problems.append(str(e))
        select = selection(skip, ages, now)
        jobs = []
        for id_kind, wanted in ids.items():
            wanted = sorted(wanted)
            for part in (wanted[n:n + AT_ONCE] for n in range(0, len(wanted), AT_ONCE)):
                chosen = [x for i in part for x in (f"--{id_kind}", str(i))]
                for t in TYPES if not any(ages.values()) else [t for t in TYPES if t != "d"]:
                    jobs.append((t, id_kind, set(part), pool.submit(
                        sf.ask, "query", f"{volume}:", *chosen, *select, "--type", t, "--group-by", "uid,gid",
                        "--json", "--minify-json")))
        # An entry on an old uid and an old gid is in the answer to both questions, and must count once.
        found = {}
        for t, id_kind, asked, job in jobs:
            for pair, n in read_counts(job.result(), id_kind, asked).items():
                found[t, pair] = n
        for one in filter(None, take_off):
            if found.get(one):
                found[one] -= 1
                result["left_alone"] += 1
    except StarfishError as e:
        problems.append(str(e))
        return result

    pairs = {}
    for (t, pair), n in found.items():
        result["types"][TYPES[t]] += n
        pairs[pair] = pairs.get(pair, 0) + n
    for (uid, gid), n in sorted(pairs.items()):
        if not n:
            continue
        result["pairs"].append({"uid": uid, "gid": gid, "entries": n})
        for id_kind, i in (("uid", uid), ("gid", gid)):
            if i in ids.get(id_kind, ()):
                result[id_kind][str(i)] = result[id_kind].get(str(i), 0) + n
    result["entries"] = sum(pairs.values())
    result["complete"] = not problems
    return result


def count_all(sf, volumes, ids, skips, ages, max_age, now, max_backlog):
    """{volume: result}"""
    monitors = sf.monitors()
    with ThreadPoolExecutor() as pool, ThreadPoolExecutor(max(1, len(volumes))) as each:
        jobs = {v: each.submit(count, sf, v, monitors.get(v), ids, skips.get(v, []), ages, max_age, pool, now,
                               max_backlog)
                for v in volumes}
        return {v: job.result() for v, job in jobs.items()}


def list_paths(sf, volume, mounts, filters, select, skip):
    """The full paths, as bytes, of what the filters find on a volume. They start with where an agent mounts it."""
    mount = next(iter(mounts.values())).rstrip("/")
    answer = sf.ask("query", f"{volume}:", *filters, *select, "-H", "--print0", "--format", "full_path")
    return [os.fsencode(f"{mount}/{path}".rstrip("/") or "/") for path in answer.split("\0")[:-1]
            if path.strip("/") not in skip]
