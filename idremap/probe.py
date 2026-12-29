# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Who still has processes or sessions on an old id, on this host. Only looks, never changes anything.

Like walk.py, this runs by itself on other hosts: only the standard library, a job as JSON on stdin, one JSON event per
line on stdout, and "end" last. It goes by id and never by name: once an account has its new id, its name belongs to the
new id. The kernel gives a process its ids when the user logs in, and nothing changes them until it ends.
"""
import json
import os
import pwd
import re
import subprocess
import sys
import time


def emit(event, **details):
    print(json.dumps({"event": event, **details}), flush=True)


def ids_of(folder):
    """(uids, gids, extra groups, real uid) of all threads of one process, or None if it ended. Threads can have ids
    of their own, as in some file servers."""
    uids, gids, groups, owner = set(), set(), set(), None
    try:
        threads = os.listdir(os.path.join(folder, "task"))
    except (FileNotFoundError, ProcessLookupError):
        return None
    for thread in threads:
        try:
            with open(os.path.join(folder, "task", thread, "status"), errors="replace") as f:
                lines = dict(line.split(":", 1) for line in f if line.startswith(("Uid:", "Gid:", "Groups:")))
        except (FileNotFoundError, ProcessLookupError):
            continue
        four = [int(x) for x in lines["Uid"].split()]
        owner = four[0] if owner is None else owner
        uids.update(four)
        gids.update(int(x) for x in lines["Gid"].split())
        groups.update(int(x) for x in lines["Groups"].split())
    return None if owner is None else (uids, gids, groups - gids, owner)


def _read(path):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def started(folder, boot):
    """When the process started, or None. Its name is in brackets and can have spaces and brackets of its own."""
    try:
        ticks = int(_read(os.path.join(folder, "stat")).rpartition(")")[2].split()[19])
    except (IndexError, ValueError):
        return None
    return boot + ticks // os.sysconf("SC_CLK_TCK") if boot else None


class OwnLogin:
    """What is only there because this check logged in here: the processes from the ssh server down to this script, the
    session, and what systemd started for the account at that moment. Anything else of the same account still counts."""
    def __init__(self, proc, pid):
        self.proc, self.pids, self.since, self.names = proc, set(), {}, set()
        chain = []
        while pid > 0 and pid not in chain:
            chain.append(pid)
            try:
                pid = int(_read(os.path.join(proc, str(pid), "stat")).rpartition(")")[2].split()[1])
            except (IndexError, ValueError):
                break
        self.pids = set(chain)
        for pid, parent in zip(chain, chain[1:]):
            ids = ids_of(os.path.join(proc, str(pid)))
            if ids and ids[3] != 0:          # the last one written is closest to the ssh server
                self.since[ids[3]] = started(os.path.join(proc, str(parent)), 1)
        m = re.search(r"/session-([^/]+)\.scope", _read(os.path.join(proc, str(chain[0]), "cgroup")))
        self.session = m and m[1]

    def has(self, pid, owner):
        if int(pid) in self.pids:
            return True
        since = self.since.get(owner)
        if since is None or f"/user@{owner}.service" not in _read(os.path.join(self.proc, pid, "cgroup")):
            return False
        return (started(os.path.join(self.proc, pid), 1) or 0) >= since


def account(uid, known={}):
    if uid not in known:
        try:
            known[uid] = pwd.getpwuid(uid).pw_name
        except KeyError:
            known[uid] = str(uid)
    return known[uid]


def look_at_processes(proc, wanted, found, own, new_gid):
    """Fills found. Returns what could not be looked at, or None."""
    if not os.path.exists(os.path.join(proc, "1")):
        return "/proc is mounted with hidepid, so other people's processes are hidden: run this as root"
    boot = next((int(line.split()[1]) for line in _read(os.path.join(proc, "stat")).splitlines()
                 if line.startswith("btime ")), None)
    refused = 0
    for pid in filter(str.isdecimal, os.listdir(proc)):
        folder = os.path.join(proc, pid)
        try:
            ids = ids_of(folder)
        except (OSError, KeyError, ValueError):
            refused += 1
            continue
        if ids is None:
            continue
        uids, gids, groups, owner = ids
        # Someone in the old and the new group loses nothing when the files change.
        groups = {g for g in groups if new_gid.get(g, g) not in (groups | gids) - {g}}
        if own and own.has(pid, owner):
            own.names.update(wanted["uid"][old] for old in uids & wanted["uid"].keys())
            continue
        for kind, field, has in (("uid", "processes", uids), ("gid", "processes", gids), ("gid", "members", groups)):
            for old in has & wanted[kind].keys():
                use = found(kind, old)
                use[field] += 1
                by = use["members_by" if field == "members" else "by"]
                by[account(owner)] = by.get(account(owner), 0) + 1
                if field == "members":
                    continue
                command = _read(os.path.join(folder, "comm")).strip() or "?"
                use["commands"][command] = use["commands"].get(command, 0) + 1
                since = started(folder, boot)
                if since and (use["since"] is None or since < use["since"]):
                    use["since"] = since
    return f"{refused} of the processes can't be read: run this as root" if refused else None


def _is_manager(loginctl, session):
    """From systemd 256 on, the service manager of a user has a session too, next to the one of each login. It is not a
    login, and its processes are counted already. Without an answer the session counts."""
    r = subprocess.run([loginctl, "show-session", session, "--property=Class", "--value"], capture_output=True,
                       text=True, errors="replace", stdin=subprocess.DEVNULL, timeout=30)
    return r.returncode == 0 and r.stdout.strip() in ("manager", "manager-early")


def look_at_sessions(job, wanted, found, own):
    """A session can stay behind without a process. Returns (what is wrong or None, whether that is a problem)."""
    if not os.path.exists(job.get("systemd", "/run/systemd/system")):
        return "no systemd here, so only the processes count", False
    loginctl = job.get("loginctl", "loginctl")
    try:
        r = subprocess.run([loginctl, "list-sessions", "--no-legend", "--no-pager"],
                           capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL, timeout=30)
        if r.returncode != 0:
            return f"loginctl failed: {r.stderr.strip() or f'status {r.returncode}'}", True
        for line in filter(str.strip, r.stdout.splitlines()):
            session, uid = line.split()[0], int(line.split()[1])
            if uid in wanted["uid"] and not (own and own.session == session) and not _is_manager(loginctl, session):
                found("uid", uid)["sessions"] += 1
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired) as e:
        return f"loginctl failed: {e}", True
    return None, False


def starts_by_itself(var, uids):
    """What can start a process for these users without a login. Yields (old id, what)."""
    for what, folders in (("crontab", ("spool/cron/crontabs", "spool/cron", "spool/cron/tabs")),
                          ("lingering services", ("lib/systemd/linger",))):
        for old, name in uids.items():
            if name and "/" not in name and any(_exists(os.path.join(var, f, name)) for f in folders):
                yield old, what
    for folder in ("spool/cron/atjobs", "spool/at"):
        with os.scandir(os.path.join(var, folder)) if _exists(os.path.join(var, folder)) else _Nothing() as files:
            for old in {f.stat(follow_symlinks=False).st_uid for f in files if f.is_file(follow_symlinks=False)}:
                if old in uids:
                    yield old, "at job"


class _Nothing:
    def __enter__(self):
        return ()

    def __exit__(self, *_):
        pass


def _exists(path):
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def main():
    began = time.time()
    job = json.load(sys.stdin)
    wanted = {kind: {int(old): name for old, name in job.get(kind, {}).items()} for kind in ("uid", "gid")}
    emit("start", host=os.uname().nodename, root=os.geteuid() == 0)
    uses, complete = {}, True

    def found(kind, old):
        return uses.setdefault((kind, old), {"processes": 0, "sessions": 0, "members": 0, "commands": {}, "by": {},
                                             "members_by": {}, "since": None})

    proc = job.get("proc", "/proc")
    # On the host where you type the command, your own shell is as real as any other.
    own = OwnLogin(proc, job.get("pid") or os.getpid()) if job.get("own_login") else None
    new_gid = {int(old): new for old, new in job.get("new_gid", {}).items()}
    why = look_at_processes(proc, wanted, found, own, new_gid)
    if why:
        emit("not checked", what="processes", why=why, problem=True)
        complete = False
    why, problem = look_at_sessions(job, wanted, found, own)
    if why:
        emit("not checked", what="sessions", why=why, problem=problem)
        complete &= not problem
    try:
        for old, what in starts_by_itself(job.get("var", "/var"), wanted["uid"]):
            emit("starts", old=old, name=wanted["uid"][old], what=what)
    except OSError as e:                     # only good to know, so this doesn't make it incomplete
        emit("not checked", what="crontabs and at jobs", why=f"{e.strerror}: {e.filename}", problem=False)
    for (kind, old), use in sorted(uses.items()):
        emit("held", kind=kind, old=old, name=wanted[kind][old], **use)
    if own and own.names:
        emit("own login", names=sorted(own.names))
    emit("end", complete=complete, seconds=round(time.time() - began, 1))


if __name__ == "__main__":
    main()
