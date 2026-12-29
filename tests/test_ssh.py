# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Many hosts over plain ssh, without Ansible. ssh and sudo are pretend ones that run everything on this machine."""
import json
import os
import shutil
import time

import pytest

from idremap.config import Config
from idremap.ssh import run_script

OTHER = "old,new,name\n30001,1200001,nobody-here\n"
DRY = ("local", "chown", "--dry-run", "--via", "ssh")

SSH = """#!/bin/bash
printf '%s\\n' "$*" >> {log}/ssh.log
while [ "$1" != -- ]; do shift; done
host=$2; shift 2
case $host in
gone*) echo "ssh: connect to host $host port 22: Connection timed out" >&2; exit 255 ;;
slow) sleep 1 ;;
banner) echo "Welcome!" ;;
one) [ -n "$FAKE_SCAN" ] && {{ echo "idremap: ready"; cat >/dev/null; echo "$FAKE_ANSWER"; exit; }} ;;
cut) $FAKE_SHELL -c "$*" | sed -u 2q; exit 255 ;;
stuck) exec sleep 60 ;;
esac
exec ${{FAKE_SHELL:-sh}} -c "$*"
"""
# Like the real one it reads the password one byte at a time, and after a wrong one it reads another line, up to three.
SUDO = """#!/bin/bash
echo "$*" >> {log}/sudo.log
prompt=; ask=1
while [ "$1" != -- ]; do
    case $1 in -p) prompt=$2; shift ;; -n) ask= ;; esac
    shift
done
shift
[ "$FAKE_SUDO" = nopassword ] && exec "$@"
[ -n "$ask" ] || {{ echo "sudo: a password is required" >&2; exit 1; }}
for n in 1 2 3; do
    if [ "$FAKE_SUDO" = rs ]; then printf '[sudo: %s] Password: ' "$prompt" >&2; else printf %s "$prompt" >&2; fi
    IFS= read -r word || {{ echo "sudo: no password was provided" >&2; exit 1; }}
    echo tried >> {log}/tries.log
    [ "$word" = "s3cret pass" ] && exec "$@"
    echo "Sorry, try again." >&2
done
echo "sudo: 3 incorrect password attempts" >&2
exit 1
"""


@pytest.fixture
def ssh(tmp_path, idremap):
    (tmp_path / "bin").mkdir()
    (tmp_path / "tree").mkdir()
    for name, text in (("ssh", SSH), ("sudo", SUDO)):
        (tmp_path / "bin" / name).write_text(text.format(log=tmp_path))
        (tmp_path / "bin" / name).chmod(0o755)

    def _ssh(*args, become="env:PW", password="s3cret pass", **env):
        return idremap(*args, "--roots", tmp_path / "tree", "--become", become, uid=OTHER, PW=password,
                       PATH=f"{tmp_path}/bin:{os.environ['PATH']}", **{**home, **env})
    # A login shell reads the settings of whoever tests this, and those can put the real sudo first in the PATH.
    (tmp_path / "home").mkdir()
    home = dict.fromkeys(("HOME", "XDG_CONFIG_HOME", "ZDOTDIR"), str(tmp_path / "home"))
    return _ssh


def log(tmp_path, name):
    path = tmp_path / f"{name}.log"
    return path.read_text() if path.exists() else ""


@pytest.mark.parametrize("shell", ["sh", "bash", "zsh", "fish", "tcsh"])
def test_hosts_with_any_login_shell(ssh, shell):
    if not shutil.which(shell):
        pytest.skip(f"no {shell} here")
    r = ssh(*DRY, "--hosts", "one,two.example.org", "--json", FAKE_SHELL=shell)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert sorted(out["hosts"]) == ["one", "two.example.org"] and out["complete"] is True


def test_the_password_is_never_on_a_command_line_or_in_the_output(ssh, tmp_path):
    r = ssh(*DRY, "--hosts", "one", "-v")
    assert r.returncode == 0 and "running: ssh" in r.stderr
    assert "s3cret" not in log(tmp_path, "ssh") + log(tmp_path, "sudo") + r.stdout + r.stderr


def test_the_new_sudo_that_writes_around_the_prompt(ssh):
    assert ssh(*DRY, "--hosts", "one", FAKE_SUDO="rs").returncode == 0


def test_a_wrong_password_is_tried_once(ssh, tmp_path):
    # The script comes after the password. sudo must not take its lines for more tries, which can lock the account.
    r = ssh(*DRY, "--hosts", "one", password="wrong")
    assert r.returncode == 2 and "one: NOT CHECKED" in r.stdout and "password" in r.stdout
    assert log(tmp_path, "tries") == "tried\n"


def test_a_sudo_that_does_not_ask_never_gets_the_password(ssh):
    r = ssh(*DRY, "--hosts", "one", FAKE_SUDO="nopassword")
    assert r.returncode == 0 and "s3cret" not in r.stdout + r.stderr


def test_nopassword(ssh):
    assert ssh(*DRY, "--hosts", "one", become="nopassword", FAKE_SUDO="nopassword").returncode == 0
    r = ssh(*DRY, "--hosts", "one", become="nopassword")
    assert r.returncode == 2 and "a password is required" in r.stdout


def test_no_sudo_at_all(ssh, tmp_path):
    assert ssh(*DRY, "--hosts", "one", become="no").returncode == 0 and log(tmp_path, "sudo") == ""


def test_an_unset_variable_stops_before_any_host(ssh, tmp_path):
    r = ssh(*DRY, "--hosts", "one", become="env:NOTHING")
    assert r.returncode == 2 and "NOTHING" in r.stderr and log(tmp_path, "ssh") == ""


def test_a_host_that_is_down(ssh):
    r = ssh(*DRY, "--hosts", "one,gone")
    assert r.returncode == 2 and "gone: NOT CHECKED, unreachable" in r.stdout and "timed out" in r.stdout
    assert "1 of 2 hosts checked" in r.stdout


def test_a_banner_and_a_lost_connection(ssh):
    assert ssh(*DRY, "--hosts", "banner").returncode == 0
    r = ssh(*DRY, "--hosts", "cut", FAKE_SHELL="sh")
    assert r.returncode == 2 and "0 of 1 host checked" in r.stdout


def test_a_host_that_never_gets_going(ssh, tmp_path, monkeypatch):
    # It lets us in and then hangs, for example because of a dead mount. The others must not wait for it.
    monkeypatch.setattr("idremap.ssh.PATIENCE", 0)
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:{os.environ['PATH']}")
    (tmp_path / "out").mkdir()
    began, done = time.time(), []
    run_script(["stuck"], "", Config(become="no", connect_timeout=1), tmp_path / "out", lambda h, p: done.append(h))
    answer = json.loads((tmp_path / "out/stuck").read_text())
    assert time.time() - began < 10 and done == ["stuck"]
    assert answer["failed"] is True and "did not start within 1 second" in answer["msg"]


def test_a_missing_python(ssh):
    r = ssh(*DRY, "--hosts", "one", "--python", "/no/such/python3")
    assert r.returncode == 2 and "one: NOT CHECKED" in r.stdout and "python3" in r.stdout


def test_hosts_run_at_the_same_time(ssh, tmp_path):
    (tmp_path / "hosts").write_text("slow\n" + "".join(f"h{n}\n" for n in range(3)))
    r = ssh(*DRY, "--hosts", f"@{tmp_path}/hosts", "--forks", "2")
    done = [line.split()[3] for line in r.stderr.splitlines() if " of 4: " in line]
    assert r.returncode == 0 and done[-1] == "slow"          # it began first, and the others did not wait for it


def test_a_file_with_hosts(ssh, tmp_path):
    (tmp_path / "hosts").write_text("# servers\none\n\ntwo   # the old one\ngone1\none\n")
    r = ssh(*DRY, "--hosts", f"@{tmp_path}/hosts,!gone1", "--json")
    assert sorted(json.loads(r.stdout)["hosts"]) == ["one", "two"]


def test_hosts_to_leave_out(ssh, tmp_path):
    (tmp_path / "never").write_text("three\n")
    r = ssh(*DRY, "--hosts", "one,two,three", "--exclude-hosts", f"two,@{tmp_path}/never", "--json")
    assert sorted(json.loads(r.stdout)["hosts"]) == ["one"] and "warning" not in r.stderr
    r = ssh(*DRY, "--hosts", "one", "--exclude-hosts", "windows")          # maybe a group, and here are no groups
    assert r.returncode == 0 and "if windows is a group, its hosts are NOT left out" in r.stderr


def test_a_file_with_hosts_to_leave_out_gives_no_warning(ssh, tmp_path):
    # A file can only hold host names, and most of them won't be in today's list.
    (tmp_path / "never").write_text("three\nfour\n")
    r = ssh(*DRY, "--hosts", "one,three", "--exclude-hosts", f"@{tmp_path}/never", "--json")
    assert sorted(json.loads(r.stdout)["hosts"]) == ["one"] and "warning" not in r.stderr
    r = ssh(*DRY, "--hosts", "one", "--exclude-hosts", f"@{tmp_path}/never,web,db")
    assert "if db or web is a group" in r.stderr and "four" not in r.stderr


@pytest.mark.parametrize("hosts, why", [
    ("one,!typo", "typo"), ("!one", "no hosts"), ("one,!one", "no hosts"), ("-oProxyCommand=x", "host name"),
    ("one;id", "host name"), ("web*", "host name"), ("../x", "host name"), ("@/no/such/file", "/no/such/file")])
def test_a_list_that_is_wrong_stops_before_any_host(ssh, tmp_path, hosts, why):
    r = ssh(*DRY, f"--hosts={hosts}")
    assert r.returncode == 2 and why in r.stderr and log(tmp_path, "ssh") == ""


def test_who_is_active_and_trees_work_too(ssh, tmp_path, idremap):
    path = f"{tmp_path}/bin:{os.environ['PATH']}"
    r = idremap("active", "check", "--via", "ssh", "--hosts", "one,two", "--become", "no", uid=OTHER, PATH=path)
    assert r.returncode == 0 and "2 of 2 hosts checked" in r.stdout, r.stdout + r.stderr
    r = ssh("tree", "chown", "--dry-run", "--via", "ssh", "--host", "one")
    assert r.returncode == 0, r.stdout + r.stderr


def test_apply_keeps_the_same_record(ssh, tmp_path):
    r = ssh("local", "chown", "--apply", "--via", "ssh", "--hosts", "one", "--records", tmp_path / "rec")
    assert r.returncode == 0
    assert json.loads(next((tmp_path / "rec").glob("*.hosts/one")).read_text())["rc"] == 0


@pytest.mark.skipif(os.getuid() < 1000, reason="needs an ordinary account")
def test_much_output_does_not_block(ssh, tmp_path):
    for n in range(3000):
        (tmp_path / "tree" / f"{'x' * 60}{n}").touch()
    (tmp_path / "gid.csv").write_text(f"old,new,name\n{(tmp_path / 'tree').stat().st_gid},1200050,ours\n")
    r = ssh(*DRY, "--hosts", "one", "--gid-map", tmp_path / "gid.csv", "--list-files", tmp_path / "list",
            IDREMAP_VALID_OLD_GIDS="1-9999999")
    assert r.returncode == 1 and (tmp_path / "list").read_bytes().count(b"\0") == 3001, r.stdout + r.stderr


def test_via_is_checked(ssh):
    r = ssh("local", "chown", "--dry-run", "--hosts", "one", "--via", "telnet")
    assert r.returncode == 2 and "telnet" in r.stderr


def test_a_tree_on_another_host_is_listed_with_plain_paths(ssh, idremap, tmp_path):   # shared storage: "verify paths" reads it here
    gid = (tmp_path / "tree").stat().st_gid
    (tmp_path / "gid.csv").write_text(f"old,new,name\n{gid},1200050,ours\n")
    maps = ("--gid-map", tmp_path / "gid.csv")
    r = ssh("tree", "chown", "--dry-run", "--via", "ssh", "--host", "one", "--roots", tmp_path / "tree", *maps,
            "--list-files", tmp_path / "list", IDREMAP_VALID_OLD_GIDS="1-9999999")
    assert r.returncode == 1 and (tmp_path / "list").read_bytes() == os.fsencode(tmp_path / "tree") + b"\0", r.stderr
    r = idremap("verify", "paths", *maps, "--list", tmp_path / "list", IDREMAP_VALID_OLD_GIDS="1-9999999")
    assert r.returncode == 1 and "1 path" in r.stdout, r.stdout + r.stderr


def test_a_password_that_was_asked_for_stays_out_of_the_environment(ssh, tmp_path, monkeypatch, capsys):
    from idremap import cli
    (tmp_path / "u.csv").write_text(OTHER)
    asked, real = [], cli.scan
    monkeypatch.setattr("idremap.ssh.getpass", lambda _: asked.append(1) or "s3cret pass")

    def scan(*args):
        assert "s3cret pass" not in os.environ.values()
        return real(*args)
    monkeypatch.setattr(cli, "scan", scan)
    monkeypatch.setattr("idremap.ssh.asked", None)               # and forget it again afterwards
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SCAN", "1")               # not a real scan of this machine's disks
    monkeypatch.setenv("FAKE_ANSWER", "")
    status = cli.main(["verify", "run", "--uid-map", str(tmp_path / "u.csv"), "--records", str(tmp_path / "rec"), "--via",
                       "ssh", "--hosts", "one", "--trees", str(tmp_path / "tree"), "--acls"])
    out = capsys.readouterr()
    assert status in (0, 2) and asked == [1], out
    assert "s3cret pass" not in os.environ.values()
