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
import json
import multiprocessing
import os
import queue
import re
import signal
import stat
import struct
import sys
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
ACLS = ("system.posix_acl_access", "system.posix_acl_default")     # the second one is what new files in it will get
ACL_KINDS = {0x02: "uid", 0x08: "gid"}       # entries for a named user or group. The others hold no id
OTHER_MOUNT = "another filesystem is mounted here: add it to --roots or --skip"
NEW_MOUNT = "mounted while this was running, so it was not walked: run it again"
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


def usable_ids(kind, id_map, names):
    """Drop ids that mean a different, local account on this host. Return {old: new}."""
    usable = {}
    for old, (new, name) in id_map.items():
        old = int(old)
        if old in names and name not in names[old]:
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

def plan_mounts(text, containers):
    """From /proc/self/mountinfo: (paths to walk, [(path, why not, is that a problem)])."""
    mounts = {}
    for line in text.splitlines():
        left, right = line.split(" - ", 1)
        _, _, device, root, path = left.split()[:5]
        path, root = _unescape(path), _unescape(root)
        mounts.pop(path, None)               # a later mount on the same path hides the earlier one
        mounts[path] = (device, root, right.split()[0])

    walk, not_walked = [], []
    for path, (device, root, kind) in mounts.items():
        if kind in VIRTUAL:
            if kind == "tmpfs" and not _under(path, ("/dev", "/run", "/sys", "/proc")):
                not_walked.append((path, "kept in memory (tmpfs)", False))
        elif _under(path, containers):
            not_walked.append((path, "container storage", False))
        elif kind in NETWORK:
            not_walked.append((path, f"network filesystem ({kind})", False))
        elif kind in NO_OWNERS:
            not_walked.append((path, f"no owners on this filesystem ({kind})", False))
        elif kind in IMAGES:
            not_walked.append((path, f"image or overlay ({kind})", False))
        elif kind not in LOCAL:
            not_walked.append((path, f"unknown filesystem type {kind}: use --roots if it should be walked", True))
        else:
            twin = _twin(path, mounts, walk, containers)
            if twin:
                not_walked.append((path, f"same files as {twin}", False))
            else:
                walk.append(path)
    return walk, not_walked


def _twin(path, mounts, walk, containers):
    """Another mount that already shows these files, as with a bind mount."""
    device, root, kind = mounts[path]
    for other, (other_device, other_root, _) in mounts.items():
        if other == path or other_device != device or _under(other, containers):
            continue
        if other_root == root:
            if other in walk:
                return other
        # btrfs subvolumes share a device but are separate trees, so only an identical root counts there.
        elif kind != "btrfs" and _under(root, (other_root,)):
            original = os.path.normpath(os.path.join(other, os.path.relpath(root, other_root)))
            # A walk stops at every mount. If one covers the original, such as a directory mounted onto itself, the
            # walk of `other` never gets to these files.
            if not any(m != other and _under(original, (m,)) and _under(m, (other,)) for m in mounts):
                return other
    return None


def _under(path, parents):
    return any(path == p or path.startswith(p.rstrip("/") + "/") for p in parents)


def _unescape(text):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), text)


def container_storage():
    found = {"/var/lib/docker", "/var/lib/containers", "/var/lib/containerd"}
    try:
        with open("/etc/docker/daemon.json") as f:
            settings = json.load(f)
        found |= {settings[k] for k in ("data-root", "graph") if settings.get(k)}
    except FileNotFoundError:
        pass
    try:
        with open("/etc/containers/storage.conf") as f:
            found |= set(re.findall(r'^\s*graphroot\s*=\s*"([^"]+)"', f.read(), re.M))
    except FileNotFoundError:
        pass
    return sorted(found | {os.path.realpath(p) for p in found})


def missing_mounts(fstab, mountinfo):
    """Local filesystems that /etc/fstab lists and that aren't mounted, such as on a dead disk. Only what is mounted
    can be walked, so without this check their files would silently be left out. Same result as plan_mounts[1]."""
    mounted = set()
    for line in mountinfo.splitlines():
        left, right = line.split(" - ", 1)
        if right.split()[0] != "autofs":     # that one only waits for someone to look inside
            mounted.add(_unescape(left.split()[4]))
    missing = []
    for line in fstab.splitlines():
        fields = line.split()
        if len(fields) < 3 or fields[0].startswith("#") or fields[2] not in LOCAL | {"auto"}:
            continue
        path = os.path.normpath(_unescape(fields[1]))
        if not path.startswith("/") or path in mounted or os.path.realpath(path) in mounted:
            continue
        if len(fields) > 3 and "noauto" in fields[3].split(","):
            missing.append((path, "in /etc/fstab as noauto, and not mounted now", False))
        else:
            missing.append((path, "in /etc/fstab but not mounted: is the disk missing?", True))
    return missing


def plan_roots(roots, mountpoints=()):
    """Check directories given by hand. Same result as plan_mounts. A root inside another one is fine if it
    is one of the mountpoints."""
    walk, not_walked = [], []
    roots = [os.path.abspath(r) for r in roots]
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
            dev = os.stat(source).st_rdev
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


def change(path, seen, uid, gid):
    """Give one entry its new ids. `seen` is its stat from the scan, and None for an id means leave it.

    Returns (did we change it, what could not be put back or None). Raises OSError if nothing was changed.

    Everything goes through one handle on the entry itself, never through the path a second time, so a file or
    symbolic link swapped in meanwhile can't be changed by mistake."""
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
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
            return True, _put_back(fd, here, special, capabilities)
    finally:
        os.close(fd)


def read_acls(path):
    """{attribute: bytes}, straight from the filesystem: with ids, never names, and the rights before the mask."""
    found = {}
    for name in ACLS:
        try:
            found[name] = os.getxattr(path, name)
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


def change_acl(path, seen, uid, gid):
    """Give the ids inside the ACLs of one entry their new numbers. Same answer as change().

    Each ACL is replaced in one step, so nobody loses access in between, and its mask stays as it was."""
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    try:
        here = f"/proc/self/fd/{fd}"
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (seen.st_dev, seen.st_ino):
            raise OSError(errno.ESTALE, "it was replaced while we were looking")
        special = st.st_mode & (stat.S_ISUID | stat.S_ISGID)
        changed = False
        with _undisturbed():
            for name, raw in read_acls(here).items():
                new, found, _ = new_acl(raw, uid, gid)
                if found["uid"] or found["gid"]:
                    os.setxattr(here, name, new)
                    changed = True
            for raw in read_acls(here).values() if changed else ():
                left = new_acl(raw, uid, gid)[1]
                if left["uid"] or left["gid"]:
                    raise OSError(errno.EIO, "the server said yes, but kept the old id in the ACL")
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
    path = os.path.join(folder, f".idremap-test-{os.getpid()}-{os.urandom(4).hex()}")
    before = os.stat(folder)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except OSError as problem:
        return f"can't make a test file there: {problem.strerror}{_squash(problem)}"
    try:
        os.fchown(fd, -1 if uid is None else uid, -1 if gid is None else gid)
        st = os.lstat(path)
        for kind, wanted, got in (("uid", uid, st.st_uid), ("gid", gid, st.st_gid)):
            if wanted is not None and got != wanted:
                return f"a test file was given {kind} {wanted}, but the server made it {got}"
    except OSError as problem:
        return f"can't change the owner of a test file there: {problem.strerror}{_squash(problem)}"
    finally:
        os.close(fd)
        os.unlink(path)
        os.utime(folder, ns=(before.st_atime_ns, before.st_mtime_ns))      # people may choose by age
    return None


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
        for _ in self.workers:
            try:
                _add(total, self.results.get(timeout=30))
            except queue.Empty:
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
        emit("walked", path=self.root, status=self.status, seconds=round(time.time() - self.started, 1),
             disks=sorted(disks), kind=kind, jobs=len(self.workers), **total)
        return self.status == "complete"

    def _work(self, first):
        signal.signal(signal.SIGINT, signal.SIG_IGN)       # never between a change of owner and putting setuid back
        counts = _empty_counts()
        stack = []
        try:
            if first:
                stack.append(self.root)
                try:
                    self._look(self.root, os.lstat(self.root), counts)
                except OSError as problem:
                    _failed(counts, problem, self.root)
            while not self.stop.is_set():
                if not stack:
                    try:
                        stack.append(self.todo.get(timeout=0.1))
                    except queue.Empty:
                        continue
                while stack and not self.stop.is_set():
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
            self.results.put(counts)

    def _directory(self, path, stack, counts):
        try:
            with os.scandir(path) as entries:
                # Looking into a directory can mount something there, and then these are not our entries.
                if self.tree and os.stat(path).st_dev != self.device:
                    _failed(counts, None, path, OTHER_MOUNT)
                    return
                for n, e in enumerate(entries):
                    if n % 1000 == 0 and self.stop.is_set():       # asking takes a lock that all workers share
                        return
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError as problem:
                        _failed(counts, problem, e.path)
                        continue
                    if e.path in self.leave_out:
                        continue
                    if self.tree and stat.S_ISDIR(st.st_mode):
                        if e.name in self.snapshots:
                            emit("not walked", path=e.path, why="snapshots, which can't be changed", problem=False)
                            continue
                        if st.st_dev != self.device:
                            _failed(counts, None, e.path, OTHER_MOUNT)
                            continue
                    elif stat.S_ISDIR(st.st_mode) and st.st_dev != self.device:
                        st = self._other_device(e.path, counts)
                        if not st:
                            continue
                    self._look(e.path, st, counts)
                    if stat.S_ISDIR(st.st_mode) and st.st_dev == self.device:
                        stack.append(e.path)
        except OSError as problem:
            _failed(counts, problem, path)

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

    def _look(self, path, st, counts):
        counts["entries"] += 1
        for kind, number in (("uid", st.st_uid), ("gid", st.st_gid)):
            counts["owners"][kind][number] = counts["owners"][kind].get(number, 0) + 1
        new_uid, new_gid = self.rules.new_ids(st)
        found = [(kind, old) for kind, old, new in (("uid", st.st_uid, new_uid), ("gid", st.st_gid, new_gid))
                 if new is not None]
        joined = False
        if self.acl:
            try:
                found, joined = self._in_acls(path, st)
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
                    changed, lost = change_acl(path, st, self.rules.uid, self.rules.gid)
                else:
                    changed, lost = change(path, st, new_uid, new_gid)
            except OSError as problem:
                _failed(counts, problem, path, "not changed, ")
                return
            if lost:
                emit("not restored", path=path, lost=lost, mode=oct(stat.S_IMODE(st.st_mode)))
                _failed(counts, None, path, f"changed, but lost {lost}")
            if not changed:
                return
            match["changed"] += 1
        if self.list_matches:
            emit("file", path=path, uid=st.st_uid, gid=st.st_gid, new_uid=new_uid, new_gid=new_gid)

    def _in_acls(self, path, st):
        """([(kind, old id), ...], did one of them have an entry for the new id as well)"""
        ids, joined = set(), False
        if not stat.S_ISLNK(st.st_mode):     # a link has no ACL, and asking would give the one of its target
            for raw in read_acls(path).values():
                _, found, both = new_acl(raw, self.rules.uid, self.rules.gid)
                ids |= {(kind, old) for kind, olds in found.items() for old in olds}
                joined |= both
        return sorted(ids), joined


def _empty_counts():
    return {"entries": 0, "owners": {"uid": {}, "gid": {}}, "errors": 0, "error_examples": [], "vanished": 0,
            "match": {"entries": 0, "uid": {}, "gid": {}, "too_new": 0, "changed": 0, "joined": 0, "links": 0,
                      "linked": set(), "links_not_compared": 0}}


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


def _failed(counts, problem, path, what=""):
    if isinstance(problem, FileNotFoundError):       # deleted while we were walking
        counts["vanished"] += 1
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
            done = "gone"
        except OSError as problem:
            failed.setdefault(problem.strerror or str(problem), []).append(name)
            continue
        answer += [path, done.encode()]
    for why, names in failed.items():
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
    if not rules.age_fits(st):
        return "left because of its age"
    _, lost = change(path, st, new_uid, new_gid)
    if lost:
        raise OSError(errno.EIO, f"changed, but lost {lost} (mode was {oct(stat.S_IMODE(st.st_mode))})")
    return "changed"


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
    accounts = not tree or any(mount_of(os.path.abspath(r), mountinfo)[0] in LOCAL for r in job["roots"])
    uid = usable_ids("uid", job.get("uid", {}), local_names(os.path.join(etc, "passwd")) if accounts else {})
    gid = usable_ids("gid", job.get("gid", {}), local_names(os.path.join(etc, "group")) if accounts else {})
    rules = Rules(uid, gid, job.get("mtime"), job.get("atime"))

    containers = container_storage()
    if job.get("roots"):
        roots, not_walked = plan_roots(job["roots"], mountpoints if tree else ())
    else:
        roots, not_walked = plan_mounts(mountinfo, containers)
    skip = [os.path.abspath(s) for s in skips_for(job.get("skip", []), {job.get("host", ""), os.uname().nodename})]
    try:
        with open(os.path.join(etc, "fstab")) as f:
            missing = missing_mounts(f.read(), mountinfo)
    except FileNotFoundError:
        missing = []
    asked = [os.path.abspath(r) for r in job.get("roots") or []]
    if asked:                                # only the ones that matter for what was asked
        missing = [m for m in missing if _under(m[0], asked) or any(_under(r, (m[0],)) for r in asked)]
    if job.get("skip_missing_disks"):
        # Not one that was asked for by name: only an empty directory is left there, and that would look clean.
        missing = [(path, "in /etc/fstab but not mounted, skipped as asked", False)
                   if problem and not any(_under(r, (path,)) for r in asked) else (path, why, problem)
                   for path, why, problem in missing]
    missing = [(path, "skipped as asked", False) if _under(path, skip) else (path, why, problem)
               for path, why, problem in missing]
    not_walked = [n for n in not_walked if n[0] not in {path for path, _, _ in missing}] + missing
    not_walked += [(r, "skipped as asked", False) for r in roots if _under(r, skip)]
    roots = [r for r in roots if not _under(r, skip)]
    listed = {path for path, _, _ in not_walked}
    for paths, why in ((skip, "skipped as asked"), (containers, "container storage")):
        not_walked += [(p, why, False) for p in paths
                       if p not in listed and p not in roots and _under(p, roots) and os.path.isdir(p)]
    if tree:
        not_walked += [(p, OTHER_MOUNT, True) for p in sorted(mountpoints)
                       if p not in roots and _under(p, roots) and not _under(p, [*skip, *containers])]
        for r in roots if job.get("apply") is True and (uid or gid) else []:
            why = cannot_change(r, uid, gid)
            if why:
                not_walked.append((r, why, True))
        roots = [r for r in roots if r not in {path for path, _, _ in not_walked}]
    without = [(r, no_acls(r, mount_of(r, mountinfo)[0])) for r in roots] if acl else []
    without = [(r, *why) for r, why in without if why]
    not_walked += without
    looked_at = bool(roots)                  # also when it turns out that there can't be ACLs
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
    signal.signal(signal.SIGINT, lambda *_: interrupted.append(True))
    waiting, running, told = [], [], time.time()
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
