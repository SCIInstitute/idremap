# Containers on old ids

Containers carry ids in places that no file scan reaches, and can bring old
ones back on disk months later:

```
idremap container check --config idremap.toml --hosts servers \
    --files /srv /opt
```

It only looks, and it is up to you (or the owner) to change what it finds.
On each host it asks Docker and Podman, also about stopped containers, and
shows where an old id is:

| It says | Meaning | What to do |
|---|---|---|
| `user`, `extra group`, `environment PUID` | set when the container was created | change it in the compose file or command, and create the container again |
| `user from the image` | the image says so | build the image again, or set another user for the container |
| `running` | its processes have that id now | if nothing else shows it, look at what the container does when it starts |
| a file and a line | it comes back when somebody creates the container again | change the file |

- **A restart is not enough.** A container keeps its ids until it is created
  again (`docker compose up --force-recreate`).
- It reads the compose files that the containers were made from, and the
  `.env` files and Dockerfiles next to them. `--files DIR ...` (or
  `container_files`) searches directories for more of them, and for
  Kubernetes YAML files.
- **It never prints a line of these files, or a value from the
  environment**, because they hold passwords. You get the name of the
  setting, the line number and the old id.
- `the user depends on UID` means a line such as `user: "${UID:-1000}"`
  without that setting in `.env`. Some shells set `UID` by themselves and
  others don't, so the same file gives another id for whoever starts it.
  Write the number down.
- `(redis in the image)` means that the number is an account of the image
  itself, by chance the same as your old id. That is fine as long as the
  container doesn't write to storage of the host. Low numbers such as 1000
  are often like that.
- `(next to the new one)` means a container that has the old and the new
  group. It works, and the old one can go.
- It needs root, or Docker doesn't answer. If root can't read a compose
  file, for example in a home directory with root squash, it counts as
  `NOT CHECKED`. Search that project with `--files` on a host that has no
  root squash for it.
- A line of more than 4,096 characters isn't searched, for example in JSON
  without line breaks. That file counts as `NOT CHECKED` too.
- **It doesn't see** files inside named Docker volumes, accounts baked into
  an image that no container uses by name, stopped containers of ordinary
  users with their own (rootless) Podman or Docker, and settings that exist
  only in a Kubernetes cluster. For the last one, look for `runAsUser`,
  `runAsGroup`, `fsGroup` and `supplementalGroups` in
  `kubectl get pods -A -o yaml`. `fsGroup` matters most: Kubernetes can give
  it to every file on a volume each time a pod starts.
