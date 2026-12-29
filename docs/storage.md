# Shared storage

## Which tool for which storage

**Put shared storage in Starfish where you can.** Its catalog already knows
who owns what, so finding the files on old ids is a query and not a walk of
the whole filesystem, and its agents can share the work of changing them.
The catalog is only as fresh as its last scan, so scan before you rely on
it.

| Storage | Use |
|---|---|
| Shared storage that is, or can be, a Starfish volume | `sf` commands. Recommended |
| Shared storage that can't be in Starfish | `tree` commands, which walk it directly |
| Each host's own disks | `local` commands |

## Root squash

Most NFS servers turn root into an unprivileged user ("root squash"). Root
then can't change who owns a file, and can't even look into private
directories, so a scan through such a mount misses files.

| Work | Needs a mount without root squash? |
|---|---|
| `map` commands | No |
| `local` commands, which skip network filesystems | No. But root must be able to read idremap and the maps, and to write the record. If they are on a squashed mount, copy them to a local disk and use `--records` |
| Changes made by Starfish jobs | Yes, on every Starfish agent that runs them |
| `tree` commands | Yes, on the host they run on |

You don't have to turn root squash off for everyone. Allow root only for the
few hosts that do the work, limited to their addresses, and take it away
again when the migration is done. The same storage can be squashed on one
path and not on another, so check the exact path you will use.

## Shared storage that can't be in Starfish

```
idremap tree chown --dry-run --uid-map uids.csv --gid-map gids.csv \
    --roots /shared/projects
idremap tree chown --apply   --uid-map uids.csv --gid-map gids.csv \
    --roots /shared/projects
```

Compare what your file servers export with Starfish's list of volumes to
find these. We had whole exports that no Starfish volume covered, so every
check there said that we were done.

Run it as root on a host whose mount has no root squash, or name that host
with `--host` (through Ansible or ssh). A tree with tens of millions of
files takes from half an hour to hours. `--host` can't show how far it is
and needs its connection the whole time, so for a big tree log in there and
start it inside `tmux` or `screen`.

- **Before `--apply` changes anything, it makes one test file at the top of
  each tree**, gives it new ids, looks at what the server made of that, and
  removes it. If that fails, for example because of root squash, nothing in
  that tree is changed. A dry run writes nothing, so it can't test this.
- If a tree turns out to be on the disk of the host itself, the output says
  so. Then the storage is probably not mounted.
- **It stays on one filesystem.** Another one mounted inside the tree is
  named, and counts as a problem until you add it to `--roots` or `--skip`.
- Directories named `.snapshot` or `.zfs` are left out and named, because
  snapshots can't be changed. `--snapshot-dirs` sets other names. One that a
  user made with such a name is a problem, until you give it to `--skip` or
  leave that name out of `--snapshot-dirs`.
- This host's own accounts don't matter on a network filesystem. For
  `--roots` on a local disk they do, as with `local`.
- The top directory is changed first, and every directory before what is in
  it. If it has the setgid bit, new files get the new group from then on.
- `--jobs` sets the workers (16), and `--timeout` a limit in seconds (none).
  Several `--roots` are done one after the other. If they are on different
  servers, you can start one run for each.
- If it was interrupted, run it again: it only changes what is still on an
  old id.

People keep working meanwhile, and somebody with an old login or a running
program can still make files on an old id. Run the dry run again afterwards.
Directories that go away during the walk are counted, because one that was
renamed can be missed.

Links, setuid, setgid, [hard links](lessons.md#hard-links), ages and records
work as for local disks.
