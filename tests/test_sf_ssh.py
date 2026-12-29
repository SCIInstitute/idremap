# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Starfish on another host, over ssh. The ssh is a pretend one that runs everything on this machine."""
import os
import shutil

import pytest
from test_starfish import DRY, ENTRIES, entry, sf, volumes  # noqa: F401 (sf is a fixture)

def odd_names(more=()):
    """Skip directories with odd names, and leave one in. 9 entries on old ids are left."""
    names = ["home/a b", "home/$HOME", "home/x.y", "home/(1)", "home/*", "home/a^b", "home/[z]", "home/=a", *more,
             "home/~;id"]
    data = {"volumes": {"data": {"entries": [
        *ENTRIES, *[entry(n, "d") for n in names], *[entry(n + "/f", uid=30001) for n in names]]}}}
    return (*DRY, "--json", "--mtime=-90d", "--skip", *["data:" + n for n in names[:-1]]), data


@pytest.fixture
def over_ssh(sf, tmp_path):
    """Like sf, but through a pretend ssh that hands the words to a login shell, as the real one does."""
    def _over_ssh(*args, shell="sh", answer="", **more):
        (tmp_path / "bin").mkdir(exist_ok=True)
        ssh = tmp_path / "bin/ssh"
        ssh.write_text(f"""#!/bin/bash
printf '%s\\n' "$*" >> {tmp_path}/ssh.log
while [ "$1" != -- ]; do shift; done
[ "$2" = starfish.example.org ] || {{ echo "ssh: Could not resolve hostname $2" >&2; exit 255; }}
{answer}
shift 2
exec {shell} -c "$*"
""")
        ssh.chmod(0o755)
        return sf(*args, PATH=f"{tmp_path}/bin:{os.environ['PATH']}", **more)
    return _over_ssh


@pytest.mark.parametrize("shell", ["sh", "bash", "zsh", "fish", "tcsh"])
def test_from_another_host_over_ssh(sf, over_ssh, tmp_path, shell):
    # The shell is that of the account on the other side, which can be any.
    if not shutil.which(shell):
        pytest.skip(f"no {shell} here")
    args, data = odd_names()
    here, there = sf(*args, data=data), over_ssh(*args, "--sf-host", "starfish.example.org", shell=shell, data=data)
    assert there.stderr == "" and volumes(there)["data"]["entries"] == volumes(here)["data"]["entries"] == 6   # not the 3 directories
    assert "BatchMode=yes" in (tmp_path / "ssh.log").read_text()


@pytest.mark.parametrize("name", ["it's", "back\\slash", "bang!"])
def test_names_that_shells_disagree_about_are_not_sent(sf, over_ssh, name):
    data = {"volumes": {"data": {"entries": [*ENTRIES, entry(name, "d")]}}}
    assert sf(*DRY, "--skip", "data:" + name, data=data).returncode == 1
    r = over_ssh(*DRY, "--skip", "data:" + name, "--sf-host", "starfish.example.org", data=data)
    assert r.returncode == 2 and "run idremap on starfish.example.org" in r.stdout


def test_an_unreachable_starfish_host(over_ssh):
    r = over_ssh(*DRY, "--sf-host", "nowhere")
    assert r.returncode == 2 and "nowhere" in r.stderr and "Could not resolve" in r.stderr


def test_a_connection_lost_halfway_is_not_a_zero(over_ssh):
    lost = 'case "$*" in *--group-by*) echo "Connection reset by peer" >&2; exit 255;; esac'
    r = over_ssh(*DRY, "--sf-host", "starfish.example.org", answer=lost)
    assert r.returncode == 2 and "data: NOT CERTAIN" in r.stdout and "Connection reset" in r.stdout


def test_a_host_that_looks_like_an_option_is_refused(sf):
    r = sf(*DRY, "--sf-host=-oProxyCommand=id")
    assert r.returncode == 2 and "sf-host" in r.stderr
