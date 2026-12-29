# Lessons

What surprised us, or cost us time. idremap takes care of many of these.
They are here because you will also use your own scripts and commands, and
because it helps to know why the tool is so careful.

## "Nothing left" that isn't true

- **A question that failed looks like zero.** `some-query | wc -l` prints 0
  when the login is broken. Look at the exit status of every part, and be
  suspicious of a zero that came very fast.
- **A place that nobody looked at is clean in every report.** Compare the
  list of your storage with what was really looked at. idremap names what it
  left out: read those lines.
- **Hosts that were down.** Somebody's desktop that was off that week still
  has old ids on its disk, and writes them to shared storage when it comes
  back.
- **Not running as root.** Private directories can't be read, and some tools
  say nothing about it. It is the same with root on a mount with root
  squash.
- **Search tools skip things.** `fd` leaves out hidden files unless you ask
  for them, so `.ssh` and `.bashrc` stay behind. Some searches don't return
  the directory that you started from, so check the top directories
  yourself.
- **Maps that only have people who still need a new id.** After the account
  has changed, nobody looks for that person's forgotten files any more.

## The catalog and the disk disagree

- **After a big change the catalog is behind**, with the scan accelerator
  too: normally minutes, but a day or more after hundreds of millions of
  changes. Check a few files with `stat` before you worry.
- **An `mtime` scan doesn't notice a new owner**, because that changes only
  the ctime. Use a `diff` scan.
- **Starfish skips files that changed after its last scan.** Home
  directories themselves and shell history are typical. Scan and run it
  again. A few rounds are normal.
- **A job that is "done" can have failures.** Look at how many entries it
  did and at the reasons.
- **Hard links make the numbers differ**, and make finished files look like
  failures. See [below](#hard-links).
- **Don't select files by ctime.** Changing the owner sets it to now.

## Hard links

A hard link is a second name for the same file. The owner, the group and the
ACL belong to the file and not to the name, so changing one name changes all
of them. Package managers, conda and some backup tools make a lot of these.

- **Starfish reports files as failed that are done.** The first name changes
  the file and its ctime. When the job gets to the next name, Starfish sees
  "file ctime changed" and refuses it. In our test with 200 such files it
  refused 146, so idremap said `PARTLY DONE`, and every file was right on
  the disk. It isn't the same number each time.
- **Don't take that for granted.** "file ctime changed" can also be a file
  that somebody really changed. A new dry run after the catalog has caught
  up, or `verify paths`, tells the two apart.
- **The counts differ.** Starfish and the dry runs count names. `local` and
  `tree` with `--apply` change each file once, so the number they changed
  can be lower than the dry run promised. The dry run shows both numbers.
- **A name you left out changes too.** If a file has one name in a directory
  that you skip and another one outside, it is changed through the other
  one. The same goes for `--roots`, and for volumes that are only part of a
  filesystem.
- **Backups that use hard links** share unchanged files between their
  copies. Changing the owner in one copy changes it in all copies that share
  the file. Leave such directories out completely, or do all of them.

To see all names of a file, use `find DIR -xdev -samefile FILE`.
`stat -c %h FILE` tells how many there are.

## Changing owners by hand

- **Use `chown -h`.** Without it a link changes the file it points to, which
  can be anywhere.
- **`chown` clears setuid, setgid and file capabilities**, also for root.
  Note them before, and put them back.
- **`setfacl -R -m` adds an entry to every file**, also those that never had
  one. Change only files that have the old entry, and use numbers, because a
  name can be another id on another host.
- **The same number can be another account.** See [One number, two
  accounts](#one-number-two-accounts).
- **Keep the lists of what you changed.** You will want to know what a file
  belonged to before.
- **Reading `getfacl` output in a script is tricky.** It prints names, and
  adds `#effective:` with other rights when the mask allows less. Copy the
  wrong one and people lose access.
- **After changing owners or ACLs over NFS, check on the same host.**
  Another one can show the old ones from its cache: owners normally for up
  to a minute, ACLs longer. In our test a second host still showed 20,000
  old ACLs five minutes after the change, and the right ones when it looked
  again.

## One number, two accounts

This one bit us. More than 100 of our old uids were between 1000 and 9999,
where Linux puts the accounts that a host makes for itself. Two examples:

- **Groups:** some of our old groups had gids from 1000 to 1006. On 12 of
  our 146 hosts, one of those numbers was a different, local group. The
  group for guests was the worst: it had 1000, like the group of the first
  local user on many hosts.
- **Users:** one old service account had uid 1000, like the first local
  user. Files with that number could be anybody's, so we didn't treat them
  as files of that account.

Changing files by number alone would have given them to the wrong owner.

**On a host's own disks**, `local` compares names. Right before each run it
looks up every old and new id in that host's `/etc/passwd` and `/etc/group`:

- **Another name:** the id is left alone on that host, and the output says
  so. If somebody else already has the **new** id there, or the local entry
  has no name, that counts as a problem.
- **The same name:** it is taken for the same account, and its files change.
  The entry in `/etc/passwd` or `/etc/group` doesn't, so remove it or change
  its number yourself. Otherwise new files get the old id again.

**On shared storage nobody can tell.** A file there has only a number, so
`sf` and `tree` change everything on an old id. Local accounts and
containers can write there too. For every old id below 10000, run the dry
run with `--list-files` first and look at the paths. Leave out what isn't
yours with `--skip`.

**Containers have accounts of their own**, often 999 or 1000, and the host
doesn't know their names. One of our hosts had almost 700,000 files of an
object store on gid 1000. They were spared only because its `/etc/group` had
a broken line with that number and no name. Look for such data before you
change a low id, and use `--skip`.

**Ids below 1000** belong to the system and its services. idremap refuses
them in a map, unless you allow them one by one, for example with
`valid_old_gids = "700, 1000-65533"`. Before you do, look up that number on
all your hosts. It can be a different service on each of them.

**Pick new ids that no host gives out by itself**, so this doesn't happen
again.

## Files on old ids keep coming back

These are the usual causes:

1. **A session or program from before the change.** It keeps its ids until
   it ends. `active check` finds it. A name that suddenly shows as a number
   somewhere is another sign of an old session, not of a broken cache.
2. **A directory with the setgid bit** that still has the old group. New
   files in it get that group, whoever makes them. So directories first,
   then files.
3. **A host that isn't in your inventory** but mounts the same storage. Look
   at who writes the new files and at what time. Lock files of browsers and
   editors often have the host name in them.
4. **A container** that was only restarted, not created again. Something
   that restarts containers by itself can also bring back one that you
   stopped.
5. **Copies.** `rsync -a`, `cp -a` and `tar` as root keep the old numbers. A
   nightly copy from a local disk brings them back every night, so change
   the source first.
6. **A restored backup or snapshot.** It has the ids of its time. Change
   them right after a restore.

## Accounts and groups

- **Check for activity again right before each change.** A check from this
  morning is worth nothing. Editors that connect over ssh come back by
  themselves.
- **A session without processes, and processes without a session, both
  happen.** End both.
- **People who have a group only as their primary one** aren't listed as its
  members. They are easily forgotten when you copy members to a new group.
  `map bridge` finds them.
- **A cache isn't the real answer.** `getent` can give the old id for a
  while. Ask your authentication system itself before you change anything
  there.
- **Not everybody has an id in the new system**: guests, service accounts,
  people who left long ago. Decide early what happens to their files.
- **Never stop the name service in one line with other commands.** If the
  line breaks in the middle, nobody can log in or use `sudo`, including you.

## Containers

- **The id can come from the shell of whoever starts it.** With
  `user: "${UID:-1000}"` and no `.env`, one person gets their own id,
  another gets 1000, and root gets 0. Write the number down explicitly.
- **It can be baked into the image**, which then has to be built again.
- **Do it as the owner of the container.** Root may not be able to read or
  change a compose file on shared storage. Check that a change really
  arrived in the file before you create the container again.
- **Lists of "hosts with containers" get old quickly.** Look at every host
  each time.
- **Stopped containers count too**, if something can start them.

## Speed

- **Think about the fraction first.** To change a few thousand files out of
  hundreds of millions, get the paths from the catalog. Walking everything
  takes hours and pushes useful data out of the server's memory.
- **Many workers help on SSDs and hurt on spinning disks.**
- **ZFS that is exported with `sync` waits for the disks on every change.**
  A small, fast log device (SLOG) made this more than ten times faster for
  us, without giving up safety.
- **For a very large change on one file server**, running on the server
  itself can be much faster than over NFS.

## Quotas

Many file servers count for each uid. Files that get a new uid count against
its quota, which is the default until somebody sets one, and changes start
to fail with "Disk quota exceeded". There are two ways around that:

- **Set the quotas of the new ids before you change any files**, if your
  storage lets you. Use the number and not the username, because until the
  account changes, the name still means the old uid.
- **Or raise the default** before you begin, change the files, set the
  quotas of the new ids, and lower the default last.
