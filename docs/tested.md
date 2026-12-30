# What has been tested, and what hasn't

The steps in the guide come from a real migration. This program was written
afterwards, from what we learned. So far it has changed only throwaway
files, though a lot of them and as root: 200,000 with Starfish jobs, the
same ones again with `tree`, 20,000 ACLs, and small sets on 110 hosts. We
checked all of them on the disk. The checks that change nothing ran on more
than 100 hosts in use.

That was on Ubuntu 24.04 and 26.04, with VAST storage over NFSv3 and
Starfish 6.7. **Not tried for real yet**, only with pretend data or not at
all:

- a change that stops because the new owner is over quota
- `--become nopassword` with an ordinary account. It worked from an account
  that logs in as root
- `map bridge` for a group in the middle of a bridge. It was right about
  groups where that was over, and about pairs of other groups that share
  some of their members
- the wait for the last lines of a Starfish log, if they come late. We only
  played back the log of a real job where that happened
- a Starfish job that stops early because too many entries failed
- `container check` with a Podman container on an old id. Docker containers
  were found
- hosts with a Python older than 3.12. The automated tests of what runs
  there pass with 3.9
- btrfs subvolumes, other storage systems, other Linux distributions, and
  NFSv4

**Known limits.** We know about these and left them as they are:

- Files in named Docker volumes, and ZFS datasets that aren't mounted, are
  not checked and not mentioned.
- `active check` goes by the number. If another, local account has the same
  number as an old id, it reports the person in the map.
- What a host answers is read into memory whole, so a broken or hostile host
  can use up the memory of the admin host.
- A directory that somebody renames during a walk can be missed. The output
  says how many went away. Run it again.
- `/etc/subuid` and `/etc/subgid` are only checked on the host that does the
  walk, not on others that mount the same storage.
- Starfish jobs put setuid and setgid back without naming those files.
- `container check` leaves out directories called `.snapshot` and `.zfs`
  without saying so, also if a user made them.
- Over NFS the server decides whether looking into a directory changes its
  access time.

If you try one of these, please open an issue and say how it went, also if
it simply worked.
