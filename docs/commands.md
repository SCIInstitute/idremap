# The commands

| Command | What it does |
|---|---|
| [`map check`](maps.md#checking-the-maps) | looks for mistakes in the maps |
| [`map verify`](maps.md#checking-the-maps) | says which accounts have their new id already |
| [`map bridge`](active.md#groups-in-use-a-bridge) | says whether everybody has both the old and the new group |
| [`active check`](active.md) | finds processes and sessions on old ids |
| [`sf chown`](starfish.md) | files on volumes that Starfish knows |
| [`tree chown`](storage.md#shared-storage-that-cant-be-in-starfish) | files on other shared storage |
| [`local chown`](hosts.md) | files on the disks of one host or many |
| [`local acl`, `tree acl`](acls.md) | the ids inside ACLs |
| [`container check`](containers.md) | finds old ids in containers and their settings |
| [`verify run`, `status`, `paths`](verify.md) | whether everything is clean, and for how many days |
| [`report`](verify.md#a-report) | one page about what was changed and what is left |

[Settings and output](settings.md) has the exit statuses, where to run each
command, and all settings.

## A first look

These only look, and change nothing. The second one counts the files on old
ids on this host's own disks:

```
idremap map check --uid-map uids.csv --gid-map gids.csv
sudo idremap local chown --dry-run --uid-map uids.csv --gid-map gids.csv
```

Every command that can change something needs `--dry-run` or `--apply`. What
you use each time can go in a [settings file](settings.md#settings).

## Where they work

You say where a command should work, and it names what it left out:

- **Hosts:** the one you run it on, or the ones you name with `--hosts`,
  such as a group from your Ansible inventory. On each host it finds the
  local disks by itself.
- **Starfish:** all volumes that Starfish knows, or the ones you name with
  `--volumes`.
- **Other shared storage:** only the directories you name with `--roots`.

`map verify` and `map bridge` are optional. They look up one name at a time
on the host they run on, for example with `getent passwd alice`, so they
need a host that knows your accounts. A list of all accounts is never
needed.
