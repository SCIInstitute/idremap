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
- `active check` on a Slurm node that runs jobs of somebody on an old id
- `--become nopassword`, for sites where `sudo` asks for nothing
- `map bridge` for a group in the middle of a bridge
- `container check` with a Podman container on an old id. Docker containers
  were found
- hosts with a Python older than 3.12. The automated tests of what runs
  there pass with 3.9
- btrfs subvolumes, other storage systems, other Linux distributions, and
  NFSv4

If you try one of these, please open an issue and say how it went, also if
it simply worked.
