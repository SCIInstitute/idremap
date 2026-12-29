# The id maps

```
old,new,name
30001,70001,alice
30002,70002,bob
```

`name` is the username, such as `alice`, and not the person's full name. In
the map for groups it is the name of the group. The first line has to be
exactly `old,new,name` in both.

Every tool works only from these files, and none of them changes your
authentication system. How you make the maps is up to you, because every
site's accounts are different. Some places to get the ids, to adapt to your
site:

- NIS: `ypcat passwd`, `ypcat group`
- One account through sssd: `getent -s sss passwd NAME`
- Active Directory: search for `uidNumber` and `gidNumber` with
  `ldapsearch`, and ask for paged results. If sssd calculates ids itself
  (`ldap_id_mapping = true`, the default for its AD provider), AD may not
  hold them.

Don't count on `getent passwd` without a name to list everyone: sssd does
that only with `enumerate = true`, and newer releases drop it for AD. Asking
for one name, as `map verify` does, keeps working. An account hidden by an
sssd filter also looks the same as one that doesn't exist.

**Leave people in the map after they have been switched.** A map made from
"whoever still needs changing" loses each person the moment their account
changes, and any files left on their old id are never looked for again. List
every old id a person has ever had, including ones from an earlier
migration.

A name in the old system and the same name in the new one can be two
different people. Read the maps before using them.

## Checking the maps

```
idremap map check  --uid-map uids.csv --gid-map gids.csv
idremap map verify --uid-map uids.csv --gid-map gids.csv
```

`map check` refuses a map that has:

- an old id listed twice, or a name with two new ids
- two old ids that become one new id, unless you pass `--allow-merge` and
  both have the same name. One new id for two names is always refused,
  because one of them would get the other's files
- a new id that is also an old id with a new number of its own. Running
  twice would then give files to the wrong person
- an id outside the ranges you set as valid, or one you marked as protected
  (see below)
- no entries at all

`map verify` is optional. It asks this host which id each name has now, and
reports the ones that aren't on the new id yet. On a host with both NIS and
sssd, `--service sss` makes sure that sssd is the one answering. sssd
answers from a cache on each host, so it can give the old id for a while
after a change. The authentication system itself is the final word.

Both exit with 0 if all is good, 1 if they found problems, and 2 if they
could not check.

## Which ids are allowed

Six settings say which ids may appear in the maps. Each is a list of ids and
ranges, such as `700, 1000-65533`:

- `valid_old_uids`, `valid_new_uids`, `valid_old_gids`, `valid_new_gids`:
  anything else is refused. The default is 1000 and up. Set your own ranges
  if you can: a tight range catches typing mistakes and swapped columns.
- `protected_uids`, `protected_gids`: never allowed, on either side.

### Choosing new ids

Linux gives users ranges of ids for their containers, in `/etc/subuid` and
`/etc/subgid`. Inside a container of their own, they can act as any id in
their range. Most distributions start these at 100000 and give each user
65,536, so with 17 local users they already reach 1,200,000. If somebody's
new id is in such a range, another user can open their files.

So look at both files on your hosts before you choose new ids, and stay
below 100000 or outside the ranges. `local` and `tree` look at them too, on
the host where they run: an id in a range is left alone, and that is a
problem. Other hosts that mount the same storage are not checked.

### Low and reserved ids

Low ids are often local accounts too. See [One number, two
accounts](lessons.md#one-number-two-accounts).

Root (0) and the two highest 32-bit ids are always refused. 65534 and 65535
usually mean "nobody", so they only count as valid when they are listed by
themselves: `1000-65533, 65535`.
