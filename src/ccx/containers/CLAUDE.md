# src/ccx/containers/

Creates, reuses and removes a project's containers and networks, and holds the host side of the OpenChamber
GUI. The contents of the proxy and gateway configuration belong in `network/`, those of the agent's in
`opencode/`. When to start or remove something is decided in `app/`.

## Modules

- `docker.py`: the `Docker` adapter. Compose runs the shared services; ccx runs each project's containers.
- `openchamber.py`: the GUI's administrator policy, password, port and HTTP check. It starts nothing: `Docker`
  runs the relay, and `runtime/openchamber.py` runs the processes in the agent container.

## Imports

`openchamber.py` may import only root modules, because `network/render.py`, `opencode/generated.py` and
`docker.py` import it. `Docker.build` imports `ccx.app.dependencies` inside the function, because `app/` is the
layer above. Keep it there.

## Reuse

- `ensure` reuses containers only if the hash in `stack.json` matches and all of them run. Anything new that
  affects a running container must go into `Docker.stack_hash`; otherwise an old container keeps the old rules.
  Add a case to `test_changed_input_recreates_the_containers`.
- Leave out of the hash what may change without a restart. `seed_config` copies `agent/opencode/` into the
  container at each open.
- `image_tag` hashes ccx's code, the version settings, the tools, the interface and the user's IDs. A new file
  type or build argument that changes the image must become part of it.

## Isolation

- The agent container joins only the internal network. It gets no real credentials, no published port and no
  `host.docker.internal`. Only the gateway reaches the host.
- Use `_common` for each new project container. It drops the capabilities, makes the root file system read-only,
  and sets the labels by which `remove` finds the container.
- Mount generated configuration read-only. Never mount the Docker socket.
- `remove` keeps the HOME volume, and removes containers one by one, because a bulk `docker rm` fails for all if
  one is already going.
- `gone` is not the opposite of `running`: it is true only if Docker confirms it. The watcher relies on that.
- Run Docker only through `self.runner`, with arguments as a list. Tests replace it.

## OpenChamber

- The GUI must follow the same rules as the terminal. `POLICY` allows only `ask`, because the other modes answer
  permission questions without the user. What the policy does not list is off.
- Only the relay publishes a port, on `127.0.0.1`. It has no credentials. Do not use the gateway for this,
  because the gateway holds the real keys.
- The relay starts after the agent container, because nginx looks up its name at the start.

## Checks

```bash
uv run --no-sync pytest tests/test_generated_docker.py  # commands, reuse, removal
uv run --no-sync pytest tests/test_openchamber.py       # policy, port, relay, processes
```

After an upgrade of OpenCode or OpenChamber, or a change to the relay or the policy, run the second file with
`CCX_RUN_DOCKER_TESTS=1`. It needs Docker and network access, because it builds the image.
`ccx verify` and `scripts/smoke.sh` check the isolation of real containers.

See "Docker runtime decision", "Topology", "GUI" and "Container reuse" in `docs/architecture.md`, and
`.opencode/skills/ccx-service-cli/SKILL.md`.
