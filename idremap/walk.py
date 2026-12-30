# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Look through this host's own disks for files on old ids, and give them their new ids if the job says "apply".

This file is sent to other hosts and run there by itself, so it uses only the standard library and imports nothing
from idremap. It reads one JSON job on stdin and prints one JSON event per line. The last line is always the "end"
event: without it the walk did not finish, whatever else was printed.

Job:    uid, gid    {"old id": [new id, name]}
        roots       directories to walk. Without it: every local filesystem
        skip        directories to leave out, or "host:/dir" for one host
        host        what this host is called in the inventory, if it isn't its own name
        mtime,atime only entries of this age, such as "+90d" for older than 90 days
        tree        true = the roots are shared storage. See main() for what that changes
        tree_jobs   workers for a tree
        snapshots   names of directories to leave out of a tree
        progress    seconds between "progress" events
        jobs, disk_jobs   workers for an SSD or virtual disk, and for a spinning or unknown one
        max_disks   how many disks to walk at the same time
        timeout     seconds for each filesystem, null for no limit
        nice        CPU priority, 0 to 19
        list        also print the path of every match, or with apply of every entry changed
        apply       true = change them. Without it nothing is changed
        acl         true = only the ids inside ACLs, not the owners

Events: start, ignored (an id left alone here), not walked, progress, walked, file, not restored, end

With --batch FILE it does something else: it is the command of a Starfish job, and FILE has the maps. See batch().
"""
import contextlib
import errno
import functools
import json
import multiprocessing
import os
import queue
import re
import signal
import stat
import struct
import sys
import threading
import time

LOCAL = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "reiserfs", "jfs", "ufs", "bcachefs"}
NETWORK = {"nfs", "nfs4", "cifs", "smb3", "lustre", "gpfs", "beegfs", "ceph", "glusterfs", "fuse.glusterfs",
           "fuse.ceph", "fuse.sshfs", "fuse.rclone", "afs", "9p", "autofs", "wekafs", "panfs", "orangefs"}
NO_OWNERS = {"vfat", "exfat", "ntfs", "ntfs3", "msdos", "fuseblk", "iso9660", "udf"}
IMAGES = {"squashfs", "erofs", "overlay", "fuse.overlayfs", "fuse.squashfuse", "fuse.snapfuse"}
VIRTUAL = {"proc", "sysfs", "devtmpfs", "devpts", "cgroup", "cgroup2", "mqueue", "hugetlbfs", "debugfs", "tracefs",
           "securityfs", "pstore", "bpf", "configfs", "fusectl", "binfmt_misc", "efivarfs", "ramfs", "nsfs",
           "selinuxfs", "rpc_pipefs", "nfsd", "fuse.gvfsd-fuse", "fuse.portal", "fuse.lxcfs", "tmpfs"}
EXAMPLES = 20
MANY_LINKS = 100_000         # each worker remembers this many files with several names, to count each file once
CAPABILITIES = "security.capability"
HOST_DISK = "/"
TOO_NEW = "left because of its age"
CONTAINER_STORAGE = ("/var/lib/docker", "/var/lib/containers", "/var/lib/containerd", "/var/lib/rancher",
                     "/var/lib/kubelet", "/var/lib/lxc", "/var/lib/lxd", "/var/lib/incus", "/var/lib/nerdctl",
                     "/var/snap/docker", "/var/snap/lxd")
ACLS = ("system.posix_acl_access", "system.posix_acl_default")     # the second one is what new files in it will get
ACL_KINDS = {0x02: "uid", 0x08: "gid"}       # entries for a named user or group. The others hold no id
OTHER_MOUNT = "another filesystem is mounted here: add it to --roots or --skip"
NEW_MOUNT = "mounted while this was running, so it was not walked: run it again"
NO_SUCH_SKIP = "to be skipped, but it doesn't exist here: is it a typo? Correct or remove it"
MAYBE_NOT_SNAPSHOTS = ("called like a directory of snapshots, but somebody may have made it. Not walked: look at it, and "
                       "give it to --skip, or use --snapshot-dirs without this name")
SUBVOLUME = ("on another filesystem, but not a mount (a btrfs subvolume?). Not walked: give it to --roots in a run of its "
             "own, and to --skip in this one")

fork = multiprocessing.get_context("fork")
print_lock = fork.Lock()


def emit(event, **details):
    line = json.dumps({"event": event, **details}) + "\n"
    with print_lock:
        sys.stdout.write(line)
        sys.stdout.flush()


# ---- what to look for ----

def parse_age(spec):
    """"+90d" means older than 90 days, "-90d" newer. The sign is required, because a bare number is ambiguous."""
    m = re.fullmatch(r"([+-])([0-9]+)d", spec)
    if not m:
        raise ValueError(f"expected an age like +90d (older than 90 days) or -90d (newer), not {spec!r}")
    return m[1], int(m[2])


class Rules:
    """Decides which entries match. Anything that changes files must ask here too, so its counts agree with a scan."""

    def __init__(self, uid, gid, mtime=None, atime=None, now=None):
        self.uid, self.gid = uid, gid        # {old: new}
        now = now or time.time()
        self.ages = [(field, sign, now - days * 86400)
                     for field, spec in (("st_mtime", mtime), ("st_atime", atime)) if spec
                     for sign, days in [parse_age(spec)]]

    def new_ids(self, st):
        """(new uid or None, new gid or None)"""
        return self.uid.get(st.st_uid), self.gid.get(st.st_gid)

    def age_fits(self, st):
        # A directory looks old when nothing was added to it, also if people work in the files below it every day. With
        # a new owner they could no longer get in. So with an age, directories wait for the run without one.
        if self.ages and stat.S_ISDIR(st.st_mode):
            return False
        # Never by ctime: changing the owner changes it.
        return all(getattr(st, field) < cutoff if sign == "+" else getattr(st, field) > cutoff
                   for field, sign, cutoff in self.ages)


def local_names(path):
    """{id: [names]} from this host's own passwd or group file."""
    names = {}
    with open(path, errors="replace") as f:
        for line in f:
            parts = line.rstrip("\n").split(":")
            if len(parts) >= 3 and parts[2].isdigit():
                names.setdefault(int(parts[2]), []).append(parts[0])
    return names


def container_ids(path):
    """[(owner, first id, last id)] from /etc/subuid or /etc/subgid. In a container of their own, these people can act
    as any id in their range."""
    ranges = []
    try:
        with open(path, errors="replace") as f:
            for line in f:
                owner, _, rest = line.strip().partition(":")
                first, _, count = rest.partition(":")
                if first.isdigit() and count.isdigit() and int(count):
                    ranges.append((owner, int(first), int(first) + int(count) - 1))
    except FileNotFoundError:
        pass
    return ranges


def usable_ids(kind, id_map, names, ranges=()):
    """Drop ids that mean a different, local account on this host. Return {old: new}."""
    usable = {}
    for old, (new, name) in id_map.items():
        old = int(old)
        taken = [(owner, which) for owner, first, last in ranges for which, number in (("old", old), ("new", new))
                 if first <= number <= last]
        if taken:
            local, which = taken[0]
            problem = True
            why = f"the {which} id is in a range that /etc/sub{kind} gives to somebody's containers"
        elif old in names and name not in names[old]:
            local = names[old][0]
            problem = local == ""
            why = "a local account with no name uses this old id" if problem else "a local account uses this old id"
        elif new in names and name not in names[new]:
            local = names[new][0]
            problem = True
            why = "a different local account already uses the new id"
        else:
            usable[old] = new
            continue
        emit("ignored", kind=kind, old=old, new=new, name=name, local=local, why=why, problem=problem)
    return usable


# ---- where to look ----

def mount_table(text):
    """{path: (device, which directory of that filesystem, type)} from /proc/self/mountinfo."""
    mounts = {}
    for line in text.splitlines():
        left, right = line.split(" - ", 1)
        _, _, device, root, path = left.split()[:5]
        path, root = _unescape(path), _unescape(root)
        mounts.pop(path, None)               # a later mount on the same path hides the earlier one
        mounts[path] = (device, root, right.split()[0])
    return mounts


def plan_mounts(text, containers, skip=()):
    """From /proc/self/mountinfo: (paths to walk, [(path, why not, is that a problem)])."""
    mounts = mount_table(text)
    ours, not_walked = [], []
    for path, (device, root, kind) in mounts.items():
        if kind in VIRTUAL:
            if kind == "tmpfs" and (_under(path, ("/dev/shm",)) or not _under(path, ("/dev", "/run", "/sys", "/proc"))):
                not_walked.append((path, "kept in memory (tmpfs)", False))
        elif _under(path, containers):
            not_walked.append((path, "container storage", False))
        elif "/.zfs/snapshot/" in path:
            not_walked.append((path, "a ZFS snapshot, which can't be changed", False))
        elif kind in NETWORK:
            not_walked.append((path, f"network filesystem ({kind})", False))
        elif kind in NO_OWNERS:
            not_walked.append((path, f"no owners on this filesystem ({kind})", False))
        elif kind in IMAGES:
            not_walked.append((path, f"image or overlay ({kind})", False))
        elif kind not in LOCAL:
            not_walked.append((path, f"unknown filesystem type {kind}: use --roots if it should be walked", True))
        elif _under(path, skip):             # before looking for copies: its files can have another name, to be walked
            not_walked.append((path, "skipped as asked", False))
        else:
            ours.append(path)
    # The mounts that show most of a filesystem first: another one is only a copy if the first one is really walked.
    chosen = []
    for path in sorted(ours, key=lambda p: len(mounts[p][1].rstrip("/"))):
        twin = _twin(path, mounts, chosen, skip)
        if twin:
            not_walked.append((path, f"same files as {twin}", False))
        else:
            chosen.append(path)
    return [p for p in ours if p in chosen], not_walked


def _twin(path, mounts, walk, skip):
    """Another mount that we walk and that already shows these files, as with a bind mount."""
    device, root, kind = mounts[path]
    for other in walk:
        other_device, other_root, _ = mounts[other]
        if other_device != device:
            continue
        if other_root == root:
            return other
        # btrfs subvolumes share a device but are separate trees, so only an identical root counts there.
        if kind != "btrfs" and _under(root, (other_root,)):
            original = os.path.normpath(os.path.join(other, os.path.relpath(root, other_root)))
            # A walk stops at every mount. If one covers the original, such as a directory mounted onto itself, the
            # walk of `other` never gets to these files. The same if the original is to be skipped.
            if not _under(original, skip) and not any(m != other and _under(original, (m,)) and _under(m, (other,)) for m in mounts):
                return other
    return None


def _under(path, parents):
    return any(path == p or path.startswith(p.rstrip("/") + "/") for p in parents)


def _unescape(text):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), text)


def container_storage(mountinfo="", etc="/etc"):
    """The directories where containers keep their files, under every name that they have on this host."""
    found = set(CONTAINER_STORAGE)
    try:
        with open(os.path.join(etc, "docker/daemon.json")) as f:
            settings = json.load(f)
        found |= {settings[k] for k in ("data-root", "graph") if settings.get(k)}
    except FileNotFoundError:
        pass
    try:
        with open(os.path.join(etc, "containers/storage.conf")) as f:
            found |= set(re.findall(r'^\s*graphroot\s*=\s*"([^"]+)"', f.read(), re.M))
    except FileNotFoundError:
        pass
    try:
        with open(os.path.join(etc, "containerd/config.toml")) as f:
            found |= set(re.findall(r"""^\s*root\s*=\s*["'](/[^"']+)["']""", f.read(), re.M))
    except FileNotFoundError:
        pass
    # What runs now shows where its storage is, also if that was only said on a command line.
    for line in mountinfo.splitlines():
        kind, _, options = line.split(" - ", 1)[1].partition(" ")
        for folder in re.findall(r"(?:upperdir|workdir)=(/[^,]+)", options) if kind == "overlay" else ():
            m = re.match(r"(/.+?)/(?:overlay2?/[0-9a-z]{25,64}(?:-init)?|io\.containerd\.[^/]+)/", _unescape(folder))
            if m:
                found.add(m[1])
    found = {os.path.normpath(p) for p in found}
    found |= {os.path.realpath(p) for p in found}
    return sorted(found | {other for p in found for other in _other_names(p, mountinfo)})


def _other_names(path, mountinfo):
    """Where else the same directory, or a part of it, can be seen because of bind mounts."""
    mounts = mount_table(mountinfo)
    mount = max((m for m in mounts if _under(path, (m,))), key=len, default=None)
    if mount is None:
        return []
    device, root, _ = mounts[mount]
    place = os.path.normpath(os.path.join(root, os.path.relpath(path, mount)))
    found = []
    for other, (other_device, other_root, _) in mounts.items():
        if other == mount or other_device != device:
            continue
        if _under(place, (other_root,)):
            found.append(os.path.normpath(os.path.join(other, os.path.relpath(place, other_root))))
        elif _under(other_root, (place,)):
            found.append(other)
    return found


def missing_mounts(fstab, mountinfo, asked=(), walked=None, skip=()):
    """Local filesystems that /etc/fstab lists and that aren't mounted, such as on a dead disk. Only what is mounted
    can be walked, so without this check their files would silently be left out. Same result as plan_mounts[1].

    For directories that were asked for by name, any kind of filesystem that should hold them counts, also a network one
    or one with noauto. Without it there is only an empty directory, and that would look clean.

    walked and skip: which mounts are walked, and what is left out below them. The files of a bind mount that isn't
    mounted are only looked at if their own directory is."""
    def looked_at(source):
        source = os.path.realpath(source)
        if not os.path.isdir(source):
            return False
        if walked is None or mount_of(source, mountinfo)[0] in NETWORK:       # that is for `tree`, under any name
            return True
        def mount(path):
            return max((m for m in mounts if _under(path, (m,))), key=len, default=None)
        mounts = mount_table(mountinfo)
        # A filesystem that is mounted twice is walked once, so any name will do. Not for btrfs, see _twin().
        btrfs = mount(source) and mounts[mount(source)][2] == "btrfs"
        return any(mount(name) in walked and not _under(name, skip)
                   for name in [source, *([] if btrfs else _other_names(source, mountinfo))])

    mounted = set()
    for line in mountinfo.splitlines():
        left, right = line.split(" - ", 1)
        if right.split()[0] != "autofs":     # that one only waits for someone to look inside
            mounted.add(_unescape(left.split()[4]))
    missing = []
    for line in fstab.splitlines():
        fields = line.split()
        if len(fields) < 3 or fields[0].startswith("#") or fields[2] == "swap":
            continue
        bind = len(fields) > 3 and bool({"bind", "rbind"} & set(fields[3].split(",")))       # their type means nothing
        if fields[2] == "none" and not bind:
            continue
        path = os.path.normpath(_unescape(fields[1]))
        holds = any(_under(r, (path,)) for r in asked)
        if not bind and fields[2] not in LOCAL | {"auto"} and (not holds or fields[2] in VIRTUAL):
            continue
        if not path.startswith("/") or path in mounted or os.path.realpath(path) in mounted:
            continue
        if holds:
            missing.append((path, "in /etc/fstab but not mounted, and it should hold what you asked for", True))
        elif bind and not any(_under(path, (r,)) for r in asked) and looked_at(_unescape(fields[0])):
            missing.append((path, f"in /etc/fstab but not mounted. Its files are in {_unescape(fields[0])}", False))
        elif len(fields) > 3 and "noauto" in fields[3].split(","):
            missing.append((path, "in /etc/fstab as noauto, and not mounted now", False))
        else:
            missing.append((path, "in /etc/fstab but not mounted: is the disk missing?", True))
    return missing


def plan_roots(roots, mountpoints=()):
    """Check directories given by hand. Same result as plan_mounts. A root inside another one is fine if it
    is one of the mountpoints."""
    walk, not_walked = [], []
    # Links are only resolved in the part above it, so that a root, what to skip and the mounts can be compared.
    roots = [os.path.abspath(r) for r in roots]
    roots = [r if os.path.islink(r) else os.path.realpath(r) for r in roots]
    for r in dict.fromkeys(roots):
        outer = [o for o in roots if o != r and _under(r, (o,)) and r not in mountpoints]
        if os.path.islink(r):
            not_walked.append((r, "is a symbolic link: give the real directory", True))
        elif not os.path.isdir(r):
            not_walked.append((r, "is not a directory on this host", True))
        elif outer:
            not_walked.append((r, f"is inside {outer[0]}: give one or the other", True))
        else:
            walk.append(r)
    return walk, not_walked


def real_names(path):
    """The names under which a walk can meet a directory: links above it are resolved, and it can be a link itself."""
    path = os.path.abspath(path)
    return {os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path)), os.path.realpath(path)}


def is_there(path):
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        pass                                 # it can't be seen from here, and that is something else
    return True


def skips_for(skips, names):
    """"/dir" is for every host and "web1:/dir" only for web1. A name without its domain matches any domain."""
    mine = []
    for skip in skips:
        m = re.fullmatch(r"([^/:]+):(/.*)", skip)
        if not m:
            mine.append(skip)
            continue
        wanted = m[1].lower()
        for name in (n.lower() for n in names if n):
            if wanted == name or ("." not in wanted and wanted == name.split(".")[0]) or (
                    "." not in name and name == wanted.split(".")[0]):
                mine.append(m[2])
                break
    return mine


# ---- disks: how many workers, and what may run at the same time ----

def find_disks(path, mountinfo, tree=False):
    """(names of the disks that hold this path, what kind they are). For a tree that can be a file server."""
    fstype, source = mount_of(path, mountinfo)
    if tree and fstype in NETWORK:
        return {source}, "network"
    dev = os.stat(path).st_dev
    pool = f"device {os.major(dev)}:{os.minor(dev)}"
    if os.major(dev) == 0:                   # btrfs, ZFS and others don't show their disk in st_dev
        if source.startswith("/dev/"):
            try:
                dev = os.stat(source).st_rdev
            except OSError:
                pass                         # in a container, or a name such as /dev/root: a disk of unknown kind
        elif fstype == "zfs":
            pool = "pool " + source.split("/")[0]
    disks = disks_under(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}")
    return set(disks) or {pool}, disk_kind(disks, _virtual_machine())


def mounts_now():
    with open("/proc/self/mountinfo") as f:
        return f.read()


def mount_of(path, mountinfo):
    """(filesystem type, source) of the mount that holds a path."""
    best, found = "", ("", "")
    for line in mountinfo.splitlines():
        left, right = line.split(" - ", 1)
        mount = _unescape(left.split()[4])
        if _under(path, (mount,)) and len(mount) >= len(best):
            fstype, source = right.split()[:2]
            best, found = mount, (fstype, _unescape(source))
    return found


def disks_under(node):
    """{disk: does it spin} for a block device in /sys, looking through partitions, LVM, encryption and RAID."""
    node = os.path.realpath(node)
    try:
        parts = os.listdir(os.path.join(node, "slaves"))
    except FileNotFoundError:
        parts = []
    if parts:
        disks = {}
        for part in parts:
            disks.update(disks_under(os.path.join(node, "slaves", part)))
        return disks
    while node != "/":
        flag = os.path.join(node, "queue/rotational")
        if os.path.exists(flag):
            with open(flag) as f:
                return {os.path.basename(node): f.read().strip() == "1"}
        node = os.path.dirname(node)
    return {}


def disk_kind(disks, virtual_machine):
    if virtual_machine:
        return "virtual"                     # no heads to move, even when it claims to spin
    if not disks:
        return "unknown"
    return "spinning" if any(disks.values()) else "SSD"


def workers_for(kind, job):
    if job.get("tree") and job.get("tree_jobs"):
        return job["tree_jobs"]
    if kind == "network":
        return 16
    if kind in ("spinning", "unknown"):
        return job.get("disk_jobs") or 4
    return job.get("jobs") or min(32, max(8, len(os.sched_getaffinity(0))))


def can_start(waiting, busy, limit):
    """The entries of waiting, (name, disks, ...), that share no disk with a running walk or with each other."""
    start, busy = [], list(busy)
    for entry in waiting:
        if len(busy) < limit and not any(entry[1] & disks for disks in busy):
            start.append(entry)
            busy.append(entry[1])
    return start


def _virtual_machine():
    """A virtual disk often claims to spin when it doesn't."""
    with open("/proc/cpuinfo") as f:
        return any(line.startswith("flags") and " hypervisor" in line for line in f)


# ---- changing ----

@contextlib.contextmanager
def _undisturbed():
    """Signals wait until this is done. Being killed after a change of owner would lose setuid and capabilities."""
    before = signal.pthread_sigmask(signal.SIG_BLOCK, (signal.SIGINT, signal.SIGTERM, signal.SIGHUP))
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, before)


def open_entry(path, folder=None):
    """A handle on the entry itself, which can't be used to read it. `folder` is the open directory that it is in. Without
    one, the whole path is checked: a user who swaps a directory in it for a link must not send us somewhere else."""
    if folder is not None:
        return os.open(os.path.basename(path), os.O_PATH | os.O_NOFOLLOW, dir_fd=folder)
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    if os.readlink(f"/proc/self/fd/{fd}") != trusted_path(path):
        os.close(fd)
        raise OSError(errno.ESTALE, "a directory in its path is a link, or was replaced while we were looking")
    return fd


def trusted_path(path):
    """The path with its links resolved, except for the last part. Only links that root made in a directory of root
    count, such as /data -> /srv/data. Any other one stays, and then this isn't where the entry really is."""
    path = os.path.abspath(path)
    return os.path.join(_trusted_folder(os.path.dirname(path)), os.path.basename(path))


@functools.lru_cache(maxsize=10_000)
def _trusted_folder(folder, depth=0):
    real = "/"
    for part in folder.split("/")[1:] if folder != "/" else ():
        above, real = real, os.path.join(real, part)
        st, holder = os.lstat(real), os.stat(above)
        if stat.S_ISLNK(st.st_mode) and st.st_uid == 0 == holder.st_uid and not holder.st_mode & 0o022 and depth < 40:
            real = _trusted_folder(os.path.normpath(os.path.join(above, os.readlink(real))), depth + 1)
    return real


def change(path, seen, uid, gid, folder=None):
    """Give one entry its new ids. `seen` is its stat from the scan, and None for an id means leave it.

    Returns (did we change it, what could not be put back or None). Raises OSError if nothing was changed.

    Everything goes through one handle on the entry itself, never through the path a second time, so a file or
    symbolic link swapped in meanwhile can't be changed by mistake."""
    fd = open_entry(path, folder)
    try:
        here = f"/proc/self/fd/{fd}"
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (seen.st_dev, seen.st_ino):
            raise OSError(errno.ESTALE, "it was replaced while we were looking")
        target = (seen.st_uid if uid is None else uid, seen.st_gid if gid is None else gid)
        if (st.st_uid, st.st_gid) == target:
            return False, None                # done already through another name (hard link)
        if (st.st_uid, st.st_gid) != (seen.st_uid, seen.st_gid):
            raise OSError(errno.ESTALE, "its owner changed while we were looking")

        # A change of owner clears setuid, setgid and capabilities on files, even for root. Some file servers also
        # clear setgid on directories.
        regular = stat.S_ISREG(st.st_mode)
        special = st.st_mode & (stat.S_ISUID | stat.S_ISGID) if regular or stat.S_ISDIR(st.st_mode) else 0
        capabilities = _capabilities(here) if regular else None
        with _undisturbed():
            os.chown(here, -1 if uid is None else uid, -1 if gid is None else gid)
            lost = _put_back(fd, here, special, capabilities)
            now = os.fstat(fd)
            if (now.st_uid, now.st_gid) != target:
                raise OSError(errno.EIO, "the server said yes, but kept the old owner")
            return True, lost
    finally:
        os.close(fd)


class PartlyChanged(OSError):
    """One of the two ACLs of a directory has its new ids, and the other one doesn't."""


def read_acls(path, handle=False):
    """{attribute: bytes}, straight from the filesystem: with ids, never names, and the rights before the mask."""
    found = {}
    for name in ACLS:
        try:
            found[name] = os.getxattr(path, name, follow_symlinks=handle)
        except OSError as problem:
            if problem.errno not in (errno.ENODATA, errno.EOPNOTSUPP):       # not supported by this kind of entry
                raise
    return found


def new_acl(raw, uid, gid):
    """(the ACL with the new ids, {"uid": old ids in it, "gid": the same}, was a new id in it already).

    The rights stay as they are. If the new id has an entry too, it gets the rights of both: an ACL can't have two."""
    if len(raw) % 8 != 4 or raw[:4] != b"\2\0\0\0":
        raise OSError(errno.EINVAL, "unknown kind of ACL")
    entries, found, joined = {}, {"uid": set(), "gid": set()}, False
    for tag, rights, number in struct.iter_unpack("<HHI", raw[4:]):
        kind = ACL_KINDS.get(tag)
        new = {"uid": uid, "gid": gid}[kind].get(number) if kind else None
        if new is not None:
            found[kind].add(number)
        key = (tag, number if new is None else new)
        joined |= key in entries
        entries[key] = entries.get(key, 0) | rights
    return (raw[:4] + b"".join(struct.pack("<HHI", tag, rights, number)
                               for (tag, number), rights in sorted(entries.items())), found, joined)


def change_acl(path, seen, uid, gid, folder=None):
    """Give the ids inside the ACLs of one entry their new numbers. Same answer as change().

    Each ACL is replaced in one step, so nobody loses access in between, and its mask stays as it was."""
    fd = open_entry(path, folder)
    try:
        here = f"/proc/self/fd/{fd}"
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (seen.st_dev, seen.st_ino):
            raise OSError(errno.ESTALE, "it was replaced while we were looking")
        special = st.st_mode & (stat.S_ISUID | stat.S_ISGID)
        changed = False
        with _undisturbed():
            try:
                for name, raw in read_acls(here, True).items():
                    new, found, _ = new_acl(raw, uid, gid)
                    if found["uid"] or found["gid"]:
                        os.setxattr(here, name, new)
                        changed = True
                for raw in read_acls(here, True).values() if changed else ():
                    left = new_acl(raw, uid, gid)[1]
                    if left["uid"] or left["gid"]:
                        raise OSError(errno.EIO, "the server said yes, but kept the old id in the ACL")
            except OSError as problem:
                if not changed:
                    raise
                lost = _put_back(fd, here, special, None)
                raise PartlyChanged(problem.errno, f"PARTLY changed, {problem.strerror}"
                                                   + (f", and lost {lost}" if lost else "")) from None
            return changed, _put_back(fd, here, special, None) if changed else None
    finally:
        os.close(fd)


def no_acls(path, fstype):
    """None if ACLs can be read here, or (why not, is that a problem)."""
    try:
        os.getxattr(path, ACLS[0])
    except OSError as problem:
        if problem.errno == errno.EOPNOTSUPP:
            if fstype in LOCAL:
                return "no ACLs on this filesystem", False
            if fstype == "nfs4":
                return ("NFSv4 doesn't show POSIX ACLs. Use an NFSv3 mount, or run this on the file server. NFSv4 ACLs "
                        "can't be changed with idremap"), True
            return "this mount doesn't show ACLs, but the server may have some", True
        if problem.errno != errno.ENODATA:
            return f"can't read ACLs: {problem.strerror}", True
    return None


def cannot_change(folder, uid, gid):
    """Try to give a new file in this directory new ids. Returns what is wrong, or None. Mode bits and mount options
    don't tell: root squash is decided by the server."""
    uid, gid = next(iter(uid.values()), None), next(iter(gid.values()), None)
    name = f".idremap-test-{os.getpid()}-{os.urandom(4).hex()}"
    # Everything goes through this handle: somebody could put a link in the place of the directory.
    try:
        there = open_folder(folder)
    except OSError as problem:
        return f"can't open it: {problem.strerror}"
    before, wrong = os.fstat(there), None
    try:
        try:
            fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=there)
        except OSError as problem:
            return f"can't make a test file there: {problem.strerror}{_squash(problem)}"
        try:
            os.fchown(fd, -1 if uid is None else uid, -1 if gid is None else gid)
            st = os.stat(name, dir_fd=there, follow_symlinks=False)
            for kind, wanted, got in (("uid", uid, st.st_uid), ("gid", gid, st.st_gid)):
                if wanted is not None and got != wanted:
                    wrong = f"a test file was given {kind} {wanted}, but the server made it {got}"
                    break
        except OSError as problem:
            wrong = f"can't change the owner of a test file there: {problem.strerror}{_squash(problem)}"
        finally:
            os.close(fd)
            try:
                os.unlink(name, dir_fd=there)
                os.utime(there, ns=(before.st_atime_ns, before.st_mtime_ns))       # people may choose by age
            except OSError as problem:
                wrong = wrong or f"can't clean up the test file {name}: {problem.strerror}"
    finally:
        os.close(there)
    return wrong


def open_folder(path):
    """Open a directory to read it, without following a link anywhere in the path. `path` has no links of its own, so if
    we end up somewhere else, somebody replaced a part of it."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags | os.O_NOATIME)
    except PermissionError:                  # only root and the owner may look without leaving a trace
        fd = os.open(path, flags)
    where = os.readlink(f"/proc/self/fd/{fd}")
    if where != path:
        os.close(fd)
        if where == path + " (deleted)":
            raise FileNotFoundError(errno.ENOENT, "it is gone")
        raise OSError(errno.ESTALE, "it was replaced or renamed while we were looking")
    return fd


def _squash(problem):
    return " (is there root squash on this path?)" if problem.errno in (errno.EPERM, errno.EACCES) else ""


def _capabilities(here):
    try:
        return os.getxattr(here, CAPABILITIES)
    except OSError as problem:
        if problem.errno in (errno.ENODATA, errno.EOPNOTSUPP):
            return None
        raise


def _put_back(fd, here, special, capabilities):
    lost = []
    try:
        mode = os.fstat(fd).st_mode
        if special & ~mode:
            os.chmod(here, stat.S_IMODE(mode) | special)
    except OSError:
        pass                                 # the check below notices
    missing = special & ~os.fstat(fd).st_mode
    lost += [name for bit, name in ((stat.S_ISUID, "setuid"), (stat.S_ISGID, "setgid")) if missing & bit]
    if capabilities is not None:
        try:
            os.setxattr(here, CAPABILITIES, capabilities)
        except OSError:
            lost.append(f"capabilities {capabilities.hex()}")
    return ", ".join(lost) or None


# ---- walking ----

class Walk:
    """One filesystem or directory, shared between several processes."""

    def __init__(self, root, rules, leave_out, jobs, timeout, list_matches, apply, tree=False,
                 snapshots=(), acl=False):
        self.root, self.rules, self.leave_out, self.list_matches = root, rules, leave_out - {root}, list_matches
        self.apply, self.tree, self.snapshots, self.acl = apply, tree, snapshots, acl
        self.device = os.lstat(root).st_dev
        self.started = time.time()
        self.deadline = self.started + (float("inf") if timeout is None else timeout)
        self.seen = fork.Value("q", 0)
        self.todo = fork.Queue()
        self.results = fork.Queue()
        self.pending = fork.Value("q", 1)      # directories given out and not finished
        self.stop = fork.Event()
        self.status = None
        # The first worker starts with the root. Putting it in the queue here would start a thread in this process, and
        # starting workers next to a thread can hang them.
        self.parent = os.getpid()
        self.workers = [fork.Process(target=self._work, args=(n == 0,), daemon=True) for n in range(jobs)]
        for w in self.workers:
            w.start()

    def finished(self):
        if self.status is None:
            if time.time() >= self.deadline:
                self.status = "timed out"
            elif any(w.exitcode is not None for w in self.workers):
                self.status = "a worker died"
            elif self.pending.value == 0:
                self.status = "complete"
        return self.status is not None

    def report(self, disks, kind):
        self.stop.set()
        total = _empty_counts()
        # On slow storage it can take a while until they notice. Their counts matter, so wait while they are alive.
        missing, patience = len(self.workers), time.time() + 600
        while missing:
            alive = any(w.is_alive() for w in self.workers)
            try:
                _add(total, self.results.get(timeout=1))
                missing -= 1
            except queue.Empty:
                if not alive or time.time() > patience:
                    self.status = "a worker died"
                    break
        for w in self.workers:
            w.join(timeout=5)
            if w.is_alive():
                w.terminate()
        match = total["match"]
        # A second name for an inode is one entry more, but no inode more.
        match["inodes"] = match["entries"] - match.pop("links") + len(match.pop("linked"))
        if self.status == "complete" and total["errors"]:
            self.status = "errors"
        try:
            if self.status == "complete" and os.lstat(self.root).st_dev != self.device:
                self.status = "went away while it was walked"
        except OSError:
            self.status = "went away while it was walked"
        emit("walked", path=self.root, status=self.status, seconds=round(time.time() - self.started, 1),
             disks=sorted(disks), kind=kind, jobs=len(self.workers),
             host_disk=self.tree and self.device == os.stat(HOST_DISK).st_dev, **total)
        return self.status == "complete"

    def enough(self):
        return self.stop.is_set()

    def _work(self, first):
        # The main process tells the workers when to stop, so that what they did is still reported.
        told = []
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, lambda *_: told.append(True))
        # If the main process was killed, nobody tells them any more.
        self.enough = lambda: bool(told) or self.stop.is_set() or os.getppid() != self.parent
        counts = _empty_counts()
        stack = []
        try:
            if first:
                stack.append(self.root)
                try:
                    self._look(self.root, os.lstat(self.root), counts)
                except OSError as problem:
                    _failed(counts, problem, self.root)
            while not self.enough():
                if not stack:
                    try:
                        stack.append(self.todo.get(timeout=0.1))
                    except queue.Empty:
                        continue
                while stack and not self.enough():
                    before = counts["entries"]
                    self._directory(stack.pop(), stack, counts)
                    with self.seen.get_lock():
                        self.seen.value += counts["entries"] - before
                    # Hand out the oldest directories when others may be idle. They tend to hold the most.
                    if len(stack) > 1 and self.todo.empty():
                        share = stack[:len(stack) // 2]
                        del stack[:len(share)]
                        with self.pending.get_lock():
                            self.pending.value += len(share)
                        for d in share:
                            self.todo.put(d)
                if not stack:                  # stopped early with work left: never count that as finished
                    with self.pending.get_lock():
                        self.pending.value -= 1
        finally:
            self.todo.cancel_join_thread()     # after a timeout, don't wait for others to take what is left
            self._send(counts)

    def _send(self, counts):
        """If the main process was killed, nobody reads them, and this process would wait for that forever."""
        self.results.put(counts)
        self.results.close()
        sending = threading.Thread(target=self.results.join_thread, daemon=True)
        sending.start()
        while sending.is_alive():
            if os.getppid() != self.parent:
                os._exit(1)
            sending.join(0.2)

    def _directory(self, path, stack, counts):
        try:
            folder = open_folder(path)
        except OSError as problem:
            _failed(counts, problem, path, folder=True)
            return
        try:
            # Looking into a directory can mount something there, and then these are not our entries.
            if os.fstat(folder).st_dev != self.device:
                if self.tree:
                    _failed(counts, None, path, OTHER_MOUNT)
                elif self._other_device(path, counts):
                    _failed(counts, None, path, NEW_MOUNT)             # it is gone again, but we didn't look
                return
            with os.scandir(folder) as entries:
                for n, e in enumerate(entries):
                    if n % 1000 == 0 and self.enough():            # asking takes a lock that all workers share
                        return
                    self._entry(folder, path, e, stack, counts)
        except OSError as problem:
            _failed(counts, problem, path, folder=True)
        finally:
            os.close(folder)

    def _entry(self, folder, above, e, stack, counts):
        path = os.path.join(above, e.name)
        if path in self.leave_out:           # before asking anything: a dead file server never answers
            return
        try:
            st = e.stat(follow_symlinks=False)
        except OSError as problem:
            _failed(counts, problem, path)
            return
        is_folder = stat.S_ISDIR(st.st_mode)
        if self.tree and is_folder:
            if e.name in self.snapshots:
                problem = not real_snapshots(st, os.fstat(folder), os.access(e.name, os.W_OK, dir_fd=folder))
                emit("not walked", path=path, why=MAYBE_NOT_SNAPSHOTS if problem else
                     "snapshots, which can't be changed", problem=problem)
                if problem:
                    _failed(counts, None, path, "not walked")
                return
            if st.st_dev != self.device:
                _failed(counts, None, path, OTHER_MOUNT)
                return
        elif is_folder and st.st_dev != self.device:
            st = self._other_device(path, counts)
            if not st:
                return
        self._look(path, st, counts, folder)
        if stat.S_ISDIR(st.st_mode) and st.st_dev == self.device:
            stack.append(path)

    def _other_device(self, path, counts):
        """The mounts are left out before the walk starts, so this one is newer, or it isn't a mount. Its stat if it is
        an ordinary directory again. Otherwise None, and it was reported."""
        mountinfo = mounts_now()
        if path in {_unescape(line.split()[4]) for line in mountinfo.splitlines()}:
            kind = mount_of(path, mountinfo)[0]
            if kind in VIRTUAL | IMAGES | NETWORK | NO_OWNERS:         # such as a container that was started
                emit("not walked", path=path, why=f"mounted while this was running ({kind})", problem=False)
            else:
                _failed(counts, None, path, NEW_MOUNT)
            return None
        try:
            st = os.lstat(path)
        except OSError as problem:
            _failed(counts, problem, path)
            return None
        if stat.S_ISDIR(st.st_mode) and st.st_dev != self.device:
            _failed(counts, None, path, SUBVOLUME)
            return None
        return st

    def _look(self, path, st, counts, folder=None):
        counts["entries"] += 1
        for kind, number in (("uid", st.st_uid), ("gid", st.st_gid)):
            counts["owners"][kind][number] = counts["owners"][kind].get(number, 0) + 1
        new_uid, new_gid = self.rules.new_ids(st)
        found = [(kind, old) for kind, old, new in (("uid", st.st_uid, new_uid), ("gid", st.st_gid, new_gid))
                 if new is not None]
        joined = False
        if self.acl:
            try:
                found, joined = self._in_acls(path, st, folder)
            except OSError as problem:
                _failed(counts, problem, path)
                return
        if not found:
            return
        match = counts["match"]
        if not self.rules.age_fits(st):
            match["too_new"] += 1
            return
        match["entries"] += 1
        if stat.S_ISREG(st.st_mode) and st.st_mode & (stat.S_ISUID | stat.S_ISGID) and not self.acl:
            match["special"] += 1
            match["special_examples"] = [*match["special_examples"], path][:EXAMPLES]
        if st.st_nlink > 1 and not stat.S_ISDIR(st.st_mode):
            match["links"] += 1
            if st.st_ino in match["linked"] or len(match["linked"]) < MANY_LINKS:
                match["linked"].add(st.st_ino)
            else:
                match["links_not_compared"] += 1
        match["joined"] += joined
        for kind, old in found:
            match[kind][old] = match[kind].get(old, 0) + 1
        if self.apply:
            try:
                if self.acl:
                    changed, lost = change_acl(path, st, self.rules.uid, self.rules.gid, folder)
                else:
                    changed, lost = change(path, st, new_uid, new_gid, folder)
            except OSError as problem:
                _failed(counts, problem, path, "" if isinstance(problem, PartlyChanged) else "not changed, ")
                return
            if lost:
                emit("not restored", path=path, lost=lost, mode=oct(stat.S_IMODE(st.st_mode)))
                _failed(counts, None, path, f"changed, but lost {lost}")
            if not changed:
                return
            match["changed"] += 1
        if self.list_matches:
            emit("file", path=path, uid=st.st_uid, gid=st.st_gid, new_uid=new_uid, new_gid=new_gid)

    def _in_acls(self, path, st, folder):
        """([(kind, old id), ...], did one of them have an entry for the new id as well)"""
        ids, joined = set(), False
        if not stat.S_ISLNK(st.st_mode):     # a link has no ACL, and asking would give the one of its target
            if folder is not None:
                path = f"/proc/self/fd/{folder}/{os.path.basename(path)}"
            for raw in read_acls(path).values():
                _, found, both = new_acl(raw, self.rules.uid, self.rules.gid)
                ids |= {(kind, old) for kind, olds in found.items() for old in olds}
                joined |= both
        return sorted(ids), joined


def real_snapshots(st, above, writable):
    """Is this what a file server shows, and not a directory that somebody gave the same name? The real ones belong to
    root, or are another filesystem, or another view of the directory above. Some look as if one could write there."""
    return st.st_dev != above.st_dev or st.st_uid == 0 or st.st_ino == above.st_ino or not writable


def _empty_counts():
    return {"entries": 0, "owners": {"uid": {}, "gid": {}}, "errors": 0, "error_examples": [], "vanished": 0, "vanished_folders": 0,
            "match": {"entries": 0, "uid": {}, "gid": {}, "too_new": 0, "changed": 0, "joined": 0, "links": 0,
                      "linked": set(), "links_not_compared": 0, "special": 0, "special_examples": []}}


def _add(total, part):
    for key, value in part.items():
        if isinstance(value, dict):
            _add(total[key], value)
        elif isinstance(value, set):
            total[key] |= value
        elif isinstance(value, list):
            total[key] = (total[key] + value)[:EXAMPLES]
        else:
            total[key] = total.get(key, 0) + value


def _failed(counts, problem, path, what="", folder=False):
    if isinstance(problem, FileNotFoundError):       # deleted while we were walking
        counts["vanished_folders" if folder else "vanished"] += 1
        return
    counts["errors"] += 1
    if len(counts["error_examples"]) < EXAMPLES:
        counts["error_examples"].append(f"{path}: {what}{problem.strerror if problem else ''}")


def batch(job, paths):
    """Change the entries that Starfish hands to one worker. `paths` are bytes, separated by zero bytes.

    Returns the answer Starfish expects: PATH, zero byte, text, zero byte, for each one that is fine. A path that is
    missing from the answer has failed. The reasons go to stderr, which Starfish keeps as the issues of the job."""
    ids = [{int(old): new for old, (new, _) in job.get(kind, {}).items()} for kind in ("uid", "gid")]
    rules = Rules(*ids, job.get("mtime"), job.get("atime"), job.get("now"))
    answer, failed = [], {}
    for path in paths.split(b"\0"):
        if not path:
            continue
        name = os.fsdecode(path)
        try:
            done = _change_one(name, rules, job.get("skip", []))
        except FileNotFoundError:
            if not_mounted(name):
                failed.setdefault("not there, and neither is its directory. Is the volume mounted on this agent?",
                                  []).append(name)
                continue
            done = "gone"
        except OSError as problem:
            failed.setdefault(problem.strerror or str(problem), []).append(name)
            continue
        answer += [path, done.encode()]
    for why, names in failed.items():
        print(f"idremap: {len(names)} {why}", file=sys.stderr)         # jobs.py compares this with the count of Starfish
        shown = [ascii(n)[1:-1] if "\n" in n or not n.isprintable() else n for n in names[:EXAMPLES]]
        if len(names) > EXAMPLES:
            shown.append(f"{len(names) - EXAMPLES} more")
        for n in shown:
            print(f"idremap: {why}: {n}", file=sys.stderr)
    return b"".join(word + b"\0" for word in answer)


def _change_one(path, rules, skip):
    st = os.lstat(path)
    new_uid, new_gid = rules.new_ids(st)
    if new_uid is None and new_gid is None:
        return "not on an old id"            # the catalog was behind, or another name of the file came first
    if _under(path, skip):
        return "skipped as asked"
    if not rules.age_fits(st):               # read or changed since the scan
        raise OSError(errno.EAGAIN, TOO_NEW)
    _, lost = change(path, st, new_uid, new_gid)
    if lost:
        raise OSError(errno.EIO, f"changed, but lost {lost} (mode was {oct(stat.S_IMODE(st.st_mode))})")
    return "changed"


def not_mounted(path):
    """For a path that is gone: the place where a volume should be mounted, or None. If the nearest directory that exists
    is on the disk that this host starts from, then this is no shared storage, only what lies under it."""
    folder, below = os.path.dirname(path), None
    while not os.path.isdir(folder):
        folder, below = os.path.dirname(folder), folder
    if os.stat(folder).st_dev != os.stat(HOST_DISK).st_dev:
        return None
    try:
        return below if os.listdir(folder) else folder
    except OSError:                          # it can't be seen, so it isn't known
        return folder


def set_priority(job):
    os.nice(job.get("nice", 19))             # the workers inherit it


def main():
    """A tree is different from a host's own disks in a few ways. Its ids belong to the whole site, so the accounts of
    this host don't matter. A mount inside it may hold files that were meant too, so that is a problem unless it is in
    roots or skip. And before anything changes, a test file shows whether owners can be changed there at all."""
    began = time.time()
    job = json.load(sys.stdin)
    tree, acl = job.get("tree") is True, job.get("acl") is True
    set_priority(job)
    emit("start", host=os.uname().nodename, root=os.geteuid() == 0, acl=acl)
    for r in job["roots"] if tree else []:
        try:
            os.listdir(r)                    # an automounter mounts it now, before we look at the mounts
        except OSError:
            pass                             # noticed below
    with open(job.get("mountinfo", "/proc/self/mountinfo")) as f:
        mountinfo = f.read()
    mountpoints = {_unescape(line.split()[4]) for line in mountinfo.splitlines()}

    etc = job.get("etc", "/etc")
    accounts = not tree or any(mount_of(os.path.realpath(r), mountinfo)[0] in LOCAL for r in job["roots"])
    uid = usable_ids("uid", job.get("uid", {}), local_names(os.path.join(etc, "passwd")) if accounts else {},
                     container_ids(os.path.join(etc, "subuid")))
    gid = usable_ids("gid", job.get("gid", {}), local_names(os.path.join(etc, "group")) if accounts else {},
                     container_ids(os.path.join(etc, "subgid")))
    rules = Rules(uid, gid, job.get("mtime"), job.get("atime"))

    names = {job.get("host", ""), os.uname().nodename}
    wanted = [os.path.abspath(s) for s in skips_for(job.get("skip", []), names)]
    skip = sorted({name for s in wanted for name in real_names(s)})
    containers = container_storage(mountinfo, job.get("etc", "/etc"))
    if job.get("roots"):
        roots, not_walked = plan_roots(job["roots"], mountpoints)
    else:
        roots, not_walked = plan_mounts(mountinfo, containers, skip)
    asked = [n for r in job.get("roots") or [] for n in {os.path.abspath(r), os.path.realpath(r)}]
    try:
        with open(os.path.join(etc, "fstab")) as f:
            missing = missing_mounts(f.read(), mountinfo, asked, roots, [*skip, *containers])
    except FileNotFoundError:
        missing = []
    if asked:                                # only the ones that matter for what was asked
        missing = [m for m in missing if _under(m[0], asked) or any(_under(r, (m[0],)) for r in asked)]
    if job.get("skip_missing_disks"):
        # Not one that was asked for by name: only an empty directory is left there, and that would look clean.
        missing = [(path, "in /etc/fstab but not mounted, skipped as asked", False)
                   if problem and not any(_under(r, (path,)) for r in asked) else (path, why, problem)
                   for path, why, problem in missing]
    missing = [(path, "skipped as asked", False) if _under(path, skip) else (path, why, problem)
               for path, why, problem in missing]
    # On one host this is a mistake. On many, a directory that only some of them have is normal, and _typos() in cli.py
    # notices if none of them has it.
    for_us = {os.path.abspath(s) for s in skips_for([s for s in job.get("skip", []) if not s.startswith("/")], names)}
    typos = [(folder, NO_SUCH_SKIP, tree or not job.get("host") or folder in for_us) for folder in wanted
             if not is_there(folder) and not any(_under(folder, (path,)) for path, _, _ in missing)]
    if job.get("only_skips"):                # a quick look before anything changes on any host
        for path, why, problem in typos:
            emit("not walked", path=path, why=why, problem=problem)
        emit("end", complete=not any(problem for _, _, problem in typos), seconds=round(time.time() - began, 1))
        return
    not_walked = [n for n in not_walked if n[0] not in {path for path, _, _ in missing}] + missing
    not_walked += [(r, "skipped as asked", False) for r in roots if _under(r, skip)]
    roots = [r for r in roots if not _under(r, skip)]
    not_walked += typos
    if job.get("apply") is True and any(problem for _, _, problem in typos):
        not_walked += [(r, "nothing was changed here, because a directory to skip doesn't exist", True) for r in roots]
        roots = []
    listed = {path for path, _, _ in not_walked}
    for paths, why in ((skip, "skipped as asked"), (containers, "container storage")):
        not_walked += [(p, why, False) for p in paths
                       if p not in listed and p not in roots and _under(p, roots) and os.path.isdir(p)]
    if job.get("roots"):
        inside = [(p, mount_of(p, mountinfo)[0]) for p in sorted(mountpoints)
                  if p not in roots and _under(p, roots) and not _under(p, [*skip, *containers])]
        not_walked += [(p, OTHER_MOUNT if tree or kind in LOCAL else f"another filesystem is mounted here ({kind})",
                        tree or kind in LOCAL) for p, kind in inside]
    if tree:
        for r in roots if job.get("apply") is True and (uid or gid) else []:
            why = cannot_change(r, uid, gid)
            if why:
                not_walked.append((r, why, True))
        roots = [r for r in roots if r not in {path for path, _, _ in not_walked}]
    without = [(r, no_acls(r, mount_of(r, mountinfo)[0])) for r in roots] if acl else []
    without = [(r, *why) for r, why in without if why]
    not_walked += without
    looked_at = bool(roots)                  # also when it turns out that there can't be ACLs
    if not looked_at and not job.get("roots") and mount_of("/", mountinfo)[0] in VIRTUAL | NETWORK | IMAGES \
            and not any(problem for _, _, problem in not_walked):
        not_walked.append(("/", "this host has no disks of its own", False))
        looked_at = True
    elif not looked_at and not any(problem for _, _, problem in not_walked):
        not_walked.append(("/", "no local filesystem was found to walk", True))
    roots = [r for r in roots if r not in {path for path, _, _ in without}]
    for path, why, problem in not_walked:
        emit("not walked", path=path, why=why, problem=problem)

    leave_out = mountpoints | set(containers) | set(skip)
    # Different disks at the same time, filesystems on the same disk one after the other.
    complete = looked_at and not any(problem for _, _, problem in not_walked)

    def gone(path):
        """Batch systems unmount a job's directory when it ends. That is only a problem if it was asked for by name."""
        nonlocal complete
        problem = bool(job.get("roots"))
        emit("not walked", path=path, why="went away before it was walked", problem=problem)
        complete &= not problem

    # Ctrl-C: let the workers finish the directory they are in, and report what was done until then.
    interrupted = []
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        # With nohup it goes on after the logout. SIGINT is ignored in every background job of a script, but it still
        # has to work, because idremap itself sends it.
        if number != signal.SIGHUP or signal.getsignal(number) != signal.SIG_IGN:
            signal.signal(number, lambda *_: interrupted.append(True))
    waiting, running, told, walked = [], [], time.time(), 0
    for r in roots:
        try:
            waiting.append((r, *find_disks(r, mountinfo, tree)))
        except FileNotFoundError:
            gone(r)
    while waiting or running:
        if interrupted:
            for walk, disks, kind in running:
                walk.status = "interrupted"
                walk.report(disks, kind)
            for root, _, _ in waiting:
                emit("not walked", path=root, why="interrupted before it was walked", problem=True)
            complete = False
            break
        for entry in can_start(waiting, [disks for _, disks, _ in running], job.get("max_disks") or 8):
            waiting.remove(entry)
            root, disks, kind = entry
            try:
                walk = Walk(root, rules, leave_out, workers_for(kind, job), job.get("timeout", 3600),
                            job.get("list", False), job.get("apply") is True, tree, job.get("snapshots") or (), acl)
            except FileNotFoundError:
                gone(root)
            else:
                running.append((walk, disks, kind))
                walked += 1
        for entry in list(running):
            walk, disks, kind = entry
            if walk.finished():
                running.remove(entry)
                complete &= walk.report(disks, kind)
        if job.get("progress") and time.time() - told >= job["progress"]:
            told = time.time()
            for walk, _, _ in running:
                emit("progress", path=walk.root, entries=walk.seen.value, seconds=round(told - walk.started))
        time.sleep(0.02)
    if roots and not walked and complete:
        emit("not walked", path="/", why="every filesystem went away before it was walked", problem=True)
        complete = False
    emit("end", complete=complete, seconds=round(time.time() - began, 1))


if __name__ == "__main__":
    if sys.version_info < (3, 9):            # fleet.py checks this too, but Starfish starts this file by itself
        sys.exit("needs Python 3.9 or newer, and " + sys.executable + " is " + sys.version.split()[0] + ": see --python")
    if sys.argv[1:2] == ["--batch"]:
        with open(sys.argv[2]) as job_file:
            the_job = json.load(job_file)
        sys.stdout.buffer.write(batch(the_job, sys.stdin.buffer.read()))
    else:
        main()
