# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Which containers on this host use an old id, or will when they are created again. Only looks, never changes anything.

Like walk.py, this runs by itself on other hosts: only the standard library, a job as JSON on stdin, one JSON event per
line on stdout, and "end" last. An id can hide in the settings of a container, in what its processes do, in its image,
and in the files it is made from, so it looks at all of them.

Those files and the environment hold passwords too. So no line and no value is ever printed, only which old id is there,
the name of the setting and the number of the line.

Job:    uid, gid    {"old id": name}
        new_gid     {"old id": new id}, to see when a container has both
        files       directories to search for compose files and the like
        engines     commands to ask (docker and podman)
"""
import errno
import fnmatch
import io
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time

FILES = ("docker-compose*.y*ml", "compose*.y*ml", "podman-compose*.y*ml", ".env", "*.env", ".env.*", "Dockerfile*",
         "Containerfile*", "*.container", "*.pod")
YAML = ("*.yml", "*.yaml")                   # in a directory to search, for Kubernetes
CONTAINER = re.compile(r"(?:^|[/-])([0-9a-f]{64})(?:\.scope|/|$)", re.M)
LIST = re.compile(r"^(\s*)(?:- )?(?:group_add|supplementalGroups):\s*(?:#.*)?$")
VARIABLE = re.compile(r"\$\{?([A-Za-z_]\w*)")
LONG = 4096                                  # characters. A longer line is data, and searching it can take hours
BIGGEST = 5_000_000                          # bytes. No file that somebody wrote by hand is longer

ONE = r"[\"']?(\d+)(?![\w.])"
PAIR = r"[\"']?(\d+)(?![\w.])(?::(\d+)(?![\w.]))?"
# Ids by the word in front of them, because a bare number can be anything: a port, a size, a time.
PATTERNS = [(re.compile(pattern), kinds) for pattern, kinds in (
    (r"(?i)(?:^|[\s\"'-])user[\"']?\s*[:=\s]\s*" + PAIR, ("uid", "gid")),              # user: "1:2", USER 1, --user=1
    (r"(?i)(?:^|[^a-z0-9])(?:[a-z0-9]+_)*[a-z]?uid[\"']?\s*(?::-|:=|[-:=])\s*" + ONE, ("uid",)),    # PUID=1, ${UID:-1}
    (r"(?i)(?:^|[^a-z0-9])(?:[a-z0-9]+_)*[a-z]?gid[\"']?\s*(?::-|:=|[-:=])\s*" + ONE, ("gid",)),
    (r"runAsUser[\"']?\s*:\s*" + ONE, ("uid",)),
    (r"(?:runAsGroup|fsGroup)[\"']?\s*:\s*" + ONE, ("gid",)),
    (r"\b(?:useradd|adduser)\b[^&|;]*?\s(?:-u|--uid)[\s=]*" + ONE, ("uid",)),
    (r"\b(?:useradd|adduser|groupadd|addgroup)\b[^&|;]*?\s(?:-g|--gid)[\s=]*" + ONE, ("gid",)),
    (r"\bchown\b[^&|;]*?\s" + PAIR, ("uid", "gid")),
    (r"--chown=" + PAIR, ("uid", "gid")),
    (r"(?:\bchown\b[^&|;]*?\s|--chown=)[\"']?[\w.-]*:(\d+)(?![\w.])", ("gid",)),                # chown :1, chown app:1
    (r"\bchgrp\b[^&|;]*?\s" + ONE, ("gid",)),
    (r"\busermod\b[^&|;]*?\s(?:-u|--uid)[\s=]*" + ONE, ("uid",)),
    (r"\b(?:usermod|groupmod)\b[^&|;]*?\s(?:-g|--gid)[\s=]*" + ONE, ("gid",)),
    (r"\b(?:docker|podman)\b.*?\s-u[\s=]*" + PAIR, ("uid", "gid")))]
INLINE = re.compile(r"(?:group_add|supplementalGroups)[\"']?\s*:\s*\[([^\]]*)\]")


def emit(event, **details):
    print(json.dumps({"event": event, **details}), flush=True)


class Wanted:
    """The old ids, and what uses them."""

    def __init__(self, job):
        self.new_gid = {int(old): new for old, new in job.get("new_gid", {}).items()}
        self.names = {kind: {int(old): name for old, name in job.get(kind, {}).items()} for kind in ("uid", "gid")}

    def use(self, kind, number, **where):
        """[one use], or [] if this isn't an old id."""
        try:
            number = int(number)
        except (TypeError, ValueError):
            return []
        name = self.names[kind].get(number)
        return [] if name is None else [{"kind": kind, "old": number, "name": name, **where}]


    def mark_new(self, uses, groups):
        """Say so where an old group has the new one next to it: then it is only a leftover."""
        groups = {str(g) for g in groups}
        for use in uses:
            if use["kind"] == "gid" and str(self.new_gid.get(use["old"])) in groups:
                use["has_new"] = True


# ---- files ----

def in_text(text, wanted):
    """The old ids in one file: [{"kind", "old", "name", "line"}], and [(line, variables that decide on a user)]."""
    uses, variables, inside = [], [], None
    for number, line in enumerate(text.splitlines(), 1):
        if len(line) > LONG or not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        item = re.match(r"\s*-\s*" + ONE, line)
        if inside is not None and indent >= inside and line.lstrip().startswith("-"):
            found = [("gid", item[1])] if item else []
        else:
            head = LIST.match(line)
            inside = len(head[1]) if head else None
            found = [(kind, value) for pattern, kinds in PATTERNS for m in pattern.finditer(line)
                     for kind, value in zip(kinds, m.groups()) if value]
            found += [("gid", n) for m in INLINE.finditer(line) for n in re.findall(r"\d+", m[1])]
        for kind, value in dict.fromkeys(found):
            uses += wanted.use(kind, value, line=number)
        if re.match(r"\s*user\s*:.*\$", line):
            variables.append((number, list(dict.fromkeys(VARIABLE.findall(line)))))
    return uses, variables


class Files:
    """Looks at each file once, also when several containers are made from it."""

    def __init__(self, wanted):
        self.wanted, self.seen, self.complete = wanted, set(), True

    def not_checked(self, what, why, problem=True):
        emit("not checked", what=what, why=why, problem=problem)
        self.complete &= not problem

    def look(self, path):
        path = os.path.normpath(path)
        if path in self.seen:
            return
        self.seen.add(path)
        try:
            text = self._read(path)
        except FileNotFoundError:
            self.not_checked(path, "this file is gone, and a container was made from it", problem=False)
            return
        except OSError as e:
            self.not_checked(path, _reason(e))
            return
        variables_file, settings = os.path.join(os.path.dirname(path), ".env"), ""
        try:
            settings = self._read(variables_file, missing="")
        except OSError as e:
            self.not_checked(variables_file, _reason(e))
        if len(text) == BIGGEST:
            self.not_checked(path, "very long, so only the first part was looked at")
        long = sum(len(line) > LONG for line in text.splitlines())
        if long:
            self.not_checked(path, f"{long} of its lines {'is' if long == 1 else 'are'} very long and left out")
        uses, variables = in_text(text, self.wanted)
        if uses:
            emit("file", path=path, uses=uses)
        known = set(re.findall(r"^\s*(?:export\s+)?([A-Za-z_]\w*)\s*=", settings, re.M))
        for line, names in variables:
            if open_names := [n for n in names if n not in known]:
                emit("variable", path=path, line=line, names=open_names)

    @staticmethod
    def _read(path, missing=None):
        try:
            # Only opening a device can already do something, and opening a pipe waits. So first look at what it is.
            there = os.open(path, os.O_PATH)
            try:
                if not stat.S_ISREG(os.fstat(there).st_mode):
                    raise OSError(errno.EINVAL, "not a regular file")
                with open(f"/proc/self/fd/{there}", errors="replace") as f:
                    return f.read(BIGGEST)
            finally:
                os.close(there)
        except FileNotFoundError:
            if missing is None:
                raise
            return missing

    def project(self, labels):
        """The files that compose made a container from, and the settings next to them."""
        folder = labels.get("com.docker.compose.project.working_dir")
        for path in filter(None, (labels.get("com.docker.compose.project.config_files") or "").split(",")):
            self.look(os.path.join(folder or "/", path))
        if folder and folder not in self.seen:
            self.seen.add(folder)
            try:
                names = os.listdir(folder)
            except FileNotFoundError:
                return                       # its compose file is gone too, and that was said
            except OSError as e:
                self.not_checked(folder, _reason(e))
                return
            for name in sorted(names):
                if _fits(name, FILES) and os.path.isfile(os.path.join(folder, name)):
                    self.look(os.path.join(folder, name))

    def search(self, top):
        if not os.path.isdir(top):
            self.not_checked(top, "is not a directory on this host")
            return

        def failed(e):
            if not isinstance(e, FileNotFoundError):
                self.not_checked(e.filename, _reason(e))

        for folder, folders, names in os.walk(top, onerror=failed):
            folders[:] = sorted(f for f in folders if f not in (".git", "node_modules", ".snapshot", ".zfs"))
            for name in sorted(names):
                if _fits(name, FILES + YAML) and os.path.isfile(os.path.join(folder, name)):
                    self.look(os.path.join(folder, name))


def _reason(e):
    return e.strerror + (" (root squash?)" if os.geteuid() == 0 and isinstance(e, PermissionError) else "")


def _fits(name, patterns):
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


# ---- containers ----

class Engine:
    """docker or podman, by its command."""

    def __init__(self, command):
        self.command, self.name = command, os.path.basename(command)
        # sudo can keep the HOME of whoever logged in, and root often can't read that one.
        self.environment = {k: v for k, v in os.environ.items() if not k.startswith("XDG_")}
        self.environment["HOME"] = pwd.getpwuid(os.geteuid()).pw_dir

    def run(self, *args):
        r = subprocess.run([self.command, *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=120,
                           env=self.environment, cwd="/")
        return r.returncode, r.stdout, r.stderr.decode(errors="replace").strip()

    def ids(self, *args):
        status, out, said = self.run(*args)
        if status != 0:
            raise OSError(0, said.splitlines()[-1] if said else f"{self.name} ended with status {status}")
        return list(dict.fromkeys(out.decode().split()))

    def inspect(self, ids, *what):
        found = []
        for n in range(0, len(ids), 100):
            status, out, said = self.run(*what, "inspect", *ids[n:n + 100])
            if status != 0 and "no such" not in said.lower():         # one that was removed meanwhile is fine
                raise OSError(0, said.splitlines()[-1] if said else f"{self.name} ended with status {status}")
            found += json.loads(out or b"[]")
        return found

    def accounts(self, container, file):
        """{name: fields} of the passwd or group file inside a container. Works for stopped ones too."""
        status, out, _ = self.run("cp", f"{container}:/etc/{file}", "-")
        if status != 0:
            return {}
        try:
            with tarfile.open(fileobj=io.BytesIO(out)) as tar:
                data = tar.extractfile(tar.next()).read()
        except (tarfile.TarError, KeyError, AttributeError):       # a link, a directory, or no archive at all
            return {}
        return {f[0]: f for line in data.decode(errors="replace").splitlines() if len(f := line.split(":")) >= 3}


def user_of(engine, container, setting):
    """(uid, gid or None) for "1000", "1000:1000", "app" or "app:staff". LookupError if a name isn't known."""
    user, _, group = setting.partition(":")
    gid = None
    if user and not user.isdecimal():
        account = engine.accounts(container, "passwd").get(user)
        if not account:
            raise LookupError(f"it runs as {user}, and the id of that account could not be found")
        user, gid = account[2], account[3] if len(account) > 3 else None
    if group and not group.isdecimal():
        entry = engine.accounts(container, "group").get(group)
        if not entry:
            raise LookupError(f"it runs with group {group}, and the id of that could not be found")
        group = entry[2]
    return user, group or gid


def group_of(engine, container, group):
    """The number of an extra group. LookupError if the name isn't known."""
    if str(group).isdecimal():
        return str(group)
    entry = engine.accounts(container, "group").get(group)
    if not entry:
        raise LookupError(f"it has the extra group {group}, and the id of that could not be found")
    return entry[2]


def is_pause(container):
    """The container that only holds the network of a pod. Any program can have that name, so its id counts too."""
    return container["kubernetes"] and container["commands"] == {"pause"} and set(container["uid"]) == {65535}


def running(proc):
    """{container id: {"kubernetes": bool, "uid": ids, "gid": ids}} from the processes themselves."""
    found = {}
    for pid in filter(str.isdecimal, os.listdir(proc)):
        try:
            with open(os.path.join(proc, pid, "cgroup")) as f:
                cgroup = f.read()
            ids = CONTAINER.findall(cgroup)
            if not ids:
                continue
            try:
                with open(os.path.join(proc, pid, "comm")) as f:
                    command = f.read().strip()
            except FileNotFoundError:
                command = "?"
            with open(os.path.join(proc, pid, "status"), errors="replace") as f:
                lines = dict(line.split(":", 1) for line in f if line.startswith(("Uid:", "Gid:", "Groups:")))
        except (FileNotFoundError, ProcessLookupError):
            continue                         # it ended
        c = found.setdefault(ids[-1], {"kubernetes": False, "commands": set(), "uid": set(), "gid": set()})
        c["commands"].add(command)
        c["kubernetes"] |= "kubepods" in cgroup
        c["uid"].update(map(int, lines["Uid"].split()))
        c["gid"].update(map(int, (lines["Gid"] + lines["Groups"]).split()))
    return found


def look_at_engine(engine, wanted, files, processes, seen):
    """Emits its containers and images. Returns how many containers it has."""
    images = {i["Id"]: i for i in engine.inspect(engine.ids("image", "ls", "-q", "--no-trunc"), "image")}
    for image in images.values():
        user, _, group = ((image.get("Config") or {}).get("User") or "").partition(":")
        uses = wanted.use("uid", user, where="user") + wanted.use("gid", group, where="user")
        if uses:
            name = ", ".join(image.get("RepoTags") or []) or image["Id"][:19]
            emit("image", engine=engine.name, name=name, uses=uses)

    count = 0
    for c in engine.inspect(engine.ids("ps", "-aq", "--no-trunc")):
        if c["Id"] in seen:                  # docker can be another name for podman
            continue
        seen.add(c["Id"])
        count += 1
        config, host = c.get("Config") or {}, c.get("HostConfig") or {}
        name, labels = c.get("Name", "").lstrip("/") or c["Id"][:12], config.get("Labels") or {}
        setting = config.get("User") or ""
        image = ((images.get(c.get("Image")) or {}).get("Config") or {}).get("User") or ""
        where = "user from the image" if setting and setting == image else "user"
        uses = []
        try:
            user, group = user_of(engine, c["Id"], setting)
            uses += wanted.use("uid", user, where=where) + wanted.use("gid", group, where=where)
        except LookupError as e:
            files.not_checked(f"{engine.name} container {name}", str(e))
        for group in host.get("GroupAdd") or []:
            try:
                uses += wanted.use("gid", group_of(engine, c["Id"], group), where="extra group")
            except LookupError as e:
                files.not_checked(f"{engine.name} container {name}", str(e))
        for text in config.get("Env") or []:
            key = text.partition("=")[0]
            for use in in_text(text, wanted)[0]:
                uses.append({**{k: use[k] for k in ("kind", "old", "name")}, "where": f"environment {key}"})
        now = processes.pop(c["Id"], {"uid": (), "gid": ()})
        runs = [u for kind in ("uid", "gid") for n in sorted(now[kind]) for u in wanted.use(kind, n, where="running")]
        for use in runs:                     # a low number is often an account that the image brings along
            for account, fields in engine.accounts(c["Id"], "passwd" if use["kind"] == "uid" else "group").items():
                if fields[2] == str(use["old"]) and account != use["name"]:
                    use["inside"] = account
        uses += runs
        wanted.mark_new(uses, [*(host.get("GroupAdd") or []), *now["gid"]])
        if uses:
            emit("container", engine=engine.name, name=name, image=config.get("Image", ""),
                 state=(c.get("State") or {}).get("Status", "?"),
                 restart=(host.get("RestartPolicy") or {}).get("Name") or "no",
                 project=labels.get("com.docker.compose.project"), uses=uses)
        files.project(labels)
    return count


def main():
    began = time.time()
    job = json.load(sys.stdin)
    wanted, count, seen = Wanted(job), 0, set()
    emit("start", host=os.uname().nodename, root=os.geteuid() == 0)
    files = Files(wanted)
    processes, proc = {}, job.get("proc", "/proc")
    if os.path.exists(os.path.join(proc, "1")):
        try:
            processes = running(proc)
        except OSError as e:
            files.not_checked("processes", f"{e.strerror}: run this as root")
    else:
        files.not_checked("processes", "/proc is mounted with hidepid, so they are hidden: run this as root")
    for command in map(shutil.which, job.get("engines", ("docker", "podman"))):
        if command:
            engine = Engine(command)
            try:
                count += look_at_engine(engine, wanted, files, processes, seen)
            except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as e:
                files.not_checked(engine.name, getattr(e, "strerror", None) or str(e))
    pauses = 0
    for container, now in sorted(processes.items()):
        count += 1
        if is_pause(now):
            pauses += 1
            continue
        uses = [u for kind in ("uid", "gid") for n in sorted(now[kind]) for u in wanted.use(kind, n, where="running")]
        wanted.mark_new(uses, now["gid"])
        if uses:
            emit("container", engine="Kubernetes" if now["kubernetes"] else "unknown", name=container[:12], image="",
                 state="running", restart="?", project=None, uses=uses)
    if any(p["kubernetes"] for p in processes.values()):
        files.not_checked("Kubernetes", "only what runs now was looked at, not the settings in the cluster",
                          problem=False)
    if pauses:
        files.not_checked("Kubernetes", 'its "pause" containers are left out. They run as 65535 everywhere',
                          problem=False)
    for top in job.get("files") or []:
        files.search(top)
    emit("end", complete=files.complete, looked_at=count, files=len([p for p in files.seen if os.path.isfile(p)]),
         seconds=round(time.time() - began, 1))


if __name__ == "__main__":
    main()
