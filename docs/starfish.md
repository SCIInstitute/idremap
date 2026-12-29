# Files on volumes that Starfish knows

```
idremap sf chown --dry-run --uid-map uids.csv --gid-map gids.csv
```

This asks Starfish what is on old ids. It changes nothing, and it doesn't
read the volumes themselves.

It uses Starfish's own `sf` command. Run idremap on the Starfish server, or
start it from your admin host with `--sf-host SERVER` (`sf_host` in the
settings file). Then everything can start from one host. There are two ways
to reach the server (`--sf-via`), and both need a login that doesn't ask for
anything, such as a key:

- `ssh`, the default, is plain ssh.
- `ansible` uses your Ansible setup, with the user, jump host or other
  connection you already set up there. It is slower, because Ansible starts
  again for every question.

If plain `sf` doesn't work over there, put its full path in `--sf-command`.

- **It is only as good as the catalog.** The output has the date of each
  catalog: when the accelerator last looked, or when the last full scan
  started. A volume whose catalog is older than 8 days
  (`--max-catalog-age`), or that never had a full scan, is `NOT CERTAIN`. An
  `mtime` scan doesn't count, because it doesn't notice a changed owner.
  With the accelerator, a volume with more than 10,000 changes still to be
  loaded (`--max-backlog`) is `NOT CERTAIN` too.
- With `--mtime` or `--atime`, directories are [left out](hosts.md).
- A failed query is `NOT CERTAIN`, never zero.
- It looks at every volume. `--volumes A,B` picks some, and the output names
  the others. Leave out volumes that are only a copy of another one.
- `--skip VOLUME:DIR ...` leaves out a directory, such as backups of other
  systems that have their own ids. One that Starfish doesn't know is a
  problem, not ignored.
- An entry on an old uid and an old gid counts once. A file with several
  names ([hard links](lessons.md#hard-links)) counts once for each name.
- Sockets, pipes and device files are counted as "other".
- `--mtime`, `--atime`, `--users` and `--groups` work as they do for local
  disks.
- `--queries` sets how many questions run at the same time (8), and
  `--timeout` how long to wait for one.

With `--sf-host`, one command can only be so long. If files on one volume
are on more than about 5,000 old uids and some are only on an old gid,
idremap says so and starts nothing there. Run it on the Starfish server
itself then.

Starfish only knows the volumes it was given. Compare them with what your
file servers export, or a whole export can be missed.

It exits with 0 if nothing is on an old id, 1 if it found some, and 2 if it
is not certain about a volume.

**Other versions of Starfish.** We used 6.7. idremap reads the JSON output
of `sf`, and it knows some messages of a job by their wording. Another
version may differ, and then it stops instead of guessing: a volume is
`NOT CERTAIN`, or a job counts as failed after its first 100 entries and the
rest isn't started. If that happens to you, compare the messages with
`sf job issues`.

## Changing them with Starfish jobs

```
idremap sf chown --apply --uid-map uids.csv --gid-map gids.csv \
    --agent-dir /shared/idremap
```

This starts Starfish jobs that run our script on the Starfish agents. **Try
it first on a few throwaway files**, with a map that has only their ids.

The agents need the script and the maps in `--agent-dir`. There are two
ways:

- a directory that this host and every agent see at the same path, and where
  this host may write
- a local directory on each agent, together with `--agent-hosts PATTERN`:
  idremap copies them there through Ansible, or with `--via ssh` over plain
  ssh. Name every agent that serves the volumes. If one of them can't be
  reached, nothing is started.

The agents run that script as root, so idremap refuses a directory where
others can write, or a path with a link in it. Each run gets its own
subdirectory, and earlier ones are never changed. You can delete old ones
once their jobs are done. The agents need Python 3.9 or newer (`--python`),
and a mount without root squash.

What it does:

- It counts first, exactly like the dry run. A volume whose count is not
  certain, for example because its catalog is too old, gets no jobs.
- Each volume starts with a small job of 100 entries, until one has worked.
  If any of those is refused, for example because of root squash, the rest
  of that volume is not started.
- Right before a change, the script looks at the file itself. One that is no
  longer on an old id is left alone. So is one that was read or changed since
  the scan, in a run with an age: the output says how many. One in a
  directory that a user replaced by a link counts as failed.
- Symbolic links, setuid, setgid and file capabilities are handled as they
  are for local disks. But unlike there, **the output doesn't name the files
  with setuid or setgid**. To see them before the change, use `tree chown
  --dry-run` on the same directories.
- Volumes are worked on side by side. `--workers-per-agent N` sets the
  workers for all of them, and `--volume-workers VOLUME=N ...` for some,
  such as few for spinning disks.
- It looks at the jobs every 30 seconds (`--poll`) and never holds a
  connection open. If you interrupt it, a running job goes on in Starfish.
  Stop that with Starfish's own commands.
- **A job that says "done" is not enough.** Every entry that failed is
  counted, and the reasons are shown, such as a quota that is full.

Starfish refuses files that changed since its last scan, so on a volume in
use some will fail. That is normal. Scan again (or let the accelerator catch
up), and run it again until the dry run finds nothing. The catalog doesn't
know about the changes until then either. idremap never starts a scan.

**Files with several names (hard links) fail too, although they are done.**
The first name changes the file, and then Starfish refuses the others
because "file ctime changed". In our test with 200 of them it refused 146,
and every file was right on the disk. The next dry run, once the catalog is
up to date, shows whether anything is really left. See [Hard
links](lessons.md#hard-links).

It exits with 0 if every job did everything, 1 if some files were left
because of their age, and 2 if anything failed or was not started. The
record of each run is in `idremap-records` (or `--records DIR`).

## With or without the Starfish scan accelerator

idremap works with both kinds of volumes, and finds out by itself which kind
each one is:

- **With the accelerator**, Starfish asks the storage system what changed,
  so the catalog stays close to current by itself. If you have it, use it
  for the volumes you will change.
- **Without it**, the catalog is as old as the last full scan. Scan just
  before you look for old ids, and again after the change, or look at the
  changed files on the disk itself with [`verify paths`](verify.md).

We used the accelerator with VAST. In normal use the catalog was at most
about 15 minutes behind, with no scheduled scans. What we learned:

- **It falls behind after very large changes.** Changing the owner of
  hundreds of millions of files makes just as many catalog updates. One
  agent did about 1,200 of those a second, so catching up would have taken
  days. A manual scan with every available agent loaded roughly 7 to 20
  times as many.
- For a change that big, leave the accelerator running while the files
  change. Then stop it, run a manual scan with all agents, and start it
  again.
- Until it has caught up, the catalog still shows old ids on files that are
  already done. Check a few with `stat` before you decide that something was
  missed.
- Don't also schedule scans of a volume that has a working accelerator. They
  get in each other's way.
