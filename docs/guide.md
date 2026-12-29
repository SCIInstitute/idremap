# Changing to new UIDs and GIDs, step by step

This is the order that worked for us, for a few billion files, about 2,500
accounts and about a hundred hosts. Nearly all of it happened while people
kept working. Only a handful of users needed a short window where they were
not logged in nor running any processes.

[The commands](commands.md) lists every command with its page.
[Lessons](lessons.md) lists what goes wrong and how to notice.

## In short

You give it two lists, one of users and one of groups, with the old and the
new ids. There are four kinds of work, each with its own commands:

- **Find the files** and ACLs that are on an old id, and the containers that
  use one. This changes nothing.
- **Make sure nobody is working.** `active check` looks for processes and
  login sessions of the users you are about to change. Whatever still runs
  as them can write new files with the old id, or fail in the middle of its
  work.
- **Change the files** and ACLs: on the disks of many hosts, on volumes that
  Starfish knows and on other shared storage.
- **Check afterwards** that no old UIDs or GIDs are present, and for how
  many days that has been true.

idremap doesn't look for active users by itself before it changes files. Run
`active check` right before, and leave out everybody who is still active.

**It doesn't touch your authentication system.** Giving the accounts and
groups their new ids in Active Directory, LDAP or whatever you use is up to
you, and step 5 says when. It only reports containers, and doesn't change
them.

## The idea

- **A file stores a number, not a name.** Changing somebody's uid in your
  authentication system changes none of their files. Someone has to visit
  every file and write the new number.
- **A group can change while people work. A user can't.** Somebody can be in
  the old and the new group at the same time, so for a while both work. But
  an account has only one uid. Its files and the account itself have to
  change together, while that person isn't working.
- **So keep that moment small.** Change inactive accounts first, then old
  files, then busy groups. What is left for the window is the recent files
  of the people who are really active. The next section says how to sort
  them.
- **Nothing is finished because a command said so.** Look again, from
  another side, and for several days.

Every command that can change something needs `--dry-run` or `--apply`.
Always run the dry run first and read it.

## Who changes when

**Sort your users and groups before you change anything.** Most of them
don't need a window, and finding out which ones do is what keeps it small.
The periods below are the ones we used. Pick the ones you are comfortable
with.

Two words that are easy to mix up:

- An **inactive** account hasn't been used for a while. That decides in
  which pass it changes.
- A user is **quiesced** if they have no login session and no process on any
  host right now. That has to be true for **every** user right before their
  account changes, and `active check` tells you. Only the old files in pass
  2 below can go earlier.

An inactive account can still have a forgotten `screen` somewhere, and your
busiest user is quiesced once they have logged out everywhere and nothing of
theirs is running.

**Users change in three passes:**

1. **Inactive accounts**, all their files at once and without a window.
   These are the disabled accounts, and the enabled ones that nobody used
   for 30 days. See step 5.
2. **Old files of active users**, early and while they work: what was
   neither changed nor read for 90 days. Only worth it for people with very
   many files. See step 7.
3. **Active users**, with the files that are left, once they are quiesced.
   See step 8.

For the last use of an account, take the latest of these three. No single
one is enough: in our Active Directory, the last login missed people who log
in with ssh keys.

- the last login in your authentication system
- the last ssh login in the logs of your hosts
- the newest file that they own

idremap doesn't make this list for you. In the end, 14 of our 233 enabled
accounts that had to change needed the window.

**Groups are of three kinds:**

1. **Not in use**: no file was read or changed for a month. They change in
   one go, however many files they have.
2. **In use, but small**: fewer than 1,000 files. They change in one go too,
   because it is over in seconds.
3. **In use and large.** They need a bridge, where everybody is in the old
   and the new group for a while.

With us, 54 groups changed in one go and 23 needed a bridge. See step 6.

## 1. Get ready

**The tool.** Copy this repository to an admin host with Python 3.12 or
newer. There is nothing to install or build: the program is `bin/idremap`.
Run it directly, add that directory to your `PATH`, or link it:

```
sudo ln -s /opt/idremap/bin/idremap /usr/local/bin/idremap
```

If you prefer pip, `pip install /opt/idremap` in a virtual environment gives
you the same command. If `sudo` or cron can't find it, use the full path.

**The two lists** of old and new ids. That is step 2.

**A way to reach your hosts.** Ansible is the default, and `--via ssh` needs
only `ssh`.

A site that can't use either isn't stuck. idremap also runs directly on a
host if you leave out `--hosts`, so any tool that can copy a folder and run
a command can use it. The code is open too, for anyone who wants to add
another way.

**Storage without root squash.** The Starfish agents, or the host that runs
`tree chown`, need a mount where root stays root. See [Root
squash](storage.md#root-squash).

**A safety net.** Take a snapshot, or know when the last one was made. There
is no undo command. A map with the columns swapped can change files back,
but only if nothing else belonged to the new ids in the meantime.

**People.** Tell the people who answer questions from users, whoever runs
backups, and whoever runs Slurm. Changing an owner can make backup software
copy a file again, so ask what a few hundred million changed files would do
to a nightly run.

## 2. Make the maps

One file for users and one for groups, with a line for each id that changes.
See [The id maps](maps.md).

```
old,new,name
30001,70001,alice
```

- `name` is the **username** (`alice`, not Alice Smith), and in the list of
  groups the name of the group. It is what you give to `--users` and
  `--groups`.
- List **every old id a person ever had**, also for people who left. Their
  files are still there. If one person has two old ids that become one new
  id, set `allow_merge = true`. Both lines need the same name.
- Leave people in after they have their new id. Otherwise the files that
  were missed are never looked for again.
- New ids must be free: nobody else's, not in the range that hosts give to
  local accounts, and [not in the ranges for
  containers](maps.md#choosing-new-ids) in `/etc/subuid` and `/etc/subgid`.

Put what never changes in a settings file, `idremap.toml`.
[`examples/idremap.toml`](../examples/idremap.toml) has every setting.

```toml
uid_map = "uids.csv"
gid_map = "gids.csv"
valid_old_uids = "20000-39999"
valid_new_uids = "70000-99999"
exclude_hosts = "windows,selfmanaged"
sf_host = "starfish.example.org"
agent_dir = "/shared/idremap"

verify_starfish = true
verify_hosts = "servers"
verify_trees = ["/shared/projects"]
verify_acls = true
```

```
idremap map check --config idremap.toml
```

Don't go on before this says that the maps are fine.

## 3. Find everything

**Make a list of all storage first**, so the tools know where to work. Most
of it they find themselves:

- **Volumes in Starfish:** `sf` commands look at every volume that Starfish
  has.
- **Disks of your hosts:** `local` commands find every local filesystem on
  the hosts that you name with `--hosts`. You don't have to list any disks.

What you have to find out yourself:

- **Shared storage that isn't in Starfish.** Compare the exports of your
  file servers with the list of volumes, and give what is missing to `tree`
  commands with `--roots`. We found two whole exports, with tens of millions
  of files, that no volume covered.
- **Hosts that aren't in your Ansible inventory.** Add them, or run idremap
  on them directly.

Then count. None of these changes anything:

```
idremap sf chown    --dry-run --config idremap.toml
idremap tree chown  --dry-run --config idremap.toml --roots /shared/projects
idremap local chown --dry-run --config idremap.toml --hosts servers
```

Keep the output. `NOT CHECKED` and `NOT CERTAIN` mean unknown, not zero.
Sort those out now, not on the day itself.

Look for ids that you don't want to touch: copies of other systems, disk
images, backups with ids of their own. Leave them out with `skip`,
`tree_skip` and `volume_skip`.

**Look inside ACLs too.** They hold ids of their own, and `chown` doesn't
change those. `acl` takes the same options:

```
idremap local acl --dry-run --config idremap.toml --hosts servers
idremap tree acl  --dry-run --config idremap.toml --roots /shared/projects
```

Use `tree acl` for Starfish volumes as well. Starfish stores POSIX ACLs only
if you turn that on for a volume, and idremap doesn't read them from there.

**Look for containers.** This finds old ids in containers, images, compose
files and `.env` files:

```
idremap container check --config idremap.toml --hosts servers \
    --files /srv /opt
```

See [Containers on old ids](containers.md) for what it can't see.

**Look for numbers in other places.** idremap doesn't know these:

- settings with a number in them: `anonuid` and `anongid` in exports,
  `/etc/subuid`, sudo rules, Samba, databases, monitoring, scripts
- quotas, which many file servers keep for each uid

Write down where they are, and who has to change them.

## 4. Try it on something small

1. **On throwaway files.** Make a few in a directory of your own, with a map
   that has only their ids. Run the dry run, `--apply` and the dry run
   again. For Starfish this shows whether the agents can reach the script
   and whether there is root squash.
2. **On one real account** that is easy: a helpful colleague, or your own
   second account, with files in every kind of place. Do all of step 5 for
   just that one, and then ask them to work for a day.

## 5. Change the inactive accounts

Most accounts are inactive: people who left, or who come back once a year.
[Who changes when](#who-changes-when) says how to find them. They don't need
a window, so do them first, in batches of a size that you can check. For
each batch:

1. **Are they quiesced?** Check it for inactive accounts too, and right
   before you change them. A new session can appear within minutes.

   ```
   idremap active check --config idremap.toml --hosts servers \
       --users alice,bob
   ```

   Leave out whoever is active, or on a host that didn't answer. `-v` prints
   a list of the others.
2. **Block their logins** in your authentication system, and run the check
   again.
3. **Change the files**, everywhere:

   ```
   idremap sf chown    --apply --config idremap.toml --users alice,bob
   idremap tree chown  --apply --config idremap.toml --users alice,bob \
       --roots /shared/projects
   idremap local chown --apply --config idremap.toml --users alice,bob \
       --hosts servers
   ```

   If step 3 found their ids inside ACLs, run `local acl` and `tree acl` in
   the same way.

   Add `--list-files FILE` to each one, with a new file every time, and keep
   those lists. There is no undo, and this is the only list of the files
   that were changed.

4. **Change the uid of the accounts** in your authentication system (Active
   Directory, LDAP or whatever you use). idremap never does that.
5. **Make hosts forget the old answer.** With sssd that is `sss_cache -E`,
   and it can still take some minutes. Don't stop sssd for this on a host
   where your own account comes from it, or you may not get back in. With
   Slurm, run `scontrol reconfigure`.
6. **Check** that the accounts have the new id, and that nothing is left:

   ```
   idremap map verify  --config idremap.toml --users alice,bob
   idremap sf chown    --dry-run --config idremap.toml --users alice,bob
   idremap local chown --dry-run --config idremap.toml --users alice,bob \
       --hosts servers
   ```

   The Starfish catalog doesn't know about the change yet. See [Checking
   afterwards](verify.md).
7. **Allow logins again.**

## 6. Change groups

**Find out which groups are in use.** Count twice, once with everything and
once with only the old files. If both give the same number of files, nobody
read or changed one in that time. Don't compare the directories: with an age
they are always left out.

```
idremap sf chown --dry-run --config idremap.toml --groups lab
idremap sf chown --dry-run --config idremap.toml --groups lab \
    --mtime=+30d --atime=+30d
```

You decide which period is long enough. Take more than your longest job may
run. We used a month. This works only where your storage keeps access times,
and a backup that reads files can change those too.

**Groups that aren't in use, and small ones,** change in one go: files
first, then the gid in your authentication system. For a small group that is
in use, tell its members: they have to log in again before they have the new
group.

**Large groups in use** need the bridge, where everybody is in the old and
the new group for a while. It needs no window, but it needs time, because
whatever is running keeps the groups that it started with. Plan for:

- the longest time that a job may run
- when everybody has logged out and in again
- when you can restart the services that use the group, and the servers
  where that is easier

`active check --groups lab` shows what still runs without the new group. The
steps are in [Groups in use: a bridge](active.md#groups-in-use-a-bridge).

**ACLs that name the group** change during the bridge too, with `local acl`
and `tree acl`, before the old group goes away.

If a uid and a gid of the same files change around the same time, give both
maps in one run. A second run over the same Starfish volume before its next
scan finds a catalog that no longer matches, and Starfish skips those files.

## 7. Change old files of busy people early

If active people have so many files that the window would take too long,
start with what they don't use:

```
idremap sf chown --dry-run --config idremap.toml --users carol \
    --mtime=+90d --atime=+90d
```

This takes only files that were neither changed nor read for 90 days, and no
directories. A directory can look old while people work in it every day, so
directories wait for the run in the window. **There is a price:** until the
account changes too, those files belong to an id that isn't theirs, so carol
can't open the private ones. Tell people, keep this period short, and skip
it if the window is long enough without it.

## 8. The window for active people

In the window everybody on the list has to be quiesced: logged out
everywhere, with nothing running. If somebody on it happens to be quiesced
earlier, change them right then, as in step 5. They don't need the window.

**Before.** Count again with a dry run, so you know how long it takes. Send
a message a week ahead, and again the day before. Something like this:

> On Wednesday from 8:00 to 12:00 we are changing the numeric ids of some
> accounts, and yours is one of them. Please save your work and log out of
> every machine before 8:00, and close `screen`, `tmux` and remote editors
> too. We will end what is still running. Your user name, password and files
> stay the same. You can log in again when you get our next message.

Add the names of the hosts where they are still logged in.
`active check --users alice` shows them, and it is the part people act on:
hardly anybody remembers every session they have open.

If you use Slurm, reserve the nodes. See [If you use
Slurm](active.md#if-you-use-slurm).

**In the window**, do the same as in step 5, with `--list-files` too. Now
you may have to end sessions: end both the processes and the login session,
because each can stay behind without the other. Check again right after
that.

**Order matters if time runs short.** Finish one person completely before
you begin with the next, so that nobody ends up half changed. Someone whose
turn doesn't come simply keeps the old id until next time.

**Afterwards**, log in as one of them, make a file, open an old one, submit
a job. Then tell everybody:

> The change to your account is finished, and you can log in again. Your
> files, user name and password are the same as before. If something says
> "permission denied" that worked last week, or you see a number where your
> name should be, please tell us and we will fix it. If you copy files from
> an old backup or disk, tell us too, because they can still have your old
> number.

idremap doesn't send messages. Usually only a few people are left for the
window, so writing to them yourself is quick.

## 9. Fix what a file scan doesn't see

Go through the list from step 3. For containers, change the ids in the
settings, then **create the container again**: a restart keeps the old ones.
Do this before the last check, or they put files on old ids again. Do it as
the person who owns the container, stop what restarts containers by itself
first, and check with `container check` that nothing is left.

## 10. Keep looking

Run this every day, for example from cron with `-q`:

```
idremap verify run --config idremap.toml
```

When something turns up, change it, and find out where it came from.
[Lessons](lessons.md#files-on-old-ids-keep-coming-back) has the usual
causes. The count of clean days starts again for that place.

```
idremap verify status --config idremap.toml
```

It wants every place clean on 7 days. `verify_days` sets another number.
Take at least as long as the time between two runs of your slowest regular
job.

## 11. Clean up

Only when `verify status` is happy. You don't have to wait for everything:
`verify status --groups lab` says whether one group is clear everywhere.

- remove the old groups, but only after `verify run --acls` has found every
  place clean
- turn root squash on again where you had turned it off
- delete the copies of the maps in `agent_dir`, and what else you made for
  this
- put quotas and backup schedules back
- write the closing report:
  `idremap report --config idremap.toml > report.md`
- **never give an old id to somebody new.** Snapshots, backups and tapes
  still have files on it, and whoever has the id could read them
- **keep** the maps and `idremap-records`. When a tape from years ago is
  restored, someone will need them
