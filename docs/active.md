# Who still uses an old id

This is about who is **quiesced**: no login session and no process on any
host, right now. It doesn't say which accounts are **inactive**, meaning not
used for a while. See [Who changes when](guide.md#who-changes-when) for
that.

A process keeps the ids it got when its user logged in, whatever happens to
the account or the files. So a forgotten `screen`, editor or job keeps
making files on the old id while you change them. Check right before you do:

```
idremap active check --config idremap.toml --hosts servers --users alice,bob
```

It only looks. For each user and group it says on which hosts there are
processes or sessions, what they are and since when. It exits with 0 if
nobody is active, 1 if someone is, and 2 if it could not check every host.

- It goes by the old **id**. An account that has its new id already, and has
  logged in again, is not active.
- **A host that did not answer means "not known"**, never "not active". `-v`
  lists who is not active, ready for the `--users` of the next command.
- A group counts if a process makes new files with it. Processes that only
  have it as an extra group are mentioned: they lose access when the files
  change, until their user logs in again. Those that have the new group too
  are fine.
- Crontabs, `at` jobs and lingering services are mentioned too, because they
  can start in the middle of your change.
- With `--hosts`, the login that the check itself needs doesn't count.
  Anything else of the same account does.
- It can change at any moment, so an answer from this morning is worth
  nothing. It doesn't see hosts that you don't name, such as desktops that
  mount the same storage, and not the jobs that wait in a batch system. See
  below for Slurm.
- It never ends anyone's session. Ask people to log out, and to close
  `screen` and `tmux` too.

Without `--hosts` it looks at this host. The options for [many
hosts](hosts.md#many-hosts-at-once) are the same as for `local chown`. It
has to be root only where `/proc` hides other people's processes, and to see
crontabs. Elsewhere `--become no` with an ordinary account is enough.

## Groups in use: a bridge

A user has one uid, but can be in many groups. So a busy group can be
changed while people work, if everybody is in the old **and** the new group
for a while. Whoever has both can reach every file, on either group. For a
group that is small, or that nobody has used for a while, this is not worth
the trouble: change it in one go. [The guide](guide.md#6-change-groups) says
how to tell.

You do steps 1, 2 and 7 in your authentication system. idremap never writes
there.

1. Rename the group, for example from `lab` to `lab-old`. It keeps its old
   gid. Make a new `lab` with the new gid.
2. Put everybody in both, and make the new one the primary group of those
   who had the old one as primary. **Add those people to `lab-old` as
   well.** They were never listed as members, so they are easily forgotten.
3. Check it, on a host that sees your accounts:

   ```
   idremap map bridge --config idremap.toml --groups lab
   ```

   It asks which groups each user of the uid map and each listed member
   gets, and names those who have only one of the two or still have the old
   one as primary. It exits with 0 if all groups are ready, 1 if not, and 2
   if it isn't sure.
4. Wait until everybody has logged in again and older jobs have ended, and
   restart the services that use the group. A session or service keeps the
   groups it began with. `active check --groups lab` names the processes
   that have the old group and not the new one.
5. Change the files: `sf chown`, `local chown` and `tree chown`, with
   `--groups lab`. Directories with the setgid bit give new files the new
   group once they have been changed.
6. Do it again for what was made meanwhile, until the dry runs find nothing.
   Then use `verify run` for some days.
7. Remove `lab-old`. Sudo rules, partitions and anything else that names the
   group see the new one from step 1 on.

## If you use Slurm

`active check` finds running jobs, because they are ordinary processes on
the compute nodes. It doesn't ask Slurm anything. These steps are for you,
or for whoever runs Slurm:

1. **Before: reserve the nodes**, so that nothing runs during the change.
   Slurm doesn't start a job that could still be running when the
   reservation begins. Make it further ahead than your longest job may take,
   because Slurm refuses a reservation on nodes whose running jobs could
   reach into it. (`IGNORE_JOBS` turns that off, but then those jobs keep
   running.) For example:

   ```
   scontrol create reservation ReservationName=idremap \
       StartTime=2030-01-15T08:00:00 Duration=08:00:00 \
       Users=root Nodes=ALL Flags=MAINT
   ```

2. **Before: look for waiting jobs** of the people whose ids you are about
   to change. A job is submitted with the numeric id of that moment, so
   don't count on one that waits to survive the change. Ask its owner to
   cancel it, and to submit it again afterwards. `squeue` takes the old ids:

   ```
   squeue --states=PENDING,SUSPENDED --users=30001,30002 \
       --format="%i %U %u %T %j"
   ```

3. **After the accounts have their new ids: run `scontrol reconfigure`**,
   once for each batch of accounts. Slurm can hold on to the old id of an
   account, and then that user's new jobs fail.
4. **Submit a small job** as one of the changed users before you delete the
   reservation: `scontrol delete ReservationName=idremap`. The job has to be
   allowed into the reservation, so add that user to its `Users` first and
   submit with `--reservation=idremap`.
