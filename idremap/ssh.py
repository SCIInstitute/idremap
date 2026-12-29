# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Run a script on many hosts over plain ssh, for sites without Ansible.

Nothing is copied to the host. ssh starts Python there, through sudo if needed, and the script goes in on stdin. Each
host's answer is saved in the same form as with Ansible, so everything after that is the same.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from getpass import getpass

from .words import detail, plural

PROMPT = "idremap-password:"
READY = "idremap: ready"
asked = None                 # the sudo password, after ask_once()
PATIENCE = 60                # seconds for logging in, sudo and starting Python, on top of the connect timeout
# Works in every login shell: no ', !, \ or $ in it. It says when it is there, and only then the script is sent.
START = f'import sys; print("{READY}", flush=True); exec(sys.stdin.read())'
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


class FleetError(Exception):
    pass


def host_names(text, exclude):
    """The hosts of a list such as "web1,web2,@FILE,!web3". There are no groups here, so @FILE is what comes closest."""
    wanted, unwanted = [], []
    for word in _words(text):
        (unwanted if word.startswith("!") else wanted).append(word.removeprefix("!"))
    if not wanted:
        raise FleetError(f"no hosts in {text!r}")
    typos = sorted(set(unwanted) - set(wanted))
    if typos:
        raise FleetError(f"to be left out, but not in the list of hosts: {', '.join(typos)}")
    never = {word.removeprefix("!") for word in _words(exclude or "")}        # "!web3" means the same there
    typed = {word.removeprefix("!") for word in re.split(r"[,\s]+", exclude or "") if not word.startswith("@")}
    strangers = sorted((never & typed) - set(wanted))         # a file can only hold host names, so nothing to say there
    if strangers:
        print(f"warning: if {' or '.join(strangers)} is a group, its hosts are NOT left out, because ssh knows no "
              "groups. List those hosts in a file and use exclude_hosts = \"@FILE\"", file=sys.stderr)
    hosts = [h for h in dict.fromkeys(wanted) if h not in never and h not in unwanted]
    if not hosts:
        raise FleetError(f"no hosts left in {text!r}")
    return hosts


def _words(text):
    words = []
    for word in filter(None, re.split(r"[,\s]+", text)):
        if word.startswith("@"):
            try:
                with open(word[1:]) as f:
                    words += _words(" ".join(line.partition("#")[0] for line in f))
            except (OSError, UnicodeDecodeError) as e:
                raise FleetError(f"can't read the list of hosts {word[1:]}: {e}") from None
        elif NAME.fullmatch(word.removeprefix("!")):
            words.append(word)
        else:
            raise FleetError(f"expected a host name or @FILE, not {word!r}. With ssh there are no patterns or groups")
    return words


def run_script(hosts, text, config, folder, on_done):
    password = _password(config.become)
    lock, running, stopped = threading.Lock(), set(), threading.Event()

    def one(host):
        if not stopped.is_set():
            answer = _one(host, text, config, password, lock, running)
            path = os.path.join(folder, host)
            with open(path + ".part", "w") as f:
                json.dump(answer, f)
            os.rename(path + ".part", path)
        return host

    waiting = list(hosts)
    with ThreadPoolExecutor(config.forks) as pool:
        jobs = [pool.submit(one, host) for host in hosts]
        try:
            for job in as_completed(jobs):
                host = job.result()
                waiting.remove(host)
                on_done(host, os.path.join(folder, host))
        except BaseException as e:
            stopped.set()
            with lock:
                for ssh in running:
                    ssh.terminate()
            if not isinstance(e, KeyboardInterrupt):
                raise
            print("interrupted: it may still be running on the hosts without a result", file=sys.stderr)
    for host in waiting:
        on_done(host, os.path.join(folder, host))


def ask_once():
    """For a command that goes to the hosts several times. Not in the environment, or every program would get it."""
    global asked
    asked = getpass("sudo password: ")


def _password(become):
    if become in ("no", "nopassword"):
        return None
    if become == "ask":
        return asked or getpass("sudo password: ")
    variable = become.removeprefix("env:")
    if not os.environ.get(variable):
        raise FleetError(f"become = {become!r}, but the environment has no {variable}")
    return os.environ[variable]


def _one(host, text, config, password, lock, running):
    """The answer of one host, with the names that Ansible uses."""
    sudo = {"no": [], "nopassword": ["sudo", "-n", "--"]}.get(config.become, ["sudo", "-S", "-p", PROMPT, "--"])
    there = shlex.join([*sudo, config.python, "-I", "-c", START, host])
    command = ["ssh", "-T", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={config.connect_timeout}",
               "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4", "--", host, there]
    detail(f"running: {shlex.join(command)}")
    # In a session of its own, so that Ctrl-C reaches us and not every ssh by itself.
    ssh = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           start_new_session=True)
    with lock:
        running.add(ssh)
    errors, wrong, sending = bytearray(), threading.Event(), threading.Lock()

    def send(data, last=False):
        with sending:
            try:
                if data and not ssh.stdin.closed:
                    ssh.stdin.write(data)
                    ssh.stdin.flush()
                if last:
                    ssh.stdin.close()
            except OSError:
                pass                         # it ended early: its exit status tells

    def watch_errors():
        """Give the password when sudo asks, and only once: after a wrong one sudo would take whatever comes next."""
        asked = 0
        while data := os.read(ssh.stderr.fileno(), 65536):
            errors.extend(data)
            if password is not None and errors.count(PROMPT.encode()) > asked and not started.is_set():
                asked += 1
                if asked == 1:
                    send(password.encode() + b"\n")
                else:
                    wrong.set()
                    send(b"", last=True)

    started = threading.Event()
    watcher = threading.Thread(target=watch_errors, daemon=True)
    watcher.start()
    limit, late = config.connect_timeout + PATIENCE, threading.Event()

    def watch_start():
        if not started.wait(limit) and ssh.poll() is None:
            late.set()
            ssh.terminate()

    threading.Thread(target=watch_start, daemon=True).start()
    out = bytearray()
    for line in ssh.stdout:
        if not started.is_set() and line.strip() == READY.encode():
            started.set()
            # Its own thread, because the host can answer before it has read everything.
            threading.Thread(target=send, args=(text.encode(), True), daemon=True).start()
        else:
            out += line
    status = ssh.wait()
    was_started = started.is_set()
    started.set()                            # nobody has to wait for it any more
    watcher.join(5)
    with lock:
        running.discard(ssh)
    said = errors.decode(errors="replace").replace(PROMPT, "").strip()
    answer = {"rc": status, "stdout": out.decode(errors="replace"), "stderr": said, "failed": status != 0}
    if wrong.is_set():
        answer.update(msg="Incorrect sudo password", stderr="")
    elif late.is_set():
        answer.update(msg=f"it did not start within {plural(limit, 'second')}", stderr="")
    elif not was_started:
        last = said.splitlines()[-1] if said else f"ssh ended with status {status}"
        answer.update(msg=last, failed=True, unreachable=status == 255)
    return answer
