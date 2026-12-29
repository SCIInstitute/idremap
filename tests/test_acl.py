# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Old ids inside ACLs. The owner of a file may put any id in its ACL, so all of this is real and needs no root."""
import errno
import json
import os
import shutil
import subprocess

import pytest
from test_walk import only, run  # noqa: F401 (run is a fixture)

from idremap import walk

OLD_U, NEW_U, OLD_G, NEW_G = 30001, 1200001, 40001, 1300001
UIDS = f"old,new,name\n{OLD_U},{NEW_U},alice\n"
GIDS = f"old,new,name\n{OLD_G},{NEW_G},lab\n"
MAPS = {"uid": {str(OLD_U): [NEW_U, "alice"]}, "gid": {str(OLD_G): [NEW_G, "lab"]}}
pytestmark = pytest.mark.skipif(not shutil.which("setfacl"), reason="needs the acl package")


def setfacl(path, *entries):
    subprocess.run(["setfacl", *(x for e in entries for x in ("-m", e)), str(path)], check=True)


def acl(path):
    """What getfacl says, which is not our own code. The part after a tab is only a comment."""
    r = subprocess.run(["getfacl", "-n", "-c", "-p", str(path)], capture_output=True, text=True, check=True)
    return {line.split("\t")[0] for line in r.stdout.splitlines() if line}


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "tree"
    (root / "shared").mkdir(parents=True)
    for name in ("user", "group", "none", "other"):
        (root / name).write_text("x")
    setfacl(root / "user", f"u:{OLD_U}:r--")
    setfacl(root / "group", f"g:{OLD_G}:rwx", "m::r--")                # the mask allows less than the entry says
    setfacl(root / "other", "u:30099:rw-")                             # an id that isn't in the map
    setfacl(root / "shared", f"d:g:{OLD_G}:rwx", f"d:u:{OLD_U}:r-x")   # only what new files will get
    (root / "link").symlink_to(root / "user")
    return root


def shape(root):
    return {p.name: (acl(p), p.stat().st_mode, p.stat().st_uid, p.stat().st_gid, p.stat().st_mtime_ns)
            for p in root.iterdir() if not p.is_symlink()}


def test_a_dry_run_counts_and_changes_nothing(idremap, tree):
    before = shape(tree)
    r = idremap("local", "acl", "--dry-run", "--roots", tree, uid=UIDS, gid=GIDS)
    assert r.returncode == 1 and "3 entries would change" in r.stdout, r.stdout + r.stderr
    assert f"uid {OLD_U} -> {NEW_U} (alice): 2" in r.stdout and f"gid {OLD_G} -> {NEW_G} (lab): 2" in r.stdout
    assert shape(tree) == before


def test_apply_changes_the_ids_and_nothing_else(idremap, tree):
    before = shape(tree)
    r = idremap("local", "acl", "--apply", "--roots", tree, uid=UIDS, gid=GIDS)
    assert r.returncode == 0 and "3 changed" in r.stdout, r.stdout + r.stderr
    swapped = {name: ({line.replace(str(OLD_U), str(NEW_U)).replace(str(OLD_G), str(NEW_G)) for line in lines}, *rest)
               for name, (lines, *rest) in before.items()}
    assert shape(tree) == swapped
    assert f"group:{NEW_G}:rwx" in acl(tree / "group") and "mask::r--" in acl(tree / "group")
    r = idremap("local", "acl", "--dry-run", "--roots", tree, uid=UIDS, gid=GIDS)
    assert r.returncode == 0 and "no ACL has an old id" in r.stdout


def test_files_without_an_acl_never_get_one(idremap, tree):
    idremap("local", "acl", "--apply", "--roots", tree, uid=UIDS, gid=GIDS)
    assert os.listxattr(tree / "none") == []


def test_a_new_file_gets_the_new_id(idremap, tree):
    idremap("local", "acl", "--apply", "--roots", tree, uid=UIDS, gid=GIDS)
    (tree / "shared/later").write_text("x")
    assert f"group:{NEW_G}:rwx" in acl(tree / "shared/later")


def test_rights_are_joined_when_the_new_id_is_there_already(idremap, tree):
    setfacl(tree / "user", f"u:{OLD_U}:r--", f"u:{NEW_U}:-w-")
    r = idremap("local", "acl", "--apply", "--roots", tree, uid=UIDS)
    assert f"user:{NEW_U}:rw-" in acl(tree / "user") and "1 entry had the new id too" in r.stdout, r.stdout


@pytest.mark.skipif(os.getuid() == 0, reason="no map may have root's id")
def test_owners_are_not_touched_and_that_is_said(idremap, tree):
    uid = os.getuid()
    r = idremap("local", "acl", "--dry-run", "--roots", tree, uid=f"old,new,name\n{uid},1200009,me\n",
                IDREMAP_VALID_OLD_UIDS="1000-9999999")
    assert r.returncode == 0 and "owners are not looked at" in r.stdout


def test_setuid_and_setgid_stay(idremap, tree):
    os.chmod(tree / "user", 0o6755)
    os.chmod(tree / "shared", 0o2775)
    idremap("local", "acl", "--apply", "--roots", tree, uid=UIDS, gid=GIDS)
    assert oct((tree / "user").stat().st_mode)[-4:] == "6755" and oct((tree / "shared").stat().st_mode)[-4:] == "2775"


def test_only_the_named_users(idremap, tree):
    idremap("local", "acl", "--apply", "--roots", tree, "--users", "alice", uid=UIDS, gid=GIDS)
    assert f"default:group:{OLD_G}:rwx" in acl(tree / "shared") and f"default:user:{NEW_U}:r-x" in acl(tree / "shared")


def test_a_local_account_on_the_old_id_is_left_alone(run, tree):
    events = run([tree], acl=True, apply=True, **MAPS, group=f"root:x:0:\nsomething:x:{OLD_G}:\n")
    assert only(events, "ignored")["name"] == "lab" and f"group:{OLD_G}:rwx" in acl(tree / "group")


def test_a_tree(idremap, tree):
    r = idremap("tree", "acl", "--dry-run", "--roots", tree, uid=UIDS, gid=GIDS)
    assert r.returncode == 1 and "3 entries would change" in r.stdout, r.stdout + r.stderr


def test_a_list_and_a_record(idremap, tree, tmp_path):
    r = idremap("local", "acl", "--apply", "--roots", tree, "--list-files", tmp_path / "list", uid=UIDS, gid=GIDS)
    assert r.returncode == 0
    listed = (tmp_path / "list").read_bytes().split(b"\0")
    assert {os.path.basename(p) for p in listed if p} == {b"user", b"group", b"shared"}
    assert [p.name for p in (tmp_path / "idremap-records").glob("*-local-acl.jsonl")]


@pytest.mark.parametrize("fstype, problem",
                         [("ext4", False), ("zfs", False), ("nfs4", True), ("nfs", True), ("cifs", True)])
def test_storage_that_shows_no_acls(tree, monkeypatch, fstype, problem):
    """On a local disk that means there are none. On a network filesystem the server can still have them."""
    def no(*a, **k):
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")
    monkeypatch.setattr(os, "getxattr", no)
    why = walk.no_acls(str(tree), fstype)
    assert why[1] is problem and ("NFSv4" in why[0]) == (fstype == "nfs4")


def test_no_acls_on_a_local_disk_is_complete(tree, monkeypatch, capsys):
    monkeypatch.setattr(walk, "no_acls", lambda path, fstype: ("no ACLs on this filesystem", False))
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"acl": True, "roots": [str(tree)], **MAPS})))
    monkeypatch.setattr(os, "nice", lambda n: 0)
    walk.main()
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[-1]["event"] == "end" and events[-1]["complete"]


def test_a_server_that_only_pretends(tree, monkeypatch):
    monkeypatch.setattr(os, "setxattr", lambda *a, **k: None)
    path = str(tree / "user")
    with pytest.raises(OSError, match="kept the old"):
        walk.change_acl(path, os.lstat(path), {OLD_U: NEW_U}, {})


def test_an_acl_we_do_not_understand_is_an_error():
    with pytest.raises(OSError, match="unknown"):
        walk.new_acl(b"\x03\0\0\0", {}, {})


def test_done_hosts_are_kept_apart():
    from idremap.fleet import job_key
    assert job_key({"uid": {}, "acl": True}) != job_key({"uid": {}})


def test_verify_looks_at_acls_when_asked(idremap, tree):
    args = ("verify", "run", "--trees", tree)
    r = idremap(*args, uid=UIDS, gid=GIDS)
    assert r.returncode == 0 and "ACLs: NOT CHECKED" in r.stdout, r.stdout + r.stderr
    r = idremap(*args, "--acls", uid=UIDS, gid=GIDS)
    assert r.returncode == 1 and "3 entries on old ids, 3 of them in ACLs" in r.stdout, r.stdout + r.stderr
    # Days that were clean without looking at ACLs don't count.
    assert "NOT CHECKED" in idremap("verify", "status", uid=UIDS, gid=GIDS).stdout
    assert idremap("verify", "status", "--acls", uid=UIDS, gid=GIDS).returncode == 1
