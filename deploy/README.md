# deploy/

agentbox's Kubernetes manifests and Flux entries. This repo is a Flux **tenant**
(homelab-gitops `docs/flux-tenants.md`): a release here changes what runs on k3s2 and
prod with no PR to homelab-gitops. The platform keeps one stub per cluster that names
the branch and entry directory, plus the cluster-scoped objects listed in
[PLATFORM-HANDOFF.md](PLATFORM-HANDOFF.md).

## Layout

```
deploy/
  flux/k3s2/live/    entry: Kustomization agentbox -> k8s/agentbox      (k3s2 today)
  flux/k3s2/lab/     entry: Kustomization agentbox -> k8s/agentbox-lab  (k3s2 once prod runs live)
  flux/prod/live/    entry: Kustomization agentbox -> k8s/agentbox-prod
  flux/k3s2/hub/     entry: Kustomization agentbox-hub -> k8s/agentbox-hub  (the second instance)
  flux/k3s2/pc/      entry: Kustomization agentbox-pc -> k8s/agentbox-pc    (the third, on the gaming PC)
  k8s/base/          every namespaced object, no namespace
  k8s/components/    kubectl-readonly, alerts (k3s2 only); image-live, image-lab (the channel pins);
                     satellite (what agentbox-hub and agentbox-pc share, the ticket-to-merge factory included)
  k8s/agentbox/      k3s2, live channel
  k8s/agentbox-lab/  k3s2, lab channel: the same instance, the lab image
  k8s/agentbox-prod/ prod, live channel; values.yaml and egress.yaml hold every prod difference
  k8s/agentbox-hub/  k3s2, namespace agentbox-hub: a satellite of the Tether hub (see Hub instance)
  k8s/agentbox-pc/   k3s2, namespace agentbox-pc: the same satellite on Andrew's gaming PC (see PC instance)
  channel.py         the image input key and the pin, for the workflows
```

There is one **live** agentbox per cluster, in namespace `agentbox`, plus on k3s2 two
instances of another kind, `agentbox-hub` (§Hub instance) and `agentbox-pc` (§PC instance). On k3s2 the live and lab
overlays are the same instance with a different image, and both entries name their
Kustomization `agentbox`, so moving the k3s2 stub between channels changes a path and
prunes nothing.

## Hub instance: agentbox-hub

A second instance on k3s2, in namespace `agentbox-hub`, running as a **satellite** of the
multi-tenant Tether hub (`https://tetherd-hub.apj.dev`). It is its own Flux tenant
(`deploy/flux/k3s2/hub/`, Kustomization `agentbox-hub`, overlay `deploy/k8s/agentbox-hub/`)
and shares only `deploy/k8s/base/` and the live image component with the live instance. What
makes it a satellite is in `deploy/k8s/components/satellite/`, shared with `agentbox-pc`. The
live instance's three overlays render exactly as before; `tests/deploy` pins that.

**Why a second namespace and not a second StatefulSet.** The base's names are not
unique-per-cluster, only per-namespace, which is how jarvis-live and jarvis-live-lab already
work. Reusing them (StatefulSet `agentbox`, so the pod is `agentbox-hub/agentbox-0`) means the
base is untouched and every namespaced name is free. The only things that can collide are
cluster-scoped, so the overlay adds none: it **reuses PriorityClass `agentbox`**, has **no
ClusterRole or binding** (no kubectl-readonly component), **no StorageClass or PV** (the home is
`local-path`; `agentbox-xfs` has one static PV, the live pod's) and **no Secret
`agentbox-ssh-pc-token`** (no PC ssh). Only the Namespace is new, made by the stub
(`PLATFORM-HANDOFF.md` §Hub instance has the stub and the full list).

**Where it runs.** `lxc-k3s2-agent-a` (pve2): critical-stateful, 4% CPU used. Not agent-c
(pve, runs agentbox-0 at about four cores) and not agent-b (pve3, the hub's node and failure
domain). Sized 250m/3Gi requested, 4 CPU/10Gi limit, because agent-a has 13.8Gi allocatable and
8.5Gi requested already. Home: 40Gi `local-path`.

**Saved builds survive a restart.** The Go and npm caches (`/var/cache/agentbox`) are on a claim of
their own, `agentbox-cache` (20Gi `local-path`, `k8s/agentbox-hub/cache-pvc.yaml`), not on the
base's emptyDir. It is out of the backups (the volume is still named `cache`), Flux never prunes it,
and emptying it is always safe: README §Build cache says how, and how its size is kept down.

**What a satellite keeps and drops** (`k8s/components/satellite/`):

| Kept | Why |
|---|---|
| herdr, herd, Claude Code, the image | that is the coding satellite |
| tetherd, as a satellite: `TETHER_HUB_URL`, `TETHER_HUB_SECRET_FILE`, `TETHER_SATELLITE_NAME`, `TETHER_HUB_SESSIONS=true` | the hub reaches this machine's sessions over the stream it dials out |
| tether HMAC key | tetherd will not start without its own |
| LifeOS, installed on the first start (README §LifeOS), with Andrew's personal files (below) | every session gets its `CLAUDE.md`, skills and hooks, as on agentbox-0 |
| `TETHER_LITELLM_URL` | offers "LiteLLM (local models)" in New session; Traefik `:8443` reaches it. No key comes with it |
| Gemini CLI and Antigravity | in the image; the egress list has the hosts they need |
| git ssh key, known hosts, Forgejo token, registry pull | clone, push, `fj`, image pull |
| the hourly backup of Andrew's LifeOS files (sidecar `lifeos-user-push`), **on agentbox-hub only** | it owns those files (below) |
| optional Anthropic API key | otherwise a login made in the pod |
| the Go and npm caches, on a claim instead of an emptyDir | the first Go build after a restart took over 10 minutes |
| the ticket-to-merge factory, **on**, with its runs from the hub (`TETHER_TSF`, `TETHER_TSF_FROM_HUB`), and its forge token | every box does the factory's work; the hub takes the tickets (§The factory) |
| the PDB, the PriorityClass | a drain does not evict a turn mid-flight, as on the live instance |

| Dropped | Why |
|---|---|
| proxy listener (`TETHER_PROXY_*`, port 7443, readiness probe, Service, ingress policy, `tetherd-server-tls` volume and Reloader annotation, `POD_IP`) | the satellite dials out, the hub reaches it over that stream |
| `TETHER_TENANCY=multi`, seal key, app sign-in (`TETHER_APP_*`, session key), `TETHER_ALLOWED_USERS`, VAPID key | hub-only; a satellite is never multi and the hub signs people in and pushes |
| `TETHER_SATELLITES` and the `andrew-gamingpc` item | a tetherd is never both hub and satellite; this is the hub's list |
| the factory's webhook secret and its classifier (URL, model, key) | the hub takes the webhook and classifies (§The factory) |
| the replay bench (`TETHER_TSF_BENCH_REPO`, its init container) | on agentbox-pc only (`k8s/agentbox-pc/tsf-bench/`) |
| `TETHER_ARENA` | the arena is Andrew's experiment. The `tether` MCP server (`tetherd mcp`) is no longer tied to the arena: the entrypoint registers it whenever tetherd starts, so this pod has it |
| suggestions, Jev and the litellm key | features of the tetherd that serves the PWA |
| sshd, the authorized-keys ConfigMap, `agentbox-ssh-pc` ServiceAccount/Role/RoleBinding | no PC ssh path |
| NetBird and its key | puts the pod on the prod overlay network; not wanted for a satellite |
| LifeOS's background jobs (`AGENTBOX_LIFEOS=off`): dashboard, activity capture, nightly model calls | off on both satellites, decided 2026-12-23. agentbox-0 runs them, and they stop when it goes |
| kubectl-readonly and alerts components | no cluster read for this pod; the alerts are k3s2-live's |
| the tether-mcp sidecar | this repo's base has none (the live pod's comes from the unmigrated homelab-gitops StatefulSet), so there was nothing to strip |

**Left out on purpose.** An agent session should find the same setup here as on agentbox-0.
These are access rights or jobs, not setup, so this machine does without them: the
ticket-to-merge factory's webhook and classifier (the hub has them; the runs are done here) and its
replay bench, LifeOS's background jobs, NetBird, sshd, read-only kubectl,
the 1Password token (`tetherd secret`) and the exe.dev key. `HUB_WITHOUT` in
`tests/deploy/test_agentbox.py` holds the full list, hub-only settings included, and a test
fails when the overlay drops or turns off anything else.

**Egress** (`k8s/components/satellite/egress.yaml`): Anthropic, Go modules, npm, GitHub, the Google
APIs (Gemini CLI), Antigravity, Traefik `:8443` (git.apj.dev, tetherd-hub.apj.dev and
litellm-proxy.lab.apj.dev), Forgejo ssh `:2222`, Loki. Not Forgejo upstream, superlogical or
Traefik `:8444`. The hub's address
192.168.10.20:443 is not a rule of its own: kube-router matches after DNAT, so the VIP never
matches; the Traefik `:8443` rule is what admits it, as it does git.apj.dev.

**Andrew's personal LifeOS files are on this machine.** agentbox-hub owns
`~/.config/LIFEOS/USER` and backs it up to `lordmuffin/lifeos-user` every hour. agentbox-0 did both
until it was retired. No other agentbox gets these files: a new install anywhere else has LifeOS's
blank ones.

- **Every hour** the sidecar `lifeos-user-push` (`k8s/agentbox-hub/lifeos-user-push/`) commits what
  changed and pushes `main`, never forced. A failure sends an alarm to ntfy. Without its key
  (item `agentbox-lifeos-user-push`) it logs `push off` and nothing is backed up; the platform's
  freshness check alarms after 36 hours.
- **At each start** the init container `lifeos-user-copy` (`k8s/agentbox-hub/lifeos-user-copy-configmap.yaml`)
  fetches with a read-only key, in at most a minute, and moves `main` forward if it can. It never throws
  local work away and never pushes. When this box and the repository have both changed, `main` stays as
  it is here, the repository's side is saved as branch `hub-remote-<date>-<time>`, and the hourly push
  alarms until someone merges that branch into `main`, in `~/.config/LIFEOS/USER`. Whatever goes wrong,
  it logs one line and lets the pod start.
- **The first start is the hand-over.** agentbox-0 owned the files until then, so that one start still
  resets `main` to the repository. What was here goes to a branch `hub-local-<date>-<time>` first, as
  before (the newest 20 are kept; they hold what LifeOS learned here until now). It then writes
  `~/.local/state/agentbox/lifeos-user-owner`. Until that file exists nothing can be pushed from here, and
  the push alarms. Delete it only to have the next start reset to the repository again.
- **Never two owners.** agentbox-0's push must be stopped before the release that brings this, and
  before that its last push must have gone through.
- A directory that is no git repository is moved to `USER.before-copy-<date>-<time>`, never deleted.
- **Every agent running here can read these files**, and change them: the change is backed up within the
  hour. The write key is mounted in the sidecar only, but an agent here can get at it (they run as the
  same user and share a home and `/run/agentbox`). It opens `lordmuffin/lifeos-user` and nothing else.

This overlay was written for a machine other people's agents run in. So **take the files out
before anyone else gets access to it**:

1. Decide who owns and backs up the files next; after step 2 nobody does. Check that the last push went
   through (the sidecar's log).
2. In `k8s/agentbox-hub/satellite.yaml` set `LIFEOS_USER_COPY` to `off` and delete the init container
   `lifeos-user-push` and its two volumes, and take `lifeos-user-push` out of `components:` in
   `kustomization.yaml`. Release. That stops the fetch and the push, but leaves the files.
3. Then remove them by hand, in the pod: `rm -rf ~/.config/LIFEOS/USER
   ~/.config/LIFEOS/USER.before-copy-* ~/.local/state/agentbox/lifeos-user-owner`. The directory holds
   the whole history, local branches included. Replace both deploy keys on `lordmuffin/lifeos-user`, the
   read-only one and the write key. To give LifeOS blank files again, run `/LifeOS setup` in Claude Code.

Notes agents made from these files elsewhere (session transcripts under `~/.claude/projects`,
for example) are not removed by this.

**The satellite's name.** A multi-tenant hub names a Computer's wire satellite
`<name>.<tenant id>` (tether docs/multi-tenant.md, computers.md §Tenants): `agentbox-hub.<12
characters of a-z0-9>`, known only once the tenant exists. Two ways in, and the overlay
holds `TETHER_SATELLITE_NAME=agentbox-hub`, right for the second only:

1. Add a Computer named `agentbox-hub` in the hub's PWA. The sheet shows the env block once,
   with `TETHER_SATELLITE_NAME=agentbox-hub.<tenant id>` and the secret. Put the secret in item
   `agentbox-hub-tether-hub-secret` and the name in `k8s/agentbox-hub/satellite.yaml`.
2. List it in the hub's own `TETHER_SATELLITES` (plain name, operator tenant) with the same item.

The name must match what the hub shows exactly or the hub refuses every request. Until the
secret exists the entrypoint logs "satellite off" and runs a plain tetherd.

### Secrets and 1Password items for agentbox-hub

Each item is its own, prefixed `agentbox-hub-`, in vault HomeLab. Three are not. Two are named in
homelab-gitops `docs/lifeos-user-backup.md`: the read-only `lifeos-user-readonly-deploy-key`, and
`agentbox-lifeos-user-push`, which is agentbox-0's own and moves here with the backup. The third is the
factory's `agentbox-tsf-forge-token`, agentbox-0's too and the same in every box. No other item is
shared with the live instance. Items are made by hand (nothing here creates them).

| Item (field) | Secret in `agentbox-hub` | Required | Value |
|---|---|---|---|
| `agentbox-hub-tether-hmac` (`key`) | `agentbox-tether-hmac` | yes | **new**, `openssl rand -hex 32`, never the live key |
| `agentbox-hub-tether-hub-secret` (`secret`) | `agentbox-tether-hub-secret` | no, without it: not a satellite | **new**, `openssl rand -hex 32`; the hub holds the same value |
| `agentbox-hub-registry-pull` (`.dockerconfigjson`) | `agentbox-registry-pull` | yes | may copy the live token (`read:package`), kept as its own item |
| `agentbox-hub-forgejo-token` (`token`) | `agentbox-forgejo-token` | yes | new token recommended; the live one is `lordmuffin`'s |
| `agentbox-hub-git-ssh` (`private-key`) | `agentbox-git-ssh` | no | **new** key, public half added in Forgejo |
| `agentbox-hub-anthropic-api-key` (`credential`) | `agentbox-anthropic-api-key` | no | new, or none: a subscription login made once in the pod |
| `lifeos-user-readonly-deploy-key` (`private-key`) | `agentbox-lifeos-user-readonly` | no, without it: LifeOS's blank files | **new** SSH key, public half a **read-only** deploy key on `lordmuffin/lifeos-user`; never the key of the hourly push |
| `agentbox-lifeos-user-push` (`private-key`) | `agentbox-lifeos-user-push` | no, without it: no backup | already there, nothing to make: the **write** deploy key agentbox-0's push used |
| `agentbox-tsf-forge-token` (`token`) | `agentbox-tsf-forge-token` | no, without it: the factory's runs open no pull request | already there, nothing to make (§The factory) |

No NetBird item, litellm key, op service account, VAPID, seal or app-session key.
`PLATFORM-HANDOFF.md` §Hub instance has the same list with the platform side.

## PC instance: agentbox-pc

The second coding satellite of the Tether hub, in namespace `agentbox-pc` on Andrew's gaming PC
(`andrew-gamingpc`), because agentbox-hub has no CPU left for a third session. Its own Flux tenant
(`deploy/flux/k3s2/pc/`, Kustomization `agentbox-pc`, overlay `deploy/k8s/agentbox-pc/`), on the live
channel, so it takes each release when agentbox-hub does. It does not exist until the platform's
stub is unsuspended (`PLATFORM-HANDOFF.md` §PC instance).

It is the same machine as agentbox-hub: everything §Hub instance says about what a satellite keeps
and drops, its egress and its saved builds holds here, and a test fails on any difference but these:

| | agentbox-hub | agentbox-pc |
|---|---|---|
| Node | `lxc-k3s2-agent-a`, on the critical-stateful allowlist | `andrew-gamingpc`, deliberately not on it (a written exception, homelab-gitops `docs/node-scheduling.md`) |
| Requests, limits | 250m/3Gi, 4 CPU/10Gi | 2 CPU/3Gi, 8 CPU/12Gi. The request keeps the sessions' share beside up to six Forgejo runners with 4 CPUs each; the limit has room for a factory run beside two sessions, which agentbox-hub's has not (§The factory) |
| The factory's replay bench | none | on (`k8s/agentbox-pc/tsf-bench/`). The factory itself is the same on both |
| Home, saved builds | 40Gi, 20Gi | 20Gi, 15Gi (`AGENTBOX_CACHE_MAX_GB=15`): the disk is shared with games |
| Name at the hub | `agentbox-hub` | `agentbox-pc`, in the hub's own `TETHER_SATELLITES` |
| LifeOS personal files | Andrew's, owned and backed up there | LifeOS's blank ones; nothing about Andrew's is in this overlay |

**While Andrew plays.** The pod tolerates no `gaming` taint: a running pod is not evicted, but one
that restarts then waits (Pending) until he stops. The node's permanent taint is only a preference
and does not keep it away.

**The first start** installs LifeOS: a few minutes and about 1.1 GB of the home. Then sign Claude in
once in the pod. Make the item `agentbox-pc-git-ssh` before it: the pod starts without it, but then
no session can push over ssh, and pushing often is what keeps work here safe (next paragraph).

**The home is replaceable by design.** It is on the PC's own disk (`local-path`). **Sessions here
commit and push often.** Lost with the PC: work that was not pushed (uncommitted files, local
branches, worktrees), session transcripts and herd plans, the Claude login, what LifeOS learned
here, tetherd's own database, and the saved builds. Everything else is made again by the first
start and a clone. Keep nothing here that exists nowhere else.

### 1Password items for agentbox-pc

Each is its own, prefixed `agentbox-pc-`, in vault HomeLab, made by hand; none is shared with
agentbox-hub or the live instance, except the factory's forge token (§The factory). Secret names and fields are as for agentbox-hub.

| Item (field) | Required | Value |
|---|---|---|
| `agentbox-pc-tether-hmac` (`key`) | yes | **new**, `openssl rand -hex 32` |
| `agentbox-pc-tether-hub-secret` (`secret`) | no, without it: not a satellite | **new**, `openssl rand -hex 32`; the hub reads the same item |
| `agentbox-pc-registry-pull` (`.dockerconfigjson`) | yes | a `read:package` token |
| `agentbox-pc-forgejo-token` (`token`) | yes | a new token |
| `agentbox-pc-git-ssh` (`private-key`) | not for the pod, but make it before the first start: without it, no git over ssh, so no push that way | **new** key (an SSH Key item, field `private key`), public half added in Forgejo with write access |
| `agentbox-pc-anthropic-api-key` (`credential`) | no | new, or none: a login made once in the pod |
| `agentbox-tsf-forge-token` (`token`) | no, without it: the factory's runs open no pull request | already there, nothing to make; the same item in every box |

## The factory: tickets to pull requests

Tether's ticket-to-merge pipeline (TSF, tether `docs/tsf.md`, "One factory over every machine"). **One
factory over every box:** the Tether hub takes Forgejo's webhook, classifies the ticket and keeps it in a
line. It gives the ticket to a connected box with room: the one with the fewest runs, then the lowest
load. There Claude builds it in a worktree of its own, and Andrew gets one approval on the phone. It never
merges: `TETHER_TSF_ALLOW_MERGE` is unset.

- **On in every box**, `agentbox-hub` and `agentbox-pc`, with the same settings
  (`k8s/components/satellite/`): `TETHER_TSF`, `TETHER_TSF_FROM_HUB`, the repositories, the build command,
  the forge, one run at a time. A new box on that component has the factory from its first day.
- **No box takes a webhook.** There is no listener, Service, webhook secret or classifier key on a box; both
  secrets are the hub's (homelab-gitops). A test fails on any of them, and on a second box that takes tickets
  without the hub: two such boxes could start the same run twice.
- **No room, or no box connected: the ticket waits in the hub's line.** When a box goes away during a run,
  the hub starts the ticket again on another box after 30 minutes, or asks a person when the run may already
  have acted. So the PC may sleep, be off or play games.

**What the entrypoint logs at start** (`kubectl logs agentbox-0 -c agentbox`):

| Line | Meaning |
|---|---|
| `tetherd tsf on (runs from the hub)` | as it should be |
| `tetherd tsf off: runs come from the hub, and this box is no satellite ...` | no usable hub secret: the box starts, without the factory |
| `tetherd tsf pull requests off: no forge token at ...` | 1Password item `agentbox-tsf-forge-token` (field `token`) is missing: a run ends ready for review. It is agentbox-0's own item, the same in every box |
| `tetherd tsf: no checkout at ...` or `... is on git-ssh.apj.dev ...` | the clone below is missing or has the wrong origin |

### The clone each box needs, once

By hand, before the first run: sign Claude in, and clone tether to `~/git/tether`. Nothing makes that clone,
and a run fails without it. Its `remote.origin.url` must be on `git.apj.dev`: tetherd opens no pull request
from a checkout whose origin is `git-ssh.apj.dev`. Check it, for the other box with `-n agentbox-pc`:

```sh
kubectl -n agentbox-hub exec agentbox-0 -c agentbox -- git -C /home/agent/git/tether config --get remote.origin.url
```

It must say `https://git.apj.dev/lordmuffin/tether.git`. When there is no checkout, first run, in the pod:

```sh
git clone ssh://git@git-ssh.apj.dev/lordmuffin/tether.git ~/git/tether
```

Then, in the pod, **both** lines, in this order:

```sh
git config --global url."ssh://git@git-ssh.apj.dev/".insteadOf "https://git.apj.dev/"
git -C ~/git/tether remote set-url origin https://git.apj.dev/lordmuffin/tether.git
```

The first keeps fetch and push working. The boxes have no https login for git, so with the second line alone
every session in this checkout and its worktrees could no longer fetch or push, and a run would start from
old code. With it git still goes over ssh, with the box's own key, which therefore needs write access to the
repository. It must be the global setting: tetherd does not push from a repository that has such a line in
its own `.git/config`.

### Size

One run at a time on each box (`TETHER_TSF_MAX_RUNS=1`). `agentbox-pc` has room for a run beside two sessions.
**`agentbox-hub` has not**: two sessions fill its 4 CPUs and 10Gi (measured 2026-12-23). A third agent there
makes all of them slower, and at 10Gi the kernel ends the whole container, sessions and tetherd included
(`memory.oom.group` is 1), not just the run. The hub does not look at free memory. To take a box out, set
`TETHER_TSF` to `"false"` in its own `satellite.yaml` and release; the entrypoint then drops
`TETHER_TSF_FROM_HUB` too.

### Updating and turning off

**Hub first, then the boxes**, each time Tether changes: a run from a hub older than the box waits
(`awaiting_hub`) and ends `needs_human` after 6 hours. A newer hub with an older box works.

**To turn it off**, let the runs under way finish first, then follow tether `docs/tsf.md`, "Turning it off":
the hub's side, then `TETHER_TSF` to `"false"` in `k8s/components/satellite/satellite.yaml` and a release.

## Merging its own pull requests

A session on `agentbox-hub` or `agentbox-pc` can merge the pull request it opened, with Tether's
`merge_pull_request` tool (tether issue #647, tether `docs/auto-merge.md`). **It is set up and
switched off.** With no policy on the box, every merge asks for a tap on the phone.

**What is set** (`k8s/components/satellite/satellite.yaml`, the same on both):

- `TETHER_AUTO_MERGE_FORGE_URL` and `TETHER_AUTO_MERGE_FORGE_TOKEN_FILE`: git.apj.dev and the token
  the pod already mounts (`agentbox-forgejo-token`). `entrypoint.sh` gives tetherd a 0600 copy of
  it. With no usable token it drops both settings and logs `tetherd self-merging off`, and tetherd
  starts without the tool. The copy is made at start: after changing the token, restart the pod.
- `mcp__tether__merge_pull_request` and `mcp__tether__list_auto_merges` in Claude's
  `permissions.allow`, so Claude does not ask a second time. tetherd still sends every merge the
  policy does not cover to the phone.

**What it needs in Forgejo.** The box's Forgejo account must have write access to the repository,
or every merge fails, tapped or not. If `main` is protected with named mergers, the account must be
one of them. Protect `main` before giving that access (see the limits).

**Turn it on, for one box.** The policy is `/home/agent/.tether/auto-merge.json`, mode 0600. For the
other box, use `-n agentbox-pc`:

```sh
kubectl -n agentbox-hub exec -i agentbox-0 -c agentbox -- sh -c \
  'umask 077; f=/home/agent/.tether/auto-merge.json; cat >$f.new && mv $f.new $f' <<'JSON'
{"enabled": true, "repos": [{"repo": "lordmuffin/tether", "tiers": ["docs", "logic"]}]}
JSON
```

It takes effect within two seconds. **Writing the file skips the allow on the phone** that
`PUT /v1/auto-merge` asks for. That route cannot be used here: tetherd's loopback gateway
(`127.0.0.1:7777`) answers 403 to everyone while `TETHER_ALLOWED_PEERS` is unset, the boxes have no
other listener, and the hub does not pass the route on.

**Stop it at once, for one box.** The same command with this as the content:

```sh
{"enabled": false}
```

`POST /v1/auto-merge/kill` does the same and needs no phone, but gets the same 403 here. To stop it
for good, set `TETHER_AUTO_MERGE_OFF=true` in `satellite.yaml` and release: the policy file is then
ignored on both boxes.

**See what is on and what merged by itself.** Ask a session on that box to call `list_auto_merges`.
It shows whether the policy is in force, any fault in the file, and each merge made without a tap.

**When it asks**, allow from the notification. An allow tapped in the app's Inbox does not count for
a merge.

**Limits:**

- Each box has its own policy. Turning it on or off on one does nothing on the other.
- The sessions on a box run as the same user as tetherd. They can read the token and could write the
  policy file. So the policy is how honest sessions work, not a wall. The wall is a protected `main`
  branch in Forgejo.
- These always go to a person, whatever the policy says: `.forgejo`, `deploy`, `scripts`, `Makefile`,
  `go.mod`, SQL, anything named auth, token or secret, a change over 25 files or 800 lines, and a
  session whose start rule keeps the merge for a tap (an approval checkpoint). The tether in the
  image at the time of writing (`fe6ac357`) cannot put a checkpoint on a satellite's session yet;
  later ones can. A checkpoint finds its session by the worktree path the session gives the tool.

## Release flow

The jarvis-voice pattern (homelab-gitops `docs/release-channels.md`), on Forgejo Actions:

1. **Every push to `main`** (`.forgejo/workflows/build.yml`, the one run of the unit tests for
   `main`) makes the commit's image,
   `git.apj.dev/lordmuffin/agentbox:sha-<7>`, then force-moves `deploy/lab` to that commit
   plus one generated commit that pins `k8s/components/image-lab` to it. When nothing the
   image is made of changed (only `deploy/`, tests, docs, workflows or `VERSION`), the
   earlier build is retagged instead of rebuilt (`channel.py key`), so the digest stays. A real
   build imports and exports the registry cache `agentbox:buildcache`, which is not a release tag.
   The `move-lab` job runs on the light lane (`runs-on: ${{ vars.LIGHT_RUNNER || 'ubuntu-latest' }}`).
2. **A release** is a `VERSION` bump merged to `main`, then a tag on that merge commit:
   `git tag v$(cat VERSION) <commit> && git push origin v$(cat VERSION)`.
   `.forgejo/workflows/release.yml` waits until `deploy/lab` has the commit, gives its
   `sha-<7>` image the tag `v<VERSION>` (a retag, never a rebuild, and never over an
   existing tag with another digest), and force-moves `deploy/live` to the commit plus a
   pin of `k8s/components/image-live`. Its poll is light work, so the job also runs on the
   light lane.
   No hand tag is needed: the `release` job in `bump-tether.yml` starts on any push to
   `main` that changes `VERSION`, and when `VERSION` went up it pushes the `v<VERSION>` tag
   with `BUMP_TOKEN` so `release.yml` runs. A tether bump gets there on its own, since
   `bump-tether.yml` opens and auto-merges the pin PR, which raises `VERSION`. A hand bump
   is the same: raise `VERSION` in a PR and merge it. A lowered or unchanged `VERSION` is
   never tagged, and an existing tag is never moved.
3. Each cluster's stub GitRepository (interval 1m) picks the move up.

**Rollback** is a workflow dispatch, never a hand push: `release.yml` with an older tag
(live), or `build.yml` on an older `main` commit (lab).

On `main`, both image components hold the last release by hand, so `main` renders and
lints. The deploy branches are the only place CI writes a pin.

## Checks

- `tests/deploy/`: the ported homelab-gitops `test_agentbox*.py` assertions plus render
  parity with today's k3s2 objects, the overlays and the channel pins. Set
  `HOMELAB_GITOPS=<checkout>` (and have `kustomize` on PATH) to run the ones that read
  platform files; they skip otherwise.
  `test_lifeos_user_copy.py` runs agentbox-hub's copy and push scripts against local repositories.
- `.forgejo/workflows/tenant.yml`: homelab-gitops' `scripts/flux_tenant_lint` for k3s2
  and prod, then `tests/deploy/` against homelab-gitops pinned at `HOMELAB_GITOPS_SHA`.
  Bump that SHA on purpose. It runs on pull requests (and by hand), not on a push to `main`:
  `deploy/` reaches `main` through a pull request that already passed it.
- `.forgejo/workflows/test.yml`: the unit tests on pull requests; `main` gets them from
  `build.yml`. Every job has a timeout. The workflows and the light lane are described in
  the top-level [README](../README.md#ci).

By hand, from a homelab-gitops checkout:

    python3 -m scripts.flux_tenant_lint --cluster k3s2 --root <this repo>
    python3 -m scripts.flux_tenant_lint --cluster prod --root <this repo>
