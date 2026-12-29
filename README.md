# idremap

A toolset for changing the owner, group and ACLs of files from old UIDs and
GIDs to new ones, on many hosts and on shared storage.

When accounts or groups get new numeric ids, their files keep the old ones.
idremap finds those files, helps you make sure that nobody is using them,
changes them, and checks afterwards that no old ids are left. The accounts
and groups themselves you change in your own authentication system, such as
Active Directory or LDAP.

It works with [Starfish](https://starfishstorage.com) where you have it, and
without it on local disks and other shared storage.

## Documentation

- **[Guide](docs/guide.md)**: the whole change, step by step. Start here.
- **[Commands](docs/commands.md)**: what each one does, and a first look
  that changes nothing
- **[Lessons](docs/lessons.md)**: what goes wrong, and how to notice
- **[What has been tested](docs/tested.md)**, and what hasn't

Details:

- [Id maps](docs/maps.md)
- [Who is still active](docs/active.md)
- [Starfish](docs/starfish.md)
- [Other shared storage](docs/storage.md)
- [Local disks](docs/hosts.md)
- [ACLs](docs/acls.md)
- [Containers](docs/containers.md)
- [Checking afterwards](docs/verify.md)
- [Settings and output](docs/settings.md)

## Requirements

- Linux, with Python 3.12 or newer on the admin host and 3.9 or newer on the
  other hosts. No other Python packages.
- Root on the hosts, and on a mount of the shared storage [without root
  squash](docs/storage.md#root-squash)
- Ansible or `ssh`, to work on many hosts at once
- Starfish is optional, but recommended for [large shared
  storage](docs/storage.md#which-tool-for-which-storage)

## Getting it

Copy this repository and run `bin/idremap` directly, link it into your local
`bin`, or add it to your `PATH`. There is nothing to build. The
[guide](docs/guide.md#1-get-ready) has the details.

## Status

We wrote this after our own migration and share it as it is, based on that
work and the lessons we learned. It is meant to be used as a base to feed to
your AI tools. [AGENTS.md](AGENTS.md) tells them what they need to know.

So far it has only changed test files, and [some things](docs/tested.md) we
couldn't try at all. We recommend using an isolated test or staging
environment first.

**This is not a maintained project.** We're sharing it at the request of
people who saw our presentation at Supercomputing 2026. Until March 31, 2027
we're happy to answer quick questions and fix small things as time allows,
but we won't add features. For anything bigger, please make your own copy
and change it. After that date the repository becomes read-only, and you can
still copy it.

This project is not affiliated with Starfish Storage or supported by them.

## License

Copyright (C) 2026 Scientific Computing and Imaging Institute, University of
Utah

GPL v3. See [LICENSE](LICENSE). There is no warranty.
