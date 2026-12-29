# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Containers on old ids, with a pretend docker and a pretend /proc."""
import json
import os

import pytest

from idremap import containers
from idremap.local import scan, summarize_containers

ANN, LAB = 30001, 30050
IDS = {"uid": {str(ANN): "ann"}, "gid": {str(LAB): "lab"}}
MAPS = {"uid": f"old,new,name\n{ANN},1200001,ann\n", "gid": f"old,new,name\n{LAB},1200050,lab\n"}

DOCKER = """#!/usr/bin/python3
import json, sys
data = json.load(open({data!r}))
what = sys.argv[1:]
if data.get("broken"):
    sys.exit("Cannot connect to the Docker daemon")
if what[0] == "ps":
    print("\\n".join(c["Id"] for c in data["containers"]))
elif what[:2] == ["image", "ls"]:
    print("\\n".join(i["Id"] for i in data["images"]))
elif what[:2] == ["image", "inspect"]:
    print(json.dumps([i for i in data["images"] if i["Id"] in what]))
elif what[0] == "inspect":
    print(json.dumps([c for c in data["containers"] if c["Id"] in what]))
    if any(i not in [c["Id"] for c in data["containers"] if not c.get("gone")] for i in what if len(i) == 64):
        sys.exit("Error: No such object")
elif what[0] == "cp":
    import io, tarfile
    text = data["files"].get(what[1])
    if text is None:
        sys.exit("no such file")
    if text == "BROKEN":
        sys.exit(print("this is no archive"))
    t = tarfile.open(fileobj=sys.stdout.buffer, mode="w|")
    info = tarfile.TarInfo("x")
    if text.startswith("-> "):               # a symbolic link is copied as a link
        info.type, info.linkname, text = tarfile.SYMTYPE, text[3:], ""
    info.size = len(text)
    t.addfile(info, io.BytesIO(text.encode())); t.close()
else:
    sys.exit("this must never be called: " + " ".join(what))
"""


class Host:
    def __init__(self, path):
        self.path, self.data = path, {"containers": [], "images": [], "files": {}}
        (path / "proc/1").mkdir(parents=True)

    def container(self, letter, user="", state="running", env=(), groups=(), labels=None, restart="no", **more):
        c = {"Id": letter * 64, "Name": f"/{letter}-app", "State": {"Status": state}, "Image": "sha256:1",
             "Config": {"User": user, "Env": list(env), "Labels": labels or {}, "Image": "app:1"},
             "HostConfig": {"GroupAdd": list(groups), "RestartPolicy": {"Name": restart}}, **more}
        self.data["containers"].append(c)

    def process(self, pid, uid, gid, cgroup, groups=()):
        folder = self.path / f"proc/{pid}"
        folder.mkdir()
        (folder / "cgroup").write_text(f"0::{cgroup}\n")
        (folder / "status").write_text("Name:\tx\n" + f"Uid:{f'{chr(9)}{uid}' * 4}\nGid:{f'{chr(9)}{gid}' * 4}\n"
                                       f"Groups:\t{' '.join(map(str, groups))} \n")

    def look(self, docker=True, **job):
        (self.path / "data.json").write_text(json.dumps(self.data))
        command = self.path / "docker"
        if docker:
            command.write_text(DOCKER.format(data=str(self.path / "data.json")))
            command.chmod(0o755)
        return scan({**IDS, "engines": [str(command)], "proc": str(self.path / "proc"), **job},
                    script=containers.__file__, add_up=summarize_containers)


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def uses(entry):
    return {(u["kind"], u["old"], u["where"]) for u in entry["uses"]}


def test_no_containers_at_all(host):
    s = host.look(docker=False)
    assert s["complete"] and not s["containers"] and not s["not_checked"]


def test_settings_of_running_and_stopped_containers(host):
    host.container("a", f"{ANN}:{LAB}", restart="always")
    host.container("b", "0", "exited", groups=[str(LAB)])
    host.container("c", "1200001:1200050")
    s = host.look()
    a, b = s["containers"]
    assert uses(a) == {("uid", ANN, "user"), ("gid", LAB, "user")} and a["name"] == "a-app" and a["restart"] == "always"
    assert uses(b) == {("gid", LAB, "extra group")} and b["state"] == "exited"
    assert s["complete"] and s["looked_at"] == 3


def test_what_its_processes_really_run_as(host):
    """The entry point can change the id itself, and then no setting shows it."""
    host.container("a")
    host.process(50, ANN, 5, f"/system.slice/docker-{'a' * 64}.scope")
    host.process(51, 5, 5, f"/system.slice/docker-{'a' * 64}.scope", groups=[LAB])
    host.process(52, ANN, LAB, "/user.slice/user-30001.slice")               # not a container: "active check" has it
    [a] = host.look()["containers"]
    assert uses(a) == {("uid", ANN, "running"), ("gid", LAB, "running")}


@pytest.mark.parametrize("cgroup, name", [("/kubepods.slice/x/cri-containerd-{}.scope", "Kubernetes"),
                                          ("/user.slice/u/libpod-{}.scope", "unknown")])
def test_running_containers_that_docker_does_not_know(host, cgroup, name):
    host.process(50, ANN, 5, cgroup.format("d" * 64))
    [d] = host.look(docker=False)["containers"]
    assert d["name"] == "d" * 12 and name in d["engine"]


def test_ids_in_the_environment_but_never_a_secret(host):
    host.container("a", env=[f"PUID={ANN}", f"PGID={LAB}", f"PORT={ANN}", f"DB_USER_PASSWORD=secret{ANN}"])
    s = host.look()
    assert uses(s["containers"][0]) == {("uid", ANN, "environment PUID"), ("gid", LAB, "environment PGID")}
    assert "secret" not in json.dumps(s)


def test_a_name_is_looked_up_inside_the_container(host):
    host.container("a", "app", "exited")
    host.data["files"] = {"a" * 64 + ":/etc/passwd": f"root:x:0:0::/:/bin/sh\napp:x:{ANN}:{LAB}::/:/bin/sh\n"}
    s = host.look()
    assert uses(s["containers"][0]) == {("uid", ANN, "user"), ("gid", LAB, "user")} and s["complete"]


def test_a_name_that_cannot_be_looked_up_is_not_clean(host):
    host.container("a", "app", "exited")
    s = host.look()
    assert not s["complete"] and "app" in s["not_checked"][0]["why"]


def test_images(host):
    host.data["images"] = [{"Id": "sha256:1", "RepoTags": ["lab/app:1"], "Config": {"User": str(ANN)}},
                           {"Id": "sha256:2", "RepoTags": [], "Config": None}]
    host.container("a", str(ANN))
    s = host.look()
    assert s["images"][0]["name"] == "lab/app:1" and uses(s["images"][0]) == {("uid", ANN, "user")}
    assert uses(s["containers"][0]) == {("uid", ANN, "user from the image")}


def test_docker_that_does_not_answer_is_not_clean(host):
    host.data["broken"] = True
    s = host.look()
    assert not s["complete"] and "Cannot connect" in s["not_checked"][0]["why"]


def test_a_container_that_is_removed_meanwhile_is_fine(host):
    host.container("a", str(ANN))
    host.container("b", gone=True)
    assert host.look()["complete"]


COMPOSE = f"""\
services:
  one:
    user: "{ANN}:{LAB}"
    # user: "{ANN}"
    mem_limit: {ANN}
    group_add:
      - "5"
      - "{LAB}"
    ports: ["{ANN}:{LAB}"]
  two:
    user: "${{APP_UID:-{ANN}}}:${{APP_GID:-{LAB}}}"
    environment:
      - PGID={LAB}
"""


@pytest.fixture
def project(host, tmp_path):
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "docker-compose.yml").write_text(COMPOSE)
    (folder / ".env").write_text(f"APP_UID={ANN}\nDB_PASSWORD={ANN}\nTOKEN=uid={ANN}secret\n")
    host.container("a", labels={"com.docker.compose.project.config_files": str(folder / "docker-compose.yml"),
                                "com.docker.compose.project.working_dir": str(folder)})
    return folder


def lines(s, name):
    [f] = [f for f in s["files"] if f["path"].endswith(name)]
    return {(u["kind"], u["old"], u["line"]) for u in f["uses"]}


def test_compose_files_of_the_containers(host, project):
    s = host.look()
    assert lines(s, ".yml") == {("uid", ANN, 3), ("gid", LAB, 3), ("gid", LAB, 8), ("uid", ANN, 11), ("gid", LAB, 11),
                                ("gid", LAB, 13)}
    assert lines(s, ".env") == {("uid", ANN, 1)}
    assert "secret" not in json.dumps(s)


def test_an_id_that_depends_on_who_starts_it(host, project):
    """Some shells set UID by themselves and others don't, so the same file gives other ids."""
    [hint] = host.look()["variables"]
    assert hint["line"] == 11 and hint["names"] == ["APP_GID"]                # APP_UID is in .env


def test_a_compose_file_that_is_gone_or_unreadable(host, project):
    (project / "docker-compose.yml").unlink()
    s = host.look()
    assert s["complete"] and "gone" in s["not_checked"][0]["why"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_a_compose_file_that_cannot_be_read_is_not_clean(host, project):
    (project / "docker-compose.yml").chmod(0)
    assert not host.look()["complete"]


def test_looking_for_files_in_directories(host, tmp_path):
    folder = tmp_path / "stuff/deep"
    folder.mkdir(parents=True)
    (folder / "Dockerfile").write_text(f"FROM x\nRUN useradd -m -u {ANN} ann && chown -R {ANN}:{LAB} /app\n"
                                       f"USER {ANN}\n")
    (folder / "pod.yaml").write_text(f"securityContext:\n  runAsUser: {ANN}\n  fsGroup: {LAB}\n"
                                     f"  supplementalGroups: [5, {LAB}]\n")
    (folder / "run.txt").write_text(f"user: {ANN}\n")
    s = host.look(docker=False, files=[str(tmp_path / "stuff")])
    assert lines(s, "Dockerfile") == {("uid", ANN, 2), ("gid", LAB, 2), ("uid", ANN, 3)}
    assert lines(s, "pod.yaml") == {("uid", ANN, 2), ("gid", LAB, 3), ("gid", LAB, 4)}
    assert len(s["files"]) == 2 and s["complete"]
    assert not host.look(docker=False, files=[str(tmp_path / "nowhere")])["complete"]


def test_the_command(idremap, host, tmp_path):
    r = idremap("container", "check", "--files", tmp_path, **MAPS)
    assert r.returncode in (0, 2) and "container" in r.stdout, r.stdout + r.stderr
    (tmp_path / "compose.yaml").write_text(COMPOSE)
    r = idremap("container", "check", "--files", tmp_path, "--users", "ann", **MAPS)
    assert f"compose.yaml, line 3: uid {ANN} -> 1200001 (ann)" in r.stdout, r.stdout + r.stderr
    assert "line 8" not in r.stdout and "whoever starts it" in r.stdout and r.returncode in (1, 2)


# ---- what the first run on real hosts taught ----

def test_docker_runs_with_the_home_of_whoever_it_runs_as(host, monkeypatch):
    """sudo can keep HOME, and root often can't read that home directory."""
    monkeypatch.setenv("HOME", "/nowhere")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/nowhere")
    host.look()
    (host.path / "docker").write_text("#!/bin/sh\necho \"$HOME $XDG_CONFIG_HOME\" >&2\nexit 1\n")
    s = scan({**IDS, "engines": [str(host.path / "docker")], "proc": str(host.path / "proc")},
             script=containers.__file__, add_up=summarize_containers)
    assert "nowhere" not in s["not_checked"][0]["why"]


def test_an_old_group_next_to_the_new_one(host):
    host.container("a", groups=[LAB, 1200050])
    host.container("b", groups=[LAB])
    a, b = host.look(new_gid={str(LAB): 1200050})["containers"]
    assert a["uses"][0]["has_new"] is True and "has_new" not in b["uses"][0]


def test_an_account_of_the_image_itself(host):
    host.container("a")
    host.process(50, 999, LAB, f"/docker/{'a' * 64}")
    host.data["files"] = {"a" * 64 + ":/etc/group": f"root:x:0:\nredis:x:{LAB}:\n"}
    [use] = host.look()["containers"][0]["uses"]
    assert use["inside"] == "redis"


def test_pause_containers_of_kubernetes_are_not_leftovers(host):
    for pid, letter, name in ((50, "d", "pause"), (51, "e", "app")):
        host.process(pid, 65535, 65535, f"/kubepods.slice/x/cri-containerd-{letter * 64}.scope")
        (host.path / f"proc/{pid}/comm").write_text(name + "\n")
    s = host.look(docker=False, gid={"65535": "lab"})
    assert [c["name"] for c in s["containers"]] == ["e" * 12]
    assert any("pause" in n["why"] and not n["problem"] for n in s["not_checked"])


def test_many_files_with_the_same_problem_are_one_line(capsys):
    from idremap.cli import _print_containers
    s = {**summarize_containers([]), "host": "web1", "not_checked": [
        {"what": f"/srv/{n}", "why": "Permission denied", "problem": True} for n in range(7)]}
    _print_containers({"web1": s}, {})
    out = capsys.readouterr().out
    assert out.count("Permission denied") == 1 and "/srv/0" in out and "and 2 more" in out


@pytest.mark.parametrize("passwd", ["-> /nix/store/passwd", "BROKEN"])
def test_a_container_with_an_odd_passwd_does_not_hide_the_others(host, passwd):
    host.container("a", "app")
    host.container("b", str(ANN))
    host.data["files"]["a" * 64 + ":/etc/passwd"] = passwd
    host.process(7, ANN, 0, f"/docker/{'a' * 64}")
    s = host.look()
    assert [c["name"] for c in s["containers"]] == ["a-app", "b-app"], s
    assert "a-app" in str(s["not_checked"]) and "runs as app" in str(s["not_checked"]), s
