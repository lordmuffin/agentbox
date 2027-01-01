# agentbox

The container image behind the `agentbox` StatefulSet on k3s2: herdr, herd, Claude Code,
Gemini CLI, Copilot CLI, Antigravity CLI and tetherd in one image, plus the entrypoint that resumes herd plans after a restart.

- Image: `git.apj.dev/lordmuffin/agentbox:sha-<7>` for every `main` commit and
  `:v<VERSION>` for a release. No image is built on GitHub or pushed to GHCR any more.
  linux/amd64 only.
- Built by `.forgejo/workflows/build.yml` on the in-cluster buildkitd, which also moves the
  `deploy/lab` branch; `.forgejo/workflows/release.yml` turns a `v<VERSION>` tag into the
  release image and moves `deploy/live` ([deploy/README.md](deploy/README.md)).
- The workload's manifests and Flux entries are in [deploy/](deploy/): this repo is a Flux
  tenant of lordmuffin/homelab-gitops, which keeps the cluster-scoped objects and the
  operator doc (`docs/agentbox.md`). Until the platform swaps to the tenant
  (`deploy/PLATFORM-HANDOFF.md`), k3s2 still runs homelab-gitops' `apps/services/agentbox/`.

## Git over ssh

At start, before tetherd, `entrypoint.sh` installs a deploy key so `git clone git@git-ssh.apj.dev:...`
works with no TTY (tetherd's New session clone). Both inputs are optional mounts; when the key is
absent or empty nothing is touched and one line is logged.

| Env | Default | Installed as |
|---|---|---|
| `AGENTBOX_GIT_SSH_KEY_FILE` | `/run/secrets/agentbox/git-ssh/key` | `~/.ssh/id_ed25519` (0600, in `~/.ssh` 0700) |
| `AGENTBOX_GIT_SSH_KNOWN_HOSTS_FILE` | `/run/secrets/agentbox/git-ssh-known-hosts/known_hosts` | `~/.ssh/known_hosts` (0644) |

`~/.ssh/config` gets a `Host git-ssh.apj.dev` block (`IdentitiesOnly`, `StrictHostKeyChecking yes`,
`BatchMode yes`). Host trust comes only from the mounted known_hosts: no ssh-keyscan, no accept-new.
Without it the key is still installed, a warning is logged, and host verification fails. No ssh-agent
is started. Redone on every start. `docs/agentbox.md` (homelab-gitops) should list the mounts.

## Browser testing

The image carries Chromium (Debian's `chromium`, plus fonts), `playwright-core` and
`@playwright/mcp`, so an agent can test tether's PWA, or any other web app, in a real browser.
The pod has no display and no user namespaces, so Chromium always runs headless with
`--no-sandbox --disable-dev-shm-usage`; every entry point below sets that.

- **Claude Code MCP.** At start the entrypoint registers a `playwright` MCP server (user scope):
  the agent navigates, clicks, types, reads the page's accessibility tree and takes screenshots
  with the `mcp__playwright__*` tools. `AGENTBOX_BROWSER_MCP=0` turns that off. It registers a
  `tether` server (`tetherd mcp`: sessions, worktrees, diffs, approvals) the same way whenever
  tetherd starts, arena or not; `AGENTBOX_TETHER_MCP=0` turns that off.
- **`agentbox-browser`**, for the shell and for scripts:

      agentbox-browser check                                   # the install works
      agentbox-browser smoke http://localhost:7000 --device "Pixel 7"
      agentbox-browser shot http://localhost:7000 /tmp/home.png --viewport 390x844

  `smoke` exits 1 on any console error, uncaught page error, failed request or HTTP >= 400,
  and reports whether the PWA manifest loads and a service worker registered. `--expect-text`,
  `--expect-selector`, `--ignore REGEX` and `--screenshot` tune it.
- **Scripted flows**: `require('agentbox-browser')` gives `launch`, `newPage` (with device
  emulation), `watch` (collects the errors above) and `smoke`. `browser/examples/pwa-flow.cjs`
  is a template.
- A site behind a private CA needs `AGENTBOX_BROWSER_IGNORE_HTTPS_ERRORS=1`; the MCP server picks
  it up at the next start. Headed mode needs a display and is not supported.

## Go module cache

tether's `make test` (`go vet`, `go test`) needs its Go modules. The pod fetches them from
proxy.golang.org through an egress rule written as Google IP ranges, which drift
(`deploy/k8s/base/networkpolicy.yaml`), and `GOMODCACHE` is an emptyDir, so a restart empties it (on a satellite it is a claim, see
[Build cache](#build-cache)).
When the range drifts, `make test` fails with "can't download Go modules".

The `gomod` stage runs `go mod download` at `TETHER_REF` and the image ships the result at
`/opt/go-mod-seed` (root-owned, ~63 MB) as a `file://` proxy: `GOPROXY=file:///opt/go-mod-seed,https://proxy.golang.org`.
Go reads the baked modules first and only goes to the network for one the seed lacks (a
dependency added after `TETHER_REF`). Bump `TETHER_REF` and `VERSION` together, as for tetherd, to
refresh it. Verified by running `go vet` on tether with an empty module cache and only the
file proxy (no network fallback).

## Build cache

`GOCACHE`, `GOMODCACHE` and `npm_config_cache` point into `/var/cache/agentbox`. On the live, lab
and prod instances that is an emptyDir, gone with the pod. On the satellites, agentbox-hub and
agentbox-pc, it is the claim `agentbox-cache`, so saved builds survive a restart and an image release.

The claim's storage (`local-path`) enforces no size, so at each start, in the background, the
entrypoint's `start_cache_trim` measures the folder. Over `AGENTBOX_CACHE_MAX_GB` (GiB, default 20; 15 on agentbox-pc)
it clears, in this order, and stops as soon as the folder fits:

1. Go build entries, longest unused first;
2. with none left and still over, all of npm's cache;
3. still over after that, all Go modules, the slowest to fetch again.

It logs one line saying what went (`agentbox: cache: ...`). Under the limit, it does nothing and says nothing. It runs at a start only, so
between restarts the folder can grow past the limit; Go itself drops build entries unused for five
days. If the line says "still over", something else fills the folder, or could not be deleted:
empty it by hand, as below.

Go does not re-check a module it has unpacked, so npm and the modules are never deleted in place:
each is first renamed to a `removing-*` folder beside it, in one step, and deleted there. If the
pod stops half-way, the next start deletes what is left of that folder, also under the limit.

**A build that is running when the modules go can fail once; run it again.** The clean-up starts
just before the saved agents resume, so one of them may be building already. The same goes for
an npm install, and a tool started with `npx` runs from npm's cache, so it may need a restart.

**Emptying it is always safe.** Go and npm check their own entries and fetch or build again what is
missing or was cut off half-written, so nothing in there is worth keeping but time. If a build
fails oddly after a crash, or the folder is too big, run in the pod:

    chmod -R u+w /var/cache/agentbox/* && rm -rf /var/cache/agentbox/*

(Go makes its modules read-only, hence the `chmod`.) The next build is a slow one. A build running
at that moment can fail; run it again.

## homelab-gitops tests

homelab-gitops' `make test` runs kustomize (render, validators), conftest (policy-verify) and kubeconform (kubeconform), and
its `make lint` runs yamllint. All four are on PATH, so both targets work in a fresh checkout:

| What | Pin | Where |
|---|---|---|
| kustomize, conftest, kubeconform | homelab-gitops `tools.versions`, same sha256 (of the linux amd64 tarball) | `/usr/local/bin` |
| yamllint | homelab-gitops `requirements-dev.txt`, installed from the baked wheelhouse | `/opt/yamllint`, linked into `/usr/local/bin` |

The `testenv` stage also bakes every tool in `tools.versions` and a wheelhouse for
`requirements-dev.txt` into `/opt/homelab-test-env` (`TDD_PREBAKED`), so `make tools` and
`make deps` install offline into the checkout's `.tools/bin` and `.venv`, which its Makefile puts
ahead of PATH. When homelab-gitops bumps one of these pins, bump the matching ARG here
(`KUSTOMIZE_*`, `CONFTEST_*`, `KUBECONFORM_*`, `YAMLLINT_VERSION`) along with `HOMELAB_GITOPS_REF` and `VERSION`;
until then `make tools` still gets the new version into `.tools/bin`.

## jarvis-voice tests

lordmuffin/jarvis-voice's `make test` and `make test-all` need uv, Python 3.12, a PostgreSQL 16
and its `pg_dump`, which the pod can't fetch at run time: PyPI is not on its egress allowlist
(homelab-gitops `docs/agentbox.md` §Containment), and nor are Debian's mirrors or Playwright's
browser CDN. The image carries:

| What | Where | Why |
|---|---|---|
| uv, uvx (`UV_VERSION`, sha256-checked) | `/usr/local/bin` | `make deps`, `uv run` |
| uv's CPython 3.12 | `/opt/uv/python` (`UV_PYTHON_INSTALL_DIR`), root-owned | `server/.python-version` |
| A uv cache with every wheel `uv sync --frozen` installs for `server/` and `linux/`, hatchling, and actionlint-py | `/opt/uv/cache` (`UV_CACHE_DIR`), owned by `agent` | PyPI is unreachable |
| actionlint (`ACTIONLINT_VERSION`, sha256-checked) | `/usr/local/bin` | workflow lint without uvx |
| 1Password CLI `op` (`OP_VERSION`, sha256-checked) | `/usr/local/bin` | `op read` once a credential is provided; see §1Password CLI |
| PostgreSQL 16 server and client, from PGDG | `/usr/lib/postgresql/16/bin`, `pg_dump`/`pg_restore`/`psql` on PATH | the integration tests and `test_backup.py` |
| Temurin JDK 17 (`JDK_VERSION`, sha256-checked) | `/opt/jdk-17` (`JAVA_HOME`, on PATH) | the Android build's JDK |
| pytest for the system python3 (`python3-pytest`) | apt | `make lint`'s `scripts/lint` tests |

The cache is baked by the `jarvis-testenv` stage from jarvis-voice at `JARVIS_VOICE_REF` (a commit
on its GitHub main) with the same `uv sync --frozen` its `make deps` runs, and the build
proves it complete with an offline sync of a copy at another path. `UV_OFFLINE=1` is set for every
process: online, uv revalidates its cached index pages (the editable builds resolve hatchling, uvx
resolves actionlint-py) and fails when PyPI refuses the connection, so offline is the only mode
that works here. Offline, an unpinned `uvx --from actionlint-py` settles on the cached version
(`ACTIONLINT_PY_VERSION`). It also means uv downloads nothing, Python builds included; for a
one-off download over an allowed host, run `env -u UV_OFFLINE uv ...`. uv takes a lock in its
cache and writes entries on every sync, so the
cache is `agent`'s and its writes go to the container's writable layer, reset at every restart;
that needs the agent container's `readOnlyRootFilesystem: false` (deploy/k8s/base). Venvs live in
each checkout and are copied from the cache (`UV_LINK_MODE=copy`), because the cache and the PVC
are different filesystems.

When jarvis-voice changes `server/uv.lock`, `linux/uv.lock` or `server/.python-version`, bump
`JARVIS_VOICE_REF` and `VERSION`: until then uv fails on a changed dependency in the pod, saying
the network is disabled and the package is not in its cache, and everything else keeps working.

A full run, in a herdr pane (an ssh shell doesn't get the image's environment):

    make deps                        # uv syncs offline, npm ci over the allowed registry; its last step, the legacy pip install, fails
    agentbox-pg run make -k test-all # the legacy, e2e and legacy-ratchet steps fail here (below); -k runs the rest

What does not run here:

- **Legacy service** (`src/jarvis_voice`, `make test-legacy`, and `make deps`' last line). Its
  `requirements.txt` is unpinned and pulls faster-whisper's ML wheels (CTranslate2, PyAV, ONNX
  Runtime, several hundred MB), and Debian's python3 refuses a system-wide `pip install`. Not baked.
- **Playwright** (`make test-e2e`). jarvis-voice's `playwright.config.ts` launches Playwright's own
  Chromium build, which `npx playwright install` downloads from a CDN the pod can't reach. The
  image's Debian Chromium does run `@playwright/test` (1.64.0 against Chromium 156, checked in the
  pod) once the config passes it as `launchOptions.executablePath`, for example from
  `process.env.AGENTBOX_CHROMIUM`; that is a jarvis-voice change. Chromium's system libraries are
  already in the image (§Browser testing).
- **Android** (`make test-android`). It skips unless `ANDROID_HOME` is set as well as a JDK, and the
  image has no Android SDK (several hundred MB, under Google's SDK licence). The SDK's hosts and
  Maven Central answered from the pod on 2026-11-29, so an SDK on the home volume is possible,
  but they are not on the allowlist by name and may not stay reachable.
- **macOS and swiftlint**, which skip off macOS. **Docker**, so testcontainers: no privileged
  mode and no Docker socket in the pod; the Postgres below takes its place.

## PostgreSQL for tests

`agentbox-pg` runs a throwaway PostgreSQL 16 as the calling user: initialised on first use in
`$AGENTBOX_PG_DIR` (default `${TMPDIR:-/tmp}/agentbox-pg-<uid>`, the pod's `/tmp` emptyDir),
listening on `127.0.0.1:$AGENTBOX_PG_PORT` (5432) and a Unix socket in that 0700 directory, with
trust authentication and fsync off. Nothing starts it at pod start, and it is gone with the pod.

    agentbox-pg start               # prints postgresql://agent@127.0.0.1:5432/postgres
    agentbox-pg run make test-all   # start, then run the command with the variables below
    eval "$(agentbox-pg env)"       # PGHOST PGPORT PGUSER PGDATABASE JARVIS_LIVE_TEST_DATABASE_URL
    agentbox-pg status              # exit 3 when it isn't running
    agentbox-pg stop
    agentbox-pg destroy             # stop and delete the data directory

`JARVIS_LIVE_TEST_DATABASE_URL` is what jarvis-voice's server tests and its Playwright harness use
instead of a testcontainer. The bootstrap user is a superuser, so tests can create databases.
Trust on loopback means any process in the pod (all of them run as `agent`, or as root in a
NetBird sidecar) can connect; keep only test data in it. `destroy` deletes only a directory
`agentbox-pg` made.

## Tether Browser pane

tetherd's Browser pane (tether `docs/host-browser.md`) runs the same Chromium: the PWA's 🌐
button shows a headless Chromium on agentbox, so you can sign in to Forgejo or GitHub once and
open a repo's branch or compare page beside its agent. The entrypoint gives tetherd, and only
tetherd (agents' shells don't inherit them):

| Setting | Default | Why |
|---|---|---|
| `TETHER_BROWSER_BIN` | `$AGENTBOX_CHROMIUM` (`/usr/bin/chromium`) | tetherd would find `chromium` on `PATH` anyway; this pins it to the binary the Playwright tools use. |
| `TETHER_BROWSER_NO_SANDBOX` | `true` | The pod has no user namespaces, so a sandboxed Chromium exits with "No usable sandbox!". Without the sandbox a renderer exploit runs as `agent`; the pod is the boundary (tether `docs/host-browser.md` §Containers). |
| `TETHER_FORGE_WEB` | `git-ssh.apj.dev=https://git.apj.dev` | Origins are `ssh://git@git-ssh.apj.dev/...`; their web pages, and the URL bar's `auto` allow-list, are on `git.apj.dev`. |
| `TETHER_BLOCKS` | `true` | tetherd registers `list_blocks`, `get_block` and `run_block` (tether `docs/blocks.md`) only when started with `--blocks`; without it TetherMCP has no block tools. Each `run_block` opens a device approval and runs in a known worktree. Needs no data dir or extra egress. `false` turns it off. |

Set any of them on the StatefulSet to override; `TETHER_BROWSER=off` turns the pane off.
`tetherd doctor`'s `browser` line shows the Chromium version and the profile
(`~/.tether/browser/profile`, on the PVC, so sign-ins survive a restart). The pane needs a
signed-in login (the SSO proxy listener or the app's sign-in), not just a NetBird peer.

## NetBird (prod-k3s access)

The image carries the NetBird client (0.81.3, sha256-checked in the `Dockerfile`) and
`netbird-join.sh`, so agentbox can manage the Hetzner `prod-k3s` cluster over the overlay.
The policy is one way (`prod-k3s: agentbox to nodes`, group `prod-k3s-agentbox`, tcp 22 and
6443; homelab-gitops `docs/prod-cluster.md` §Agentbox access). **Off by default**: nothing
starts unless a setup key is present, and a failed join is logged and ignored, so it can never
stop agentbox from starting.

- **Setup key.** Made by hand in NetBird (auto-assigns `prod-k3s-agentbox`, reusable, short
  expiry) and kept in 1Password. It reaches the pod as a mounted Secret file,
  `/run/secrets/agentbox/netbird/setup-key` (`NB_SETUP_KEY_FILE` to move it), or as
  `NB_SETUP_KEY` (prefer the file: an env var shows in the pod spec). The entrypoint lifts it
  out of its own environment before herdr starts, so panes and agents do not inherit it; the
  script writes it to a 0600 file for `--setup-key-file`, deletes that after `netbird up`, and
  never puts it on argv or in a log. The peer's identity is kept on the home volume
  (`~/.config/agentbox/netbird`), so a restart reconnects instead of registering another peer.
  `AGENTBOX_NETBIRD=off` disables it even with a key.
- **Mode: userspace (netstack), no privileges.** The pod is non-root with every capability
  dropped and no `/dev/net/tun`, so the entrypoint runs the client in netstack mode: no root,
  no capability, no device. Netstack installs **no routes**, so `10.60.1.0/24` is not on the
  pod's network; reach the cluster through the SOCKS5 proxy on `127.0.0.1:1080`
  (`NB_SOCKS5_PORT`), the way `netbird-ci-join.sh` does in CI. Peers are reached, so use a
  node's overlay address (`netbird status` lists the `prod-k3s-*` peers):

      kubectl config set-cluster prod-k3s --server=https://<overlay-ip>:6443 \
        --proxy-url=socks5://127.0.0.1:1080 --certificate-authority=... --embed-certs
      ssh -o ProxyCommand='python3 -I /opt/agentbox/socks5-connect.py 127.0.0.1:1080 %h %p' root@<overlay-ip>
      curl -sk --socks5-hostname 127.0.0.1:1080 https://<overlay-ip>:6443/ping

  The merged policy's destination is the routed *subnet* group, not the nodes' overlay
  addresses, and netstack does not use subnet routes, so the overlay-address path needs a rule
  from `prod-k3s-agentbox` to the nodes group (as `prod-k3s: CI to nodes` has), and the API
  certificate must carry that address (or use `--tls-server-name`).
- **Mode: kernel, for the real `10.60.1.0/24` route.** `netbird-join.sh kernel` (or
  `NB_MODE=kernel`) installs a `wt0` interface and the route for the whole pod, so
  `https://10.60.1.11:6443` works unmodified and the policy needs no change. That needs root,
  `NET_ADMIN` and `/dev/net/tun`, which the agent container must never get. Run it as a
  **sidecar container of this same image** (a pod shares one network namespace), with
  `command: ["/opt/agentbox/netbird-join.sh", "kernel"]`, `runAsUser: 0`, `NET_ADMIN`, the
  tun device, and the same key Secret. It joins with `--disable-dns` (so the pod's cluster DNS
  is untouched), `--block-inbound` and `--disable-server-routes`. The k3s2 nodes are LXC
  containers, so `/dev/net/tun` must also be passed to the node CT.

`netbird-join.sh` is covered by `tests/test_image.py` against a fake `netbird`. A real join
needs a setup key and was not run by the change that added it.

## Restored agent sessions

herdr saves every pane it has opened in `~/.config/herdr/session.json`, including the
Claude session each pane was running, and restores all of them at once on start -- one
`claude --resume <id>` per bound pane, about 240 MB each. A box that has accumulated a
pane per feature worktree therefore asks for far more than its memory limit and is
OOM-killed part-way through the restore, on every restart, because the state that causes
it lives on the PVC.

`prune_sessions.py` bounds that. The entrypoint runs it before it starts herdr (a live
herdr rewrites `session.json` from memory and would undo it), keeping the newest
`$AGENTBOX_MAX_LIVE_AGENTS` bindings whose herd plan is still in progress -- the same
statuses `resume.py` resumes -- plus the `$AGENTBOX_MAX_ADHOC_AGENTS` (6) most recently
active sessions with no herd plan (the ones started from Tether or by hand), as long as
their Claude transcript was written to in the last `$AGENTBOX_ADHOC_MAX_AGE_HOURS` (24).
Everything else is stripped. Every pod replacement, including each image bump, ends all
running Claudes; the kept ones come back with `claude --resume`, the stripped ones as a
shell. A stripped pane keeps its place,
its directory and its scrollback and comes back as a plain shell; no transcript is
touched, and every stripped id is appended to
`~/.local/state/agentbox/pruned-sessions.tsv` so it can be picked up by hand:

    claude --resume <session-id>      # run in the pane's cwd

To see what a prune would do without writing anything, in the pod:

    /opt/agentbox/prune_sessions.py report

To prune by hand -- recovering a box that is already OOM-looping, or after changing the
cap -- the server has to be down, because herdr would otherwise overwrite the result:

    kubectl -n agentbox scale statefulset agentbox --replicas=0   # wait for the pod to go
    # then, with the PVC mounted in a pod that is not running herdr:
    /opt/agentbox/prune_sessions.py report                        # check first
    /opt/agentbox/prune_sessions.py apply
    kubectl -n agentbox scale statefulset agentbox --replicas=1

`apply` refuses to run while a herdr server is up; `--force` overrides that. Each run
backs `session.json` up beside itself as `session.json.<stamp>.bak`, so a prune can be
undone by moving the backup back with the server still down.

### Resume by hand

After herdr is up, the entrypoint resumes in-progress herd plans, newest first, under the
same `$AGENTBOX_MAX_LIVE_AGENTS` cap as the prune: an agent herdr already restored
counts toward it, and once that many plan agents are running it starts no more. Without
the cap, every in-progress plan got a fresh agent, the ones prune had just stripped
included, and a box with 17 running plans was OOM-killed at 14Gi on every start. Each plan
past the cap logs `agentbox: resume deferred <branch>` and keeps its state. To pick one up
once there is room, in the pod:

    herdr agent start <agent> --kind claude --pane <a pane in its worktree> -- --continue
    cd <source checkout> && herd plan -R <branch>

`<agent>` is the name the `resume` line logs. Each plan has one `herd <agent>` tab in the
`agentbox` workspace, reused on every start. Images up to 0.3.63 opened a new one each
time, and the entrypoint closes those duplicates, keeping the newest.

## LifeOS

Every agentbox has [LifeOS](https://github.com/danielmiessler/LifeOS), also one that starts on
an empty home volume. The image carries its release, v8.761.0, read-only in `/opt/lifeos`
(`LIFEOS_VERSION` and `LIFEOS_REF` in the Dockerfile), with bun (`BUN_VERSION`,
sha256-checked, `/usr/local/bin/bun`), the `lifeos` command and `lifeos-services.sh`. LifeOS
itself lives on the volume: `~/.claude`, with the personal files at `~/.config/LIFEOS/USER`.
A new install gets LifeOS's blank ones, except on agentbox-hub: that machine starts with a copy
of Andrew's and refreshes it at each start ([deploy/README.md](deploy/README.md) §Hub instance,
also for how to take it out).

**Installing.** On start, before the Claude hooks step, the entrypoint's `install_lifeos` looks
at `~/.claude/LIFEOS/VERSION`:

- There: nothing is installed or changed, whoever installed it. When it is not the image's
  version, both are logged.
- Missing: it runs LifeOS's own installer (`InstallAll.ts --yes --json`) for at most 300 s
  (`AGENTBOX_LIFEOS_INSTALL_TIMEOUT`). The installer fetches npm packages, so it needs
  registry.npmjs.org, and it takes about 1.1 GB of the volume. No package's install script runs.
- Any failure is one log line and the pod starts without LifeOS (or with part of it); the next
  start tries again. `~/.local/state/agentbox/lifeos-install.started` marks an unfinished
  install, `lifeos-install.done` one this step finished. A VERSION with neither was put there
  by hand.

`AGENTBOX_LIFEOS_INSTALL=off` skips the step. It is not `AGENTBOX_LIFEOS`, which is about the
background services below. Every line is `agentbox: lifeos-install: ...`.

**Approvals.** LifeOS ships a long `permissions.allow` list (`sed`, `mv`, `git commit`,
WebFetch, edits under `~/.claude` and more) that would run without a Tether approval. On an
install the entrypoint made, `lifeos_approvals` keeps it out at every start: from
`~/.claude/settings.json`, and, because LifeOS's SessionStart hook rebuilds that file, from
LifeOS's `settings.system.json` and through `USER/CONFIG/settings.user.json`, whose
`permissions.allow` it sets to `{"__merge": "remove"}` (or to this machine's own entries, when
it has any). LifeOS's deny and ask lists stay. The deny list applies to agents here too: it
refuses `python3 -c`, `perl -e` and a force push to main, for example. An install made by hand
keeps the permissions it has.

**Upgrading** is never automatic: an image with another version only logs both. To do it on
purpose, back up `~/.claude` and `~/.config/LIFEOS`, then run `/LifeOS setup` in Claude Code, or
the image's release in a shell in the pod:

    d=$(mktemp -d); printf '[install]\nignoreScripts = true\n' >"$d/.bunfig.toml"
    XDG_CONFIG_HOME=$d bun /opt/lifeos/Tools/InstallAll.ts --yes --mode upgrade --skill-root /opt/lifeos \
      --components statusline,tooltips,spinnerverbs,agents,commands,workflows \
      --decline-services pulse,pulse-menubar,deriver,conduit,conduit.insight,modelsync

then restart the pod, so the approvals and Claude hooks steps run on the result. Don't take v10
or later into the image as it is: it has no `LIFEOS_SYSTEM_PROMPT.md`, which `lifeos` needs.

**Plain `claude` and `lifeos`.** Tether and herd plans start plain `claude`. It gets LifeOS's
`CLAUDE.md`, skills and hooks, but not its system prompt: only the `lifeos` command loads that.

`lifeos` (`/usr/local/bin/lifeos`) launches Claude with LifeOS's system prompt, which plain
`claude` doesn't load; every argument goes to LifeOS's launcher (`lifeos --local`,
`lifeos -r`). It is a command rather than the shell alias setup offers, because the PVC has
no `~/.profile`: an alias in `~/.bashrc` never reaches the login shells sshd, herdr and
Tether start, and neither did `~/.bun/bin` on PATH. Decline the alias step in setup. On
every start the entrypoint also links `~/.bun/bin/bun` to the image's bun when the volume
has none, because LifeOS's Pulse scripts and hook resolver call bun by that path.

LifeOS normally runs its core background services as systemd `--user` units, which a pod
with the entrypoint as PID 1 can't run. So the install declines them by label (they are
recorded in `~/.claude/LIFEOS/USER/CONFIG/services.json`, so Doctor doesn't report them as
missing) and the entrypoint runs `lifeos-services.sh` instead, once it finds
`~/.claude/LIFEOS/PULSE/pulse.ts`:

- **Pulse**, supervised and restarted 30 s after it exits, on `127.0.0.1:31337` only. Reach
  it through the Tether Browser pane, an `ssh -L 31337:127.0.0.1:31337` over the herdr sshd,
  or `kubectl port-forward`. Nothing here sets `LIFEOS_PULSE_BIND_ALL`.
- **Conduit** (every `pollIntervalSec`, 120 s), its **insight builder** (hourly), the
  **deriver** (daily 03:00 pod time) and **model sync** (daily 05:10), with the commands
  and cadence of the shipped unit files. Each runs under its own `flock`; its last start is
  stamped in `~/.local/state/agentbox/lifeos/`, so a restart doesn't rerun a daily job.
  A daily job whose slot passed while the pod was down runs on the next tick.
- Not run: the Pulse menu-bar app (macOS only).

The insight builder, the deriver and model sync's carrier probe make model calls on the
pod's Claude login. Pulse adds one resident bun process (roughly 100-200 MB) to the pod's
memory. `AGENTBOX_LIFEOS=off` turns all of this off; `LIFEOS_PULSE=off` and
`LIFEOS_JOBS=off` turn off one half. Every line is `agentbox: lifeos ...`; Pulse's own
logs are in `~/.claude/LIFEOS/PULSE/logs/`.

Conduit's app-focus source needs macOS, so in the pod its useful source is git commits from the
worktrees under `~/git/wt`, set in `~/.config/LIFEOS/USER/CONDUIT/config.json`. `PULSE/Desktop`
(the Electron app) can't build `node-pty` here (no compiler) and isn't used; a setup by hand needs
its packages installed with `bun install --ignore-scripts` in that directory first.

## Claude hooks

tetherd learns about a Claude session only through Claude Code's hooks. Without them it records
nothing: no inbox entries, no phone pushes, permission prompts stay in the terminal, and the
Tether hub's sidebar has no `⋯` status menu (Mark done, Archive) for this computer's agents.

Right after pruning herdr's saved session, before herdr restores any agent, the entrypoint merges
`claude-hooks.json` (tether `docs/hooks.md`, "Sample `settings.json` hooks block") into
`~/.claude/settings.json` on every start:

- An event with no `tetherd hook` command gets the block's entry, after any hooks it already has.
- An event that already has one (shell or exec form, any path to `tetherd`) is left as it is, so
  a hand-tuned timeout or matcher survives. To drop an event, set `AGENTBOX_CLAUDE_HOOKS=off`
  and manage the file yourself.
- Other keys and hooks are kept. A `settings.json` that does not parse is left alone (logged).
- With tetherd down, the hook client prints nothing and Claude asks in the terminal, so the hooks
  are safe before tetherd starts.

Claude reads its hooks when a session starts, so sessions already running pick them up only after
a restart. `kubectl exec -n agentbox agentbox-0 -- tetherd doctor` should then show `ok   claude
hooks`. When tether's sample block changes, copy it to `claude-hooks.json` again.

## Forgejo MCP

The image carries [forgejo-mcp](https://github.com/raohwork/forgejo-mcp) (0.0.7, sha256-checked
in the `Dockerfile`), so agents get git.apj.dev as tools: issues, labels, milestones, comments,
pull requests and Actions runs (read), wiki pages and releases. It runs over stdio, one process
per Claude session, so there is no Deployment, Service or NetworkPolicy to add.

- **Token.** A dedicated Forgejo token, mounted at
  `/run/secrets/agentbox/forgejo-mcp-token/token` (`AGENTBOX_FORGEJO_MCP_TOKEN_FILE`), apart from
  `agentbox-forgejo-token` (fj's and herd's) so its scopes stay what this needs: `read:repository`
  and `read:user` for the reads, `write:issue` for issues, labels, milestones and comments.
  `forgejo-mcp-agentbox` (the command Claude runs) reads the file and hands the token to the
  server in its environment only: never in argv, `~/.claude.json` or a log line. The server asks
  Forgejo for its version at startup, so a bad token or an unreachable server makes it exit.
- **Registration.** At start, with a usable token, the entrypoint registers a user-scope `forgejo`
  server with Claude (`claude mcp`, in `~/.claude.json` on the PVC), so tools read
  `mcp__forgejo__<tool>`. Without a token it removes its own registration and logs
  `forgejo-mcp: no token, not registered`, so agents never see a server that can't start.
  `AGENTBOX_FORGEJO_URL` (default `https://git.apj.dev`) picks the Forgejo.
- **What asks.** The read tools in `forgejo-mcp-read-tools.txt` (the server's own `readOnlyHint`
  tools) are added to `~/.claude/settings.json` `permissions.allow`, one exact name each, so they
  never prompt. Every other tool, writes included, goes through Claude's permission hook, so it
  asks on the phone through tether. The entrypoint keeps every other key and entry in that file,
  drops a stale or hand-added `mcp__forgejo__` entry that isn't on the list (a wildcard would
  allow writes), and leaves a `settings.json` it can't parse alone.
- **Off.** `AGENTBOX_FORGEJO_MCP=off` skips all of it.
- **Bumping forgejo-mcp.** Change `FORGEJO_MCP_VERSION` and `FORGEJO_MCP_SHA256` in the
  `Dockerfile` (the sha256 is of the downloaded `forgejo-mcp.linux.amd64`; its `.sha1` companion
  is a sha1, useful only as a cross-check), run `tests/capture_forgejo_mcp_tools.sh` to redo
  `tests/fixtures/forgejo-mcp-tools.json` and `forgejo-mcp-read-tools.txt`, and read the read-list
  diff by hand before committing: a tool that gained a write must not be on it. The capture runs
  the server against codeberg.org, because git.apj.dev requires sign-in. Bump `VERSION`.

Still to do in homelab-gitops after this image is built and released (same order as
[Bumping](#bumping): the image first, the pin last):

- [ ] 1Password item `agentbox-forgejo-mcp-token`: a Forgejo token for the agent's user, scoped
  `read:repository`, `read:user`, `write:issue`.
- [ ] A `OnePasswordItem` for it in `apps/services/agentbox/onepassworditems.yaml`.
- [ ] A volume and mount at `/run/secrets/agentbox/forgejo-mcp-token` in `statefulset.yaml`.
- [ ] The StatefulSet's image tag bump to the release that has forgejo-mcp, once that image exists.

Until the mount exists the image runs as before: the step logs and skips.

## T3 Code

[T3 Code](https://t3.codes) 0.1.18, in `/opt/t3code` (root's, read-only for `agent`, not on `PATH`): a server
that runs Claude threads in this box and shows them in Andrew's T3 Code app beside his other machines. It is
in the image for every box and **on in agentbox-pc only**, at `https://t3-pc.lab.apj.dev`. Tether stays what
answers approvals: a thread is an ordinary Claude session, so tetherd's hooks (§Claude hooks) are in it.

**On or off.** `AGENTBOX_T3CODE=on`, set by `deploy/k8s/components/t3code`; anything else is off. To turn it
off in agentbox-pc, take the component and the patches `t3code-host.yaml` and `t3code-url.yaml` out of
`deploy/k8s/agentbox-pc/kustomization.yaml` and release. To turn it on in another box, add the component after
`satellite`, with that box's own host in two such patches; its namespace also needs the certificate
`lab-apj-dev-tls` (homelab-gitops, as in its #1258).

**How it runs** (`entrypoint.sh` §2e). It listens on the pod's address, port 3773, and nowhere else. Its data is
in `~/.t3code-server` (0700, on the home volume), so projects, threads and paired devices survive a restart of
the pod. It is restarted 10 seconds after it exits, longer each time up to 5 minutes, and never stops the box.
The pod's log says only that it started, stopped or exited, and the version. T3 Code's own output starts with a
working pairing link, so it goes to `~/.t3code-server/server.log` (0600, at most two files of about 1 MB). It is
not started, with a line that says why, when `/etc/t3code/policy.json` is missing or does not turn full access and
T3 Connect off, when port 3773 is taken (Andrew's trial script may have it), or when `server.log` is a link or a
pipe instead of a file. With no policy file T3 Code would run with no limits at all.

**The limits** are two files in the component, mounted read-only and owned by root:

- `policy.json`, T3 Code's [machine-wide policy](https://t3.codes/docs/managed-policy), which its server enforces
  for every device. No full access (Auto is the highest mode), new threads start in Supervised, T3 Connect off,
  usage reports off, no updates of itself or of Claude, other devices allowed, and Claude the only agent, because
  Tether's hooks are Claude's. No webhooks, no cookies from other browsers, no tunnel to the box's local ports, and
  no worktree commands out of a repository's `t3.json`. It also fixes which `claude` runs, with which arguments,
  config folder and environment. T3 Code's own server settings could say that too, but an agent here can write that
  file; it cannot write this one.
- `claude-settings.json`, which the policy gives every Claude thread with `--settings`: no bypass mode, and rules
  that keep agents from T3 Code's command, keys, database, settings and logs, and from linking this box to another
  machine. It is not in `~/.claude/settings.json`, which LifeOS rebuilds here. Threads can still use their worktrees
  and attachments, which are in the same folder. The rules for commands match the text of a command, so they stop
  an accident, not an agent that words it differently; the policy is the limit that holds.

A changed limit restarts the pod, since T3 Code reads its policy only when it starts. Check one with
`/opt/t3code/t3 policy check policy.json`.

**Pair a device.** On the home network, the tailnet or NetBird:

    kubectl -n agentbox-pc exec agentbox-0 -c agentbox -- agentbox-t3-pair

It prints one link, `https://t3-pc.lab.apj.dev/pair#token=...`, which works once, for 5 minutes, and gives that
device full control of T3 Code here, terminals included. Open it on the device, or paste it in the app under
Settings → Environments → Add environment. The box shows up as `agentbox-0`, the pod's name; rename it there.
Do not put the link in a chat or a note. Settings → Sharing & access lists the paired devices and removes one.

**Other machines.** T3 Code on another of Andrew's machines can link to this box, so that its agents can start and
follow threads here, and an agent client can use `https://t3-pc.lab.apj.dev/mcp`. Both need a code from the command
above (the part after `token=`) and end after 30 days. Either way a thread here gets Auto at most: one that asked
for full access was given Auto. `linkedEnvironments` is left out of the policy because `false` refuses links in both
directions. What holds back a link from this box to another machine is therefore: the other machine's pairing code,
which only its owner can make; and the rules above. agentbox-pc's egress is open to the whole homelab
(`deploy/README.md` §PC instance), so the network does not hold it back: every device and service at home, T3 Code on
the gaming PC included, can be reached from it. Do not give this box a pairing code of another machine.

The route passes every path of its one host. What each use was seen to need (0.1.18), for a route that passes less:

| Use | Paths |
|---|---|
| Paired device | `/pair`, `/assets/*` and the page's other files, `/api/auth/browser-session`, `/api/auth/session`, `/api/auth/websocket-ticket`, `/ws` (web socket); more of `/api/*` as it is used |
| MCP sign-in | `/.well-known/oauth-protected-resource` (also with `/mcp`), `/.well-known/oauth-authorization-server`, `/oauth/mcp/register`, `/oauth/mcp/authorize`, `/oauth/mcp/decision`, `/oauth/mcp/token`, `/oauth/mcp/revoke`; `authorize` leads to the page `/connect-agent`, which needs `/assets/*` and by the program's code `/oauth/mcp/approval` |
| MCP | `/mcp` |
| Link from another machine | `/.well-known/t3/environment`, `/oauth/mcp/register`, `/oauth/mcp/decision`, `/oauth/mcp/token`, `/oauth/mcp/revoke`, `/mcp`; by the program's code also `/api/links/thread` and what is under it, to follow a thread |

A link insists on https, and the MCP sign-in answers with the address it was asked at, so the proxy has to pass on
the host name and send `X-Forwarded-Proto: https`. For a web socket Traefik sends `wss` instead, which T3 Code does
not take for https: it refuses the app's connection to `/ws` with 401 (`url_mismatch`), although pairing works. The
route's middleware `t3code-forwarded-https` therefore sets `https` on every request.

**Raise the version.** The app on the Mac updates itself, and app and server must speak the same protocol, so
this pin has to follow: when the app says the server is behind, set `T3CODE_VERSION` and `T3CODE_SHA256` (its line
in the release's `SHA256SUMS`) in the `Dockerfile` and release. Read the release notes for the policy first: T3 Code
refuses to start on a key it does not know. After a release, try one Allow, one Deny and one command a rule blocks.

**Go back.** Turn it off as above, or go back to an older release. An older T3 Code may refuse a database that a
newer one has written; then move `~/.t3code-server` aside, which loses the threads and the paired devices.

**What it does not protect against.** T3 Code, its agents, tetherd and every other session here run as one user.
An agent that ignores its rules can read T3 Code's keys and data in this box, make itself a pairing link, stop
T3 Code or start another program. Only T3 Code's own threads have the rules, and a repository's or the home's Claude
settings can still allow a command, so that Supervised does not ask for it; other Claude sessions here have no such
rules. The policy holds against all of them, for the T3 Code that the entrypoint runs. Every pod in the cluster can
reach the sign-in page through Traefik, because NetBird's traffic looks like a pod's; pairing is the lock there.
Processes on the PC itself (the node) can reach the port directly. Between Traefik and the pod the traffic is
plain http, inside the cluster.

With nothing running it uses about 300 MB of memory. Unpacked it adds about 500 MB to the image.

## 1Password CLI

`op` is in the image (`OP_VERSION`, sha256-checked, from `cache.agilebits.com`), so an agent can
run `op read "op://<vault>/<item>/<field>"` once a credential is provided. The image ships none:
no service-account token and no 1Password item. How the pod authenticates for `op` itself is a
decision made in homelab-gitops, and `op` also needs egress to 1Password's hosts.

The entrypoint wires one thing: tetherd's approved secret requests (`tetherd secret read|run|inject`,
tether `docs/op-approvals.md`; every read is approved on the phone).

| Env | Default | Effect |
|---|---|---|
| `AGENTBOX_OP_TOKEN_FILE` | `/run/secrets/agentbox/op-service-account/credential` | If it exists and is non-empty, copied to a 0600 file in `AGENTBOX_RUNTIME_DIR` and named in `TETHER_OP_SERVICE_ACCOUNT_TOKEN_FILE`, which turns secret requests on. Absent or empty: the variable is unset, secret requests stay off, one line is logged. |

tetherd requires a regular 0600 file, and the mounted Secret is a group-readable symlink, hence
the copy. Only the path is exported: the token is never put in `OP_SERVICE_ACCOUNT_TOKEN` or any
other environment variable, so the phone approval stays the only way in through tetherd.

## Bumping

1. Change the pin and its sha256 in the `Dockerfile`, or change the scripts. The pull request
   runs the unit tests once (`test.yml`); nothing is built until it merges. A stage that
   downloads with curl needs `COPY curlrc /root/.curlrc` before it (or in a stage it is built
   from), which makes curl retry a dropped download; `tests/test_image.py` checks this.
2. Merge to `main`. `build.yml` runs the unit tests, builds with the registry cache (a bump of
   tetherd or herd leaves the npm install layer cached), pushes `sha-<7>` and moves `deploy/lab`
   to it.
3. To release, raise `VERSION` in a PR and merge it. The `release` job in `bump-tether.yml`
   tags the merge commit `v<VERSION>`; `release.yml` then waits for `deploy/lab` to have that
   commit, retags lab's image and moves `deploy/live`
   ([deploy/README.md](deploy/README.md) §Release flow).
4. Until homelab-gitops swaps to the tenant, k3s2 still runs the StatefulSet pin in
   homelab-gitops `apps/services/agentbox/`: bump it there to the new `v<VERSION>@<digest>`
   by hand, as before. A pin ahead of its image leaves `agentbox-0` in `ImagePullBackOff`.

## Tests

    python3 -m unittest discover -s tests -t .

CI runs this once per event: on a pull request by `test.yml`, on a push to `main` as the first
step of `build.yml` (see [CI](#ci)).

`tests/test_resume.py` covers which herd plans the entrypoint resumes,
`tests/test_resume_shell.py` the entrypoint's resume step against a fake herdr (the cap
and the herd tabs; needs `jq`), `tests/test_prune_sessions.py` which restored agent
bindings survive a prune, `tests/test_agentbox_pg.py` `agentbox-pg` against a fake `initdb`
and `pg_ctl`, `tests/test_wrapper.py` the `forgejo-mcp-agentbox` wrapper and
`tests/test_forgejo_mcp.py` the entrypoint's Forgejo MCP step (see [Forgejo MCP](#forgejo-mcp)),
`tests/test_claude_hooks.py` its Claude hooks step and the shipped hooks block (see
[Claude hooks](#claude-hooks); needs `jq`),
`tests/test_lifeos_install.py` the LifeOS install and approvals steps against a fake installer,
and, where there is a `bun`, LifeOS's own settings merge on the result (see [LifeOS](#lifeos)),
`tests/test_cache_trim.py` its build cache clean-up on a temporary folder (see
[Build cache](#build-cache)),
`tests/test_op_token.py` its 1Password token step against a fake tetherd (see
[1Password CLI](#1password-cli)),
`tests/deploy/test_t3code.py` T3 Code's limits and route, and its entrypoint step against a stand-in
program (see [T3 Code](#t3-code); needs `jq`),
`tests/test_image.py` holds the Dockerfile, entrypoint and workflows to their rules, and
`tests/deploy/` the Kubernetes manifests (with `HOMELAB_GITOPS=<checkout>` and `kustomize`
for the checks that read platform files or render; see [deploy/README.md](deploy/README.md)).

## CI

Forgejo Actions, in `.forgejo/workflows/`. Nothing runs on GitHub.

| Workflow | Runs on | What it does | Timeout |
|---|---|---|---|
| `test.yml` | pull request, by hand | the unit tests | 15 min |
| `tenant.yml` | pull request, by hand | homelab-gitops' tenant lint and `tests/deploy/` | 20 min |
| `build.yml` `build-and-push-buildkit` | push to `main`, by hand | the unit tests, then the image build (or a retag when nothing the image is made of changed) | 45 min |
| `build.yml` `move-lab` | after the build | moves `deploy/lab` | 10 min |
| `release.yml` `promote` | a `v*` tag, by hand | retags lab's image as `v<VERSION>`, moves `deploy/live` | 40 min |

- Tests run once per event. `test.yml` and `tenant.yml` skip a push to `main` because
  `build.yml` tests it; a branch with no pull request is not tested until one opens. A newer push
  to the same pull request cancels the run in flight.
- Image builds import and export a registry cache at `git.apj.dev/lordmuffin/agentbox:buildcache`,
  so a restarted buildkitd (its local cache is an emptyDir) does not mean a cold build. The
  export is `mode=min`: only the final image's layers go into the cache. `mode=max` would also
  cache every intermediate stage, including the clones of the private tether and herd repos, and
  that package is readable by other signed-in Forgejo users. A missing or failed cache never fails
  the build. `buildcache` is not a release tag and nothing deploys it.
- The light lane: `move-lab` and `promote` only run git, curl and `python3 deploy/channel.py`, so
  they take `runs-on: ${{ vars.LIGHT_RUNNER || 'ubuntu-latest' }}`. With the repository variable
  `LIGHT_RUNNER=light` they run on the small light runner pod (0.5 CPU, 512 MB); until it is set
  they run on a full runner as before. The build, `test.yml` and `tenant.yml` stay on full runners.
- The platform side of this (the runner pods, the cache, the numbers) is homelab-gitops
  `docs/ci-efficiency.md`.

The Dockerfile can still be built by hand against GitHub (`SOURCE_BASE=https://github.com/lordmuffin`
and a GitHub token with Contents: read on tether, herd and homelab-gitops as the
`forgejo_read_token` secret); that is a break-glass build, and no workflow does it.

## Actions secrets

| Secret | Source |
|---|---|
| `BUILDKIT_CA`, `BUILDKIT_CERT`, `BUILDKIT_KEY` | k3s2 Secret `buildkit/buildkit-client-tls` (homelab-gitops `docs/buildkit.md` §Clients). Refresh after cert-manager renews it, next on 2027-09-26. |
| `REGISTRY_TOKEN` | Forgejo token for user `lordmuffin`, scope `write:package`: the Forgejo build pushes `git.apj.dev/lordmuffin/agentbox`, the `buildcache` tag included. `GHCR_TOKEN` is not used anywhere in this repository. |
| `SOURCE_READ_TOKEN` | `op://HomeLab/agentbox build read token/token`: Forgejo user `agentbox-build`, Read on lordmuffin/tether and lordmuffin/herd, scope `read:repository`. Forgejo refuses secret names that start with `FORGEJO_`. |
