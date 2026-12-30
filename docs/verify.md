# Checking afterwards, and for a while

```
idremap verify run --config idremap.toml
idremap verify status --config idremap.toml
idremap verify status --config idremap.toml --groups lab
```

`verify run` looks for old ids everywhere in one go, with the same code as
the dry runs. It changes nothing on them. Say where to look with
`--starfish`, `--hosts PATTERN` and `--trees DIR ...` (`--tree-host HOST`
for a host without root squash), or once in the settings with
`verify_starfish`, `verify_hosts`, `verify_trees` and `verify_tree_host`.
Places on the command line replace the ones in the settings.

A tree on the disk that the host starts from is `NOT CHECKED`, because
usually that means that the shared storage isn't mounted. If it really
belongs there, name it with `--local-trees` or `verify_local_trees` as well.

Right after a change, another host can still show the old owners or ACLs of
shared storage from its NFS cache. If `--trees` finds something that you
just changed, look again some minutes later. See [Changing owners by
hand](lessons.md#changing-owners-by-hand).

**One clean look is not the end.** A restored backup, a forgotten program or
an old login can make files on old ids days later. So every run is
remembered in `verify.jsonl` in the records directory. Run it daily, for
example from cron with `-q`, and don't delete old groups or accounts until
`verify status` is happy. It wants 7 clean days, or what you set with
`--days N` or `verify_days`.

- `--acls` (or `verify_acls`) looks inside ACLs too, on the hosts and in the
  trees. Without it the output says that ACLs were not checked. Those runs
  have a count of their own, so use `--acls` with `verify status` as well.
- Days count for each host, volume and tree. When something is found there,
  its count starts again.
- A host that is down keeps its days but gets no new one, so a fleet where
  some host is always down can still get there.
- For a volume the day is that of its catalog. Asking the same catalog on
  three days is still one day.
- Other maps, or other skipped directories, start a new count.
- **It also counts for each old id**, so that one busy group doesn't hold up
  the others. `--groups lab` or `--users alice` asks only about those, for
  example before you delete a group. An id is as clear as the place where it
  has the fewest days, and a place that was never checked keeps it at 0.
  Containers and settings are not part of this.
- `verify status` only reads what was remembered. It exits with 0 if every
  place was clean on enough days, 1 if not, and 2 if a place could never be
  checked. `--exclude-hosts` hides hosts that no longer exist, and
  `--exclude-places 'tree /shared/typo'` any other place.

**After changing a volume, its catalog is behind.** With the scan
accelerator, `--wait MINUTES` asks again until the volume is clean. Without
it you would need a new scan, which is a lot for a few files. Look at the
disk instead:

```
idremap sf chown --dry-run --config idremap.toml --list-files before.list
idremap sf chown --apply   --config idremap.toml
idremap verify paths       --config idremap.toml --list before.list
```

- Run `verify paths` as root, on a host that has the storage at the same
  path as the Starfish agent and without root squash. It takes the lists of
  `local chown` (without `--hosts`) and `tree chown` too.
- It only looks at the paths in the list. Files made since then need a scan.
- Paths that are gone are mentioned. If none of the paths in some place is
  there, or if only the disk of the host itself is there, the storage is
  probably not mounted, and the exit status is 2. For a list from `local
  chown`, add `--local`: what isn't there any more was deleted.
  It is still a problem if nothing of the list is there, or if it was on a
  disk in `/etc/fstab` that isn't mounted.

## A report

```
idremap report --config idremap.toml > report.md
```

`report` makes one page from the records: what was changed and when, what is
left, and for how long every place and every old id has been clean. It is
Markdown, which is also good to read as plain text. It only reads the
records directory, so it needs no root, no hosts and no Starfish.

- It counts the runs that changed ids from these maps. Runs with other ids
  are listed on their own and not added up, for example when somebody went
  back to the old ids.
- A run that was stopped shows `NOT FINISHED`, and its number is `at least`
  that many.
- An entry is counted again each time a run changes it, for example first
  its user and later its group.
- What is left comes from `verify run`. If a run changed something in a
  place, or could not finish there, and nobody has looked at that place
  since, the report names it and exits with 2. A look at another place
  doesn't count, also if both show the same storage.
- `--days`, `--acls`, `--exclude-hosts` and `--exclude-places` work as for
  `verify status`. `-v` adds the names of the hosts that a run did not
  finish, and `--json` has everything.
- The page has names of people, groups, hosts and directories in it. Read it
  before you pass it on.
- It exits with 0 if nothing is left and every place was clean on enough
  days, 1 if not yet, and 2 if that isn't known.

If root ran some commands and you ran others, use the same `--records`
directory for all of them. The report sees only one. Only the account that
made a record can read it, because it has names from private directories, so
then run `report` as root too. As root, idremap refuses a records directory
that is a link, or that others could change or replace. That is one where
the directory, or one above it, belongs to somebody other than you or root,
or can be written by its group or by everybody.
