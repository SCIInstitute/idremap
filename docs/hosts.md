# Files on a host's own disks

```
idremap local chown --dry-run --uid-map uids.csv --gid-map gids.csv
```

This counts the files, directories and links on old ids. It changes nothing.
Run it as root, or it can't look into other people's directories.

- It walks every local filesystem and names the mounts it left out, such as
  network filesystems, container storage and images. `--roots DIR ...` walks
  only those directories, and `--skip DIR ...` leaves some out. One that
  doesn't exist is a problem, because it may be a typo, and then nothing is
  changed. With `--hosts` it is a problem if no host has it. A dry run says
  so at the end, and `--apply` asks all hosts before it changes anything.
- Container storage is left out under every path it can be seen at. idremap
  knows the usual places of Docker, Podman, containerd, Kubernetes, LXC, LXD
  and Incus, reads the settings of the first three, and looks at what runs.
  Give any other place to `--skip`.
- Files in memory (`tmpfs`, such as `/dev/shm`) are not checked. They are
  gone after a restart.
- A local filesystem that is in `/etc/fstab` but not mounted counts as a
  problem (exit status 2), because its disk may have died and its files
  can't be checked. Use `--skip` for one you know about, or
  `--skip-missing-disks` for all of them. They are still named, but new ones
  no longer stand out. A missing disk you name in `--roots` is never
  skipped. `noauto` entries are only mentioned, unless they should hold a
  directory in `--roots`.
- A btrfs subvolume that isn't mounted by itself, such as
  `/var/lib/machines` or a snapshot, is not walked and counts as a problem.
  Give it to `--roots` in a run of its own, and to `--skip` in the normal
  one. We only tested this with a pretend one.
- Several workers share each filesystem. SSDs and virtual disks get one
  worker for each core, from 8 to 32 (`--jobs`). Spinning disks and ones of
  unknown kind, such as ZFS pools, get 4 (`--disk-jobs`). Up to 8 disks are
  walked at the same time (`--max-disks`), but filesystems on the same disk
  take turns, also behind LVM or RAID. The output says what kind of disk it
  found and how many workers it used.
- `--mtime +90d` counts only entries last changed more than 90 days ago. The
  rest are still mentioned. Directories are always among the rest: one can
  look old while people work in it every day, and with a new owner they
  could not get in any more. Change those in a run without an age.
- `--list-files FILE` writes every matching path to a new file, each ending
  in a zero byte because names can contain newlines.
- An id that belongs to a different, local account on that host is left
  alone and reported. So is one [in a range for
  containers](maps.md#choosing-new-ids).
- It names the files that run as their owner or group (setuid, setgid). They
  do that for the new one too, so look at them before you change them:
  anybody who had the old id could have made one.

It exits with 0 if nothing is on an old id, 1 if it found some, and 2 if it
could not check everything. That is never reported as "nothing found".

Use `--apply` instead of `--dry-run` to change them. It selects entries in
the same way, and:

- changes a symbolic link itself, never what it points to
- puts back setuid, setgid and file capabilities, which Linux clears when a
  file changes owner. Anything it could not put back is reported
- writes a record of each run in `idremap-records` (or `--records DIR`), and
  refuses to start if it can't
- changes a file with several names once, so the number can be lower than in
  the dry run. See [Hard links](lessons.md#hard-links)
- can be run again: entries already on their new id are left alone

It exits with 0 if everything was changed, 1 if some were left because of
their age, and 2 if something failed. Prove that a host is clear with a
separate `--dry-run` afterwards.

## Many hosts at once

With `--hosts`, the same command runs on other hosts, through Ansible or
over plain ssh. Ansible is the default, and you need it only on the host you
start from:

```
idremap local chown --dry-run --config idremap.toml \
    --hosts 'servers:desktops'
```

- There is no default for `--hosts`. List the hosts and groups that must
  never be touched in `exclude_hosts` in the config file, such as Windows
  machines. A name in either one that Ansible doesn't know stops the run,
  because a misspelled group would otherwise not be left out.
- To leave out a few hosts that are down, use Ansible's own syntax,
  `--hosts 'servers,!web3,!web7'`, or `--exclude-hosts web3,web7`, which
  adds to the list in the config file. Keep the single quotes, because `!`
  means something to some shells. A host that is left out is not in the
  totals either, so remember to do it later.
- **Hosts that are down, or work in batches:** run the same command again
  with `--unfinished`. It leaves out every host that is done, which means
  that a complete run as root left nothing on an old id. So keep going with
  `--hosts servers --apply --unfinished` until it says there is nothing to
  do, or do one group at a time. Hosts that did not answer last time start
  last, so they don't hold up the others. This is kept in `host-status.json`
  in the `--records` directory, so use the same one each time, with the same
  account. Other maps, `--skip`, `--roots` or ages start from the beginning.
  Finish with a `--dry-run` without `--unfinished`, because files on old ids
  may have come back.
- **A host is clean only if its own scan finished and said so.**
  Unreachable, a wrong sudo password, no Python and no answer all count as
  `NOT CHECKED`, and a scan that left something out as `PARTLY CHECKED`. The
  last lines count the hosts and name the ones to run again.
- It asks for your sudo password. `--become nopassword` is for sites that
  don't need one, `--become no` for logging in as root, and
  `--become env:NAME` reads it from an environment variable, so it is never
  in a file.
- `--skip web1:/dir` leaves a directory out on one host only. If nobody
  knows a host with that name, nothing is started: Ansible is asked for its
  whole inventory, and with `--via ssh` it has to be one of `--hosts`.
  Without `--hosts` it has to be this host, also if the skip is in a
  settings file that several hosts share.
- With `--apply` and `--skip`, it first asks all hosts whether they have the
  directories to skip. If no host has one of them, it is probably a typo,
  and nothing is changed anywhere.
- `--forks` sets how many hosts run at the same time (30), and
  `--connect-timeout` how long to wait for one (10 seconds).
- **The slowest hosts start first**, because one that starts last holds up
  the whole run. How long each host took is kept in `host-seconds.json` in
  the `--records` directory, also after a dry run. A host without a time
  there goes first. Runs with `--roots` don't count.
- With `--apply`, the record has the result of every host, and the raw
  answers are kept next to it.
- Your own `ansible.cfg` stays in charge of how to connect. If home
  directories are on a mount with root squash, root can't read what Ansible
  copies there. The simplest way out is `--via ssh`, which copies nothing.
  Or set `ANSIBLE_REMOTE_TMP` to a local directory that root made
  beforehand, that belongs to you with mode 0700, and that is in a directory
  where only root can write. **Don't use one in `/tmp` or `/var/tmp`:**
  another user could make it first, and change the script that root runs.
  The same helps if Ansible can't use its temp folder on a host, which
  happens when an earlier run as root left it behind.
- Ubuntu 26.04 comes with a new `sudo` (sudo-rs). ansible-core 2.21.5 does
  not recognize its password prompt, 2.21.6 and 2.22 do. With an older one,
  run those hosts by themselves with `ANSIBLE_BECOME_EXE=sudo.ws` set, the
  classic sudo. A site that already logs in as root, or whose `sudo` needs
  no password, doesn't have this problem.

### Without Ansible

`--via ssh` (or `via = "ssh"` in the settings) uses only `ssh`, and
everything else stays the same:

```
idremap local chown --dry-run --config idremap.toml --via ssh \
    --hosts '@servers.txt,!web3'
```

- `--hosts` and `--exclude-hosts` take host names and `@FILE`, a file with a
  name on each line (`#` starts a comment). There are no patterns or groups.
  A name in `exclude_hosts` that isn't in the list gives a warning, because
  it could be a group that only Ansible knows, and then its hosts are not
  left out. Host names from a `@FILE` there give no warning.
- You need a key that logs in without a question, and hosts whose keys `ssh`
  knows already. User names, ports and jump hosts come from your
  `~/.ssh/config`.
- `--become` works in the same way. The password goes to `sudo` through the
  connection, never on a command line. A wrong one is tried once on each
  host.
- Nothing is copied to the host, so there is no temp folder to go wrong.

### Without Ansible or ssh

Leave out `--hosts`, and idremap works on the host it runs on. So anything
that can copy a folder and run a command can use it: copy this folder and
your id maps to each host and run the same command there as root. `--json`
and the exit status tell your tool how it went. The code is open too, if you
want to add another way to reach hosts.

### On the hosts

The hosts need Python 3.9 or newer. If `/usr/bin/python3` is older, as on
RHEL 8 and its relatives, install a newer one next to it and name it with
`--python /usr/bin/python3.12`. That one path is used on all hosts of a run.
