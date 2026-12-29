# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Settings. A command line flag beats an IDREMAP_* environment variable, which beats the config file.

Nothing has a built-in path. A misspelled or badly typed setting is an error, never ignored.
"""
import os
import re
import tomllib
from dataclasses import dataclass, fields

from .ids import IdSet
from .maps import DEFAULT_VALID, NONE


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    uid_map: str | None = None
    gid_map: str | None = None
    allow_merge: bool = False
    valid_old_uids: IdSet = DEFAULT_VALID
    valid_new_uids: IdSet = DEFAULT_VALID
    valid_old_gids: IdSet = DEFAULT_VALID
    valid_new_gids: IdSet = DEFAULT_VALID
    protected_uids: IdSet = NONE
    protected_gids: IdSet = NONE
    service: str | None = None
    skip: list | None = None
    skip_missing_disks: bool = False
    records: str = "idremap-records"
    jobs: int | None = None                  # None: decided on the host that is scanned
    disk_jobs: int | None = None
    max_disks: int | None = None
    timeout: int = 3600
    nice: int = 19
    tree_jobs: int | None = None             # None: 16 on a network filesystem
    tree_timeout: int | None = None          # None: no limit, a big tree takes hours
    tree_skip: list | None = None
    snapshot_dirs: tuple | list = (".snapshot", ".zfs")
    via: str = "ansible"
    inventory: str | None = None
    exclude_hosts: str | None = None
    forks: int = 30
    connect_timeout: int = 10
    python: str = "/usr/bin/python3"
    become: str = "ask"
    sf_command: str = "sf"
    sf_host: str | None = None
    sf_via: str = "ssh"
    volumes: list | None = None
    volume_skip: list | None = None
    max_catalog_age: int = 8                 # days. Leaves room for a weekly full scan
    max_backlog: int = 10_000                # changes that the accelerator saw and the catalog doesn't have yet
    queries: int = 8
    agent_dir: str | None = None
    agent_hosts: str | None = None
    workers_per_agent: int | None = None     # None: what Starfish is set up with
    volume_workers: list | None = None
    batch_size: int = 5000
    poll: int = 30
    verify_starfish: bool = False
    verify_hosts: str | None = None
    verify_trees: list | None = None
    verify_tree_host: str | None = None
    verify_local_trees: list | None = None   # these are on the disk that the host starts from, and that's fine
    verify_acls: bool = False
    verify_days: int = 7
    container_files: list | None = None


PATHS = ("uid_map", "gid_map", "records", "inventory")
TUNING = {"jobs": (1, None), "disk_jobs": (1, None), "max_disks": (1, None), "timeout": (1, None), "nice": (0, 19)}
NUMBERS = {**TUNING, "tree_jobs": (1, None), "tree_timeout": (1, None), "forks": (1, None),
           "connect_timeout": (1, None), "max_catalog_age": (1, None), "max_backlog": (0, None),
           "queries": (1, None), "workers_per_agent": (1, None), "batch_size": (1, None), "poll": (1, None),
           "verify_days": (1, None)}
LISTS = {"skip": "directories", "tree_skip": "directories", "snapshot_dirs": "directory names",
         "volumes": "volumes", "volume_skip": "VOLUME:DIR", "volume_workers": "VOLUME=N", "verify_trees": "directories",
         "verify_local_trees": "directories",         "container_files": "directories"}
ID_SETS = ("valid_old_uids", "valid_new_uids", "valid_old_gids", "valid_new_gids", "protected_uids",
           "protected_gids")
SWITCHES = ("allow_merge", "skip_missing_disks", "verify_starfish", "verify_acls")
YES_NO = {"1": True, "true": True, "yes": True, "0": False, "false": False, "no": False}


def load_config(flags, env):
    """flags: {setting: value}, where None means not given. env: usually os.environ."""
    names = [f.name for f in fields(Config)]
    values = {}
    path = flags.get("config") or env.get("IDREMAP_CONFIG")
    if path:
        values.update(_read_file(path, names))
    never = [values["exclude_hosts"]] if "exclude_hosts" in values else []
    for name in names:
        variable = "IDREMAP_" + name.upper()
        if variable in env:
            values[name] = _check(name, _from_text(name, env[variable], variable), variable)
            never += [values[name]] if name == "exclude_hosts" else []
        if flags.get(name) is not None:
            values[name] = _check(name, flags[name], "--" + name.replace("_", "-"))
            never += [values[name]] if name == "exclude_hosts" else []
    if never:                # the only setting that adds up: leaving out one more host must not let the others in
        values["exclude_hosts"] = ",".join(never)
    return Config(**values)


def _read_file(path, names):
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, ValueError) as e:
        raise ConfigError(f"can't read the config file {path}: {e}") from None
    unknown = sorted(set(data) - set(names))
    if unknown:
        raise ConfigError(f"{path}: unknown setting {', '.join(unknown)}. Known: {', '.join(names)}")
    for name, value in data.items():
        data[name] = _check(name, value, f"{path}: {name}")
        folder = os.path.dirname(os.path.abspath(path))
        if name in PATHS:
            data[name] = os.path.join(folder, value)
        elif name in ("skip", "tree_skip", "verify_trees", "verify_local_trees", "container_files"):
            data[name] = [v if re.match(r"[^/:]+:/", v) else os.path.join(folder, v) for v in value]
    return data


def _from_text(name, text, where):
    """The environment holds only text, so turn it into what the setting needs."""
    if name in SWITCHES:
        if text.lower() not in YES_NO:
            raise ConfigError(f"{where}: expected true or false, not {text!r}")
        return YES_NO[text.lower()]
    if name in NUMBERS and text.isdecimal():
        return int(text)
    return [part.strip() for part in text.split(",")] if name in LISTS else text


def _check(name, value, where):
    """Return the value ready to use, or raise ConfigError."""
    if name in SWITCHES:
        if type(value) is not bool:
            raise ConfigError(f"{where}: expected true or false, not {value!r}")
        return value
    if name in NUMBERS:
        low, high = NUMBERS[name]
        if type(value) is not int or value < low or (high is not None and value > high):
            wanted = f"from {low} to {high}" if high is not None else f"of at least {low}"
            raise ConfigError(f"{where}: expected a whole number {wanted}, not {value!r}")
        return value
    if name in LISTS:
        if type(value) is not list or not all(type(v) is str and v.strip() for v in value):
            raise ConfigError(f"{where}: expected a list of {LISTS[name]}, not {value!r}")
        for v in value if name == "volume_workers" else []:
            if not re.fullmatch(r".+=[1-9][0-9]*", v):
                raise ConfigError(f"{where}: expected VOLUME=N, such as data=4, not {v!r}")
        return value
    if type(value) is not str or not value.strip():
        raise ConfigError(f"{where}: expected text that isn't empty, not {value!r}")
    if name == "become" and not re.fullmatch(r"ask|nopassword|no|env:[A-Za-z_][A-Za-z0-9_]*", value):
        raise ConfigError(f"{where}: expected ask, nopassword, no or env:VARIABLE, not {value!r}")
    if name == "sf_host" and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", value):
        raise ConfigError(f"{where}: expected a host name, not {value!r}")
    if name == "agent_dir" and (not re.fullmatch(r"(/[A-Za-z0-9._-]+)+/?", value) or ".." in value.split("/")):
        # It becomes part of the command line of a job, which Starfish takes apart itself.
        raise ConfigError(f"{where}: expected a full path of letters, digits, dots, - and _, not {value!r}")
    if name in ("via", "sf_via") and value not in ("ssh", "ansible"):
        raise ConfigError(f"{where}: expected ssh or ansible, not {value!r}")
    if name in ID_SETS:
        try:
            return IdSet(value)
        except ValueError as e:
            raise ConfigError(f"{where}: {e}") from None
    return value
