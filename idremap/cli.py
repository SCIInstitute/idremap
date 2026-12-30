# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""The idremap command."""
import argparse
import io
import json
import os
import re
import sys
import time
import traceback
from contextlib import nullcontext, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from tempfile import TemporaryDirectory

from . import __version__, words
from .bridge import look as look_at_bridge
from .config import ID_SETS, TUNING, ConfigError, load_config
from .fleet import (FleetError, done_before, host_times, install_on, job_key, matching, read_result, remember_done,
                    remember_times, run, silent_before)
from .install import InstallError, install, unsafe
from .jobs import Jobs, parts
from .live import LookupFailed, live_id
from .local import CONTAINERS, PROBE, WALKER, scan, summarize, summarize_containers, summarize_probe
from .maps import DEFAULT_VALID, MapError, load_map
from .report import DONE, read_runs
from .ssh import ask_once
from .starfish import Starfish, StarfishError, count_all, list_paths, no_folders, selection
from .verify import (CLEAN, FOUND, NOT_KNOWN, VerifyError, history_key, ids_standing, look_at_paths, remember,
                     standing)
from .walk import NO_SUCH_SKIP, parse_age, skips_for
from .words import plural, progress

OK, FOUND_PROBLEMS, COULD_NOT_CHECK, INTERRUPTED = 0, 1, 2, 130
DATABASE = {"uid": "passwd", "gid": "group"}
WORD = {"uid": "users", "gid": "groups"}
FILES_AND_ACLS = (("chown", "change files from old ids to new ones"),
                  ("acl", "give the ids inside POSIX ACLs their new numbers. chown never does that"))
SHOWN = 20        # how many ids to list on screen
CHOWN_CODES = "Exit status: 0 = nothing (left) on old ids, 1 = some are, 2 = not everything could be checked or done."
EXIT_CODES = "Exit status: 0 = all good, 1 = problems found, 2 = could not check."


class Stop(Exception):
    """Can't go on. The message goes to stderr and the exit status is COULD_NOT_CHECK."""


def main(argv=None):
    """Returns the exit status. Whatever goes wrong here is COULD_NOT_CHECK: Python itself would exit with 1 after a
    crash, and that means that something was found."""
    before = sys.stdout, sys.stderr, os.umask(0o077)      # records and lists have names from private directories
    sys.stdout, sys.stderr = words.Visible(sys.stdout), words.Visible(sys.stderr)
    try:
        return _main(argv)
    finally:
        sys.stdout, sys.stderr = before[:2]
        os.umask(before[2])


def _main(argv):
    args = _parser().parse_args(argv)
    words.level = args.verbose - args.quiet
    try:
        status = _run(args)
        sys.stdout.flush()
        return status
    except KeyboardInterrupt:
        print("idremap: interrupted", file=sys.stderr)
        return INTERRUPTED
    except BrokenPipeError:
        pass                                 # such as "| head"
    except OSError as e:
        print(f"idremap: {e}", file=sys.stderr)
    except Exception:
        traceback.print_exc()
        print("idremap: this is a bug in idremap. Please report it with the lines above", file=sys.stderr)
        return COULD_NOT_CHECK
    try:                                     # what could not be written now can't be written at the end either
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except (OSError, ValueError):
        pass
    return COULD_NOT_CHECK


def _run(args):
    try:
        config = load_config(vars(args), os.environ)
        if not (config.uid_map or config.gid_map):
            raise Stop("no id map given: use --uid-map, --gid-map or a config file")
        _records(config.records)
        return args.run(args, config)
    except (Stop, ConfigError, FleetError, InstallError, LookupFailed, MapError, StarfishError,
            VerifyError) as e:
        print(f"idremap: {e}", file=sys.stderr)
        return COULD_NOT_CHECK


def _records(folder):
    """Root must not trust, or write to, records that somebody else could have put there."""
    if os.geteuid() != 0:
        return
    ours = {0, int(os.environ.get("SUDO_UID") or 0)}
    folder = os.path.abspath(folder)         # with a slash at the end, a link would not look like one
    why = "it is a link" if os.path.islink(folder) else (
        # Under the name that was given somebody could change a link, and under the real one a directory.
        unsafe(folder, ours) or unsafe(os.path.realpath(folder), ours))
    if why:
        raise Stop(f"the records directory {folder} is not safe to use as root: {why}. Use --records "
                   "with a directory of your own, on a disk of this host")


def _parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", metavar="FILE", help="settings file (TOML)")
    common.add_argument("--uid-map", metavar="FILE", help="CSV of users: old,new,name")
    common.add_argument("--gid-map", metavar="FILE", help="CSV of groups: old,new,name")
    common.add_argument("--allow-merge", action=argparse.BooleanOptionalAction, default=None,
                        help="allow two old ids to become one new id")
    ids = common.add_argument_group("which ids are allowed in the maps", "IDS is a list such as 700,1000-65533,65535")
    for name in ID_SETS:
        what = name.replace("_", " ")
        ids.add_argument("--" + name.replace("_", "-"), metavar="IDS",
                         help=f"{what}, refused in the map" if name.startswith("protected") else
                         f"{what} (default {DEFAULT_VALID})")
    common.add_argument("--json", action="store_true", help="machine-readable output")
    loud = common.add_mutually_exclusive_group()
    loud.add_argument("-q", "--quiet", action="store_true", help="only problems and totals")
    loud.add_argument("-v", "--verbose", action="store_true", help="also every disk, id, job and command that is run")

    parser = argparse.ArgumentParser(prog="idremap", description="Change files from old UIDs and GIDs to new ones.")
    parser.add_argument("--version", action="version", version=f"idremap {__version__}")
    areas = parser.add_subparsers(metavar="AREA", required=True)
    actions = areas.add_parser("map", help="check the id maps").add_subparsers(metavar="ACTION", required=True)

    check = actions.add_parser("check", parents=[common], help="look for mistakes in the maps", epilog=EXIT_CODES)
    check.set_defaults(run=map_check)

    verify = actions.add_parser("verify", parents=[common], epilog=EXIT_CODES,
                                help="compare the maps with the ids this host sees now")
    verify.add_argument("--service", metavar="NAME", help="ask only this getent service, such as sss or nis")
    verify.set_defaults(run=map_verify)

    bridge = actions.add_parser("bridge", parents=[common], epilog=EXIT_CODES, help="for groups in use: does everybody "
                                "have the old and the new group, so that the ids of files can change while they work")
    bridge.add_argument("--groups", type=_names, metavar="A,B", help="only these groups")
    bridge.set_defaults(run=map_bridge)

    aged = []
    actions = areas.add_parser("local", help="files on this host's own disks").add_subparsers(
        metavar="ACTION", required=True)
    for name, what in FILES_AND_ACLS:
        chown = actions.add_parser(name, parents=[common], allow_abbrev=False,
                                   help=what,
                                   epilog=CHOWN_CODES)
        mode = chown.add_mutually_exclusive_group(required=True)
        mode.add_argument("--dry-run", action="store_true", help="count what would change, and change nothing")
        mode.add_argument("--apply", action="store_true", help="change them")
        chown.add_argument("--records", metavar="DIR",
                           help="--apply writes a record of each run here (default ./idremap-records)")
        chown.add_argument("--roots", nargs="+", metavar="DIR",
                           help="only these directories (default: every local disk)")
        chown.add_argument("--skip", nargs="+", metavar="DIR",
                           help="leave these directories out. web1:/dir leaves it out only on web1")
        chown.add_argument("--skip-missing-disks", action=argparse.BooleanOptionalAction, default=None,
                           help="a disk that is in /etc/fstab but not mounted is named, but the scan can still be "
                           "complete")
        chown.add_argument("--list-files", metavar="FILE", help="write every matching path to this new file, "
                           "each ending in a zero byte (for xargs -0)")
        chown.add_argument("--jobs", type=_positive, metavar="N",
                           help="workers for each SSD or virtual disk (default: one for each core, from 8 to 32)")
        chown.add_argument("--disk-jobs", type=_positive, metavar="N",
                           help="workers for each spinning disk, or one of unknown kind such as a ZFS pool (default 4)")
        chown.add_argument("--max-disks", type=_positive, metavar="N",
                           help="how many disks to work on at the same time (default 8)")
        chown.add_argument("--timeout", type=_positive, metavar="SECONDS",
                           help="give up on a filesystem after this long (default 3600)")
        chown.add_argument("--nice", type=int, metavar="N",
                           help="CPU priority, from 0 (normal) to 19 (give way to everything else, the default)")
        _many_hosts(chown).add_argument(
            "--unfinished", action="store_true",
            help="only the hosts where an earlier run with the same maps left something, or got no answer")
        chown.set_defaults(run=local_chown, acl=name == "acl")
        aged.append(chown)

    actions = areas.add_parser("sf", help="files on volumes that Starfish knows").add_subparsers(
        metavar="ACTION", required=True)
    volumes = actions.add_parser("chown", parents=[common], allow_abbrev=False,
                                 help="change files from old ids to new ones",
                                 epilog=CHOWN_CODES)
    mode = volumes.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="count what would change, and change nothing")
    mode.add_argument("--apply", action="store_true", help="change them, with Starfish jobs")
    volumes.add_argument("--volumes", type=_names, metavar="A,B", help="only these volumes (default: all)")
    volumes.add_argument("--skip", dest="volume_skip", nargs="+", metavar="VOLUME:DIR",
                         help="leave these directories out")
    volumes.add_argument("--max-catalog-age", type=_positive, metavar="DAYS",
                         help="don't trust a volume whose last full scan is older (default 8)")
    volumes.add_argument("--max-backlog", type=_positive, metavar="N", help="don't trust a volume with more changes than "
                         "this still being loaded by the accelerator (default 10000)")
    volumes.add_argument("--queries", type=_positive, metavar="N",
                         help="how many questions to ask Starfish at the same time (default 8)")
    volumes.add_argument("--timeout", type=_positive, metavar="SECONDS",
                         help="give up on a question after this long (default 3600)")
    volumes.add_argument("--sf-command", metavar="COMMAND", help="how to run Starfish's sf command (default sf)")
    volumes.add_argument("--sf-host", metavar="HOST", help="run sf on this host (default: on this one)")
    volumes.add_argument("--sf-via", choices=("ssh", "ansible"), help="how to reach --sf-host (default ssh)")
    volumes.add_argument("--inventory", metavar="FILE", help="Ansible inventory, for --sf-via ansible and "
                         "--agent-hosts")
    volumes.add_argument("--connect-timeout", type=_positive, metavar="SECONDS", help="for --sf-host (default 10)")
    volumes.add_argument("--list-files", metavar="FILE", help="write the path of every entry on an old id, as an agent "
                         "sees it, to this new file, for verify paths")
    agents = volumes.add_argument_group("--apply: the jobs")
    agents.add_argument("--agent-dir", metavar="DIR", help="where the Starfish agents find the script and the maps. "
                        "Either a directory they share with this host, or a local one together with --agent-hosts")
    agents.add_argument("--agent-hosts", metavar="PATTERN", help="copy them to --agent-dir on these hosts, through "
                        "Ansible or ssh: every agent that takes part")
    agents.add_argument("--via", choices=("ansible", "ssh"), help="how to reach --agent-hosts (default ansible)")
    agents.add_argument("--become", metavar="HOW", help="how to become root on --agent-hosts: ask, nopassword, no or "
                        "env:VARIABLE (default ask)")
    agents.add_argument("--python", metavar="PATH", help="Python on the agents (default /usr/bin/python3)")
    agents.add_argument("--workers-per-agent", type=_positive, metavar="N",
                        help="workers on each agent (default: what Starfish is set up with)")
    agents.add_argument("--volume-workers", nargs="+", metavar="VOLUME=N", help="other numbers for some volumes, "
                        "such as few for spinning disks")
    agents.add_argument("--batch-size", type=_positive, metavar="N", help="entries for one worker at a time "
                        "(default 5000)")
    agents.add_argument("--poll", type=_positive, metavar="SECONDS", help="how often to look at the jobs (default 30)")
    agents.add_argument("--records", metavar="DIR", help="where to write a record of each run (default "
                        "./idremap-records)")
    volumes.set_defaults(run=sf_chown)
    aged.append(volumes)

    actions = areas.add_parser("tree", help="directories on shared storage that Starfish can't have").add_subparsers(
        metavar="ACTION", required=True)
    for name, what in FILES_AND_ACLS:
        trees = actions.add_parser(name, parents=[common], allow_abbrev=False,
                                   help=what,
                                   epilog=CHOWN_CODES)
        mode = trees.add_mutually_exclusive_group(required=True)
        mode.add_argument("--dry-run", action="store_true", help="count what would change, and change nothing")
        mode.add_argument("--apply", action="store_true",
                          help="change them, after a test file showed that it is possible")
        trees.add_argument("--roots", nargs="+", required=True, metavar="DIR",
                           help="the directories, one after the other")
        trees.add_argument("--skip", dest="tree_skip", nargs="+", metavar="DIR", help="leave these directories out")
        trees.add_argument("--snapshot-dirs", type=_names, metavar="A,B",
                           help="leave out directories with these names (default .snapshot,.zfs)")
        trees.add_argument("--records", metavar="DIR",
                           help="--apply writes a record of each run here (default ./idremap-records)")
        trees.add_argument("--list-files", metavar="FILE", help="write every matching path to this new file, "
                           "each ending in a zero byte (for xargs -0)")
        trees.add_argument("--jobs", dest="tree_jobs", type=_positive, metavar="N",
                           help="workers (default 16 on a network filesystem)")
        trees.add_argument("--timeout", dest="tree_timeout", type=_positive, metavar="SECONDS",
                           help="give up on a directory after this long (default: never)")
        trees.add_argument("--nice", type=int, metavar="N",
                           help="CPU priority, from 0 (normal) to 19 (give way to everything else, the default)")
        there = trees.add_argument_group("on another host, through Ansible or ssh")
        there.add_argument("--host", metavar="NAME", help="run on this host, such as the one without root squash")
        there.add_argument("--via", choices=("ansible", "ssh"), help="how to reach it (default ansible)")
        there.add_argument("--inventory", metavar="FILE", help="Ansible inventory (default: the one Ansible is set up "
                           "with)")
        there.add_argument("--connect-timeout", type=_positive, metavar="SECONDS", help="default 10")
        there.add_argument("--python", metavar="PATH", help="Python on that host (default /usr/bin/python3)")
        there.add_argument("--become", metavar="HOW", help="how to become root there: ask, nopassword, no or "
                           "env:VARIABLE (default ask)")
        trees.set_defaults(run=tree_chown, acl=name == "acl")
        aged.append(trees)

    actions = areas.add_parser("active", help="who still uses an old id").add_subparsers(
        metavar="ACTION", required=True)
    active = actions.add_parser("check", parents=[common], allow_abbrev=False, help="look for processes and sessions "
                                "on old ids, right before their files are changed", epilog="Exit status: 0 = nobody is "
                                "active, 1 = some are, 2 = not known, because not every host could be checked.")
    active.add_argument("--records", metavar="DIR", help="where earlier runs noted which hosts were down. Those start "
                        "last (default ./idremap-records)")
    _many_hosts(active)
    active.set_defaults(run=active_check)

    actions = areas.add_parser("container", help="containers on old ids").add_subparsers(metavar="ACTION", required=True)
    box = actions.add_parser("check", parents=[common], allow_abbrev=False, help="look for old ids in containers, their "
                             "images and the files they are made from. Changes nothing", epilog="Exit status: 0 = no old "
                             "ids, 1 = some, 2 = not everything could be checked.")
    box.add_argument("--files", dest="container_files", nargs="+", metavar="DIR", help="search these directories for "
                     "compose files, .env files, Dockerfiles and YAML files too")
    box.add_argument("--records", metavar="DIR", help="where earlier runs noted which hosts were down. Those start last "
                     "(default ./idremap-records)")
    _many_hosts(box)
    box.set_defaults(run=container_check)

    _verify_parser(areas, common)

    page = areas.add_parser("report", parents=[common], allow_abbrev=False, help="one page about what was changed, what "
                            "is left, and for how long it has been clean", epilog="Exit status: 0 = nothing is left and "
                            "every place was clean on enough days, 1 = not yet, 2 = not known.")
    page.add_argument("--days", dest="verify_days", type=_positive, metavar="N",
                      help="clean on at least this many days (default 7)")
    page.add_argument("--acls", dest="verify_acls", action="store_true", default=None,
                      help="go by the verify runs that looked inside ACLs too")
    page.add_argument("--records", metavar="DIR", help="where the other commands wrote their records")
    page.add_argument("--exclude-hosts", metavar="A,B", help="leave out what verify said about these hosts, such as "
                      "ones that are gone")
    page.add_argument("--exclude-places", nargs="+", metavar="PLACE", help="leave out these places too, written as here, "
                      "such as 'tree /shared/typo'")
    page.set_defaults(run=report, users=None, groups=None)

    for p in aged:
        for field, what in (("mtime", "changed"), ("atime", "read")):
            p.add_argument(f"--{field}", type=_age, metavar="AGE",
                           help=f"+90d = only entries last {what} more than 90 days ago. --{field}=-90d = less")
    for p in (verify, active, box, *aged):
        p.add_argument("--users", type=_names, metavar="A,B", help="only these users")
        p.add_argument("--groups", type=_names, metavar="A,B", help="only these groups")
    return parser


def _verify_parser(areas, common):
    actions = areas.add_parser("verify", help="is everything off the old ids, and does it stay so").add_subparsers(
        metavar="ACTION", required=True)
    look = actions.add_parser("run", parents=[common], allow_abbrev=False, epilog=CHOWN_CODES,
                              help="look everywhere for old ids, and remember what was found")
    look.add_argument("--starfish", dest="verify_starfish", action="store_true", default=None,
                      help="the volumes that Starfish knows, as in sf chown")
    look.add_argument("--volumes", type=_names, metavar="A,B", help="only these volumes (default: all)")
    look.add_argument("--trees", dest="verify_trees", nargs="+", metavar="DIR",
                      help="directories on shared storage, as in tree chown")
    look.add_argument("--tree-host", dest="verify_tree_host", metavar="NAME", help="look at --trees on this host")
    look.add_argument("--local-trees", dest="verify_local_trees", nargs="+", metavar="DIR", help="which of --trees really "
                      "are on the disk that the host starts from. Any other tree there means that the storage isn't mounted")
    look.add_argument("--acls", dest="verify_acls", action="store_true", default=None,
                      help="look inside ACLs too, on the hosts and in the trees")
    look.add_argument("--wait", type=_positive, metavar="MINUTES", help="while a volume isn't clean, ask Starfish again "
                      "for this long. Its catalog needs time after a big change")
    look.add_argument("--every", type=_positive, default=180, metavar="SECONDS",
                      help="how often to ask with --wait (default 180)")
    look.add_argument("--records", metavar="DIR", help="where to remember it (default ./idremap-records)")
    _many_hosts(look)
    look.set_defaults(run=verify_run)

    status = actions.add_parser("status", parents=[common], allow_abbrev=False, help="how long each place has been "
                                "clean, going by the earlier runs", epilog="Exit status: 0 = every place was clean on "
                                "enough days, 1 = some were not, 2 = not known.")
    status.add_argument("--days", dest="verify_days", type=_positive, metavar="N",
                        help="clean on at least this many days (default 7)")
    status.add_argument("--users", type=_names, metavar="A,B", help="only say how it is for the old ids of these users")
    status.add_argument("--groups", type=_names, metavar="A,B", help="the same for groups, such as before you delete one")
    status.add_argument("--acls", dest="verify_acls", action="store_true", default=None,
                        help="only the runs that looked inside ACLs too")
    status.add_argument("--records", metavar="DIR", help="where verify run remembered it")
    status.add_argument("--exclude-hosts", metavar="A,B", help="don't show these hosts, such as ones that are gone")
    status.add_argument("--exclude-places", nargs="+", metavar="PLACE", help="don't show these places, written as in the "
                        "output, such as 'tree /shared/typo'")
    status.set_defaults(run=verify_status)

    paths = actions.add_parser("paths", parents=[common], allow_abbrev=False, epilog=CHOWN_CODES,
                               help="look at the paths of a list on the disk itself, not in a catalog")
    paths.add_argument("--list", required=True, metavar="FILE", help="what --list-files wrote before the change")
    paths.add_argument("--local", action="store_true", help="the list is from local chown on this host, so what isn't "
                       "there any more was deleted, and no storage is missing")
    paths.set_defaults(run=verify_paths)


def _many_hosts(parser):
    many = parser.add_argument_group("many hosts, through Ansible or ssh")
    many.add_argument("--hosts", metavar="PATTERN",
                      help="run on these hosts instead of this one: an Ansible pattern such as 'servers,!web3', or "
                           "with --via ssh names and files with names, such as 'web1,@servers.txt,!web3'")
    many.add_argument("--via", choices=("ansible", "ssh"), help="how to reach them (default ansible)")
    many.add_argument("--exclude-hosts", metavar="PATTERN",
                      help="hosts and groups to leave out, besides those in the config file")
    many.add_argument("--inventory", metavar="FILE", help="Ansible inventory (default: the one Ansible is set up with)")
    many.add_argument("--forks", type=_positive, metavar="N", help="hosts at the same time (default 30)")
    many.add_argument("--connect-timeout", type=_positive, metavar="SECONDS", help="default 10")
    many.add_argument("--python", metavar="PATH", help="Python on those hosts (default /usr/bin/python3)")
    many.add_argument("--become", metavar="HOW", help="how to become root there: ask for the sudo password (the "
                      "default), nopassword, no (already root), or env:VARIABLE to read the password from")
    return many


def _entries(count):
    return plural(count, "entry", "entries")


def _time(seconds):
    return plural(round(seconds), "second") if seconds < 120 else plural(round(seconds / 60), "minute")


def _age(text):
    try:
        parse_age(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None
    return text


def _positive(text):
    if not text.isdecimal() or int(text) == 0:
        raise argparse.ArgumentTypeError(f"expected a whole number above 0, not {text!r}")
    return int(text)


def _names(text):
    names = [n.strip() for n in text.split(",") if n.strip()]
    if not names:
        raise argparse.ArgumentTypeError("no names given")
    return names


def _load(kind, path, config):
    return load_map(path, allow_merge=config.allow_merge, valid_old=getattr(config, f"valid_old_{kind}s"),
                    valid_new=getattr(config, f"valid_new_{kind}s"), protected=getattr(config, f"protected_{kind}s"))


def _span(numbers):
    numbers = sorted(numbers)
    return f"{numbers[0]}-{numbers[-1]}"


def map_check(args, config):
    report = {"ok": True}
    for kind, path in (("uid", config.uid_map), ("gid", config.gid_map)):
        if not path:
            report[kind] = None
            continue
        try:
            id_map = _load(kind, path, config)
            report[kind] = {"file": str(path), "entries": len(id_map.entries), "changes": len(id_map.changes),
                            "old_ids": _span(e.old for e in id_map.entries),
                            "new_ids": _span(e.new for e in id_map.entries), "problems": []}
        except MapError as e:
            report["ok"] = False
            report[kind] = {"file": str(path), "entries": None, "changes": None, "problems": e.problems}

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for kind in ("uid", "gid"):
            r = report[kind]
            if r is None:
                print(f"{kind} map: not given")
            elif r["problems"]:
                print(f"{kind} map: {plural(len(r['problems']), 'problem')} in {r['file']}")
                print("\n".join(f"  {p}" for p in r["problems"]))
            else:
                print(f"{kind} map: good, {_entries(r['entries'])}, {plural(r['changes'], 'id')} to change, "
                      f"old {r['old_ids']}, new {r['new_ids']} ({r['file']})")
                if words.level > 0:
                    for e in _load(kind, r["file"], config).entries:
                        print(f"  {e.old} -> {e.new} ({e.name})")
    return OK if report["ok"] else FOUND_PROBLEMS


def map_verify(args, config):
    chosen = _chosen(args, config)
    report = {"ok": True}
    for kind, entries in chosen.items():
        results = _compare(kind, entries, config.service)
        report[kind] = {"file": getattr(config, f"{kind}_map"), "results": results}
        report["ok"] &= all(r["status"] == "ok" for r in results)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for kind in chosen:
            _print_results(kind, report[kind]["results"])
    return OK if report["ok"] else FOUND_PROBLEMS


def map_bridge(args, config):
    if not config.gid_map:
        raise Stop("a bridge is for groups: use --gid-map")
    args.users = None
    entries = [e for e in _chosen(args, config)["gid"] if e.old != e.new]
    users = {e.name for e in _load("uid", config.uid_map, config).entries} if config.uid_map else set()
    groups, missing = look_at_bridge(entries, users)
    good = all(g["state"] in ("ready", "finished", "empty") for g in groups)
    if args.json:
        print(json.dumps({"ready": good, "groups": groups, "users_not_found": missing}, indent=2))
    else:
        for g in groups:
            if words.level >= 0 or g["state"] in ("not ready", "not started", "not found"):
                _print_bridge(g)
        if missing and words.level >= 0:
            print(f"{plural(len(missing), 'user')} of the uid map {'was' if len(missing) == 1 else 'were'} not found, so "
                  "not looked at" + (f": {', '.join(missing)}" if words.level > 0 else ""))
        if not config.uid_map:
            print("without --uid-map this misses people who have the old group only as their primary one")
    if any(g["not_found"] for g in groups):
        return COULD_NOT_CHECK
    return OK if good else FOUND_PROBLEMS


def _print_bridge(g):
    def who(names):
        return ", ".join(names[:SHOWN]) + (f" and {len(names) - SHOWN:,} more" if len(names) > SHOWN else "")

    say = {"ready": f"ready, {plural(len(g['both']), 'user has', 'users have')} both", "finished": "finished, nobody has "
           "the old one", "empty": "nobody is in it", "not ready": "NOT READY", "not found": "NOT FOUND, neither the old "
           "nor the new one", "not started": f"NOT STARTED, {plural(len(g['only_old']), 'user has', 'users have')} only "
           "the old one"}
    print(f"{g['name']} ({g['old']} -> {g['new']}): {say[g['state']]}")
    if g["state"] == "not ready":
        for key, one, many, what in (
                ("only_old", "user has", "users have", "only the old one, and would lose access"),
                ("only_new", "user has", "users have", "only the new one, and can't reach files still on the old one"),
                ("primary_old", "user still has", "users still have", "the old one as the primary group, and keeps "
                 "making files on it" if len(g["primary_old"]) == 1 else "the old one as the primary group, and keep "
                 "making files on it"),
                ("not_found", "member was", "members were", "not found, so not known")):
            if g[key]:
                print(f"  {plural(len(g[key]), one, many)} {what}: {who(g[key])}")


def _chosen(args, config):
    """{"uid": map entries, "gid": map entries}, narrowed by --users and --groups. Leaves out a kind not asked about."""
    names = {"uid": args.users, "gid": args.groups}
    paths = {"uid": config.uid_map, "gid": config.gid_map}
    chosen = {}
    for kind, path in paths.items():
        if names[kind] and not path:
            raise Stop(f"--{WORD[kind]} needs --{kind}-map")
        # Naming only users means the groups weren't asked about, and the other way round.
        if not path or (any(names.values()) and not names[kind]):
            continue
        entries = _load(kind, path, config).entries
        if names[kind]:
            missing = sorted(set(names[kind]) - {e.name for e in entries})
            if missing:
                raise Stop(f"not in the {kind} map: {', '.join(missing)}")
            entries = [e for e in entries if e.name in names[kind]]
        chosen[kind] = entries
    return chosen


def _not_checked(chosen, config):
    return {kind: f"no {kind} map given" if not getattr(config, f"{kind}_map") else "not asked for"
            for kind in WORD if kind not in chosen}


def _compare(kind, entries, service):
    accounts = {}
    for e in entries:
        accounts.setdefault(e.name, {"new": e.new, "old": []})["old"].append(e.old)

    results = []
    for name, ids in accounts.items():
        live = live_id(DATABASE[kind], name, service)
        if live is None:
            status = "not found"
        elif live == ids["new"]:
            status = "ok"
        elif live in ids["old"]:
            status = "old"
        else:
            status = "different"
        results.append({"name": name, "status": status, "live": live, **ids})
    return results


def _print_results(kind, results):
    count = {s: sum(r["status"] == s for r in results) for s in ("ok", "old", "different", "not found")}
    print(f"{kind} map: {plural(len(results), 'name')}: {count['ok']} on the new id, "
          f"{count['old']} still on the old id, {count['different']} on some other id, {count['not found']} not found")
    for r in results:
        if r["status"] != "ok" or words.level > 0:
            live = "" if r["live"] is None else f", is {r['live']}"
            print(f"  {r['name']}: {r['status']} (expected {r['new']}{live})")
    if count["not found"] == len(results):
        print(f"  none of the names was found: is the directory service working on this host?")
    elif count["not found"]:
        print("  not found can also mean that the directory service is down or filters the account out")


def local_chown(args, config):
    if args.unfinished and not args.hosts:
        raise Stop("--unfinished needs --hosts")
    chosen = _chosen(args, config)
    job = {kind: {str(e.old): [e.new, e.name] for e in entries if e.old != e.new} for kind, entries in chosen.items()}
    job.update(roots=args.roots, skip=config.skip or [], skip_missing_disks=config.skip_missing_disks,
               mtime=args.mtime, atime=args.atime, list=bool(args.list_files),
               **{name: getattr(config, name) for name in TUNING})
    job.update(apply=args.apply, acl=args.acl)
    not_checked = _not_checked(chosen, config)
    hosts = matching(args.hosts, config) if args.hosts else None
    _skip_hosts(config.skip, hosts, config)
    began, before, first = time.time(), [], None
    if args.unfinished:
        done = done_before(config.records, job_key(job))
        before, hosts = [h for h in hosts if h in done], [h for h in hosts if h not in done]
        if not hosts:
            if args.json:
                print(json.dumps({"complete": True, "hosts": {}, "done_before": before, "not_checked": not_checked},
                                 indent=2))
            else:
                print(f"{plural(len(before), 'host')} done in earlier runs, nothing to do")
            return OK
    if hosts:                    # a slow host that starts last holds up the whole run. One we don't know may be slow
        # Hosts that are probably down go last, or they keep all the forks waiting.
        times, silent = host_times(config.records), silent_before(config.records)
        hosts.sort(key=lambda h: (h in silent, -times.get(h, float("inf"))))
        if any(h in times for h in hosts):
            progress("the slowest first, going by earlier runs")
    check = hosts and config.skip and (args.apply or before)
    if check:
        first = _look_for_skips(before + hosts, job, config)
    # x: never write over an earlier list or record. Both are opened before anything changes.
    with open(args.list_files, "xb") if args.list_files else nullcontext() as out, \
            _record(config.records, f"local-{'acl' if args.acl else 'chown'}") if args.apply else nullcontext() as record:
        if record:
            _write_line(record, {"started": _now(), "command": sys.argv, "hosts": hosts, "job": job})
        if hosts:
            results = _scan_hosts(hosts, job, config, out, record)
            _typos(results, first)
        else:
            summary = scan(job, _lister(out, ""))
        if record:
            _write_line(record, {"finished": _now()} if hosts else {"finished": _now(), "result": summary})
    if hosts:
        if not args.roots and not args.acl:
            remember_times(config.records, results)
        remember_done(config.records, job_key(job), results, args.apply)
        return _report_hosts(results, before, not_checked, chosen, args, record, time.time() - began)

    if args.json:
        print(json.dumps({**summary, "not_checked": not_checked}, indent=2))
    else:
        _print_scan(summary, not_checked, chosen, args.apply)
        if record:
            print(f"record: {record.name}")
    return _exit_status([summary], args.apply)


def active_check(args, config):
    chosen = _chosen(args, config)
    ids = {kind: {e.old: e.name for e in entries if e.old != e.new} for kind, entries in chosen.items()}
    job = {kind: {str(old): name for old, name in names.items()} for kind, names in ids.items()}
    job["new_gid"] = {str(e.old): e.new for e in chosen.get("gid", []) if e.old != e.new}
    if args.hosts:
        job["own_login"] = True              # leave out the login that Ansible needs for this
        silent = silent_before(config.records)
        hosts = sorted(matching(args.hosts, config), key=lambda h: h in silent)
        results = _scan_hosts(hosts, job, config, None, None, PROBE, summarize_probe)
    else:
        summary = scan(job, script=PROBE, add_up=summarize_probe)
        results = {summary["host"] or "this host": summary}
    return _report_active(results, ids, _not_checked(chosen, config), args.json)


def container_check(args, config):
    chosen = _chosen(args, config)
    job = {kind: {str(e.old): e.name for e in entries if e.old != e.new} for kind, entries in chosen.items()}
    job.update(files=config.container_files or [], new_gid={str(e.old): e.new for e in chosen.get("gid", [])})
    if args.hosts:
        silent = silent_before(config.records)
        hosts = sorted(matching(args.hosts, config), key=lambda h: h in silent)
        results = _scan_hosts(hosts, job, config, None, None, CONTAINERS, summarize_containers)
    else:
        summary = scan(job, script=CONTAINERS, add_up=summarize_containers)
        results = {summary["host"] or "this host": summary}
    found = any(s[what] for s in results.values() for what in ("containers", "images", "files"))
    complete = all(s["complete"] for s in results.values())
    not_checked = _not_checked(chosen, config)
    if args.json:
        print(json.dumps({"complete": complete, "hosts": results, "not_checked": not_checked}, indent=2))
    else:
        for kind, why in not_checked.items():
            print(f"{WORD[kind]}: NOT CHECKED, {why}")
        _print_containers(results, {(kind, e.old): e.new for kind, entries in chosen.items() for e in entries})
    return COULD_NOT_CHECK if not complete else FOUND_PROBLEMS if found else OK


def _print_containers(results, new):
    def say(uses):
        """One text for each id, with all the places it is in."""
        places = {}
        for u in uses:
            about = [f"{u['inside']} in the image" if u.get("inside") else "",
                     "next to the new one" if u.get("has_new") else ""]
            about = ", ".join(filter(None, about))
            places.setdefault((u["kind"], u["old"], u["name"]), []).append(u["where"] + (f" ({about})" if about else ""))
        return "; ".join(f"{kind} {old} -> {new[kind, old]} ({name}): {', '.join(dict.fromkeys(where))}"
                         for (kind, old, name), where in places.items())

    down = {h: s for h, s in results.items() if s["host"] is None and s["error"]}
    files, variables = {}, {}                # the same file on shared storage is one file, however many hosts see it
    for host, s in sorted(results.items()):
        if host in down:
            continue
        if s["error"]:
            print(f"{host}: {_state(s, False)}, {s['error']}")
        for c in s["containers"]:
            about = [c["state"], *([f"restart {c['restart']}"] if c["restart"] not in ("no", "?") else []),
                     *([f"project {c['project']}"] if c["project"] else [])]
            print(f"{host}: {c['engine']} container {c['name']} ({', '.join(about)})\n    {say(c['uses'])}")
        for i in s["images"]:
            print(f"{host}: {i['engine']} image {i['name']}\n    {say(i['uses'])}")
        for f in s["files"]:
            for u in f["uses"]:
                files.setdefault((f["path"], u["line"], u["kind"], u["old"], u["name"]), []).append(host)
        for v in s["variables"]:
            variables.setdefault((v["path"], v["line"], tuple(v["names"])), []).append(host)
        reasons = {}
        for n in s["not_checked"]:
            if n["problem"] or words.level >= 0:
                reasons.setdefault((n["problem"], n["why"]), []).append(n["what"])
        for (problem, why), things in reasons.items():
            start = f"{host}: {'NOT CHECKED: ' if problem else ''}"
            if len(things) == 1:
                print(f"{start}{things[0]}: {why}")
                continue
            shown = things if words.level > 0 else things[:5]
            print(f"{start}{plural(len(things), 'path')}: {why}", *(f"    {t}" for t in shown), sep="\n")
            if len(shown) < len(things):
                print(f"    and {len(things) - len(shown):,} more")

    def on(hosts):
        return "" if len(results) == 1 else f" [{_some(hosts)}]"

    for (path, line, kind, old, name), hosts in sorted(files.items()):
        print(f"{path}, line {line}: {kind} {old} -> {new[kind, old]} ({name}){on(hosts)}")
    for (path, line, names), hosts in sorted(variables.items()) if words.level >= 0 else []:
        print(f"{path}, line {line}: the user depends on {' and '.join(names)}, so it can be another one for whoever "
              f"starts it. Write the number into .env{on(hosts)}")
    for line in _silent(down, False):
        print(line)
    total = {what: sum(len(s[what]) for s in results.values()) for what in ("containers", "images")}
    print(f"{total['containers']:,} of {plural(sum(s['looked_at'] for s in results.values()), 'container')}, "
          f"{plural(total['images'], 'image')} and {plural(len({f[0] for f in files}), 'file')} with old ids")
    if len(results) > 1 or not all(s["complete"] for s in results.values()):
        print(f"{sum(s['complete'] for s in results.values())} of {plural(len(results), 'host')} checked")
        _print_unfinished(results, False)


def _report_active(results, ids, not_checked, as_json=False):
    """One block for each user and group, because the question is who is active and not where."""
    uses, starts = {}, {}
    for host, s in sorted(results.items()):
        for use in s["held"]:
            uses.setdefault((use["kind"], use["old"]), {})[host] = use
        for x in s["starts"]:
            starts.setdefault((x["name"], x["what"]), []).append(host)
    # Someone who only has an old group as an extra one makes no new files with it.
    active = {key: {h: u for h, u in hosts.items() if u["processes"] or u["sessions"]} for key, hosts in uses.items()}
    active = {key: hosts for key, hosts in active.items() if hosts}
    complete = all(s["complete"] for s in results.values())
    # By name, because --users and --groups take names, and one name can have several old ids.
    busy = {(kind, ids[kind][old]) for kind, old in active}
    rest = {kind: list(dict.fromkeys(n for _, n in sorted(names.items()) if (kind, n) not in busy))
            for kind, names in ids.items()}
    status = COULD_NOT_CHECK if not complete else FOUND_PROBLEMS if active else OK
    if as_json:
        print(json.dumps({"complete": complete, "hosts": results, "not_checked": not_checked,
                          "active": {kind: list(dict.fromkeys(n for old, n in sorted(names.items()) if (kind, old) in active))
                                     for kind, names in ids.items()},
                          "not_active": rest if complete else {}}, indent=2))
        return status

    for kind, why in not_checked.items():
        print(f"{WORD[kind]}: NOT CHECKED, {why}")
    for (kind, old), hosts in sorted(active.items(), key=lambda a: (a[0][0] != "uid", a[0][1])):
        _print_active(kind, old, ids[kind][old], hosts)
    if words.level >= 0:
        for (kind, old), hosts in sorted(uses.items()):
            count = sum(u["members"] for u in hosts.values())
            if count and (kind, old) not in active:
                who = sorted({name for u in hosts.values() for name in u["members_by"]})
                print(f"group {ids[kind][old]} ({old}) is an extra group of {plural(count, 'process', 'processes')} by "
                      f"{_some(who)}. They lose it when its files are changed, and have to log in again")
        for (name, what), hosts in sorted(starts.items()):
            print(f"user {name} has {'a crontab' if what == 'crontab' else 'an at job' if what == 'at job' else what} "
                  f"on {_some(hosts)}, which can start by itself")
        skipped = {}
        for host, s in sorted(results.items()):
            for n in s["not_checked"]:
                if not n["problem"]:
                    skipped.setdefault((n["what"], n["why"]), []).append(host)
        for (thing, why), hosts in sorted(skipped.items()):
            print(f"{thing}: not looked at on {_some(hosts) if len(hosts) < 4 else plural(len(hosts), 'host')} ({why})")
        own = {}
        for host, s in sorted(results.items()):
            for name in s["own_login"]:
                own.setdefault(name, []).append(host)
        for name, hosts in sorted(own.items()):
            print(f"not counted: the login of this check itself, as {name} on "
                  f"{_some(hosts) if len(hosts) < 4 else plural(len(hosts), 'host')}")
    down = {h: s for h, s in results.items() if s["host"] is None and s["error"]}
    for line in _silent(down, False):
        print(line)
    for host, s in sorted(results.items()):
        problems = [f"{n['what']}: {n['why']}" for n in s["not_checked"] if n["problem"]]
        problems += [s["error"]] if s["error"] and host not in down else []
        for p in problems:
            print(f"{host}: {'' if s['complete'] else _state(s, False) + ', '}{p}")
    if words.level > 0:
        for kind, names in rest.items():
            if names:
                print(f"{'not active' if complete else 'not known'}: {','.join(names)}")
    print(" and ".join(f"{sum(k == kind for k, _ in active)} of {plural(len(names), WORD[kind][:-1])}"
                       for kind, names in ids.items()) + " active")
    if len(results) > 1 or not complete:
        print(f"{sum(s['complete'] for s in results.values())} of {plural(len(results), 'host')} checked")
    if not complete:
        _print_unfinished(results, False)
        print("anyone who was not found may still be active there")
    return status


def _some(names):
    names = list(names)
    limit = 5 if words.level < 1 else len(names)
    return ", ".join(names[:limit]) + (f" and {len(names) - limit:,} more" if len(names) > limit else "")


def _print_active(kind, old, name, hosts):
    def what(processes, sessions):
        return [plural(n, *w) for n, w in ((processes, ("process", "processes")), (sessions, ("session",))) if n]

    total = [sum(u[field] for u in hosts.values()) for field in ("processes", "sessions")]
    since = min((u["since"] for u in hosts.values() if u["since"]), default=None)
    print(f"ACTIVE: {WORD[kind][:-1]} {name} ({old}), {' and '.join(what(*total))} on {plural(len(hosts), 'host')}"
          + (f", since {time.strftime('%Y-%m-%d %H:%M', time.localtime(since))}" if since else ""))
    if words.level < 0:
        return
    limit = 5 if words.level < 1 else len(hosts)
    for host, u in sorted(hosts.items())[:limit]:
        commands = [f"{c} {n}" if u["processes"] > 1 else c
                    for c, n in sorted(u["commands"].items(), key=lambda c: (-c[1], c[0]))]
        parts = what(u["processes"], u["sessions"])
        if u["processes"]:
            parts[0] += f" ({_some(commands)})" + (f" by {_some(sorted(u['by']))}" if kind == "gid" else "")
        print(f"    {host}: {', '.join(parts)}")
    if len(hosts) > limit:
        print(f"    and {plural(len(hosts) - limit, 'more host')}")


def tree_chown(args, config):
    if any(os.path.abspath(r) == "/" for r in args.roots):
        raise Stop("--roots / is the whole host. Name the directories on shared storage")
    chosen = _chosen(args, config)
    hosts = matching(args.host, config, exclude=False) if args.host else None
    if hosts and len(hosts) != 1:
        raise Stop(f"--host needs one host, and {args.host} is {len(hosts)}: {' '.join(hosts)}")
    _skip_hosts(config.tree_skip, hosts, config)
    job = {kind: {str(e.old): [e.new, e.name] for e in entries if e.old != e.new} for kind, entries in chosen.items()}
    job.update(tree=True, acl=args.acl, apply=args.apply, roots=args.roots, skip=config.tree_skip or [], max_disks=1,
               snapshots=list(config.snapshot_dirs), tree_jobs=config.tree_jobs, timeout=config.tree_timeout,
               nice=config.nice, mtime=args.mtime, atime=args.atime, list=bool(args.list_files), progress=60)

    def on_progress(e):
        progress(f"{e['path']}: {_entries(e['entries'])} so far, {plural(e['seconds'] // 60, 'minute')}")

    with open(args.list_files, "xb") if args.list_files else nullcontext() as out, \
            _record(config.records, f"tree-{'acl' if args.acl else 'chown'}") if args.apply else nullcontext() as record:
        if record:
            _write_line(record, {"started": _now(), "command": sys.argv, "host": args.host, "job": job})
        if hosts:
            # The paths of shared storage are the same everywhere, and "verify paths" wants them like that.
            [summary] = _scan_hosts(hosts, job, config, out, record, name_host=False).values()
        else:
            summary = scan(job, _lister(out, ""), on_progress)
        if record:
            _write_line(record, {"finished": _now(), "result": summary})
    not_checked = _not_checked(chosen, config)
    if args.json:
        print(json.dumps({**summary, "not_checked": not_checked}, indent=2))
    else:
        _print_scan(summary, not_checked, chosen, args.apply, args.host or "this host")
        if record:
            print(f"record: {record.name}")
    return _exit_status([summary], args.apply)


def sf_chown(args, config):
    entries = _chosen(args, config)
    ids = {kind: {e.old for e in found if e.old != e.new} for kind, found in entries.items()}
    sf = Starfish(config)
    known = sf.volumes()
    chosen = config.volumes or sorted(known)
    unknown = sorted(set(chosen) - set(known))
    if unknown or not chosen:
        raise Stop(f"Starfish has no volume {', '.join(unknown) or 'at all'}. It has: {', '.join(sorted(known))}")
    skips = {}
    for text in config.volume_skip or []:
        volume, colon, path = text.partition(":")
        path = re.sub("/+", "/", path.strip("/"))
        if not colon or not path or volume not in known or {"", ".", ".."} & set(path.split("/")):
            raise Stop(f"--skip needs VOLUME:DIR with a volume that Starfish has, not {text!r}")
        if path not in skips.setdefault(volume, []):
            skips[volume].append(path)

    ages = {"mtime": args.mtime, "atime": args.atime}
    now = int(time.time())
    if args.apply:
        for text in config.volume_workers or []:
            if text.rsplit("=", 1)[0] not in known:
                raise Stop(f"--volume-workers: Starfish has no volume for {text!r}")
        if not config.agent_dir:
            raise Stop("--apply needs --agent-dir, where the Starfish agents find the script")
        if not re.fullmatch(r"(/[A-Za-z0-9._-]+)+", config.python):
            raise Stop(f"--python: expected a full path without spaces, not {config.python!r}")
    with open(args.list_files, "xb") if args.list_files else nullcontext() as out:
        results = count_all(sf, chosen, ids, skips, ages, config.max_catalog_age, now, config.max_backlog)
        for volume, r in results.items() if out else ():
            skip, listed = skips.get(volume, []), 0
            for filters, _ in parts(r["pairs"], ids):
                found = list_paths(sf, volume, known[volume], filters,
                                   [*selection(skip, ages, now), *no_folders(ages)], skip)
                out.writelines(path + b"\0" for path in found)
                listed += len(found)
            if listed < r["entries"]:
                print(f"warning: only {listed:,} of {_entries(r['entries'])} on {volume} could be listed",
                      file=sys.stderr)
    record = None
    if args.apply:
        maps = {kind: {str(e.old): [e.new, e.name] for e in found if e.old != e.new}
                for kind, found in entries.items()}
        mounted = {f"{mount.rstrip('/')}/{path}" for v, paths in skips.items() for path in paths
                   for mount in known[v].values()}
        job = {**maps, **ages, "now": now, "skip": sorted(mounted)}
        with _record(config.records, "sf-chown") as record:
            _write_line(record, {"started": _now(), "command": sys.argv, "maps": maps, "job": job})
            for volume, r in results.items():
                _write_line(record, {"volume": volume, "before": r})
            _apply(sf, config, results, known, ids, skips, ages, now, job, record)
            _write_line(record, {"finished": _now(), "volumes": results})
    complete = sum(r["complete"] for r in results.values())
    left_out = sorted(set(known) - set(chosen))
    not_checked = _not_checked(entries, config)
    if args.json:
        print(json.dumps({"complete": complete == len(results), "record": record and record.name,
                          "volumes": results, "not_looked_at": left_out,
                          "not_checked": not_checked}, indent=2))
    else:
        for kind, why in not_checked.items():
            print(f"{WORD[kind]}: NOT CHECKED, {why}")
        for field, what in (("mtime", "changed"), ("atime", "read")):
            if ages[field]:
                sign, days = parse_age(ages[field])
                print(f"only entries last {what} {'more' if sign == '+' else 'less'} than {plural(days, 'day')} ago, and no "
                      "directories: those wait for a run without an age")
        for volume, r in sorted(results.items()):
            if words.level >= 0 or not r["complete"]:
                _print_volume(volume, r, entries)
        if left_out and words.level >= 0:
            print(f"not looked at: {', '.join(left_out)}")
        print(f"{complete} of {plural(len(results), 'volume')} {'done' if args.apply else 'checked'}, "
              f"{_entries(sum(r['entries'] for r in results.values()))} on old ids"
              + (f", {sum(r['done'] for r in results.values()):,} done" if args.apply else ""))
        if args.apply and any(r["done"] for r in results.values()) and words.level >= 0:
            print("the catalog does not know about these changes yet. After the next scan (or once the accelerator has "
                  "caught up), --dry-run shows what is left")
        if record:
            print(f"record: {record.name}")
    if complete < len(results):
        return COULD_NOT_CHECK
    return FOUND_PROBLEMS if any(r["too_new"] if args.apply else r["entries"] for r in results.values()) else OK


def _apply(sf, config, results, known, ids, skips, ages, now, job, record):
    """Start the jobs for every volume that could be counted, and add to the results what came of them."""
    for r in results.values():
        r.update(jobs=[], done=0, failed=0, too_new=0)
        if not r["complete"]:
            r["problems"].append("nothing was started")
    todo = {v: r for v, r in results.items() if r["complete"] and r["entries"]}
    if not todo:
        return
    name = os.path.basename(record.name).split("Z")[0].replace(".", "-")
    if config.agent_hosts:
        hosts = matching(config.agent_hosts, config, exclude=False)
        short = {h.split(".")[0] for h in hosts}
        agents = {re.sub(r"^\w+://|:\d+$", "", a) for v in todo for a in known[v]}
        missing = sorted(a for a in agents if a.split(".")[0] not in short)
        if missing:
            print(f"warning: these agents are not in --agent-hosts by name: {' '.join(missing)}", file=sys.stderr)
        install_on(hosts, config.agent_dir, name, job, config)
    else:
        install(config.agent_dir, name, WALKER.read_text(), job)
    Jobs(sf, config, name, lambda volume, j: _write_line(record, {"volume": volume, "job": j})).run_all(
        todo, ids, skips, ages, now)


def _print_volume(volume, r, entries):
    t = r["types"]
    done = f"{r['done']:,} done of " if "done" in r else ""
    state = "" if r["complete"] else "NOT CERTAIN, " if not done else "PARTLY DONE, " if r["done"] else "NOT DONE, "
    print(f"{volume}: {state}{done}{_entries(r['entries'])} on old ids "
          f"({plural(t['files'], 'file')}, {plural(t['dirs'], 'directory', 'directories')}, "
          f"{plural(t['links'], 'link')}, {t['other']:,} other)")
    for problem in r["problems"]:
        print(f"  PROBLEM: {problem}")
    if r.get("too_new"):
        print("  " + plural(r["too_new"], "left because of its age", "left because of their age"))
    for j in r.get("jobs", []) if words.level > 0 else []:
        print(f"  job {j['id']} ({j['state']}): {j['done']:,} done, {j['failed']:,} failed")
    if r["catalog"] and r["catalog"]["date"]:
        waiting = r["catalog"]["waiting"]
        print(f"  catalog of {r['catalog']['date'][:16].replace('T', ' ')} ({r['catalog']['kind']})"
              + (f", {plural(waiting, 'change')} still being loaded" if waiting else ""))
    for path in r["skipped"]:
        print(f"  {path}: skipped")
    _print_ids(r, entries)


def verify_run(args, config):
    maps = _maps(args, config)
    given = [args.hosts, args.verify_starfish, args.verify_trees]
    if any(given):                           # places on the command line replace the ones in the settings
        config = replace(config, verify_hosts=args.hosts, verify_starfish=bool(args.verify_starfish),
                         verify_trees=args.verify_trees)
    if not (config.verify_hosts or config.verify_starfish or config.verify_trees):
        raise Stop("nowhere to look: use --starfish, --hosts or --trees, or verify_starfish, verify_hosts and "
                   "verify_trees in the settings")
    if config.become == "ask" and (config.verify_hosts or config.verify_trees and config.verify_tree_host):      # once, not for each part
        ask_once()
    remember(config.records, "", [], 0)      # better to know now than after an hour that this can't be written

    places = _verify_volumes(config) if config.verify_starfish else {}
    actions = ("chown", "acl") if config.verify_acls else ("chown",)
    both = {"chown": "looking at owners and groups first", "acl": "now the ACLs"} if config.verify_acls else {}
    if config.verify_hosts:
        for action in actions:
            if both:
                progress(both[action])
            found, why = _dry_run(local_chown, config, "local", action, f"--hosts={config.verify_hosts}")
            _add_places(places, {f"host {h}": _place(s) for h, s in found["hosts"].items()} if found else
                        {"hosts": _unknown(why)})
    for tree in config.verify_trees or []:
        there = [f"--host={config.verify_tree_host}"] if config.verify_tree_host else []
        for action in actions:
            if both:
                progress(f"tree {tree}: {both[action]}")
            found, why = _dry_run(tree_chown, config, "tree", action, "--roots", tree, *there)
            _add_places(places, {f"tree {tree}": _tree_place(found, tree, config) if found else _unknown(why)})

    until = time.time() + 60 * (args.wait or 0)
    while args.wait and (late := [p for p, s in places.items() if p.split()[0] in ("volume", "Starfish")
                                  and s["state"] != CLEAN]):
        if time.time() + args.every > until:
            progress(f"no longer waiting for {', '.join(late)}")
            break
        progress(f"not clean yet: {', '.join(late)}. Asking again in {plural(args.every, 'second')}")
        time.sleep(args.every)
        names = [p.removeprefix("volume ") for p in late if p != "Starfish"]
        places.pop("Starfish", None)
        places.update(_verify_volumes(replace(config, volumes=names or config.volumes), again=bool(names)))

    key = history_key(maps, config)
    remember(config.records, key, [{"place": p, **{k: s[k] for k in ("state", "entries", "seen")},
                                    **({"complete": s["complete"], "uid": sorted(s["uid"]), "gid": sorted(s["gid"])}
                                       if s["state"] == FOUND else {})}
                                   for p, s in places.items() if " " in p], time.time())
    before = standing(config.records, key)
    for p, s in places.items():
        s["days"] = before[p]["days"] if p in before else 0
    not_checked = _not_checked(maps, config)
    if args.json:
        if not config.verify_acls:
            not_checked["acls"] = "not asked for"
        print(json.dumps({"complete": all(s["complete"] for s in places.values()), "places": places,
                          "not_checked": not_checked}, indent=2))
    else:
        for kind, why in not_checked.items():
            print(f"{WORD[kind]}: NOT CHECKED, {why}")
        _acls_not_checked(config, volumes=config.verify_starfish)
        _print_places(places, maps)
    if not all(s["complete"] for s in places.values()):
        return COULD_NOT_CHECK
    return FOUND_PROBLEMS if any(s["state"] == FOUND for s in places.values()) else OK


def _maps(args, config):
    args.users = args.groups = None          # always the whole map, or the clean days would mean nothing
    return {kind: [[e.old, e.new, e.name] for e in found] for kind, found in _chosen(args, config).items()}


def _add_places(places, more):
    """Add what a second look, at the ACLs, says about the same places."""
    for p, s in more.items():
        if p in places:
            first = places[p]
            s = {**s, "state": next(x for x in (FOUND, NOT_KNOWN, CLEAN) if x in (first["state"], s["state"])),
                 "complete": first["complete"] and s["complete"], "entries": first["entries"] + s["entries"],
                 **{kind: {old: first[kind].get(old, 0) + s[kind].get(old, 0) for old in {**first[kind], **s[kind]}}
                    for kind in WORD},
                 "problems": list(dict.fromkeys(first["problems"] + s["problems"]))}
        places[p] = s
    # A look that didn't start says nothing about any host, whatever the other one found.
    for p, s in places.items() if "hosts" in places else ():
        if p.startswith("host ") and s["complete"]:
            s.update(state=NOT_KNOWN if s["state"] == CLEAN else s["state"], complete=False, problems=[*s["problems"], *places["hosts"]["problems"]])


def _acls_not_checked(config, volumes=False):
    if not config.verify_acls:
        print("ACLs: NOT CHECKED, that needs --acls")
    elif volumes:
        print("ACLs on volumes: NOT CHECKED, because idremap doesn't get them from Starfish. Use --trees")


def _dry_run(chown, config, area, action, *args):
    """(what the dry run of this area says, None), or (None, why it could not run). It is the same code, so verify can't
    look at anything else than what the dry run and the change look at."""
    answer = io.StringIO()
    try:
        with redirect_stdout(answer):
            chown(_parser().parse_args([area, action, "--dry-run", "--json", *args]), config)
        return json.loads(answer.getvalue()), None
    except (Stop, FleetError, StarfishError) as e:
        return None, str(e)


def _verify_volumes(config, again=False):
    found, why = _dry_run(sf_chown, config, "sf", "chown")
    if not found:
        return {"Starfish": _unknown(why)}
    places = {}
    for volume, r in found["volumes"].items():
        date = r["catalog"] and r["catalog"]["date"]
        places[f"volume {volume}"] = {
            "state": FOUND if r["entries"] else CLEAN if r["complete"] else NOT_KNOWN, "complete": r["complete"],
            "entries": r["entries"], "uid": r["uid"], "gid": r["gid"], "problems": r["problems"],
            "seen": int(datetime.fromisoformat(date).timestamp() if date else time.time())}
    if found["not_looked_at"] and not again:
        progress(f"volumes not looked at: {', '.join(found['not_looked_at'])}")
    return places


def _unknown(why):
    return {"state": NOT_KNOWN, "complete": False, "entries": 0, "uid": {}, "gid": {}, "problems": [why],
            "seen": int(time.time())}


def _place(s):
    """What verify needs from the scan of one host or tree. Old ids that were seen are certain, also in a scan that
    could not look everywhere."""
    problems = [s["error"]] if s["error"] else []
    problems += [f"{w['path']}: {w['status']}" + "".join(f", {e}" for e in w["error_examples"][:1])
                 for w in s["walked"] if w["status"] != "complete"]
    problems += [f"{n['path']}: not walked, {n['why']}" for n in s["not_walked"] if n["problem"]]
    problems += [f"{i['kind']} {i['old']} ({i['name']}) left alone: {i['why']}" for i in s["ignored"] if i["problem"]]
    return {"state": FOUND if s["entries"] else CLEAN if s["complete"] else NOT_KNOWN, "complete": s["complete"],
            "entries": s["entries"], "acls": s["entries"] if s["acl"] else 0, "uid": s["uid"], "gid": s["gid"],
            "problems": problems, "seen": int(time.time())}


def _tree_place(s, tree, config):
    """An empty directory where the storage should be mounted looks clean, and it is on the disk of the host itself."""
    p = _place(s)
    if any(w.get("host_disk") for w in s["walked"]) and os.path.abspath(tree) not in {
            os.path.abspath(t) for t in config.verify_local_trees or []}:
        p.update(state=NOT_KNOWN if p["state"] == CLEAN else p["state"], complete=False,
                 problems=[*p["problems"], f"{HOST_DISK_HINT} If it belongs there: --local-trees"])
    return p


def _print_places(places, maps):
    names = {kind: {old: (new, name) for old, new, name in found} for kind, found in maps.items()}
    clean, reasons = {}, {}
    for p, s in sorted(places.items()):
        if s["state"] == CLEAN:
            clean.setdefault((p.split()[0], s["days"]), []).append(p)
        elif s["state"] == NOT_KNOWN:
            word = "NOT CERTAIN" if p.startswith("volume ") else "NOT CHECKED"
            why = "; ".join(s["problems"]) or "no reason given"
            host = p.removeprefix("host ")
            reasons.setdefault((word, why.replace(host, "HOST") if p != host else why), []).append((p, why))
    for (what, days), found in sorted(clean.items()) if words.level >= 0 else []:
        if what == "host" and len(found) > 5 and words.level < 1:
            print(f"{plural(len(found), 'host')}: clean, {plural(days, 'day')}")
        else:
            for p in found:
                print(f"{p}: clean, {plural(days, 'day')}")
    for p, s in sorted(places.items()):
        if s["state"] == FOUND:
            print(f"{p}: {_entries(s['entries'])} on old ids"
                  + (f", {s['acls']:,} of them in ACLs" if s.get("acls") else "")
                  + ("" if s["complete"] else ", and PARTLY CHECKED"))
            for problem in s["problems"]:
                print(f"  PROBLEM: {problem}")
            for kind in names:
                ids = sorted(s[kind].items(), key=lambda pair: -pair[1])
                for old, count in ids[:SHOWN]:
                    new, name = names[kind][int(old)]
                    print(f"  {kind} {old} -> {new} ({name}): {count:,}")
                if len(ids) > SHOWN:
                    print(f"  and {plural(len(ids) - SHOWN, f'more {kind}')}: use --json to see the rest")
    for (word, why), found in sorted(reasons.items(), key=lambda r: len(r[1])):
        if len(found) == 1:
            print(f"{found[0][0]}: {word}, {found[0][1]}")
        else:
            print(f"{plural(len(found), 'place')}: {word}, {why}\n    {', '.join(p for p, _ in found)}")
    if any(p.startswith("volume ") and s["state"] == FOUND for p, s in places.items()) and words.level >= 0:
        print("a volume can look like this until its catalog knows about the change: scan it, or use --wait")
    good = sum(s["state"] == CLEAN for s in places.values())
    print(f"{good} of {plural(len(places), 'place')} clean")


def _look_back(args, config, asked=None):
    """What verify run remembered, for verify status and the report: how every place and every old id stands."""
    maps, days = _maps(args, config), config.verify_days
    key = history_key(maps, config)
    places = standing(config.records, key)
    looked_at = set(places)
    gone = {f"host {h}" for h in _left_out(config)} | set(getattr(args, "exclude_places", None) or ())
    places = {p: s for p, s in places.items() if p not in gone}
    names = {kind: {e.old: e.name for e in found if e.old != e.new} for kind, found in asked.items()} if asked else \
        {kind: {old: name for old, new, name in found if old != new} for kind, found in maps.items()}
    ids = ids_standing(config.records, key, [(kind, old) for kind in names for old in names[kind]],
                       leave_out=looked_at - set(places))
    never = {p for p, s in places.items() if s["state"] == NOT_KNOWN and not s["days"]}
    enough = {p for p, s in places.items() if s["days"] >= days and s["state"] != FOUND}
    return maps, places, names, ids, never, enough


def _left_out(config):
    return {h.removeprefix("!") for h in re.split(r"[,:\s]+", config.exclude_hosts or "") if h}


def _ids_json(names, ids):
    return {kind: {old: {"name": name, **ids[kind, old]} for old, name in found.items()}
            for kind, found in names.items()}


def verify_status(args, config):
    asked, days = _chosen(args, config) if args.users or args.groups else None, config.verify_days
    _, places, names, ids, never, enough = _look_back(args, config, asked)
    if not places:
        raise Stop(f"nothing remembered in {config.records} for these maps and skipped directories. Start with "
                   "verify run")
    good = all(s["days"] >= days for s in ids.values()) if asked else len(enough) == len(places)
    if args.json:
        print(json.dumps({"days": days, "enough": good, "places": places, "ids": _ids_json(names, ids)}, indent=2))
    else:
        _acls_not_checked(config, volumes=any(p.startswith("volume ") for p in places))
        if not asked:
            print("\n".join(_place_lines(places, enough, days)))
        print("\n".join(_clear_lines(ids, names, days, each=bool(asked))))
    if good:
        return OK
    if asked:
        never &= {p for s in ids.values() if s["days"] < days for p in s["places"]}
    return COULD_NOT_CHECK if never else FOUND_PROBLEMS


def _place_lines(places, enough, days, short=False):
    """short: only what is not clean for long enough yet, and many hosts that stand the same share a line."""
    lines, same = [], {}
    for p, s in sorted(places.items(), key=lambda x: (x[0] in enough, x[1]["days"], x[0])):
        if p in enough and (words.level < 0 or short and words.level < 1):
            continue
        what = {CLEAN: "clean", NOT_KNOWN: "NOT KNOWN last time, clean before that"}.get(
            s["state"], f"{_entries(s['entries'])} on old ids")
        clean = "" if s["state"] == FOUND else f", {plural(s['days'], 'day')}"
        if s["state"] == NOT_KNOWN and not s["days"]:
            what, clean = "NOT KNOWN, never found clean", ""
        look = time.strftime("%Y-%m-%d %H:%M", time.localtime(s["looked"]))
        if short and words.level < 1 and p.startswith("host ") and s["state"] != FOUND:
            same.setdefault(what + clean, []).append((p, look))
        else:
            lines.append(f"{p}: {what}{clean} (last look {look})")
    for text, found in same.items():
        if len(found) > 5:
            names = "" if text.startswith("clean") else ": " + " ".join(p.removeprefix("host ") for p, _ in found)
            lines.append(f"{plural(len(found), 'host')}: {text}{names}")
        else:
            lines += [f"{p}: {text} (last look {look})" for p, look in found]
    return [*lines, f"{len(enough)} of {plural(len(places), 'place')} clean on {plural(days, 'day')} or more"]


def _clear_lines(ids, names, days, each=False):
    """Which old ids are clear everywhere. Often one place holds up hundreds of them, and then they share a line."""
    lines, waiting = [], {}
    for (kind, old), s in ids.items():
        text = f"{kind} {old} ({names[kind][old]})"
        if s["days"] < days:
            waiting.setdefault((s["days"], tuple(s["places"])), []).append(text)
        elif each or words.level > 0:
            lines.append(f"{text}: clear, {plural(s['days'], 'day')}")
    for (count, places), found in sorted(waiting.items()) if each or words.level >= 0 else []:
        why = f"NOT CLEAR, {plural(count, 'day')}, because of {_some(places)}"
        if len(found) > 5 and not each and words.level < 1:
            lines.append(f"{plural(len(found), 'id')}: {why}")
        else:
            lines += [f"{text}: {why}" for text in found]
    return [*lines, " and ".join(f"{sum(ids[kind, old]['days'] >= days for old in found)} of "
                                 f"{plural(len(found), WORD[kind][:-1])}" for kind, found in names.items())
            + f" clear on {plural(days, 'day')} or more"]


def report(args, config):
    if not os.path.isdir(config.records):
        raise Stop(f"there is no directory {config.records}. Use --records to say where the other commands wrote "
                   "their records")
    maps, places, names, ids, never, enough = _look_back(args, config)
    runs, others, unreadable = read_runs(config.records, maps)
    left_out = {f"host {h}" for h in _left_out(config)} | set(args.exclude_places or ())
    since = {}                               # {place that a run changed, or could not finish: the files of those runs}
    for r in runs + [o for o in others if o["went_back"]] if places else ():
        for p in r["touched"]:
            if p not in left_out and (r["finished"] or r["started"]) > _last_look(places, p):
                since.setdefault(p, []).append(r["file"])
    good = bool(places) and len(enough) == len(places) and not since and not unreadable
    not_checked = _not_checked(maps, config)
    if args.json:
        print(json.dumps({"days": config.verify_days, "enough": good, "runs": runs, "other_runs": others,
                          "unreadable": unreadable, "changed_since_last_look": since,
                          "places": places, "ids": _ids_json(names, ids) if places else {},
                          "not_checked": not_checked}, indent=2))
    else:
        print("\n".join(_page(config, runs, others, unreadable, since, places, names, ids, enough, not_checked)))
    return OK if good else COULD_NOT_CHECK if never or since or unreadable or not places else FOUND_PROBLEMS


def _last_look(places, changed):
    """When verify run last got an answer for this place, or for a tree around it. Hosts by their short name, because
    a run without --hosts only knows what the host calls itself."""
    kind, name = changed.split(" ", 1)

    def covers(p):
        other = p.partition(" ")[2]
        if not p.startswith(kind + " "):
            return False
        if kind == "host":
            return other.split(".")[0] == name.split(".")[0]
        return other == name or kind == "tree" and name.startswith(other.rstrip("/") + "/")
    return max((s["known"] for p, s in places.items() if covers(p)), default=0)


def _headline(places, enough, since, days):
    """The answer in a sentence or two. What nobody could look at comes before "nothing was found"."""
    dirty = sum(s["state"] == FOUND for s in places.values())
    unknown = sum(s["state"] == NOT_KNOWN for s in places.values())
    total = plural(len(places), "place")
    if not places:
        return ("NOT KNOWN what is left: nobody has looked yet with these maps and skipped directories. Start with "
                "verify run.")
    if dirty:
        result = f"Not finished: {dirty} of {total} had entries on old ids the last time."
        if unknown:
            result += f" {unknown:,} could not be checked."
    elif since:
        return (f"NOT KNOWN for {_some(sorted(since))}: something was changed there, or a change did not finish, and "
                "nobody has looked since. Run verify run again.")
    elif len(enough) == len(places):
        result = f"Nothing is left on old ids, and every place was clean on {plural(days, 'day')} or more."
        if unknown:
            result += f" {unknown:,} of them could not be checked the last time."
    elif unknown:
        result = f"NOT KNOWN for {unknown:,} of {total}, which could not be checked the last time."
        if unknown < len(places):
            result += " Nothing was found in the rest."
    else:
        result = f"Nothing was found the last time, but not every place was clean on {plural(days, 'day')} yet."
    return result + (" Nobody has looked since the last change, so run verify run again." if since else "")


def _page(config, runs, others, unreadable, since, places, names, ids, enough, not_checked):
    """The lines of the report. It is Markdown, and good to read as it is."""
    days = config.verify_days
    result = _headline(places, enough, since, days)
    asked = " and ".join(plural(len(found), WORD[kind][:-1]) for kind, found in names.items())
    lines = ["# Changing to new ids", "", f"{time.strftime('%Y-%m-%d %H:%M')}, {asked} to change. From the records in "
             f"{os.path.abspath(config.records)}.", "", f"**{result}**", "", "## What was changed", ""]
    for action, what in (("chown", "{} changed in {}."), ("acl", "ACLs of {} changed in {}.")):
        found = [r for r in runs if r["what"].endswith(action) and (r["changed"] or not r["finished"])]
        if found:
            text = what.format(_entries(sum(r["changed"] for r in found)), plural(len(found), "run"))
            sure = all(r["finished"] for r in found)
            lines.append(text if sure else f"At least {text}")
        elif action == "chown":
            lines.append("Nothing was changed, going by these records.")
    lines += ["", *_run_lines(runs)] if runs else []
    if others:
        lines += ["", f"{plural(len(others), 'run')} with other ids than these maps, not counted above:", "",
                  *_run_lines(others, every=True)]
    if unreadable:
        lines += ["", *(f"- CAN'T READ {name}: {why}. It may have changed something" for name, why in unreadable.items())]
    if places:
        lines += ["", "## What is left", "", *(f"- {x}" for x in _place_lines(places, enough, days, short=True)),
                  *(f"- {x}" for x in _clear_lines(ids, names, days))]
    lines += ["", "## What this doesn't say", ""]
    lines += [f"- {WORD[kind]}: NOT CHECKED, {why}" for kind, why in not_checked.items()]
    if not config.verify_acls:
        lines.append("- ACLs: NOT CHECKED, unless you use --acls here and with verify run")
    elif any(p.startswith("volume ") for p in places):
        lines.append("- ACLs on volumes: NOT CHECKED, because idremap doesn't get them from Starfish")
    return [*lines, "- Containers, settings, quotas and backups are not in these records",
            "- Storage that nobody told verify run about is not in this report"]


def _run_lines(runs, every=False):
    lines, idle = [], 0
    for r in runs:
        states = list(r["states"].values())
        if not every and not r["changed"] and r["finished"] and set(states) <= {DONE} and words.level < 1:
            idle += 1
            continue
        kind = {"local": "host", "sf": "volume", "tree": "directory"}[r["what"].split()[0]]
        where = r["where"]
        if kind == "directory":
            text = _some(where) + (f" on {r['on']}" if r["on"] else "")
        elif kind == "volume":
            text = f"volume{'' if len(where) == 1 else 's'} {_some(where)}" if where else "nothing to do"
        else:
            text = where[0] if len(where) == 1 else plural(len(where), "host")
        facts = [f"{'' if r['finished'] else 'at least '}{r['changed']:,} changed"]
        if not r["finished"]:
            facts.append("NOT FINISHED")
        elif len(set(states)) < 2:
            facts += states[:1] or [DONE]
        else:
            many = {"host": "hosts", "volume": "volumes", "directory": "directories"}[kind]
            facts.append(f"{states.count(DONE)} of {len(states)} {many} done")
        if r["too_new"]:
            facts.append(plural(r["too_new"], "left because of its age", "left because of their age"))
        if r["lost"]:
            facts.append(f"{r['lost']:,} lost setuid, setgid or capabilities")
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["started"]))
        lines.append(f"- {when}, {r['what']}, {text}: {', '.join(facts)}")
        if words.level > 0 and len(states) > 1:
            for state in sorted(set(states) - {DONE}):
                lines.append(f"  - {state}: {' '.join(p for p, x in r['states'].items() if x == state)}")
    if idle:
        lines.append(f"- {plural(idle, 'more run')} found nothing to change")
    return lines


def verify_paths(args, config):
    maps = _maps(args, config)
    r = look_at_paths(args.list, {kind: {old for old, new, _ in found if old != new} for kind, found in maps.items()},
                      local=args.local)
    complete = not r["errors"] and not r["not_there"]
    not_checked = _not_checked(maps, config)
    if args.json:
        print(json.dumps({"complete": complete, **r, "not_checked": not_checked}, indent=2))
    else:
        for kind, why in not_checked.items():
            print(f"{WORD[kind]}: NOT CHECKED, {why}")
        for e in r["examples"]:
            print(f"on an old id: {words.one_line(e['path'])} (uid {e['uid']}, gid {e['gid']})")
        if r["on_old_ids"] > len(r["examples"]):
            print(f"and {r['on_old_ids'] - len(r['examples']):,} more")
        for why, (count, example) in r["errors"].items():
            print(f"PROBLEM: can't look at {plural(count, 'path')}: {why}, for example "
                  + words.one_line(example))
        for start in r["not_there"]:
            print(f"PROBLEM: none of the paths in {words.one_line(start)} is there. Is it mounted here?")
        print(f"{r['looked_at']:,} of {plural(r['paths'], 'path')} looked at, {r['on_old_ids']:,} on old ids"
              + (f", {plural(r['gone'], 'is', 'are')} gone, such as {words.one_line(r['gone_examples'][0])}" if r["gone"] else ""))
    if not complete:
        return COULD_NOT_CHECK
    return FOUND_PROBLEMS if r["on_old_ids"] else OK


def _exit_status(summaries, applied):
    if not all(s["complete"] for s in summaries):
        return COULD_NOT_CHECK
    left = sum(s["too_new"] + (0 if applied else s["entries"]) for s in summaries)
    return FOUND_PROBLEMS if left else OK


def _skip_hosts(skips, hosts, config):
    """Stop if a skip such as web1:/dir is for a host that nobody knows, or the directory would be changed without a
    word. A settings file can have skips for hosts that aren't in this run, so ask Ansible for all it knows."""
    def strangers(names):
        return [s for s in skips or [] if not skips_for([s], names)]
    unknown = strangers(hosts or [os.uname().nodename])
    if unknown and hosts and config.via != "ssh":
        unknown = strangers([*hosts, *matching("all", config, exclude=False)])
    if unknown:
        raise Stop(f"{', '.join(unknown)} should be skipped, and {'no host of this run' if hosts else 'this host does not'}"
                   f"{' has' if hosts else ' have'} that name. Is the name misspelled? Correct or remove it")


def _look_for_skips(hosts, job, config):
    """Before the first change: is there a directory to skip that no host has? Also ask the hosts that are done already,
    because it can be one of theirs. Returns what they said."""
    if config.become == "ask":
        ask_once()
    progress("looking for the directories to skip first")
    results = _scan_hosts(hosts, {**job, "only_skips": True, "apply": False, "list": False}, config, None, None)
    if not any(s["host"] and not s["error"] for s in results.values()):
        raise Stop("nothing was changed: none of the hosts could say whether it has the directories to skip. "
                   + "; ".join(sorted(f"{h}: {s['error'] or 'no answer'}" for h, s in results.items())))
    _typos(results)
    typos = sorted({n["path"] for s in results.values() for n in s["not_walked"] if n["problem"]})
    if typos:
        silent = sorted(h for h, s in results.items() if s["host"] is None)
        raise Stop(f"nothing was changed: {', '.join(typos)} should be skipped and doesn't exist. Is it a typo? Correct "
                   "or remove it. If only one host has it, write HOST:DIR"
                   + (f". No answer from {' '.join(silent)}" if silent else ""))
    return results


def _typos(results, first=None):
    """A directory to skip that only some hosts have is normal. If no host has it, it is probably misspelled, and the one
    that was meant was not left out. `first` is what hosts said before the run, also ones that are not in it."""
    answers = [s for s in results.values() if s["host"]]
    # A host that broke off may not have come to this, so it doesn't count as one that has the directory.
    nowhere = [{n["path"] for n in s["not_walked"] if n["why"] == NO_SUCH_SKIP}
               for s in [*answers, *(first or {}).values()] if s["host"] and not s.get("error")]
    for path in set.intersection(*nowhere) if nowhere else ():
        for s in answers:
            s["complete"] = False
            for n in s["not_walked"]:
                n["problem"] |= n["path"] == path and n["why"] == NO_SUCH_SKIP


def _lister(out, host):
    def put(e):
        # What a host says must not be able to add files of another one to the list.
        if not e["path"].startswith("/") or "\0" in e["path"]:
            raise ValueError(f"not a full path: {e['path']!r}")
        out.write(os.fsencode(host + e["path"]) + b"\0")
    return put if out else None


def _scan_hosts(hosts, job, config, out, record, script=WALKER, add_up=summarize, name_host=True):
    """{host: summary}. Says on stderr how far it is, and writes each host to the record as soon as it is done."""
    results = {}
    progress(f"{plural(len(hosts), 'host')}: {' '.join(hosts)}")

    def on_done(host, path):
        s = results[host] = read_result(path, _lister(out, host + ":" if name_host else ""), add_up)
        if record:
            _write_line(record, {"host": host, "result": s})
        progress(f"  {len(results)} of {len(hosts)}: {host} {_state(s, job.get('apply'))}")

    with nullcontext(os.path.splitext(record.name)[0] + ".hosts") if record else TemporaryDirectory() as folder:
        run(hosts, job, config, folder if record else os.path.join(folder, "hosts"), on_done, script)
    return results


def _report_hosts(results, before, not_checked, entries, args, record, seconds):
    summaries = results.values()
    complete = sum(s["complete"] for s in summaries)
    if args.json:
        out = {"complete": complete == len(results), "hosts": results, "done_before": before,
               "not_checked": not_checked}
        print(json.dumps(out, indent=2))
        return _exit_status(summaries, args.apply)

    for kind, why in not_checked.items():
        print(f"{WORD[kind]}: NOT CHECKED, {why}")
    if args.acl and words.level >= 0:
        print("only the ids inside ACLs, owners are not looked at (that is chown)")
    silent = {h: s for h, s in results.items() if s["host"] is None and s["error"] and words.level < 1}
    for host, s in sorted(results.items()):
        if host in silent:
            continue
        if words.level > 0:
            _print_scan(s, {}, entries, args.apply, host)
        elif words.level == 0 or not s["complete"]:
            _print_host(host, s, args.apply)
    if words.level == 0:
        print(*_skipped(results), sep="\n", end="\n" if _skipped(results) else "")
    for line in _silent(silent, args.apply):
        print(line)
    if before:
        print(f"{plural(len(before), 'host')} done in earlier runs and left out")
    print(f"{complete} of {plural(len(results), 'host')} {'done' if args.apply else 'checked'}, "
          f"{_entries(sum(s['entries'] for s in summaries))} on old ids"
          + (f", {sum(s['changed'] for s in summaries):,} changed" if args.apply else ""))
    slow = sorted((h for h, s in results.items() if s["seconds"] is not None), key=lambda h: -results[h]["seconds"])
    if words.level >= 0:
        print(f"took {_time(seconds)}" + (". Slowest: " + ", ".join(f"{h} {_time(results[h]['seconds'])}"
                                                                    for h in slow[:5]) if slow else ""))
    if complete < len(results):
        _print_unfinished(results, args.apply)
        if args.apply:
            print("run this again with --unfinished to do only the hosts that are not done")
    if record:
        print(f"record: {record.name}")
    return _exit_status(summaries, args.apply)


def _state(s, applied):
    """How it went on one host, in a word or two."""
    word = "done" if applied else "checked"
    return word if s["complete"] else f"{'NOT' if s['host'] is None else 'PARTLY'} {word.upper()}"


def _print_unfinished(results, applied):
    names = {}
    for host, s in sorted(results.items()):
        names.setdefault(_state(s, applied), []).append(host)
    for state in sorted(n for n in names if n.isupper()):
        print(f"{state}: {' '.join(names[state])}")


def _silent(results, applied):
    """Hosts that never ran the scan. Half of them can be down, so those with the same reason share one line."""
    reasons = {}
    for host, s in sorted(results.items()):
        why = re.sub(rf"(?<![\w.-]){re.escape(host)}(?![\w-])", "HOST", s["error"])
        reasons.setdefault(why, []).append(host)
    lines = []
    for why, hosts in sorted(reasons.items(), key=lambda r: len(r[1])):
        if len(hosts) == 1:
            lines.append(f"{hosts[0]}: {_state(results[hosts[0]], applied)}, {results[hosts[0]]['error']}")
        else:
            lines += [f"{plural(len(hosts), 'host')}: {_state(results[hosts[0]], applied)}, {why}", "    " + " ".join(hosts)]
    return lines


def _skipped(results):
    """One line for each directory that was left out, however many hosts have it. What is inside it goes without
    saying, except a disk that is missing: that always gets a line with the names of its hosts."""
    asked, where = "skipped as asked", {}
    for host, s in sorted(results.items()):
        paths = {n["path"]: n["why"] for n in s["not_walked"] if n["why"].endswith(asked)}
        for path, why in paths.items():
            if why != asked or not any(path.startswith(outer.rstrip("/") + "/") for outer in paths if outer != path):
                where.setdefault((path, why), []).append(host)
    return [f"{path}: not walked, {why} on "
            f"{', '.join(hosts) if why != asked or len(hosts) < 4 else plural(len(hosts), 'host')}"
            for (path, why), hosts in sorted(where.items())]


def _print_host(host, s, applied):
    facts = [_state(s, applied)]
    if s["error"]:
        facts.append(s["error"])
    if s["host"]:
        facts.append(f"{_entries(sum(w['entries'] for w in s['walked']))} looked at")
        facts.append(f"{s['entries']:,} on old ids" + (f", {s['changed']:,} changed" if applied else ""))
        if s["joined"]:
            facts.append(f"{s['joined']:,} had the new id too")
        if s["too_new"]:
            facts.append(plural(s["too_new"], "more left because of its age", "more left because of their age"))
        if not s["root"]:
            facts.append("NOT running as root")
    print(f"{host}: {', '.join(facts)}")
    for i in s["ignored"]:
        print(f"    {i['kind']} {i['old']} ({i['name']}) left alone: {i['why']}"
              f"{', ' + i['local'] if i['local'] else ''}")
    for w in s["walked"]:
        if w["status"] != "complete":
            print(f"    {w['path']}: {w['status']}")
            for example in w["error_examples"][:3]:
                print(f"      error: {example}")
    for n in s["not_walked"]:
        if n["problem"]:
            print(f"    {n['path']}: not walked, {n['why']}")
    for w in s["walked"]:
        for note in _notes(w):
            print(f"    {note}")
    if s["not_restored"]:
        print(f"    {len(s['not_restored']):,} changed but lost setuid, setgid or capabilities: see the record")


HOST_DISK_HINT = "this is on the disk of the host itself. Is the shared storage mounted?"


def _notes(w):
    """What is no error, but good to know before or after a change."""
    notes = []
    if w["match"].get("special"):
        notes.append(f"{plural(w['match']['special'], 'file runs', 'files run')} as the owner or group (setuid, setgid), "
                     "and will run as the new one. Look at them first: " + ", ".join(w["match"]["special_examples"]))
    if w.get("vanished_folders"):
        notes.append(f"{plural(w['vanished_folders'], 'directory', 'directories')} went away during the walk. If they were "
                     "renamed, the next run finds them")
    if w.get("host_disk"):
        notes.append(HOST_DISK_HINT)
    return notes


def _now():
    return datetime.now(timezone.utc).isoformat()


def _record(folder, what):
    os.makedirs(folder, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    return open(os.path.join(folder, f"{stamp}-{os.uname().nodename}-{what}.jsonl"), "x")


def _write_line(file, data):
    file.write(json.dumps(data) + "\n")
    file.flush()
    os.fsync(file.fileno())


def _print_scan(s, not_checked, entries, applied, host="this host"):
    quiet = words.level < 0
    how = "running as root" if s["root"] else "NOT running as root, may miss files"
    if not (quiet and s["complete"]):
        print(f"{s['host']}: {how}" if s["host"] else f"{host}: the scan did not start")
    for kind, why in not_checked.items():
        print(f"  {WORD[kind]}: NOT CHECKED, {why}")
    if s["acl"] and not quiet:
        print("  only the ids inside ACLs, owners are not looked at (that is chown)")
    for i in s["ignored"]:
        if quiet and not i["problem"]:
            continue
        print(f"  {'PROBLEM: ' if i['problem'] else ''}{i['kind']} {i['old']} ({i['name']}) left alone: {i['why']}"
              f"{', ' + i['local'] if i['local'] else ''}")
    for w in s["walked"]:
        if quiet and w["status"] == "complete":
            continue
        storage = w["kind"] if w["kind"] == "network" else f"{w['kind']} disk"
        print(f"  {w['path']}: {w['status']}, {_entries(w['entries'])} looked at, {w['match']['entries']:,} on old ids "
              f"({w['seconds']}s, {plural(w['jobs'], 'worker')}, {storage} {', '.join(w['disks'])})")
        for example in w["error_examples"]:
            print(f"    error: {example}")
        if w["errors"] > len(w["error_examples"]):
            print(f"    and {w['errors'] - len(w['error_examples']):,} more")
        for note in _notes(w):
            print(f"    {note}")
    for n in s["not_walked"]:
        if quiet and not n["problem"]:
            continue
        print(f"  {'PROBLEM: ' if n['problem'] else ''}{n['path']}: not walked, {n['why']}")
    if s["error"]:
        print(f"  PROBLEM: {s['error']}")

    if not quiet:
        _print_ids(s, entries)

    if s["not_restored"]:
        print(f"  PROBLEM: {len(s['not_restored']):,} changed but lost setuid, setgid or capabilities. The record "
              "has each path and what it had")
    if s["joined"]:
        print(f"{plural(s['joined'], 'entry', 'entries')} had the new id too, {'and it got' if applied else 'which gets'} "
              "the rights of both")
    if applied and s["entries"]:
        print(f"{s['changed']:,} changed, of {_entries(s['entries'])} on old ids (a file with several names counts "
              "as one change)")
    elif s["entries"]:
        print(f"{_entries(s['entries'])} would change ({'at least ' if s['links_not_compared'] else ''}"
              f"{s['inodes']:,} without counting hard links twice)")
    if s["too_new"]:
        print(f"{plural(s['too_new'], 'more is', 'more are')} on old ids but too new or too old for the age you "
              "asked for")
    if not s["complete"]:
        print(f"{_state(s, applied)}: there may be more. See the problems above")
    elif not s["entries"] and not s["too_new"]:
        print("no ACL has an old id" if s["acl"] else "nothing on the old ids")


def _print_ids(s, entries):
    for kind, known in entries.items():
        by_old = {e.old: e for e in known}
        found = sorted(s[kind].items(), key=lambda pair: -pair[1])
        for old, count in found[:SHOWN]:
            e = by_old[int(old)]
            print(f"  {kind} {old} -> {e.new} ({e.name}): {count:,}")
        if len(found) > SHOWN:
            print(f"  and {plural(len(found) - SHOWN, f'more {kind}')}: use --json to see the rest")
