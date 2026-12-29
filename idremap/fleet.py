# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Run the walker on many hosts through Ansible, or over plain ssh (ssh.py).

A host counts as complete only if its own scan said so. Unreachable, wrong sudo password, no Python, no output and no
result at all are all "not complete", because Ansible doesn't report every one of those as a failure.
"""
import hashlib
import itertools
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time

from . import ssh
from .local import WALKER, events_from, summarize
from .ssh import FleetError
from .words import detail

ASKED = "IDREMAP_ASKED"            # only Ansible gets it, for the helper in _become()
TIMES, STATUS = "host-seconds.json", "host-status.json"

HOST_PYTHON = (3, 9)                 # older than the one here needs to be. RHEL 9 and its relatives have it
# In front of everything else, because an older Python can't even read the rest.
CHECK = f"""\
import sys
if sys.version_info < {HOST_PYTHON}:
    sys.exit("needs Python {'.'.join(map(str, HOST_PYTHON))} or newer, and " + sys.executable + " is "
             + sys.version.split()[0] + ": see --python")
"""

# Sent to each host as one script. The job goes inside it, because a big id map doesn't fit on a command line.
SCRIPT = CHECK + """\
import io, json
job = json.loads({job!r})
job["host"] = sys.argv[1]
sys.stdin = io.StringIO(json.dumps(job))
exec(compile({script!r}, {name!r}, "exec"), {{"__name__": "__main__"}})
"""


INSTALL = CHECK + """\
import json
code = {{"__name__": "idremap_install"}}
exec(compile({installer!r}, "install.py", "exec"), code)
code["install"]({folder!r}, {run!r}, {script!r}, json.loads({job!r}))
print("idremap: installed")
"""


def matching(pattern, config):
    """The names of the hosts to use. A name or group that doesn't exist is an error, also in exclude_hosts."""
    if config.via == "ssh":
        return ssh.host_names(pattern, config.exclude_hosts)
    command = ["ansible", pattern, "--list-hosts", *_inventory(config)]
    if config.exclude_hosts:
        left_out = [x.strip() for x in config.exclude_hosts.replace(":", ",").split(",") if x.strip()]
        command += ["--limit", ",".join(["all", *("!" + x for x in left_out)])]
    detail(f"running: {shlex.join(command)}")
    try:
        r = subprocess.run(command, env=_environment(), capture_output=True, text=True, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        raise FleetError("--hosts needs Ansible, and there is no ansible command here") from None
    if r.returncode != 0:
        raise FleetError(f"Ansible can't list the hosts: {_last_line(r.stderr) or _last_line(r.stdout)}")
    hosts = [line.strip() for line in r.stdout.splitlines() if line.startswith("    ")]
    if not hosts:
        raise FleetError(f"no hosts match {pattern!r}")
    return hosts


def run(hosts, job, config, folder, on_done, script=WALKER):
    """Run the script on the hosts. Calls on_done(host, result file) for each one, also for those that never gave a result."""
    os.makedirs(folder)
    text = SCRIPT.format(job=json.dumps(job), script=script.read_text(), name=script.name)
    _run_script(hosts, text, config, folder, on_done)


def host_times(folder):
    """{host: seconds} of earlier runs. They only decide the order, so a damaged file is the same as none."""
    try:
        with open(os.path.join(folder, TIMES)) as f:
            return {host: float(seconds) for host, seconds in json.load(f).items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def remember_times(folder, results):
    _save(folder, TIMES, host_times(folder) | {h: s["seconds"] for h, s in results.items() if s["seconds"] is not None})


def job_key(job):
    """The same for two runs that look for the same things in the same places, whatever their speed."""
    what = [job.get(k) for k in ("uid", "gid", "roots", "skip_missing_disks", "mtime", "atime")]
    what += ["acl"] if job.get("acl") else []
    return hashlib.sha256(json.dumps([*what, sorted(job.get("skip") or [])], sort_keys=True).encode()).hexdigest()


def _status(folder):
    """{"silent": hosts that did not answer last time, "done": {job key: {host: when}}}. Damaged is the same as
    empty: then a host is only done once more."""
    try:
        with open(os.path.join(folder, STATUS)) as f:
            data = json.load(f)
        return {"silent": sorted(set(data["silent"])), "done": {k: dict(v.items()) for k, v in data["done"].items()}}
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return {"silent": [], "done": {}}


def silent_before(folder):
    return set(_status(folder)["silent"])


def done_before(folder, key):
    return set(_status(folder)["done"].get(key, {}))


def remember_done(folder, key, results, applied):
    """A host is done when a complete scan as root left nothing on an old id. It stays done while it is down."""
    status = _status(folder)
    silent, done = set(status["silent"]), status["done"].setdefault(key, {})
    for host, s in results.items():
        if s["host"] is None:
            silent.add(host)
            continue
        silent.discard(host)
        left = s["entries"] - (s["changed"] if applied else 0) + s["too_new"]
        if s["complete"] and s["root"] and not left and not s["not_restored"]:
            done[host] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        else:
            done.pop(host, None)
    _save(folder, STATUS, {**status, "silent": sorted(silent)})


def _save(folder, name, data):
    try:
        os.makedirs(folder, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=folder, prefix=name, delete=False) as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.replace(f.name, os.path.join(folder, name))
    except OSError as e:
        print(f"can't remember how each host went: {e}", file=sys.stderr)


def install_on(hosts, folder, run, job, config):
    """Put the script and the maps of one run on the Starfish agents. Raises FleetError unless all of them have it."""
    text = INSTALL.format(installer=WALKER.with_name("install.py").read_text(), folder=folder, run=run,
                          script=WALKER.read_text(), job=json.dumps(job))
    failed = {}

    def on_done(host, path):
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            failed[host] = "no result"
            return
        if data.get("unreachable") or data.get("rc") != 0 or "idremap: installed" not in data.get("stdout", ""):
            failed[host] = _last_line(data.get("stderr", "")) or _reason(data.get("msg", "")) or "no reason given"

    with tempfile.TemporaryDirectory() as results:
        _run_script(hosts, text, config, results, on_done)
    if failed:
        hosts_with = {}
        for host, why in sorted(failed.items()):
            hosts_with.setdefault(why, []).append(host)
        raise FleetError("could not put the script on every agent, so nothing was started: "
                         + "; ".join(f"{', '.join(names)}: {why}" for why, names in hosts_with.items()))


def _run_script(hosts, text, config, folder, on_done):
    if config.via == "ssh":
        return ssh.run_script(hosts, text, config, folder, on_done)
    with tempfile.TemporaryDirectory() as private:            # only readable by us
        script = os.path.join(private, "idremap-walk.py")
        with open(script, "w") as f:
            f.write(text)
        command = ["ansible", ",".join(hosts), *_inventory(config), "--forks", str(config.forks),
                   "--timeout", str(config.connect_timeout), *_become(config.become, private),
                   "-m", "script", "-a", json.dumps({"cmd": script + " {{ inventory_hostname }}",
                                                     "executable": config.python + " -I"})]
        detail(f"running: {shlex.join(command)}")
        with open(os.path.join(private, "log"), "w") as log:
            environment = _results_in(folder, private)
            if config.become == "ask" and ssh.asked:
                environment[ASKED] = ssh.asked
            ansible = subprocess.Popen(command, env=environment, stdout=log)
            waiting = list(hosts)
            try:
                while waiting and ansible.poll() is None:
                    time.sleep(0.2)
                    for host in [h for h in waiting if os.path.exists(os.path.join(folder, h))]:
                        waiting.remove(host)
                        on_done(host, os.path.join(folder, host))
                ansible.wait()
            except KeyboardInterrupt:
                ansible.wait()
                print("interrupted: it may still be running on the hosts without a result", file=sys.stderr)
        for host in waiting:
            on_done(host, os.path.join(folder, host))


def run_command(host, command, config, timeout):
    """Run one command on one host, without a shell. Returns (exit status, stdout, stderr)."""
    if any(mark in word for word in command for mark in ("{{", "{%", "{#")):
        raise FleetError(f"a name with {{{{, {{% or {{# can't be sent through Ansible: run idremap on {host}")
    with tempfile.TemporaryDirectory() as private:
        ansible = subprocess.run(
            ["ansible", host, *_inventory(config), "--timeout", str(config.connect_timeout), "-m", "command", "-a",
             json.dumps({"argv": command, "expand_argument_vars": False, "strip_empty_ends": False})],
            env=_results_in(private, private), capture_output=True, text=True, stdin=subprocess.DEVNULL,
            timeout=timeout)
        try:
            with open(os.path.join(private, host)) as f:
                data = json.load(f)
        except (OSError, ValueError):
            raise FleetError(f"no result from {host}: {_last_line(ansible.stderr) or 'no reason given'}") from None
    why = _reason(data.get("msg", ""))
    if data.get("unreachable"):
        raise FleetError(f"{host} is unreachable: {why}")
    if type(data.get("rc")) is not int:
        raise FleetError(f"no exit status from {host}: {why}")
    return data["rc"], data.get("stdout", ""), data.get("stderr", "") or why


def _results_in(folder, private):
    # Our plugin writes one file for each host. Naming it here also keeps the site's own plugins, such as ones that
    # send mail, out of this. Ansible leaves an empty directory in TMPDIR on every run.
    return {**_environment(), "IDREMAP_RESULTS": os.path.abspath(folder), "ANSIBLE_LOAD_CALLBACK_PLUGINS": "1",
            "ANSIBLE_CALLBACK_PLUGINS": str(WALKER.with_name("ansible_plugins")),
            "ANSIBLE_CALLBACKS_ENABLED": "idremap_results", "TMPDIR": private}


def read_result(path, on_file, add_up=summarize):
    """The summary of one host, from the file Ansible wrote for it."""
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return _not_complete(add_up([]), "no result from this host")
    except ValueError:
        return _not_complete(add_up([]), "its result was cut off")

    # A login banner can come before the first event. After that, anything odd means it is not complete.
    lines = itertools.dropwhile(lambda line: '"event": "start"' not in line, data.get("stdout", "").splitlines())
    summary = add_up(events_from(lines, on_file))
    why = _reason(data.get("msg", "")) or _last_line(data.get("stderr", ""))
    if data.get("unreachable"):
        return _not_complete(summary, f"unreachable: {why}")
    if data.get("failed") or data.get("rc") not in (0, None):
        return _not_complete(summary, _last_line(data.get("stderr", "")) or why or f"exit status {data.get('rc')}")
    if summary["host"] is None:
        return _not_complete(summary, f"the scan did not start: {why or 'no output'}")
    if not summary["ended"]:
        return _not_complete(summary, "the scan stopped before the end")
    return summary


def _not_complete(summary, why):
    summary.update(complete=False, error=why)
    return summary


def _inventory(config):
    return ["--inventory", config.inventory] if config.inventory else []


def _environment():
    # The site's own ansible.cfg and ANSIBLE_* settings stay in charge, except for these.
    return {**os.environ, "ANSIBLE_GATHERING": "explicit", "ANSIBLE_CACHE_PLUGIN": "memory",
            "ANSIBLE_HOST_PATTERN_MISMATCH": "error"}


def _become(how, private):
    if how == "no":
        return []
    if how == "nopassword":
        return ["--become"]
    if how == "ask" and not ssh.asked:
        return ["--become", "--ask-become-pass"]
    variable = ASKED if how == "ask" else how.removeprefix("env:")
    if how != "ask" and not os.environ.get(variable):
        raise FleetError(f"become = {how!r}, but the environment has no {variable}")
    # Ansible runs this and reads the password from its output, so it is never in a file or on a command line.
    helper = os.path.join(private, "password")
    with open(helper, "w") as f:
        f.write(f"#!/bin/sh\nprintf '%s\\n' \"${variable}\"\n")
    os.chmod(helper, 0o700)
    return ["--become", "--become-password-file", helper]


def _reason(msg):
    """What Ansible says went wrong, on one line."""
    if "waiting for privilege escalation prompt" in msg:
        return ("sudo there never asked for the password in a way that Ansible understands. Ubuntu 26.04 has a new "
                "sudo with this problem: update ansible-core here to 2.21.6 or newer, or set "
                "ANSIBLE_BECOME_EXE=sudo.ws for such hosts, the classic one")
    if "Failed to create temporary directory" not in msg:
        return _last_line(msg)
    folder = re.search(r'mkdir -p "` echo (.+?) `"', msg)
    where = folder[1] if folder else "on that host"
    return (f"Ansible can't use its temp folder {where}, which may belong to somebody "
            "else, such as root. Set ANSIBLE_REMOTE_TMP to another path. If that does not help, check the login")


def _last_line(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""
