# agentbox

The container image behind the `agentbox` StatefulSet on k3s2: herdr, herd, Claude Code,
Gemini CLI, Copilot CLI and tetherd in one image, plus the entrypoint that resumes herd plans after a restart.

- Image: `ghcr.io/lordmuffin/agentbox:v<VERSION>`, linux/amd64 only. The same digest is
  also on Forgejo's registry as `git.apj.dev/lordmuffin/agentbox:v<VERSION>`.
- A push to `main` that changes the image builds it on GitHub (`.github/workflows/build.yml`,
  from the GitHub mirror) and pushes it to GHCR. GitHub can't reach git.apj.dev, so
  `.forgejo/workflows/mirror.yml` runs on the same pushes, waits for the tag on GHCR and
  copies it to Forgejo with `crane`. `.forgejo/workflows/build.yml` is a dispatch-only
  fallback that builds on the in-cluster buildkitd and pushes to both. None of them
  overwrites a tag that already exists.
- The workload, its secrets and the operator doc live in lordmuffin/homelab-gitops:
  `apps/services/agentbox/` and `docs/agentbox.md`.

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

## Bumping

1. Change the pin and its sha256 in the `Dockerfile`, or change the scripts.
2. Bump `VERSION` in the same commit. A change to the scripts alone needs a bump too.
3. Merge to `main` and wait for the build to push `v<VERSION>` to GHCR and the mirror
   to copy it to Forgejo. If the mirror timed out (a slow or failed GitHub build),
   dispatch `mirror.yml` once GHCR has the tag.
4. Only then bump the StatefulSet's image tag in homelab-gitops. A pin ahead of its
   image leaves `agentbox-0` in `ImagePullBackOff`.

## Tests

    python3 -m unittest discover -s tests -t .

`tests/test_resume.py` covers which herd plans the entrypoint resumes,
`tests/test_prune_sessions.py` which restored agent bindings survive a prune, and
`tests/test_image.py` holds the Dockerfile, entrypoint and workflow to their rules.

## Actions secrets

| Secret | Source |
|---|---|
| `BUILDKIT_CA`, `BUILDKIT_CERT`, `BUILDKIT_KEY` | k3s2 Secret `buildkit/buildkit-client-tls` (homelab-gitops `docs/buildkit.md` §Clients). Refresh after cert-manager renews it, next on 2027-09-26. |
| `GHCR_TOKEN` | `op://HomeLab/GHCR push token/token`. The mirror uses it to pull from GHCR. |
| `PACKAGE_TOKEN` | `op://HomeLab/Forgejo package push token/token`: a Forgejo access token for `lordmuffin`, scope `write:package`. Used by `build.yml` and `mirror.yml` to push to `git.apj.dev/lordmuffin/agentbox`. |
| `SOURCE_READ_TOKEN` | `op://HomeLab/agentbox build read token/token`: Forgejo user `agentbox-build`, Read on lordmuffin/tether and lordmuffin/herd, scope `read:repository`. Forgejo refuses secret names that start with `FORGEJO_`. |
