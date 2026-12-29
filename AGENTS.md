# For AI tools, and people, who change this code

idremap changes the owner, group and ACLs of files from old UIDs and GIDs to
new ones. It runs as root on other people's storage, and there is no undo.
Its authors don't maintain it beyond the date in the README, so make your
own copy and adapt that.

## Before you run anything

- **Never run `--apply` on real files unless the person asked for exactly
  that**, saw the dry run, and knows how to get the old owners back, for
  example from a snapshot.
- Try every change on throwaway files first, with a map that has only ids
  that nobody uses.
- Read [docs/guide.md](docs/guide.md) for the order of a migration,
  [docs/lessons.md](docs/lessons.md) for what goes wrong, and
  [docs/tested.md](docs/tested.md) for what has never been tried for real.

## Rules that must not break

1. **An error is never a zero.** A host that didn't answer, a query that
   failed, a directory that couldn't be read or an old catalog means "not
   known", with exit status 2. Never "nothing found". Most of the code
   exists because of this rule.
2. **Everything that changes something needs `--dry-run` or `--apply`.**
   There is no default.
3. **Dry run, change and check choose files with the same code** (`Rules` in
   `walk.py`), or their counts can't be compared.
4. **Look again right before a change.** `change()` and `change_acl()` open
   the file once, compare it with what the scan saw, and never follow a
   symbolic link, also not one higher up in the path. A change of owner
   clears setuid, setgid and capabilities, so they are put back, and no
   signal may come in between.
5. **Choose files by age with mtime or atime, never ctime**, because
   changing the owner changes that. With an age, never change directories.
6. **Say what was left out**, always: filesystems, volumes, hosts, ids.
7. **Refuse when unsure**: a new id that is also somebody's old id, root's
   id, a local account with the same number.
8. **No site names, paths or ids in the code.** They come from a flag, an
   `IDREMAP_*` variable or the settings file, in that order.
9. **Only Python's standard library.** `walk.py`, `probe.py`,
   `containers.py` and `install.py` are sent to other hosts and run there
   alone, so they import nothing from this package and have to work with
   Python 3.9.
10. **Records are never overwritten**, and passwords never go into a file or
    onto a command line.

## Where things are

| File | What it does |
|---|---|
| `idremap/cli.py` | all commands, their flags and what they print |
| `idremap/walk.py` | looks through disks and trees, and makes the changes. Also what the Starfish jobs run |
| `idremap/maps.py`, `config.py`, `ids.py` | the id maps, the settings, and sets of ids |
| `idremap/local.py`, `fleet.py`, `ssh.py` | run a script here, on many hosts through Ansible, or over ssh |
| `idremap/starfish.py`, `jobs.py`, `install.py` | ask Starfish, start its jobs, and give the agents the script |
| `idremap/probe.py`, `containers.py` | who is active, and which containers use an old id |
| `idremap/live.py`, `bridge.py` | the ids that accounts and groups have right now |
| `idremap/verify.py`, `report.py` | whether everything is clean, and what was done |
| `idremap/words.py` | singular and plural, and how much is printed |

## Tests

```
python3 -m pytest
sudo python3 -B -m pytest -p no:cacheprovider --basetemp /tmp/NEW \
    tests/test_apply.py
```

- They need pytest, and use pretend versions of Starfish, ssh, sudo and
  Docker. Some skip themselves without Ansible, the `acl` package or an
  account in two groups. The second line runs the ones that need root, on
  files of their own.
- Write a test first and see it fail. For every "clean" result, also test
  that a failure doesn't look clean.
- The tests also check the documentation: every command in it must be valid
  and every link must lead somewhere.
- **`tests/fake_sf.py` copies Starfish 6.7.** Another version may answer
  differently, so compare it with your own `sf`.

## Words

Say that ids or owners **change**, nothing that sounds like `mv`: the files
stay where they are. Use `plural()` for counts. Short sentences, no jargon:
the reader may be in the middle of a maintenance window.
