# Old ids inside ACLs

An ACL stores ids of its own, for each person or group that it names.
`chown` never touches them, so after a migration those people have lost
access, and somebody who gets an old id later has it.

```
idremap local acl --dry-run --config idremap.toml --hosts servers
idremap tree acl  --dry-run --config idremap.toml --roots /shared/projects
```

`acl` takes the same options as `chown`, with `--dry-run` and `--apply`, and
works in the same way. The difference is that it looks only at the ids
inside ACLs and not at owners, so you need both.

- It changes only the ACLs that have an old id, also the default ones that
  new files in a directory get. Files without an ACL never get one. Rights
  and the mask stay as they are.
- If an ACL already has an entry for the new id, there can be only one, and
  it gets the rights of both. The output counts these.
- **Change them while both ids work**, which for a group in use is during
  the bridge, and before the old group is removed.
- **Volumes in Starfish need `tree acl` too**, on a host that mounts them
  without root squash. Starfish stores POSIX ACLs only if you turn that on
  for a volume (`sf volume enable-posix-acl`, off by default), and we never
  used that. So there is no `sf acl`. If you know where people use ACLs,
  name only those directories.
- It has to ask for the ACL of every entry. Over NFS that took between half
  and six times as long as looking at owners in our tests, depending on what
  was cached.
- It knows POSIX ACLs: the usual Linux filesystems, and NFSv3. NFSv4 has its
  own kind, and those can't be changed. Such a mount counts as
  `NOT CHECKED`, never as clean. Use an NFSv3 mount or run it on the file
  server, if that has POSIX ACLs.
