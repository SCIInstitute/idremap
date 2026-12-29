# Settings and output

## Where to run each command

Everything can start from one admin host:

| Command | Runs on | To start it from an admin host |
|---|---|---|
| `map check` | any host with the maps | |
| `map verify`, `map bridge` | the host whose accounts you want to check | run it there |
| `local chown`, `local acl` | the host with the disks, as root | `--hosts` |
| `tree chown`, `tree acl` | a host that mounts the storage without root squash, as root | `--host` |
| `sf chown` | the Starfish server, or any host that can reach it | `--sf-host`, and `--agent-hosts` or a shared `--agent-dir` |
| `container check` | the host with the containers, as root | `--hosts` |
| `verify run` | the admin host | `sf_host` in the settings, `--hosts`, `--tree-host` |
| `verify status`, `report` | any host with the maps and the records | |
| `verify paths` | a host that mounts the storage without root squash, as root | run it there |

## Output and exit status

Results go to stdout. Progress, warnings and errors go to stderr.

| Flag | What it does |
|---|---|
| `-q`, `--quiet` | only problems and totals, for cron jobs and scripts |
| `-v`, `--verbose` | also every disk, id and job of each host or volume, and the Ansible and Starfish commands it runs |
| `--json` | everything, for other programs. `-q` and `-v` don't change it |

| Exit status | Meaning |
|---|---|
| 0 | All good: nothing is on an old id, or everything was changed |
| 1 | It worked, and found something: files on old ids, or problems in a map |
| 2 | Not known: it could not check everything, something failed, or the command was wrong. Never take this for "clean" |
| 130 | Interrupted with Ctrl-C before there was anything to report |

After Ctrl-C, `kill` or a lost connection during a scan or change of this
host's files, the workers finish the directory they are in, so no file is
left half done. The run then reports what it did until then, with status 2.

## Settings

A flag beats an environment variable (`IDREMAP_UID_MAP`), which beats the
config file (`--config` or `IDREMAP_CONFIG`). See
[`examples/idremap.toml`](../examples/idremap.toml).

What a site sets once can go in the config file: the maps, the allowed ids,
`skip`, `records`, and the tuning (`jobs`, `disk_jobs`, `max_disks`,
`timeout`, `nice`). For trees that is `tree_jobs`, `tree_timeout`,
`tree_skip` and `snapshot_dirs`. So can `inventory`, `exclude_hosts`,
`forks`, `connect_timeout`, `python` and `become`, and for Starfish
`sf_host`, `sf_via`, `sf_command`, `volumes`, `volume_skip` (`--skip` of
`sf chown`), `max_catalog_age`, `max_backlog`, `queries`, `agent_dir`,
`agent_hosts`, `workers_per_agent`, `volume_workers`, `batch_size` and
`poll`.

What narrows a single run is only a flag, so that a forgotten line in a file
can't quietly leave files out: `--hosts`, `--roots`, `--users`, `--groups`,
`--mtime`, `--atime`. Directories left out by `skip` are named in the output
of every scan that would have reached them.
