# agentbox

The container image behind the `agentbox` StatefulSet on k3s2: herdr, herd, Claude Code,
Gemini CLI, Copilot CLI and tetherd in one image, plus the entrypoint that resumes herd plans after a restart.

- Image: `git.apj.dev/lordmuffin/agentbox:sha-<7>` for every `main` commit and
  `:v<VERSION>` for a release (Forgejo), plus `ghcr.io/lordmuffin/agentbox:v<VERSION>` from
  the GitHub mirror's build. linux/amd64 only.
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
  with the `mcp__playwright__*` tools. `AGENTBOX_BROWSER_MCP=0` turns that off.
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

LifeOS lives on the PVC (`~/.claude`, with its USER tree at `~/.config/LIFEOS/USER`) and is
installed by running `/LifeOS setup` in Claude Code in the pod. The image provides only what
the PVC can't: bun (`BUN_VERSION`, sha256-checked, `/usr/local/bin/bun`), the `lifeos`
command and `lifeos-services.sh`.

`lifeos` (`/usr/local/bin/lifeos`) launches Claude with LifeOS's system prompt, which plain
`claude` doesn't load; every argument goes to LifeOS's launcher (`lifeos --local`,
`lifeos -r`). It is a command rather than the shell alias setup offers, because the PVC has
no `~/.profile`: an alias in `~/.bashrc` never reaches the login shells sshd, herdr and
Tether start, and neither did `~/.bun/bin` on PATH. Decline the alias step in setup. On
every start the entrypoint also links `~/.bun/bin/bun` to the image's bun when the volume
has none, because LifeOS's Pulse scripts and hook resolver call bun by that path.

LifeOS normally runs its core background services as systemd `--user` units, which a pod
with the entrypoint as PID 1 can't run. So setup here declines them by label (they are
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

Two things don't follow from the image alone. Sessions launched as plain `claude` (herd
plans, Tether) get `CLAUDE.md` but not LifeOS's system prompt; that loads only through
`lifeos`. And Conduit's app-focus source needs macOS, so in the pod its useful source is git commits
from the worktrees under `~/git/wt`, set in `~/.config/LIFEOS/USER/CONDUIT/config.json`.

`PULSE/Desktop` (the Electron app) can't build `node-pty` here (no compiler) and isn't used;
setup needs its packages installed with `bun install --ignore-scripts` in that directory
first.

## Bumping

1. Change the pin and its sha256 in the `Dockerfile`, or change the scripts.
2. Merge to `main`. The build pushes `sha-<7>` and moves `deploy/lab` to it.
3. To release, bump `VERSION` in a PR, merge it, and once `deploy/lab` has that commit push
   the tag `v<VERSION>` on it. `release.yml` retags lab's image and moves `deploy/live`
   ([deploy/README.md](deploy/README.md) §Release flow).
4. Until homelab-gitops swaps to the tenant, k3s2 still runs the StatefulSet pin in
   homelab-gitops `apps/services/agentbox/`: bump it there to the new `v<VERSION>@<digest>`
   by hand, as before. A pin ahead of its image leaves `agentbox-0` in `ImagePullBackOff`.

## Tests

    python3 -m unittest discover -s tests -t .

`tests/test_resume.py` covers which herd plans the entrypoint resumes,
`tests/test_resume_shell.py` the entrypoint's resume step against a fake herdr (the cap
and the herd tabs; needs `jq`), `tests/test_prune_sessions.py` which restored agent
bindings survive a prune, and
`tests/test_image.py` holds the Dockerfile, entrypoint and workflows to their rules, and
`tests/deploy/` the Kubernetes manifests (with `HOMELAB_GITOPS=<checkout>` and `kustomize`
for the checks that read platform files or render; see [deploy/README.md](deploy/README.md)).

## Actions secrets

| Secret | Source |
|---|---|
| `BUILDKIT_CA`, `BUILDKIT_CERT`, `BUILDKIT_KEY` | k3s2 Secret `buildkit/buildkit-client-tls` (homelab-gitops `docs/buildkit.md` §Clients). Refresh after cert-manager renews it, next on 2027-09-26. |
| `REGISTRY_TOKEN` | Forgejo token for user `lordmuffin`, scope `write:package`: the Forgejo build pushes `git.apj.dev/lordmuffin/agentbox`. (`GHCR_TOKEN`, `op://HomeLab/GHCR push token/token`, is now only for the GitHub mirror's build.) |
| `SOURCE_READ_TOKEN` | `op://HomeLab/agentbox build read token/token`: Forgejo user `agentbox-build`, Read on lordmuffin/tether and lordmuffin/herd, scope `read:repository`. Forgejo refuses secret names that start with `FORGEJO_`. |
