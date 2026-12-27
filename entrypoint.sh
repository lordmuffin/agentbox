#!/usr/bin/env bash
# agentbox entrypoint: herdr server, tetherd, then resume the herd plans that were
# in progress when the pod last stopped. docs/agentbox.md §Entrypoint.
#
# Start order:
#   0. Prune herdr's saved agent bindings, so the restore cannot OOM the container
#      (prune_sessions.py; keeps $AGENTBOX_MAX_LIVE_AGENTS in-progress plans and
#      $AGENTBOX_MAX_ADHOC_AGENTS recently active ad-hoc sessions).
#   0a'. LifeOS (README §LifeOS): a home volume with no ~/.claude/LIFEOS/VERSION gets the
#      release in /opt/lifeos installed, once (up to AGENTBOX_LIFEOS_INSTALL_TIMEOUT seconds);
#      off with AGENTBOX_LIFEOS_INSTALL=off. An install that is there is never touched. A failed
#      one is logged and tried again on the next start. Where this step installed it, every
#      start also keeps LifeOS's permissions.allow list out of Claude's settings, so approvals
#      stay as strict as without LifeOS. Every line is "agentbox: lifeos-install" or
#      "agentbox: lifeos-approvals". Never stops the harness.
#   0a. Claude hooks (README §Claude hooks), before herdr restores any agent: merges
#      tetherd's hooks (claude-hooks.json) into ~/.claude/settings.json, so every session
#      is recorded; off with AGENTBOX_CLAUDE_HOOKS=off. Every line is
#      "agentbox: claude-hooks". Never stops the harness.
#   1. `herdr server` headless, under setsid (saved SSH machines need a detached
#      daemon); wait until `herdr status` says running.
#   2. tetherd, configured entirely through TETHER_* env vars that hold URLs and
#      file paths, never secrets. The secret files are copied to a private
#      0700 runtime dir at mode 0600 first: tetherd refuses a group-readable
#      secret file, and a Kubernetes secret volume with fsGroup is group-readable.
#      Notifications are Web Push only (tether #48): no Home Assistant token.
#      The HMAC key is required: without it tetherd is not started and that is
#      logged; the harness still runs. The VAPID key comes from its secret when
#      that is mounted, otherwise tetherd generates one on the home volume.
#   2a. git over ssh: the deploy key and pinned host key from the mounted secrets are
#      installed in ~/.ssh before tetherd starts, so its New session clone works
#      (see AGENTBOX_GIT_SSH_KEY_FILE below). No ssh-agent is started.
#   2a'. fj (forgejo-cli): the mounted Forgejo API token is loaded into fj's login for
#      git.apj.dev, so `fj pr status` etc. work (see AGENTBOX_FORGEJO_TOKEN_FILE below).
#      `fj-reauth` reruns this step after the 1Password item is rotated.
#   2a''. NetBird (optional, off unless a setup key is mounted): netbird-join.sh joins
#      the overlay in userspace (netstack) mode, in the background, so agents can reach
#      the Hetzner prod-k3s cluster through a SOCKS5 proxy on 127.0.0.1:1080 (README
#      §NetBird). Needs no root and no capability. A failed join is logged and ignored.
#   2a'''. Forgejo MCP (README §Forgejo MCP), after tetherd and before plans resume: registers
#      the `forgejo` MCP server with claude and allows its read tools in settings.json when the
#      token is mounted; off with AGENTBOX_FORGEJO_MCP=off. Every line is "agentbox: forgejo-mcp".
#      Never stops the harness.
#   2b. sshd, for the PC's herdr (`herdr machine add agentbox`, docs/agentbox.md
#      §herdr machine): as this user, on 127.0.0.1:2222 only, with
#      /etc/agentbox/sshd_config. Its ed25519 host key is generated once on the
#      home volume, so it survives restarts. A supervisor restarts sshd if it
#      exits (10 s apart). Every line is "agentbox: sshd ...", sshd's own log
#      included. sshd failing never stops the harness.
#   2c. LifeOS (README §LifeOS): when ~/.claude/LIFEOS is installed on the home volume,
#      lifeos-services.sh runs its core background services in place of the systemd
#      --user units the pod can't run: Pulse (supervised, 127.0.0.1:31337 only) plus
#      Conduit, the insight builder, the deriver and model sync on their unit files'
#      cadence. Every line is "agentbox: lifeos ...". Not installed, or failing, never
#      stops the harness.
#   2d. Build cache clean-up (README §Build cache), in the background: when
#      /var/cache/agentbox is over AGENTBOX_CACHE_MAX_GB, its oldest Go build entries go, and
#      only when that is not enough all of npm, then all Go modules.
#      One line, "agentbox: cache: ...", only when there was something to do or to refuse.
#   2e. T3 Code (README §T3 Code), only with AGENTBOX_T3CODE=on: /opt/t3code/t3 on
#      AGENTBOX_T3CODE_ADDR, port 3773, under the machine-wide policy /etc/t3code/policy.json,
#      without which it is not started. A supervisor restarts it if it exits. Every line is
#      "agentbox: t3code ..."; T3 Code's own output, which holds a pairing link, goes to a 0600
#      file on the home volume and never here. Never stops the harness.
#   3. No herdr Mobile Relay (docs/agentbox.md §Decisions, relay-in-pod: no).
#   4. For each plan resume.py selects, newest first: get a pane in its worktree's
#      workspace, `herdr agent start` the agent there (herd -R never starts one), then
#      run `herd plan -R <branch>` once in its tab of the "agentbox" workspace, the
#      same "herd <agent>" tab every start (duplicates left by older images are
#      closed first). Agents herdr already restored count toward
#      $AGENTBOX_MAX_LIVE_AGENTS; once that many are running, the remaining plans
#      log "agentbox: resume deferred <branch>" and are left as they are.
#      Every step logs a line starting "agentbox: resume"; a failure logs
#      "agentbox: resume failed <branch>: <why>" and that plan is not retried.
#   5. SIGTERM/SIGINT: ^C each herd this script started (so no gate runs against
#      an interrupted agent and burns the fix-up turn), Esc every plan's agent,
#      stop sshd, T3 Code and LifeOS, stop tetherd (it denies pending approvals), `herdr server stop` (a clean
#      stop keeps the workspaces for next time), wait up to
#      AGENTBOX_STOP_TIMEOUT seconds, then kill what is left.
#   6. Otherwise wait on the herdr server, so the container lives as long as it does.
#
# Settings (env, with defaults). Stage 4's manifests mount these paths:
#   AGENTBOX_LIB              dir holding resume.py, prune_sessions.py and resume-plan.sh
#                             (default: this script's dir)
#   AGENTBOX_HERDR_SESSION    herdr's saved session, pruned before herdr starts
#                             ($HOME/.config/herdr/session.json)
#   AGENTBOX_MAX_LIVE_AGENTS  how many herd plans get an agent at start (6): the
#                             restored `claude --resume` panes prune keeps, and the cap
#                             resume stops starting fresh agents at. Each costs ~240 MB
#                             before it does any work, so this is what bounds the start
#                             against the container's memory limit. 0 keeps none.
#   AGENTBOX_MAX_ADHOC_AGENTS  how many restored sessions with no herd plan (Tether's, or
#                             ones started by hand) to keep on top of those (6), most
#                             recently active first. Same cost each. 0 keeps none.
#   AGENTBOX_ADHOC_MAX_AGE_HOURS  an ad-hoc session is only kept if its Claude transcript
#                             was written to in the last this many hours (24).
#   AGENTBOX_PRUNE_MANIFEST   where stripped session ids are recorded, to resume by hand
#                             ($HOME/.local/state/agentbox/pruned-sessions.tsv)
#   AGENTBOX_WT_ROOT          herd worktrees ($HOME/git/wt)
#   AGENTBOX_PLAN_ARGS_DIR    agent args saved by agentbox-plan ($HOME/.local/state/agentbox/plans)
#   AGENTBOX_EVENTS           resume-plan.sh's result log, echoed to stdout ($HOME/.local/state/agentbox/events.log)
#   AGENTBOX_RUNTIME_DIR      private copies of the secret files (/tmp/agentbox; not the PVC)
#   AGENTBOX_STOP_TIMEOUT     seconds to wait for children on shutdown (100; the pod gets 120)
#   AGENTBOX_AGENT_START_TIMEOUT  ms for `herdr agent start` (90000, as herd's create_agent)
#   AGENTBOX_HMAC_KEY_FILE    tetherd's HMAC key (/run/secrets/agentbox/tether-hmac/key)
#   TETHER_WEBPUSH_KEY        the mounted VAPID key, PKCS#8 PEM (/run/secrets/agentbox/tether-vapid/key).
#                             Replaced by a 0600 copy. If it is missing or empty, tetherd uses
#                             $HOME/.tether/vapid.key on the home volume, generated on first
#                             start and kept across restarts (logged). Switching between the two
#                             changes the key, and every registered device must re-register.
#   AGENTBOX_GIT_SSH_KEY_FILE  OpenSSH ed25519 private key for git-ssh.apj.dev
#                             (/run/secrets/agentbox/git-ssh/key). If it exists and is non-empty it
#                             is installed on every start as ~/.ssh/id_ed25519 (0600, trailing
#                             newline ensured) in ~/.ssh (0700), with ~/.ssh/config holding a
#                             `Host git-ssh.apj.dev` block (IdentityFile, IdentitiesOnly,
#                             StrictHostKeyChecking yes, BatchMode yes). Absent or empty: nothing
#                             is touched and one line is logged. The key is never logged.
#   AGENTBOX_GIT_SSH_KNOWN_HOSTS_FILE  the pinned server host key line(s)
#                             (/run/secrets/agentbox/git-ssh-known-hosts/known_hosts), installed as
#                             ~/.ssh/known_hosts (0644). Host trust comes only from this file (no
#                             ssh-keyscan, no accept-new): without it the key is still installed,
#                             a warning is logged, and host verification fails.
#   AGENTBOX_FORGEJO_TOKEN_FILE  Forgejo API token for fj (/run/secrets/agentbox/forgejo-token/token,
#                             the Secret agentbox-forgejo-token from 1Password HomeLab /
#                             agentbox-forgejo-token). If it holds a token, fj's login for
#                             AGENTBOX_FORGEJO_HOST is replaced with it on every start (stdin, never
#                             argv or the log). Absent or empty: fj is untouched and one line is
#                             logged. The token is not checked against the API here.
#   AGENTBOX_FORGEJO_HOST     the instance fj logs in to (git.apj.dev)
#   AGENTBOX_FORGEJO_MCP      off: no Forgejo MCP server is registered or allowed (default on).
#   AGENTBOX_FORGEJO_URL      the Forgejo the MCP server talks to (https://git.apj.dev); read by the
#                             forgejo-mcp-agentbox wrapper, not by this script.
#   AGENTBOX_FORGEJO_MCP_TOKEN_FILE  the MCP server's own token (/run/secrets/agentbox/forgejo-mcp-token/
#                             token, scopes read:repository, read:user, write:issue). Usable (readable,
#                             non-blank): `forgejo` is registered with claude at user scope, command
#                             /usr/local/bin/forgejo-mcp-agentbox, and the read tools in
#                             /opt/agentbox/forgejo-mcp-read-tools.txt are added to
#                             ~/.claude/settings.json permissions.allow as mcp__forgejo__<tool> (other
#                             keys and entries are kept; stale mcp__forgejo__ entries are dropped; a
#                             settings.json that does not parse is left alone). Otherwise a
#                             registration this script made is removed. Never logs the token.
#   AGENTBOX_CLAUDE_HOOKS     off: ~/.claude/settings.json's hooks are left alone (default on).
#   AGENTBOX_CLAUDE_HOOKS_FILE  the hooks block to merge (/opt/agentbox/claude-hooks.json, tether
#                             docs/hooks.md "Sample settings.json hooks block"). Each of its events with
#                             no `tetherd hook` command in settings.json gets the block's entry
#                             appended; an event that already has one is left as it is, as are other
#                             keys and hooks. A settings.json that does not parse is left alone (logged).
#   NB_SETUP_KEY_FILE         NetBird setup key (/run/secrets/agentbox/netbird/setup-key, the Secret
#                             agentbox-netbird-setup-key from 1Password). NB_SETUP_KEY holds it
#                             inline instead; this script drops it from its own environment at the
#                             start, so herdr, panes and agents never inherit it. Neither present:
#                             NetBird is off (one line logged). Never on argv, never logged.
#   NB_MANAGEMENT_URL, NB_HOSTNAME, NB_SOCKS5_PORT, NB_STATE_DIR, NB_MODE  see netbird-join.sh
#                             (https://netbird.apj.dev, agentbox, 1080, home volume, netstack)
#   AGENTBOX_NETBIRD          off: never start NetBird, key or not (default on)
#   AGENTBOX_SSHD_CONFIG      sshd's config (/etc/agentbox/sshd_config, in the image)
#   AGENTBOX_SSHD_DIR         sshd's host key, on the home volume ($HOME/.config/agentbox/sshd)
#   AGENTBOX_SSH_AUTHORIZED_KEYS  the mounted public key(s) sshd accepts; only checked here
#                             for logging, sshd_config names the path (/etc/agentbox/ssh/authorized_keys)
#   AGENTBOX_SSHD             off: don't run sshd at all (default on)
#   AGENTBOX_LIFEOS           off: don't run LifeOS's services, installed or not (default on).
#                             LIFEOS_PULSE, LIFEOS_JOBS, LIFEOS_TICK etc.: see lifeos-services.sh
#   AGENTBOX_CACHE_MAX_GB     the size (GiB) /var/cache/agentbox is cut back to at each start (20).
#   AGENTBOX_LIFEOS_INSTALL   off: don't install LifeOS on a volume that has none (default on).
#                             Not the same as AGENTBOX_LIFEOS, which is only about its services.
#   AGENTBOX_LIFEOS_INSTALL_TIMEOUT  seconds the installer gets (300)
#   AGENTBOX_LIFEOS_PAYLOAD   the LifeOS release in the image (/opt/lifeos)
#   AGENTBOX_LIFEOS_STATE     path prefix of the step's marker files, <prefix>.started, .done and
#                             .allow-before ($HOME/.local/state/agentbox/lifeos-install)
#   TETHER_TENANCY            single (default) or multi. multi needs the 32-byte seal key at
#                             AGENTBOX_SEAL_KEY_FILE (/run/secrets/agentbox/tether-seal/key) and makes
#                             this tetherd a hub (TETHER_COMPUTERS_DIR, default $HOME/.tether/computers).
#   TETHER_PROXY_CLIENT_CA    public CA of tether-proxy-ca, from the reflected tetherd-server-tls
#                             Secret (/run/secrets/agentbox/tetherd-server/ca.crt)
#   AGENTBOX_OP_TOKEN_FILE    the 1Password service-account token, vault Tether only
#                             (/run/secrets/agentbox/op-service-account/credential). If it exists
#                             and is non-empty, a 0600 copy in AGENTBOX_RUNTIME_DIR is named in
#                             TETHER_OP_SERVICE_ACCOUNT_TOKEN_FILE, which turns on
#                             `tetherd secret read|run|inject` (each read approved on the phone).
#                             Absent or empty: the variable is unset, secret requests stay off,
#                             one line is logged. The token is never exported or logged.
#   TETHER_APPROVAL_TIMEOUT   (300s, tetherd's default and the PC's setting)
#   TETHER_LOKI_URL           (http://loki-gateway.observability.svc.cluster.local)
#   TETHER_APP_OIDC_ISSUER, TETHER_APP_OIDC_CLIENT_ID  the Android app's sign-in (tether
#                             docs/mobile-signin.md). tetherd needs these two and the session
#                             key, or none of them: it refuses to start on a partial set.
#   TETHER_APP_SESSION_KEY_FILE  the key tether_app cookies are signed with
#                             (/run/secrets/agentbox/tether-app-session/key). Replaced by a 0600
#                             copy. If the key or either OIDC setting is missing, all three are
#                             unset and app sign-in is off (logged); tetherd still starts.
#   POD_IP                    downward-API status.podIP; tetherd's --proxy-addr is $POD_IP:7443.
#                             Unset means no proxy listener (logged).
#   TETHER_SUGGEST_KEY_FILE   litellm-proxy key for suggestions (unset: none). Replaced by a 0600
#                             copy in AGENTBOX_RUNTIME_DIR; if the file is missing or empty,
#                             TETHER_SUGGEST_URL is unset too and suggestions are off (logged).
#   TETHER_JEV_KEY_FILE       litellm-proxy key for Jev (ask_jev_file/ask_jev_files and the approval
#                             check). Replaced by a 0600 copy; if the file is missing or empty,
#                             TETHER_JEV_URL is unset too and Jev is off (logged).
#   TETHER_SATELLITES         hub federation, name=secret-file,... (tether docs/federation.md;
#                             unset: not a hub). Each file gets a 0600 copy and the list is
#                             rewritten to the copies. A satellite whose file is missing, empty,
#                             under 32 bytes, the HMAC key or another satellite's secret, or whose
#                             name is bad or repeated, is dropped and logged; with none left,
#                             TETHER_SATELLITES is unset. Set, it wins over the satellite settings.
#   TETHER_HUB_URL, TETHER_HUB_SECRET_FILE, TETHER_SATELLITE_NAME  satellite federation (unset:
#                             not a satellite). The secret gets a 0600 copy; without the URL or
#                             a usable secret all satellite settings are unset (logged).
#   TETHER_TSF, TETHER_INGRESS_SECRET_FILE, TETHER_TSF_CLASSIFIER_KEY_FILE  the ticket-to-merge
#                             pipeline (tether docs/tsf.md; unset: off). Both files get 0600
#                             copies. No webhook secret: TETHER_TSF and TETHER_TSF_BENCH_REPO are
#                             unset (off, logged). No classifier key: TETHER_TSF_CLASSIFIER_URL is
#                             unset too (logged), so tetherd acts on no event. TETHER_TSF off:
#                             TETHER_TSF_FROM_HUB and TETHER_TSF_BENCH_REPO (logged) are unset, as
#                             tetherd starts with neither of them alone.
#                             TETHER_TSF_FORGE_TOKEN_FILE (pull requests, --tsf-allow-pr) gets a
#                             0600 copy too; a missing token unsets it and TETHER_TSF_ALLOW_PR
#                             (logged). The other TETHER_TSF_* pass through.
#   TETHER_TSF_FROM_HUB       with TETHER_TSF: the runs come from the Tether hub, which takes the
#                             webhook and classifies. The webhook secret, the classifier key and
#                             its URL are then not needed and unset. Without a usable hub secret, or
#                             with TETHER_HUB_SESSIONS off, TETHER_TSF, this and
#                             TETHER_TSF_BENCH_REPO are unset (off, logged).
#   TETHER_AUTO_MERGE_FORGE_URL, TETHER_AUTO_MERGE_FORGE_TOKEN_FILE  the Forgejo and the token that
#                             the merge_pull_request tool merges with (tether docs/auto-merge.md;
#                             unset: no such tool). The token gets a 0600 copy. Without a usable
#                             token, or with only one of the two, both are unset (logged). With
#                             them, that tool and list_auto_merges are added to
#                             ~/.claude/settings.json permissions.allow. No merge happens without
#                             a tap until the box has a policy (deploy/README.md §Merging its own
#                             pull requests).
#   AGENTBOX_T3CODE           on: run T3 Code (default off). Any other value is off.
#   AGENTBOX_T3CODE_ADDR      the one address it listens on: the pod's, from the downward API.
#                             Not named POD_IP: that one is tetherd's proxy listener's.
#   AGENTBOX_T3CODE_URL       the https address devices use, for agentbox-t3-pair
#   TETHER_ARENA, TETHER_ARENA_REPO  the multi-agent arena (tether docs/arena.md; unset: off).
#                             The repo defaults to git/arena-scratch under $HOME and is created
#                             with one empty commit if missing. The other TETHER_ARENA_* pass through.
#   AGENTBOX_TETHER_MCP       0 skips registering `tetherd mcp` with claude as "tether" (default 1;
#                             it is registered whenever tetherd starts, arena or not).
#   AGENTBOX_BROWSER_MCP      0 skips registering the Playwright MCP server with claude (default 1).
#   AGENTBOX_BROWSER_IGNORE_HTTPS_ERRORS  1: the MCP server and `agentbox-browser` accept
#                             certificates from a private CA (Chromium doesn't read the system store).
#   TETHER_BROWSER_BIN        tetherd's Browser pane Chromium (AGENTBOX_CHROMIUM, /usr/bin/chromium)
#   TETHER_BROWSER_NO_SANDBOX (true: the pod has no user namespaces; tether docs/host-browser.md §Containers)
#   TETHER_FORGE_WEB          (git-ssh.apj.dev=https://git.apj.dev, for Open on Forgejo and the pane's allow-list)
#   TETHER_BLOCKS             (true: the block tools list_blocks/get_block/run_block; each run is approved on the phone)
#   TETHER_ALLOWED_USERS etc. any other TETHER_* setting is passed through to tetherd as is.
set -euo pipefail

: "${HOME:=/home/agent}"
AGENTBOX_LIB=${AGENTBOX_LIB:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}
AGENTBOX_WT_ROOT=${AGENTBOX_WT_ROOT:-$HOME/git/wt}
AGENTBOX_PLAN_ARGS_DIR=${AGENTBOX_PLAN_ARGS_DIR:-$HOME/.local/state/agentbox/plans}
AGENTBOX_EVENTS=${AGENTBOX_EVENTS:-$HOME/.local/state/agentbox/events.log}
AGENTBOX_RUNTIME_DIR=${AGENTBOX_RUNTIME_DIR:-/tmp/agentbox}
AGENTBOX_STOP_TIMEOUT=${AGENTBOX_STOP_TIMEOUT:-100}
AGENTBOX_HMAC_KEY_FILE=${AGENTBOX_HMAC_KEY_FILE:-/run/secrets/agentbox/tether-hmac/key}
AGENTBOX_SEAL_KEY_FILE=${AGENTBOX_SEAL_KEY_FILE:-/run/secrets/agentbox/tether-seal/key}
AGENTBOX_VAPID_KEY_FILE=${TETHER_WEBPUSH_KEY:-/run/secrets/agentbox/tether-vapid/key}
AGENTBOX_APP_SESSION_KEY_FILE=${TETHER_APP_SESSION_KEY_FILE:-/run/secrets/agentbox/tether-app-session/key}
AGENTBOX_OP_TOKEN_FILE=${AGENTBOX_OP_TOKEN_FILE:-/run/secrets/agentbox/op-service-account/credential}
AGENTBOX_GIT_SSH_KEY_FILE=${AGENTBOX_GIT_SSH_KEY_FILE:-/run/secrets/agentbox/git-ssh/key}
AGENTBOX_GIT_SSH_KNOWN_HOSTS_FILE=${AGENTBOX_GIT_SSH_KNOWN_HOSTS_FILE:-/run/secrets/agentbox/git-ssh-known-hosts/known_hosts}
AGENTBOX_FORGEJO_TOKEN_FILE=${AGENTBOX_FORGEJO_TOKEN_FILE:-/run/secrets/agentbox/forgejo-token/token}
AGENTBOX_FORGEJO_HOST=${AGENTBOX_FORGEJO_HOST:-git.apj.dev}
AGENTBOX_FORGEJO_MCP=${AGENTBOX_FORGEJO_MCP:-on}
AGENTBOX_FORGEJO_MCP_TOKEN_FILE=${AGENTBOX_FORGEJO_MCP_TOKEN_FILE:-/run/secrets/agentbox/forgejo-mcp-token/token}
AGENTBOX_FORGEJO_MCP_COMMAND=${AGENTBOX_FORGEJO_MCP_COMMAND:-/usr/local/bin/forgejo-mcp-agentbox}
AGENTBOX_FORGEJO_MCP_READ_TOOLS=${AGENTBOX_FORGEJO_MCP_READ_TOOLS:-$AGENTBOX_LIB/forgejo-mcp-read-tools.txt}
AGENTBOX_CLAUDE_HOOKS=${AGENTBOX_CLAUDE_HOOKS:-on}
AGENTBOX_CLAUDE_HOOKS_FILE=${AGENTBOX_CLAUDE_HOOKS_FILE:-$AGENTBOX_LIB/claude-hooks.json}
AGENTBOX_SSHD_CONFIG=${AGENTBOX_SSHD_CONFIG:-/etc/agentbox/sshd_config}
AGENTBOX_SSHD_DIR=${AGENTBOX_SSHD_DIR:-$HOME/.config/agentbox/sshd}
AGENTBOX_SSH_AUTHORIZED_KEYS=${AGENTBOX_SSH_AUTHORIZED_KEYS:-/etc/agentbox/ssh/authorized_keys}
AGENTBOX_SSHD=${AGENTBOX_SSHD:-on}
AGENTBOX_CACHE_MAX_GB=${AGENTBOX_CACHE_MAX_GB:-20}
AGENTBOX_LIFEOS=${AGENTBOX_LIFEOS:-on}
AGENTBOX_LIFEOS_INSTALL=${AGENTBOX_LIFEOS_INSTALL:-on}
AGENTBOX_LIFEOS_INSTALL_TIMEOUT=${AGENTBOX_LIFEOS_INSTALL_TIMEOUT:-300}
AGENTBOX_LIFEOS_PAYLOAD=${AGENTBOX_LIFEOS_PAYLOAD:-/opt/lifeos}
AGENTBOX_LIFEOS_STATE=${AGENTBOX_LIFEOS_STATE:-$HOME/.local/state/agentbox/lifeos-install}
AGENTBOX_T3CODE=${AGENTBOX_T3CODE:-off}
AGENTBOX_T3CODE_BIN=${AGENTBOX_T3CODE_BIN:-/opt/t3code/t3}
AGENTBOX_T3CODE_POLICY=${AGENTBOX_T3CODE_POLICY:-/etc/t3code/policy.json}
AGENTBOX_T3CODE_PORT=${AGENTBOX_T3CODE_PORT:-3773}
AGENTBOX_T3CODE_PAUSE=${AGENTBOX_T3CODE_PAUSE:-10}
AGENTBOX_T3CODE_STOP=${AGENTBOX_T3CODE_STOP:-20}
AGENTBOX_T3CODE_LOG_MAX=${AGENTBOX_T3CODE_LOG_MAX:-1048576}
export TETHER_PROXY_CLIENT_CA=${TETHER_PROXY_CLIENT_CA:-/run/secrets/agentbox/tetherd-server/ca.crt}
# Home Assistant is gone (tether #48); tetherd only warns about these, so drop them.
unset TETHER_HA_URL TETHER_HA_TOKEN_FILE TETHER_HA_NOTIFY_SERVICE TETHER_HA_CHANNEL
export TETHER_APPROVAL_TIMEOUT=${TETHER_APPROVAL_TIMEOUT:-300s}
export TETHER_LOKI_URL=${TETHER_LOKI_URL:-http://loki-gateway.observability.svc.cluster.local}
# Panes inherit the server's env: resume-plan.sh and agentbox-plan read these.
export AGENTBOX_LIB AGENTBOX_WT_ROOT AGENTBOX_PLAN_ARGS_DIR AGENTBOX_EVENTS

AGENTBOX_AGENT_START_TIMEOUT=${AGENTBOX_AGENT_START_TIMEOUT:-90000}
AGENTBOX_HERDR_SESSION=${AGENTBOX_HERDR_SESSION:-$HOME/.config/herdr/session.json}
AGENTBOX_MAX_LIVE_AGENTS=${AGENTBOX_MAX_LIVE_AGENTS:-6}
AGENTBOX_PRUNE_MANIFEST=${AGENTBOX_PRUNE_MANIFEST:-$HOME/.local/state/agentbox/pruned-sessions.tsv}
export AGENTBOX_HERDR_SESSION AGENTBOX_MAX_LIVE_AGENTS AGENTBOX_PRUNE_MANIFEST
# Panes running herd plan -R, one per line. A file, because resume runs in a
# background subshell (so SIGTERM is handled at once, not after a 90 s agent start).
HERD_PANES=$AGENTBOX_RUNTIME_DIR/herd-panes

herdr_pid="" tetherd_pid="" sshd_sup_pid="" t3code_sup_pid="" cache_trim_pid="" lifeos_install_pid="" lifeos_pid="" netbird_pid="" nb_key="" tail_pid="" resume_pid="" stopping=0
pane_env=()

log() { printf 'agentbox: %s\n' "$*"; }

# --- 0. prune the saved agent bindings ----------------------------------------------
# herdr restores every pane it ever saved, one `claude --resume` each, all at
# once. A box with a pane per feature worktree therefore asks for far more
# memory than the container has and is OOM-killed mid-restore, every restart,
# because the state causing it is on the PVC. Keep the newest
# $AGENTBOX_MAX_LIVE_AGENTS bindings whose herd plan is still in progress, plus
# the $AGENTBOX_MAX_ADHOC_AGENTS most recently active sessions with no plan
# (read from the env by prune_sessions.py), so a rollout does not leave the
# sessions in use sitting at a shell. Strip the rest; stripped panes come back as plain shells and their ids go to
# $AGENTBOX_PRUNE_MANIFEST, so any of them can be resumed by hand.
#
# This must run before start_herdr: a live herdr rewrites session.json from
# memory and would undo it.
prune_sessions() {
  [[ -f $AGENTBOX_HERDR_SESSION ]] || { log "prune: no saved herdr session yet"; return 0; }
  local out
  if ! out=$(python3 "$AGENTBOX_LIB/prune_sessions.py" apply \
               --session "$AGENTBOX_HERDR_SESSION" \
               --max-live "$AGENTBOX_MAX_LIVE_AGENTS" \
               --manifest "$AGENTBOX_PRUNE_MANIFEST" 2>&1); then
    # Never block the start: an unpruned restore may still come up.
    log "prune failed (starting anyway): ${out//$'\n'/ }"
    return 0
  fi
  while IFS= read -r line; do [[ -n $line ]] && log "prune: $line"; done <<<"$out"
}

# --- 0a. claude hooks ----------------------------------------------------------------
# tetherd learns about a Claude session only through these hooks. Without them it records
# nothing: no inbox, no phone pushes, permission prompts stay in the terminal, and the hub's
# sidebar has no status menu (Mark done, Archive) for this computer's agents. The home volume
# outlives the image, so the merge runs on every start instead of once by hand. An event that
# already has a `tetherd hook` command is kept as it is (a hand-tuned timeout or matcher
# survives). With tetherd down the hook client falls through and Claude asks in the terminal
# (tether docs/hooks.md), so the hooks are safe before tetherd starts. Never fatal.
# shellcheck disable=SC2016  # the $ are jq's
claude_hooks_jq='
  def is_tetherd: (.command? // "") | strings | test("^\\s*(\\S*/)?tetherd(\\s|$)");
  def has_tetherd: any(.[]? | (.hooks? // [])[]?; is_tetherd);
  def missing($w): . as $s | [$w.hooks | keys_unsorted[] | select(. as $k | $s.hooks[$k] // [] | has_tetherd | not)];
'

setup_claude_hooks() {
  if [[ $AGENTBOX_CLAUDE_HOOKS == off ]]; then
    log "claude-hooks off"; return 0
  fi
  if ! command -v jq >/dev/null 2>&1; then
    log "claude-hooks: jq not installed; skipped"; return 0
  fi
  local want=$AGENTBOX_CLAUDE_HOOKS_FILE settings=$HOME/.claude/settings.json missing tmp
  if ! jq -e '(.hooks | type == "object") and (.hooks | all(.[]; type == "array"))' "$want" >/dev/null 2>&1; then
    log "claude-hooks: WARNING no usable hooks block at $want; settings.json untouched"; return 0
  fi
  if [[ ! -e $settings ]]; then
    if ! { mkdir -p "$HOME/.claude" && printf '{}\n' >"$settings"; }; then
      log "claude-hooks: WARNING could not create $settings"; return 0
    fi
  fi
  if ! jq -e 'type == "object" and ((.hooks // {}) | type == "object")
              and ((.hooks // {}) | all(.[]; type == "array"))' "$settings" >/dev/null 2>&1; then
    log "claude-hooks: WARNING $settings is not usable JSON; settings.json untouched"; return 0
  fi
  missing=$(jq -r --slurpfile w "$want" "$claude_hooks_jq"' missing($w[0]) | join(" ")' "$settings") || return 0
  if [[ -z $missing ]]; then
    log "claude-hooks: kept; every event has a tetherd hook"; return 0
  fi
  tmp=$(mktemp "$settings.XXXXXX") || return 0
  if jq --slurpfile w "$want" "$claude_hooks_jq"'
        reduce missing($w[0])[] as $k (.; .hooks[$k] = ((.hooks[$k] // []) + $w[0].hooks[$k]))' \
        "$settings" >"$tmp"; then
    chmod --reference="$settings" "$tmp" 2>/dev/null || true
    if mv "$tmp" "$settings"; then
      log "claude-hooks: added $missing"
    else
      rm -f "$tmp"; log "claude-hooks: WARNING could not replace $settings; settings.json untouched"
    fi
  else
    rm -f "$tmp"; log "claude-hooks: WARNING merge failed; settings.json untouched"
  fi
}

# --- 0a'. LifeOS install ---------------------------------------------------------------
# README §LifeOS. The image carries LifeOS's release (/opt/lifeos, the Dockerfile's lifeos
# stage); LifeOS itself lives in ~/.claude and ~/.config/LIFEOS on the home volume. A volume
# with none gets it here, before setup_claude_hooks, so tetherd's hooks are merged last. An
# install that is already there is never touched, whoever made it.
#
# Two marker files say what this step did: lifeos-install.started is written before the
# installer runs and removed when it succeeded; lifeos-install.done is written only then. So
# "started" means half-finished (retried on the next start), and VERSION with neither marker
# means an install made by hand. Never fatal.
#
# LifeOS's core services (Services.ts, the rows with optIn false), all declined: there is no
# systemd in the pod, so the installer would fail on them. lifeos-services.sh runs them.
LIFEOS_CORE_SERVICES=pulse,pulse-menubar,deriver,conduit,conduit.insight,modelsync
# DeployComponents' default set without worksweep and derivedsync (systemd units again) and
# helm (a desktop terminal). `automode` must never be here: it turns permission prompts off.
LIFEOS_COMPONENTS=statusline,tooltips,spinnerverbs,agents,commands,workflows

json_edit() {  # <file> <jq args...>: rewrite a JSON file through jq; 0 changed, 1 failed, 2 already so
  local file=$1 tmp
  shift
  tmp=$(mktemp "$file.XXXXXX" 2>/dev/null) || return 1
  if ! jq "$@" "$file" >"$tmp" 2>/dev/null || [[ ! -s $tmp ]]; then rm -f "$tmp"; return 1; fi
  if jq -e --slurpfile new "$tmp" '. == $new[0]' "$file" >/dev/null 2>&1; then rm -f "$tmp"; return 2; fi
  chmod --reference="$file" "$tmp" 2>/dev/null || true
  mv -f "$tmp" "$file" 2>/dev/null || { rm -f "$tmp"; return 1; }
}

# LifeOS's settings.system.json has a long permissions.allow list. InstallSettings adds only
# the top-level keys settings.json lacks, so a `permissions` that is already there, holding
# LifeOS's deny and ask rules and whatever was there before, keeps the allow list out.
lifeos_seed_permissions() {
  local settings=$HOME/.claude/settings.json shipped=$AGENTBOX_LIFEOS_PAYLOAD/install/settings.system.json rc=0
  if [[ ! -e $settings ]]; then
    mkdir -p "$HOME/.claude" && printf '{}\n' >"$settings" || return 1
  fi
  jq -e 'type == "object" and ((.permissions // {}) | type == "object")
         and ((.permissions // {}) | [.allow, .deny, .ask] | all(. == null or type == "array"))' \
    "$settings" >/dev/null 2>&1 || return 1
  if [[ ! -e $AGENTBOX_LIFEOS_STATE.started ]]; then  # a retry keeps the first start's record
    jq '.permissions.allow // []' "$settings" >"$AGENTBOX_LIFEOS_STATE.allow-before" || return 1
  fi
  # shellcheck disable=SC2016  # the $ are jq's
  json_edit "$settings" --slurpfile s "$shipped" '
    def add($more): (. // []) as $have | $have + (($more // []) - $have);
    .permissions = ((.permissions // {})
      | .deny |= add($s[0].permissions.deny) | .ask |= add($s[0].permissions.ask))' || rc=$?
  ((rc != 1))
}

# The installer only adds missing files, so one a killed copy left short would stay short.
# Before a retry, remove each file that is a cut-off copy of the release's, and the npm
# packages beside each package.json LifeOS brought, which a killed `bun install` can leave
# incomplete. bun's download cache in ~/.bun stays, so every try gets further than the last.
lifeos_clear_cut_off_copies() {
  python3 - "$AGENTBOX_LIFEOS_PAYLOAD/install" "$HOME" <<'PY' || true
import os, shutil, sys
src, home = sys.argv[1:]
data = os.path.join(home, ".config/LIFEOS/USER")
pairs = [(d, os.path.join(home, ".claude", d)) for d in ("LIFEOS", "skills", "hooks", "agents", "commands", "workflows")]
if not os.path.exists(os.path.join(data, ".git")):  # a git tree there holds someone's own files
    pairs.append(("USER", data))
for name, dst in pairs:
    for root, _, files in os.walk(os.path.join(src, name)):
        if "package.json" in files:
            shutil.rmtree(os.path.join(dst, os.path.relpath(root, os.path.join(src, name)), "node_modules"), ignore_errors=True)
        for f in files:
            a = os.path.join(root, f)
            b = os.path.join(dst, os.path.relpath(a, os.path.join(src, name)))
            try:
                if os.path.islink(b) or os.path.getsize(b) >= os.path.getsize(a):
                    continue
                with open(a, "rb") as x, open(b, "rb") as y:
                    short = y.read()
                    if x.read(len(short)) == short:
                        os.unlink(b)
            except OSError:
                pass
PY
}

install_lifeos() {
  if [[ $AGENTBOX_LIFEOS_INSTALL == off ]]; then
    log "lifeos-install off (AGENTBOX_LIFEOS_INSTALL=off)"; return 0
  fi
  local payload=$AGENTBOX_LIFEOS_PAYLOAD state=$AGENTBOX_LIFEOS_STATE version=$HOME/.claude/LIFEOS/VERSION
  local want have work report rc=0 step t0=$SECONDS
  want=$(tr -d '[:space:]' 2>/dev/null <"$payload/install/LIFEOS/VERSION") || want=""
  if [[ -f $version && ! -e $state.started ]]; then
    have=$(tr -d '[:space:]' 2>/dev/null <"$version") || have=""
    if [[ -z $want || $have == "$want" ]]; then
      log "lifeos-install: kept LifeOS ${have:-?}"
    else
      log "lifeos-install: kept LifeOS ${have:-?}; the image has $want, never upgraded by itself (README §LifeOS)"
    fi
    return 0
  fi
  if [[ -z $want || ! -f $payload/Tools/InstallAll.ts ]]; then
    log "lifeos-install: no LifeOS release at $payload; not installed"; return 0
  fi
  if ! command -v bun >/dev/null 2>&1 || ! command -v jq >/dev/null 2>&1; then
    log "lifeos-install: bun or jq not installed; not installed"; return 0
  fi
  lifeos_home_bun
  if ! mkdir -p "$(dirname "$state")" || ! lifeos_seed_permissions; then
    log "lifeos-install: WARNING could not set the permissions in ~/.claude/settings.json; not installed"; return 0
  fi
  if [[ -e $state.started ]]; then
    log "lifeos-install: the last install did not finish; trying again"
    lifeos_clear_cut_off_copies
  fi
  if ! work=$(mktemp -d "$AGENTBOX_RUNTIME_DIR/lifeos-install.XXXXXX") || ! date -u +%FT%TZ >"$state.started"; then
    log "lifeos-install: WARNING no place for the marker or the report; not installed"; return 0
  fi
  rm -f "$state.done"
  # No package's install script runs: LifeOS's Mac desktop app would download Electron and
  # compile node-pty, which has no compiler here. bun reads this from its global config only.
  printf '[install]\nignoreScripts = true\n' >"$work/.bunfig.toml"
  report=$work/report.json
  log "lifeos-install: installing LifeOS $want (up to ${AGENTBOX_LIFEOS_INSTALL_TIMEOUT}s)"
  # --mode fresh, or a half-finished tree would take the upgrade path. In the background, so a
  # SIGTERM reaches shutdown() at once.
  env HOME="$HOME" CLAUDE_CONFIG_DIR="$HOME/.claude" LIFEOS_CONFIG_DIR="$HOME/.config/LIFEOS" XDG_CONFIG_HOME="$work" \
    timeout -k 10 "$AGENTBOX_LIFEOS_INSTALL_TIMEOUT" \
    bun "$payload/Tools/InstallAll.ts" --yes --json --mode fresh --skill-root "$payload" \
      --components "$LIFEOS_COMPONENTS" --decline-services "$LIFEOS_CORE_SERVICES" \
    >"$report" 2>/dev/null </dev/null &
  lifeos_install_pid=$!
  wait "$lifeos_install_pid" || rc=$?
  lifeos_install_pid=""
  have=$(tr -d '[:space:]' 2>/dev/null <"$version") || have=""
  if ((rc == 0)) && jq -e '.ok == true' "$report" >/dev/null 2>&1 && [[ $have == "$want" ]]; then
    if printf '%s\n' "$want" >"$state.done" && rm -f "$state.started"; then
      log "lifeos-install: LifeOS $want installed in $((SECONDS - t0))s"
    else
      log "lifeos-install: WARNING installed, but could not write $state.done; the next start installs again"
    fi
  elif ((rc == 124 || rc == 137)); then
    log "lifeos-install: WARNING stopped after ${AGENTBOX_LIFEOS_INSTALL_TIMEOUT}s; starting without a finished LifeOS, the next start tries again"
  else
    # Only the step's name: the report holds paths and every child's output.
    step=$(jq -r '[.steps[]? | select(.status == "failed") | .name][0] // "unknown" | tostring | .[:40]' "$report" 2>/dev/null) || step=""
    log "lifeos-install: WARNING failed (exit $rc, step ${step:-unknown, no readable report}); starting without a finished LifeOS, the next start tries again"
  fi
  rm -rf "$work"
}

# Approvals stay as strict as before LifeOS: nothing from its permissions.allow list may run
# without asking. Every start, wherever install_lifeos ran, because three files can bring the
# list back:
#   settings.json         what Claude reads
#   settings.system.json  LifeOS's half; a fresh install has none, an upgrade places it
#   USER/CONFIG/settings.user.json  the user's half, which may come from another machine
# LifeOS's SessionStart hook rebuilds the first from the other two (MergeSettings.ts). So the
# list goes from the first two, and the user's half gets {"__merge": "remove"}, or, when
# entries of this machine's own are to stay, exactly those (an array there replaces LifeOS's).
# It also may not turn prompts off (the automode component's three keys) unless settings.json
# already does, nor define `hooks` without tetherd's, which the merge would then drop.
lifeos_approvals() {
  local state=$AGENTBOX_LIFEOS_STATE claude=$HOME/.claude user keep rc before what=""
  [[ -e $state.started || -e $state.done ]] || return 0
  local settings=$claude/settings.json system=$claude/settings.system.json
  local shipped=$AGENTBOX_LIFEOS_PAYLOAD/install/settings.system.json
  if ! command -v jq >/dev/null 2>&1; then
    log "lifeos-approvals: WARNING jq not installed; LifeOS's allow list not checked"; return 0
  fi
  [[ -e $settings ]] || printf '{}\n' >"$settings" 2>/dev/null || true
  # Every list LifeOS brought, minus what this machine allowed before the install.
  # shellcheck disable=SC2016  # the $ are jq's
  if ! keep=$(jq -c -n --slurpfile live "$settings" \
      --slurpfile a <(cat "$shipped" 2>/dev/null || true) --slurpfile b <(cat "$system" 2>/dev/null || true) \
      --slurpfile before <(cat "$state.allow-before" 2>/dev/null || true) '
        (([$a[], $b[]] | map(.permissions.allow // []) | add // []) - ($before[0] // [])) as $lifeos
        | ($live[0].permissions.allow // []) - $lifeos' 2>/dev/null); then
    log "lifeos-approvals: WARNING $settings or a LifeOS settings file is not usable JSON; not checked"; return 0
  fi
  rc=0
  # shellcheck disable=SC2016
  json_edit "$settings" --argjson keep "$keep" '
    if .permissions.allow == null then . elif $keep == [] then del(.permissions.allow) else .permissions.allow = $keep end' || rc=$?
  ((rc == 0)) && what+=" settings.json"
  ((rc == 1)) && { log "lifeos-approvals: WARNING could not rewrite $settings"; return 0; }
  if [[ -f $system ]]; then
    rc=0; json_edit "$system" 'del(.permissions.allow)' || rc=$?
    ((rc == 0)) && what+=" settings.system.json"
    ((rc == 1)) && log "lifeos-approvals: WARNING could not rewrite $system"
  fi
  user=$claude/LIFEOS/USER
  [[ -d $user ]] || user=$HOME/.config/LIFEOS/USER
  if [[ -d $user ]]; then
    user=$user/CONFIG/settings.user.json
    before=$(sha256sum "$user" 2>/dev/null | cut -d' ' -f1) || true
    if [[ ! -e $user ]]; then mkdir -p "$(dirname "$user")" 2>/dev/null && printf '{}\n' >"$user" 2>/dev/null || true; fi
    rc=0
    # shellcheck disable=SC2016
    json_edit "$user" --argjson keep "$keep" --slurpfile live "$settings" --arg hooks "$AGENTBOX_CLAUDE_HOOKS" \
      --slurpfile w <(cat "$AGENTBOX_CLAUDE_HOOKS_FILE" 2>/dev/null || true) "$claude_hooks_jq"'
      def entries: if type == "array" then . elif type == "object" then (.values? // []) else [] end;
      .permissions.allow = (if $keep == [] then {"__merge": "remove"} else $keep end)
      | if .permissions.defaultMode != $live[0].permissions.defaultMode then del(.permissions.defaultMode) else . end
      | reduce ("skipDangerousModePermissionPrompt", "skipAutoPermissionPrompt") as $k
          (.; if .[$k] == true and $live[0][$k] != true then del(.[$k]) else . end)
      | if (.hooks | type) == "object" and $hooks != "off" then
          reduce (($w[0].hooks // {}) | keys_unsorted[]) as $k
            (.; if (.hooks[$k] | entries | has_tetherd) then .
                elif (.hooks[$k] | type) == "object" and .hooks[$k].__merge == "append"
                then .hooks[$k].values += $w[0].hooks[$k]
                else .hooks[$k] = ((.hooks[$k] | entries) + $w[0].hooks[$k]) end)
        else . end' || rc=$?
    if ((rc == 0)); then
      what+=" settings.user.json"
      # Its sha256 before and after, for anything that must tell this edit from a person's.
      printf '%s %s\n' "${before:-absent}" "$(sha256sum "$user" | cut -d' ' -f1)" >"$state.overlay" 2>/dev/null || true
    fi
    ((rc == 1)) && log "lifeos-approvals: WARNING could not rewrite LifeOS's settings.user.json"
  fi
  log "lifeos-approvals: LifeOS's allow list is out${what:+; rewrote$what}"
}

# --- 1. herdr ------------------------------------------------------------------------
start_herdr() {
  mkdir -p "$HOME/.config/herdr"
  # In a session of its own: herdr counts only a session leader as a detached
  # daemon (`herdr status server --json`: detached_server_daemon), and saved SSH
  # machines refuse a server that isn't one. Without it the PC's `herdr machine
  # add` says "remote server is not ready for saved machines", or offers to
  # replace the server, which kills every pane (docs/agentbox.md §herdr machine).
  # A background job here is never a process-group leader, so setsid execs in
  # place and $! is still herdr's pid, which main() waits on.
  setsid herdr server >>"$HOME/.config/herdr/agentbox-server.log" 2>&1 </dev/null &
  herdr_pid=$!
  local i
  for ((i = 0; i < 150; i++)); do
    if herdr status 2>/dev/null | grep -q 'status: running'; then
      log "herdr server running (pid $herdr_pid, detached daemon: $(herdr status server --json 2>/dev/null |
        jq -r '.capabilities.detached_server_daemon // "unknown"' 2>/dev/null || echo unknown))"
      return 0
    fi
    kill -0 "$herdr_pid" 2>/dev/null || break
    sleep 0.2
  done
  log "herdr server did not start; see ~/.config/herdr/agentbox-server.log"
  return 1
}

# --- 1b. git over ssh ----------------------------------------------------------------
# tetherd clones with no TTY and BatchMode, so the key and the pinned host key must be
# in place first. The secret is the source of truth: redone on every start.
setup_git_ssh() {
  local dir=$HOME/.ssh key=$AGENTBOX_GIT_SSH_KEY_FILE kh=$AGENTBOX_GIT_SSH_KNOWN_HOSTS_FILE
  if [[ ! -s $key ]]; then
    log "git ssh: no key at $key; ssh clones off"; return 0
  fi
  if ! {
    (umask 077 && mkdir -p "$dir") && chmod 700 "$dir" &&
    (umask 077 && cat "$key" >"$dir/id_ed25519.tmp") &&
    { [[ -z $(tail -c1 "$dir/id_ed25519.tmp") ]] || printf '\n' >>"$dir/id_ed25519.tmp"; } &&
    chmod 600 "$dir/id_ed25519.tmp" && mv -f "$dir/id_ed25519.tmp" "$dir/id_ed25519" &&
    cat >"$dir/config.tmp" <<'CONF' &&
Host git-ssh.apj.dev
  IdentityFile ~/.ssh/id_ed25519
  IdentitiesOnly yes
  StrictHostKeyChecking yes
  BatchMode yes
CONF
    chmod 644 "$dir/config.tmp" && mv -f "$dir/config.tmp" "$dir/config"
  } 2>/dev/null; then
    rm -f "$dir/id_ed25519.tmp" "$dir/config.tmp"
    log "git ssh: could not install the key in $dir; ssh clones off"; return 0
  fi
  if [[ -s $kh ]] && install -m 644 "$kh" "$dir/known_hosts" 2>/dev/null; then
    log "git ssh: key installed in $dir for git-ssh.apj.dev, host key pinned from $kh"
  else
    log "git ssh: WARNING key installed in $dir but no known_hosts at $kh; host verification will fail"
  fi
}

# --- 1c. fj (forgejo-cli) -------------------------------------------------------------
# The mounted token is the source of truth: fj's stored login is replaced on every start
# (fj add-token refuses a host that already has one, hence the logout first).
setup_forgejo_cli() {
  local file=$AGENTBOX_FORGEJO_TOKEN_FILE host=$AGENTBOX_FORGEJO_HOST token
  token=$(tr -d '[:space:]' 2>/dev/null <"$file") || token=""
  if [[ -z $token ]]; then
    log "fj: no token at $file; fj not logged in"; return 0
  fi
  if ! command -v fj >/dev/null 2>&1; then
    log "fj: not installed; skipped"; return 0
  fi
  fj auth logout "$host" >/dev/null 2>&1 || true
  if printf '%s' "$token" | fj -H "$host" auth add-token >/dev/null 2>&1; then
    log "fj: logged in to $host with the token from $file"
  else
    log "fj: WARNING could not add the token from $file for $host"
  fi
}

# --- 1d. browser testing --------------------------------------------------------------
# Registers the Playwright MCP server with Claude Code (user scope, in ~/.claude.json on the
# PVC) so agents can drive the image's Chromium: navigate, click, read the accessibility tree,
# take screenshots. Idempotent, never fatal, and AGENTBOX_BROWSER_MCP=0 turns it off. The
# server is headless with --no-sandbox because the pod has neither a display nor user namespaces.
setup_browser_mcp() {
  [[ ${AGENTBOX_BROWSER_MCP:-1} == 0 ]] && { log "browser: MCP registration off"; return 0; }
  if ! command -v claude >/dev/null 2>&1 || ! command -v playwright-mcp >/dev/null 2>&1; then
    log "browser: claude or playwright-mcp not installed; skipped"; return 0
  fi
  local args=(--headless --no-sandbox --executable-path "${AGENTBOX_CHROMIUM:-/usr/bin/chromium}")
  [[ ${AGENTBOX_BROWSER_IGNORE_HTTPS_ERRORS:-} =~ ^(1|true|yes|on)$ ]] && args+=(--ignore-https-errors)
  claude mcp remove --scope user playwright >/dev/null 2>&1 || true
  if claude mcp add --scope user playwright -- playwright-mcp "${args[@]}" >/dev/null 2>&1; then
    log "browser: playwright MCP registered for claude"
  else
    log "browser: WARNING could not register the playwright MCP server"
  fi
}

# --- 1d'. forgejo-mcp -----------------------------------------------------------------
# Registers the Forgejo MCP server with Claude Code (user scope, in ~/.claude.json on the PVC)
# when the token file is usable, and allows its read tools in ~/.claude/settings.json (README
# §Forgejo MCP). Writes are left to Claude's permission hook, so they ask on the phone. Never
# fatal, never logs the token. The wrapper (forgejo-mcp-agentbox) reads the token itself.
forgejo_mcp_token_usable() {  # same test as the wrapper: a readable file, non-blank once trimmed
  local file=$AGENTBOX_FORGEJO_MCP_TOKEN_FILE token=""
  [[ -f $file && -r $file ]] && token=$(<"$file") || token=""
  [[ -n $(trim "$token") ]]
}

forgejo_mcp_registered() {  # a user-scope stdio `forgejo` whose command is the wrapper, with no args
  local out
  out=$(claude mcp get forgejo 2>/dev/null) || return 1
  grep -q '^  Scope: User config' <<<"$out" \
    && grep -q '^  Type: stdio$' <<<"$out" \
    && grep -qx "  Command: $AGENTBOX_FORGEJO_MCP_COMMAND" <<<"$out" \
    && ! grep -q '^  Args: *[^ ]' <<<"$out"
}

forgejo_mcp_allow_reads() {  # merge the read tools into permissions.allow; sets forgejo_mcp_allowed to how many
  local list=$AGENTBOX_FORGEJO_MCP_READ_TOOLS settings=$HOME/.claude/settings.json want tmp
  [[ -r $list ]] || { log "forgejo-mcp: WARNING no read list at $list; settings.json untouched"; return 1; }
  want=$(jq -Rn '[inputs | select(length > 0) | "mcp__forgejo__" + .]' <"$list") || return 1
  if [[ ! -e $settings ]]; then
    mkdir -p "$HOME/.claude" && printf '{}\n' >"$settings" || return 1
  fi
  if ! jq -e 'type == "object" and ((.permissions // {}) | type == "object")
              and ((.permissions.allow // []) | type == "array")' "$settings" >/dev/null 2>&1; then
    log "forgejo-mcp: WARNING $settings is not usable JSON; settings.json untouched"; return 1
  fi
  tmp=$(mktemp "$settings.XXXXXX") || return 1
  if jq --argjson want "$want" '
        .permissions.allow = (
          ((.permissions.allow // [])
           | map(select((startswith("mcp__forgejo__") | not) or (. as $e | $want | index($e)))))
          + ($want - (.permissions.allow // [])))' "$settings" >"$tmp"; then
    if cmp -s "$tmp" "$settings" || jq -e --slurpfile new "$tmp" '. == $new[0]' "$settings" >/dev/null; then
      rm -f "$tmp"
    else
      chmod --reference="$settings" "$tmp" 2>/dev/null || true
      mv "$tmp" "$settings"
    fi
  else
    rm -f "$tmp"; return 1
  fi
  forgejo_mcp_allowed=$(jq -n --argjson want "$want" '$want | length')
}

setup_forgejo_mcp() {
  if [[ $AGENTBOX_FORGEJO_MCP == off ]]; then
    log "forgejo-mcp off"; return 0
  fi
  if ! command -v claude >/dev/null 2>&1 || ! command -v jq >/dev/null 2>&1; then
    log "forgejo-mcp: claude or jq not installed; skipped"; return 0
  fi
  if ! forgejo_mcp_token_usable; then
    if forgejo_mcp_registered; then
      claude mcp remove --scope user forgejo >/dev/null 2>&1 || true
    fi
    log "forgejo-mcp: no token, not registered"; return 0
  fi
  local outcome=kept forgejo_mcp_allowed=0
  if ! forgejo_mcp_registered; then
    claude mcp remove --scope user forgejo >/dev/null 2>&1 || true
    if claude mcp add-json --scope user forgejo \
         "{\"type\":\"stdio\",\"command\":\"$AGENTBOX_FORGEJO_MCP_COMMAND\"}" >/dev/null 2>&1; then
      outcome=registered
    else
      log "forgejo-mcp: WARNING could not register the server"; return 0
    fi
  fi
  if forgejo_mcp_allow_reads; then
    log "forgejo-mcp: $outcome; $forgejo_mcp_allowed read tools allowed"
  else
    log "forgejo-mcp: $outcome; read tools not allowed"
  fi
}

# --- 1e. netbird ----------------------------------------------------------------------
# Optional and never fatal. netbird-join.sh runs in the background (a join can take a
# minute), in userspace mode, and logs its own "agentbox: netbird ..." lines. The key was
# lifted out of the environment at the top of main, so it reaches only that one process.
setup_netbird() {
  if [[ ${AGENTBOX_NETBIRD:-on} == off ]]; then log "netbird: off (AGENTBOX_NETBIRD=off)"; return 0; fi
  if [[ ! -x $AGENTBOX_LIB/netbird-join.sh ]]; then log "netbird: $AGENTBOX_LIB/netbird-join.sh missing; skipped"; return 0; fi
  NB_SETUP_KEY=$nb_key NB_MODE=${NB_MODE:-netstack} "$AGENTBOX_LIB/netbird-join.sh" </dev/null &
  netbird_pid=$!
  nb_key=""
}

# --- 2. tetherd ----------------------------------------------------------------------
private_copy() {  # <src> <name>: copy a secret file to the runtime dir at 0600, print its path
  local dst=$AGENTBOX_RUNTIME_DIR/$2
  [[ -s $1 ]] || return 1
  install -m 600 "$1" "$dst" && printf '%s\n' "$dst"
}

trim() {  # <s>: print s without leading or trailing whitespace
  local s=$1
  s=${s#"${s%%[![:space:]]*}"}
  printf '%s' "${s%"${s##*[![:space:]]}"}"
}

federation_secret() {  # <file>: print its secret (whitespace dropped) if tetherd would take it
  local s
  [[ -s $1 && -r $1 ]] || return 1
  s=$(tr -d '[:space:]' <"$1") || return 1
  ((${#s} >= 32)) || return 1  # tether config.MinFederationSecretLen
  printf '%s' "$s"
}

# Federation (tether docs/federation.md): a hub's TETHER_SATELLITES is a comma list of
# name=secret-file, a satellite's secret is TETHER_HUB_SECRET_FILE. tetherd exits on a
# group-readable secret, a short one, one that is also the HMAC key, two satellites
# with one name or one secret, or hub and satellite settings together. So every
# secret gets a 0600 private copy, TETHER_SATELLITES is rewritten to the copies, and
# a satellite that would stop tetherd is dropped and logged instead: a partial set
# must never take the hub down (homelab-gitops #895). Secrets are compared, never logged.
federation_secrets() {  # after TETHER_HMAC_SECRET_FILE is the private copy
  local hmac="" raw name file secret copy kept="" names=","
  local -a entries secrets=()
  hmac=$(tr -d '[:space:]' <"$TETHER_HMAC_SECRET_FILE" 2>/dev/null) || hmac=""
  if [[ -n $(trim "${TETHER_SATELLITES:-}") ]]; then
    if [[ -n ${TETHER_HUB_URL:-}${TETHER_HUB_SECRET_FILE:-}${TETHER_SATELLITE_NAME:-} ]]; then
      log "tetherd federation: TETHER_SATELLITES makes this a hub; ignoring TETHER_HUB_URL, TETHER_HUB_SECRET_FILE and TETHER_SATELLITE_NAME"
    fi
    unset TETHER_HUB_URL TETHER_HUB_SECRET_FILE TETHER_SATELLITE_NAME TETHER_HUB_HANDOFF_TIMEOUT TETHER_HUB_SESSIONS
    IFS=, read -ra entries <<<"$TETHER_SATELLITES"
    for raw in "${entries[@]}"; do
      [[ -n $(trim "$raw") ]] || continue
      if [[ $raw != *=* ]]; then
        log "tetherd federation: satellite entry \"$(trim "$raw")\" dropped: not name=secret-file"; continue
      fi
      name=$(trim "${raw%%=*}") file=$(trim "${raw#*=}")
      name=${name,,}
      if ! [[ $name =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]]; then
        log "tetherd federation: satellite \"$name\" dropped: not a DNS label like andrew-gamingpc"; continue
      fi
      if [[ $names == *",$name,"* ]]; then
        log "tetherd federation: satellite $name dropped: named twice"; continue
      fi
      if ! secret=$(federation_secret "$file"); then
        log "tetherd federation: satellite $name dropped: no secret of at least 32 bytes at $file"; continue
      fi
      if [[ -n $hmac && $secret == "$hmac" ]]; then
        log "tetherd federation: satellite $name dropped: its secret is the HMAC key"; continue
      fi
      if [[ " ${secrets[*]} " == *" $secret "* ]]; then
        log "tetherd federation: satellite $name dropped: its secret is another satellite's"; continue
      fi
      if ! copy=$(private_copy "$file" "satellite-$name.secret"); then
        log "tetherd federation: satellite $name dropped: could not copy $file"; continue
      fi
      names+="$name," secrets+=("$secret") kept+="${kept:+,}$name=$copy"
    done
    if [[ -n $kept ]]; then
      export TETHER_SATELLITES=$kept
      names=${names#,}
      log "tetherd federation hub: satellites ${names%,}"
    else
      unset TETHER_SATELLITES
      log "tetherd federation hub off: no usable satellite"
    fi
    return 0
  fi
  unset TETHER_SATELLITES
  [[ -n ${TETHER_HUB_URL:-}${TETHER_HUB_SECRET_FILE:-}${TETHER_SATELLITE_NAME:-} ]] || return 0
  if [[ -n ${TETHER_HUB_URL:-} ]] && secret=$(federation_secret "${TETHER_HUB_SECRET_FILE:-}") \
      && [[ -z $hmac || $secret != "$hmac" ]] \
      && copy=$(private_copy "$TETHER_HUB_SECRET_FILE" hub.secret); then
    export TETHER_HUB_SECRET_FILE=$copy
    log "tetherd federation satellite of $TETHER_HUB_URL as ${TETHER_SATELLITE_NAME:-the host name}"
  else
    log "tetherd federation satellite off: needs TETHER_HUB_URL and a secret of at least 32 bytes, not the HMAC key, at ${TETHER_HUB_SECRET_FILE:-(TETHER_HUB_SECRET_FILE unset)}"
    unset TETHER_HUB_URL TETHER_HUB_SECRET_FILE TETHER_SATELLITE_NAME TETHER_HUB_HANDOFF_TIMEOUT TETHER_HUB_SESSIONS
  fi
}

# Multi-tenancy (TETHER_TENANCY=multi): each tenant signs in with its own OIDC provider.
# tetherd needs a hub (TETHER_COMPUTERS_DIR) and a 32-byte seal key at 0600 for the tenant
# client secrets, and exits otherwise. A missing key falls back to single, logged, rather
# than leaving tetherd down; an unknown value is left for tetherd to reject.
multi_tenancy() {
  [[ ${TETHER_TENANCY:-single} == multi ]] || return 0
  local seal
  if ! seal=$(private_copy "$AGENTBOX_SEAL_KEY_FILE" tether-seal.key); then
    log "tetherd multi-tenancy off: no seal key at $AGENTBOX_SEAL_KEY_FILE (tetherd init creates one)"
    unset TETHER_TENANCY TETHER_SEAL_KEY_FILE TETHER_COMPUTERS_DIR; return 0
  fi
  if [[ -n ${TETHER_HUB_URL:-}${TETHER_HUB_SECRET_FILE:-} ]]; then
    log "tetherd multi-tenancy off: needs a hub, but this one is configured as a satellite"
    unset TETHER_TENANCY TETHER_SEAL_KEY_FILE TETHER_COMPUTERS_DIR; return 0
  fi
  export TETHER_SEAL_KEY_FILE=$seal
  export TETHER_COMPUTERS_DIR=${TETHER_COMPUTERS_DIR:-$HOME/.tether/computers}
  log "tetherd multi-tenancy on (computers dir $TETHER_COMPUTERS_DIR)"
}

# Ticket-to-merge pipeline (TETHER_TSF, tether docs/tsf.md). tetherd exits when
# --ingress-secret-file or --tsf-classifier-key-file is group-readable, and both mounts
# are 0440 (fsGroup), so each gets a 0600 private copy. Missing pieces fail closed and
# never stop tetherd: no webhook secret turns the pipeline off (and takes the replay bench with
# it: tetherd exits on --tsf-bench-repo without --tsf), no classifier key turns the classifier
# off (tetherd then acts on no event). Secrets are never logged.
# With TETHER_TSF_FROM_HUB the hub takes the webhook and classifies: neither secret is needed, and
# the settings for them go, so nothing is half configured. tetherd exits on it without --tsf,
# --hub-url and --hub-sessions, so without a hub both go off together.
# With TETHER_TSF off, the two settings tetherd does not start on without it go, and so does TETHER_TSF
# itself: tetherd exits on a word that is no bool ("off").
tsf_secrets() {
  local on='^(1|t|T|true|TRUE|True)$' from_hub="" copy classifier=off
  [[ ${TETHER_TSF_FROM_HUB:-} =~ $on ]] && from_hub=1
  if ! [[ ${TETHER_TSF:-} =~ $on ]]; then
    [[ -z ${TETHER_TSF_BENCH_REPO:-} ]] || log "tetherd tsf bench off: the factory is off (TETHER_TSF)"
    unset TETHER_TSF TETHER_TSF_FROM_HUB TETHER_TSF_BENCH_REPO; return 0
  fi
  if [[ -n $from_hub ]]; then
    unset TETHER_INGRESS_SECRET_FILE TETHER_TSF_CLASSIFIER_KEY_FILE TETHER_TSF_CLASSIFIER_URL
    # federation_secrets has run: no URL here means no usable hub secret.
    if [[ -z ${TETHER_HUB_URL:-} ]] || ! [[ ${TETHER_HUB_SESSIONS:-} =~ $on ]]; then
      log "tetherd tsf off: runs come from the hub, and this box is no satellite with TETHER_HUB_SESSIONS on"
      unset TETHER_TSF TETHER_TSF_FROM_HUB TETHER_TSF_BENCH_REPO; return 0
    fi
    log "tetherd tsf on (runs from the hub)"
    tsf_checkouts
  else
    if copy=$(private_copy "${TETHER_INGRESS_SECRET_FILE:-}" tsf-ingress.secret); then
      export TETHER_INGRESS_SECRET_FILE=$copy
    else
      log "tetherd tsf off: no webhook secret at ${TETHER_INGRESS_SECRET_FILE:-(TETHER_INGRESS_SECRET_FILE unset)}"
      unset TETHER_TSF TETHER_INGRESS_SECRET_FILE TETHER_TSF_BENCH_REPO; return 0
    fi
    if [[ -n ${TETHER_TSF_CLASSIFIER_KEY_FILE:-} ]]; then
      if copy=$(private_copy "$TETHER_TSF_CLASSIFIER_KEY_FILE" tsf-classifier.key); then
        export TETHER_TSF_CLASSIFIER_KEY_FILE=$copy
      else
        log "tetherd tsf classifier off: no key at $TETHER_TSF_CLASSIFIER_KEY_FILE (no event is acted on)"
        unset TETHER_TSF_CLASSIFIER_URL TETHER_TSF_CLASSIFIER_KEY_FILE
      fi
    fi
    [[ -n ${TETHER_TSF_CLASSIFIER_URL:-} ]] && classifier=on
    log "tetherd tsf on (classifier $classifier)"
  fi
  # Pull requests (--tsf-allow-pr) need the forge token as a 0600 file too. Without a usable
  # one they go off (runs end ready for review) and the pipeline carries on.
  if [[ -n ${TETHER_TSF_FORGE_TOKEN_FILE:-} ]]; then
    if copy=$(private_copy "$TETHER_TSF_FORGE_TOKEN_FILE" tsf-forge.token); then
      export TETHER_TSF_FORGE_TOKEN_FILE=$copy
    else
      log "tetherd tsf pull requests off: no forge token at $TETHER_TSF_FORGE_TOKEN_FILE"
      unset TETHER_TSF_FORGE_TOKEN_FILE TETHER_TSF_ALLOW_PR
    fi
  fi
}

# One line for each checkout in TETHER_TSF_REPOS (owner/name=path,...) that a run cannot use. Nothing
# makes the clone, and tetherd opens no pull request from an origin on another host name than the forge's.
# Said only: it can be put right while tetherd runs. The origin is never printed, it may hold a password.
tsf_checkouts() {
  local raw name dir origin
  local -a entries
  IFS=, read -ra entries <<<"${TETHER_TSF_REPOS:-}"
  for raw in "${entries[@]}"; do
    name=$(trim "${raw%%=*}") dir=$(trim "${raw#*=}")
    [[ $raw == *=* && $dir == /* ]] || continue
    if [[ ! -e $dir/.git ]]; then
      log "tetherd tsf: no checkout at $dir, every run for $name will fail; clone it (deploy/README.md, The factory)"
      continue
    fi
    origin=$(git -C "$dir" config --get remote.origin.url 2>/dev/null) || origin=""
    if [[ $origin == *git-ssh.apj.dev[:/]* ]]; then
      log "tetherd tsf: the origin of $dir is on git-ssh.apj.dev, no pull request for $name can be opened; it must be on git.apj.dev (deploy/README.md, The factory)"
    fi
  done
}

# Self-merging (tether docs/auto-merge.md): the forge that `merge_pull_request` merges on. tetherd
# exits when only one of the two settings is there, and when the token file is missing, empty or
# group-readable, as the mount is (0440, fsGroup). So the token gets a 0600 private copy, and
# without a usable one both settings go and tetherd starts without the tool. This turns no merge
# on: that is the policy (~/.tether/auto-merge.json), and without one every merge asks on the
# phone. The mounted file, which fj reads too, is left alone. The token is never logged.
auto_merge_token() {
  local url file=${TETHER_AUTO_MERGE_FORGE_TOKEN_FILE:-} copy
  url=$(trim "${TETHER_AUTO_MERGE_FORGE_URL:-}")
  [[ -n $url$file ]] || return 0
  if [[ -n $url && -f $file && -r $file && -n $(tr -d '[:space:]' <"$file") ]] \
      && copy=$(private_copy "$file" auto-merge.token); then
    export TETHER_AUTO_MERGE_FORGE_URL=$url TETHER_AUTO_MERGE_FORGE_TOKEN_FILE=$copy
    log "tetherd self-merging: merge_pull_request is offered for $url; a merge asks on the phone unless this box's policy covers it"
  else
    log "tetherd self-merging off: needs TETHER_AUTO_MERGE_FORGE_URL and a token at ${file:-(TETHER_AUTO_MERGE_FORGE_TOKEN_FILE unset)}"
    unset TETHER_AUTO_MERGE_FORGE_URL TETHER_AUTO_MERGE_FORGE_TOKEN_FILE
  fi
}

# Claude asks before an MCP tool that permissions.allow does not name, and that question goes to
# the phone too: a second tap for a merge that asks, and one for a merge the policy lets through.
# So where merge_pull_request is offered, it and the read-only list_auto_merges are allowed by
# their exact names (never a wildcard: other tether tools must keep asking). tetherd itself sends
# every merge the policy does not cover to the phone. Every other entry and key stays. Never fatal.
allow_merge_tools() {
  [[ -n ${TETHER_AUTO_MERGE_FORGE_URL:-} ]] || return 0
  local settings=$HOME/.claude/settings.json rc=0
  if [[ ! -e $settings ]]; then
    mkdir -p "$HOME/.claude" 2>/dev/null && printf '{}\n' 2>/dev/null >"$settings" || true
  fi
  if ! jq -e 'type == "object" and ((.permissions // {}) | type == "object")
              and ((.permissions.allow // []) | type == "array")' "$settings" >/dev/null 2>&1; then
    log "tetherd self-merging: WARNING $settings is not usable JSON; left alone, so Claude asks before the merge tool"; return 0
  fi
  # shellcheck disable=SC2016  # the $ are jq's
  json_edit "$settings" --argjson want '["mcp__tether__merge_pull_request", "mcp__tether__list_auto_merges"]' '
    .permissions.allow = ((.permissions.allow // []) as $have | $have + ($want - $have))' || rc=$?
  ((rc != 1)) || log "tetherd self-merging: WARNING could not rewrite $settings, so Claude asks before the merge tool"
}

# The arena (TETHER_ARENA, tether docs/arena.md). tetherd needs TETHER_ARENA_REPO, a
# throwaway main checkout the factions' worktrees are cut from, relative to its files
# root ($HOME). It defaults to git/arena-scratch on the home volume and is created on
# first start with one empty commit on main. Factions play only through `tetherd mcp`,
# so it is registered with Claude Code (user scope) as "tether". A repo that can't be
# created turns the arena off (logged); tetherd still starts. Never fatal.
arena_setup() {
  [[ ${TETHER_ARENA:-} =~ ^(1|t|T|true|TRUE|True)$ ]] || return 0
  export TETHER_ARENA_REPO=${TETHER_ARENA_REPO:-git/arena-scratch}
  local dir=$TETHER_ARENA_REPO
  [[ $dir == /* ]] || dir=${TETHER_FILES_ROOT:-$HOME}/$dir
  if [[ ! -d $dir/.git ]]; then
    if [[ -e $dir/.git ]]; then
      log "tetherd arena off: $dir is a linked worktree, not a main checkout"
      unset TETHER_ARENA TETHER_ARENA_REPO; return 0
    fi
    if mkdir -p "$dir" 2>/dev/null && git -C "$dir" init -q -b main 2>/dev/null \
        && git -C "$dir" -c user.name=agentbox -c user.email=agentbox@localhost \
             commit -q --allow-empty -m "arena scratch repository" 2>/dev/null; then
      log "tetherd arena: created $dir"
    else
      log "tetherd arena off: could not create a git checkout at $dir"
      unset TETHER_ARENA TETHER_ARENA_REPO; return 0
    fi
  fi
  log "tetherd arena on (repo $TETHER_ARENA_REPO)"
}

# Registers `tetherd mcp` with Claude Code (user scope, in ~/.claude.json on the PVC) as
# "tether", so agents have tetherd's tools (sessions, worktrees, diffs, approvals; tether
# docs/agent-tools.md). It does not need the arena: that only adds the arena_* tools. Runs
# whenever tetherd starts, so a satellite has it too. Idempotent, never fatal, and
# AGENTBOX_TETHER_MCP=0 turns it off.
tether_mcp_setup() {
  [[ ${AGENTBOX_TETHER_MCP:-1} == 0 ]] && { log "tetherd mcp: registration off"; return 0; }
  if ! command -v claude >/dev/null 2>&1; then
    log "tetherd mcp: claude not installed; not registered"; return 0
  fi
  claude mcp remove --scope user tether >/dev/null 2>&1 || true
  if claude mcp add --scope user tether -- tetherd mcp >/dev/null 2>&1; then
    log "tetherd mcp: registered for claude"
  else
    log "tetherd mcp: WARNING could not register tetherd mcp with claude"
  fi
}

start_tetherd() {
  local hmac vapid
  if ! hmac=$(private_copy "$AGENTBOX_HMAC_KEY_FILE" tether-hmac.key); then
    log "tetherd not started: no HMAC key at $AGENTBOX_HMAC_KEY_FILE"; return 0
  fi
  export TETHER_HMAC_SECRET_FILE=$hmac
  federation_secrets
  multi_tenancy
  tsf_secrets
  auto_merge_token
  allow_merge_tools || true
  arena_setup
  tether_mcp_setup
  # Web Push's VAPID key. The mounted secret is 0400/0440, so it gets a private copy.
  if vapid=$(private_copy "$AGENTBOX_VAPID_KEY_FILE" vapid.key); then
    export TETHER_WEBPUSH_KEY=$vapid
  else
    export TETHER_WEBPUSH_KEY=$HOME/.tether/vapid.key
    log "tetherd VAPID key: none at $AGENTBOX_VAPID_KEY_FILE; using $TETHER_WEBPUSH_KEY on the home volume (generated on first start)"
  fi
  # Android app sign-in: all three settings or none, never a partial set.
  local appkey
  if [[ -n ${TETHER_APP_OIDC_ISSUER:-} && -n ${TETHER_APP_OIDC_CLIENT_ID:-} ]] \
      && appkey=$(private_copy "$AGENTBOX_APP_SESSION_KEY_FILE" app-session.key); then
    export TETHER_APP_SESSION_KEY_FILE=$appkey
  else
    if [[ -n ${TETHER_APP_OIDC_ISSUER:-}${TETHER_APP_OIDC_CLIENT_ID:-} ]]; then
      log "tetherd app sign-in off: needs TETHER_APP_OIDC_ISSUER, TETHER_APP_OIDC_CLIENT_ID and a key at $AGENTBOX_APP_SESSION_KEY_FILE"
    fi
    unset TETHER_APP_OIDC_ISSUER TETHER_APP_OIDC_CLIENT_ID TETHER_APP_SESSION_KEY_FILE
  fi
  # Next-step suggestions. tetherd exits on a group-readable key file, and the
  # mounted one is 0440 (fsGroup), so it gets a private copy too. With no key yet
  # suggestions are turned off rather than sent without one.
  if [[ -n ${TETHER_SUGGEST_KEY_FILE:-} ]]; then
    local suggest_key
    if suggest_key=$(private_copy "$TETHER_SUGGEST_KEY_FILE" litellm.key); then
      export TETHER_SUGGEST_KEY_FILE=$suggest_key
    else
      log "tetherd suggestions off: no key at $TETHER_SUGGEST_KEY_FILE"
      unset TETHER_SUGGEST_URL TETHER_SUGGEST_KEY_FILE
    fi
  fi
  # Jev (tether docs/jev.md): the same litellm-proxy and key as suggestions, so the same
  # private-copy rule; with no key Jev is turned off, not sent without one.
  if [[ -n ${TETHER_JEV_KEY_FILE:-} ]]; then
    local jev_key
    if jev_key=$(private_copy "$TETHER_JEV_KEY_FILE" jev.key); then
      export TETHER_JEV_KEY_FILE=$jev_key
    else
      log "tetherd jev off: no key at $TETHER_JEV_KEY_FILE"
      unset TETHER_JEV_URL TETHER_JEV_KEY_FILE
    fi
  fi
  # 1Password secret requests (`tetherd secret read|run|inject`, tether docs/op-approvals.md).
  # tetherd wants a regular 0600 file and the mounted Secret is a group-readable symlink, so
  # it gets a private copy. Only the path is exported, never the token: no
  # OP_SERVICE_ACCOUNT_TOKEN, so agents cannot read the vault around the phone approval.
  # Without the Secret the variable stays unset and tetherd answers "secret requests are off".
  local optoken
  if optoken=$(private_copy "$AGENTBOX_OP_TOKEN_FILE" op-service-account.token); then
    export TETHER_OP_SERVICE_ACCOUNT_TOKEN_FILE=$optoken
    log "tetherd secret requests on (token copied from $AGENTBOX_OP_TOKEN_FILE)"
  else
    unset TETHER_OP_SERVICE_ACCOUNT_TOKEN_FILE
    log "tetherd secret requests off: no token at $AGENTBOX_OP_TOKEN_FILE"
  fi
  # A PEM, not just a non-empty file: the tetherd-server-tls volume is optional,
  # so until reflector copies the Secret there is no CA file at all.
  if [[ -n ${POD_IP:-} ]] && grep -q -- '-----BEGIN CERTIFICATE-----' "$TETHER_PROXY_CLIENT_CA" 2>/dev/null; then
    export TETHER_PROXY_ADDR=$POD_IP:7443
  else
    unset TETHER_PROXY_ADDR
    log "tetherd proxy listener off: needs POD_IP and a PEM certificate in $TETHER_PROXY_CLIENT_CA"
  fi
  # The Browser pane (tether docs/host-browser.md): the image's Chromium, without its
  # sandbox because the pod has no user namespaces (§Containers; the pod is the boundary).
  # Here, not at the top, so only tetherd gets them and agents' shells don't.
  export TETHER_BROWSER_BIN=${TETHER_BROWSER_BIN:-${AGENTBOX_CHROMIUM:-/usr/bin/chromium}}
  export TETHER_BROWSER_NO_SANDBOX=${TETHER_BROWSER_NO_SANDBOX:-true}
  # Origins are ssh://git@git-ssh.apj.dev/..., whose web pages are on git.apj.dev.
  export TETHER_FORGE_WEB=${TETHER_FORGE_WEB:-git-ssh.apj.dev=https://git.apj.dev}
  # Supervised execution blocks (tether docs/blocks.md): without this tetherd leaves
  # list_blocks, get_block and run_block out of `tetherd mcp`. Each run is a command, so
  # tetherd asks for a device approval first and runs it inside a worktree it knows; blocks
  # need no data dir and no egress beyond the pod's own. Set TETHER_BLOCKS=false to turn off.
  export TETHER_BLOCKS=${TETHER_BLOCKS:-true}
  tetherd serve </dev/null &
  tetherd_pid=$!
  log "tetherd started (pid $tetherd_pid, proxy ${TETHER_PROXY_ADDR:-off})"
}

# --- 2b. sshd ------------------------------------------------------------------------
# sshd must be run by absolute path (it re-execs itself).
AGENTBOX_SSHD_BIN=${AGENTBOX_SSHD_BIN:-/usr/sbin/sshd}

sshd_log() {  # prefix sshd's own stderr (-e) so it reads as the entrypoint's
  local line
  while IFS= read -r line; do printf 'agentbox: sshd %s\n' "$line"; done
}

sshd_host_key() {  # <key path>: generate the host key the first time; it then stays on the volume
  local key=$1
  (umask 077 && mkdir -p "$AGENTBOX_SSHD_DIR") && chmod 700 "$AGENTBOX_SSHD_DIR" || return 1
  if [[ ! -s $key || ! -s $key.pub ]]; then
    rm -f "$key" "$key.pub"
    ssh-keygen -q -t ed25519 -N '' -C "agentbox-0 sshd host key" -f "$key" </dev/null >/dev/null || return 1
    log "sshd host key generated (first start on this volume)"
  fi
  # sshd refuses a host key that group or others can read.
  chmod 600 "$key"
}

supervise_sshd() {  # <host key>: run sshd in the foreground; restart it 10 s after it exits
  local key=$1 pid="" rc
  trap 'if [[ -n $pid ]]; then kill -TERM "$pid" 2>/dev/null; fi; exit 0' TERM
  while :; do
    "$AGENTBOX_SSHD_BIN" -D -e -f "$AGENTBOX_SSHD_CONFIG" -h "$key" </dev/null 2> >(sshd_log) &
    pid=$!
    log "sshd started (pid $pid)"
    rc=0
    wait "$pid" || rc=$?
    pid=""
    log "sshd exited ($rc); restarting in 10s"
    sleep 10 &
    wait $! || true
  done
}

start_sshd() {
  if [[ $AGENTBOX_SSHD == off ]]; then log "sshd off (AGENTBOX_SSHD=off)"; return 0; fi
  local key=$AGENTBOX_SSHD_DIR/ssh_host_ed25519_key conf listen keys line
  if ! sshd_host_key "$key"; then
    log "sshd not started: could not create a host key in $AGENTBOX_SSHD_DIR"; return 0
  fi
  log "sshd host key $(ssh-keygen -lf "$key.pub")"
  # -T checks the config the way the daemon will read it, and says where it listens.
  if ! conf=$("$AGENTBOX_SSHD_BIN" -T -f "$AGENTBOX_SSHD_CONFIG" -h "$key" 2>&1 </dev/null); then
    log "sshd not started: $AGENTBOX_SSHD_CONFIG failed its check: ${conf//$'\n'/; }"; return 0
  fi
  listen=$(awk 'tolower($1) == "listenaddress" { print $2 }' <<<"$conf" | paste -sd, -)
  keys=$(grep -cE '^[^#[:space:]]' "$AGENTBOX_SSH_AUTHORIZED_KEYS" 2>/dev/null || true)
  if ((${keys:-0} == 0)); then
    log "sshd: no public key in $AGENTBOX_SSH_AUTHORIZED_KEYS yet, so every login is refused (docs/agentbox.md §herdr machine)"
  else
    while IFS= read -r line; do log "sshd authorized key: $line"; done \
      < <(ssh-keygen -lf "$AGENTBOX_SSH_AUTHORIZED_KEYS" 2>/dev/null || true)
  fi
  # The subshell must not run shutdown() on a signal: supervise_sshd sets its own trap.
  ( trap - TERM INT; supervise_sshd "$key" ) &
  sshd_sup_pid=$!
  log "sshd supervisor started (pid $sshd_sup_pid, listening on ${listen:-?} only)"
}

# --- 2c. lifeos ----------------------------------------------------------------------
lifeos_home_bun() {  # ~/.bun/bin/bun -> the image's bun, unless the volume already has one
  # LifeOS's Pulse scripts and hooks/lib/resolve-bin.ts call $HOME/.bun/bin/bun by path.
  local home_bun=$HOME/.bun/bin/bun image_bun
  image_bun=$(command -v bun 2>/dev/null) || { log "lifeos: no bun on PATH; $home_bun not linked"; return 0; }
  if [[ -e $home_bun ]]; then return 0; fi
  if mkdir -p "$(dirname "$home_bun")" && ln -sfn "$image_bun" "$home_bun"; then
    log "lifeos: linked $home_bun -> $image_bun"
  else
    log "lifeos: could not link $home_bun -> $image_bun"
  fi
}

start_lifeos() {  # LifeOS's core services (lifeos-services.sh), when it is installed on the volume
  lifeos_home_bun
  if [[ $AGENTBOX_LIFEOS == off ]]; then log "lifeos off (AGENTBOX_LIFEOS=off)"; return 0; fi
  if [[ ! -f $HOME/.claude/LIFEOS/PULSE/pulse.ts ]]; then
    log "lifeos not installed on this volume (run /LifeOS setup in Claude Code); services not started"
    return 0
  fi
  # Its own trap stops Pulse and any job in flight; shutdown() must not run in the subshell.
  ( trap - TERM INT; exec "$AGENTBOX_LIB/lifeos-services.sh" ) &
  lifeos_pid=$!
  log "lifeos services started (pid $lifeos_pid)"
}

# --- 4. resume -----------------------------------------------------------------------
bootstrap_workspace() {  # the "agentbox" workspace herd runs in; reused if restored
  local ws
  ws=$(herdr workspace list | jq -r '[.result.workspaces[] | select(.label == "agentbox")][0].workspace_id // empty') || return 1
  if [[ -z $ws ]]; then
    ws=$(herdr workspace create --cwd "$HOME" --label agentbox --no-focus | jq -r '.result.workspace.workspace_id // empty') || return 1
  fi
  [[ -n $ws ]] && printf '%s\n' "$ws"
}

worktree_pane() {  # <repo> <worktree> <agent>: a shell pane in the worktree's workspace
  local repo=$1 wt=$2 agent=$3 ws
  ws=$(herdr worktree list --cwd "$repo" |
       jq -r --arg p "$wt" '[.result.worktrees[] | select(.path == $p)][0].open_workspace_id // empty') || return 1
  if [[ -n $ws ]]; then
    herdr pane list --workspace "$ws" | jq -re '.result.panes[0].pane_id'
  else
    herdr worktree open --cwd "$repo" --path "$wt" --label "$agent" --no-focus | jq -re '.result.root_pane.pane_id'
  fi
}

dedupe_herd_tabs() {  # <agentbox workspace>: close all but the newest "herd <agent>" tab per agent
  # Up to 0.3.63 every start opened a new herd tab per resumed plan and never
  # closed the old one. herdr saves and restores them all, each a shell, so a
  # crash-looping box gained a dozen panes a restart (595 tabs on 2026-11-28).
  # The newest tab of each label is kept: it has the last run's scrollback.
  local ws=$1 tabs tab n=0
  tabs=$(herdr tab list --workspace "$ws" | jq -r '
    [.result.tabs[] | select(.label | startswith("herd "))] | group_by(.label)[] | .[:-1][] | .tab_id') || return 0
  while IFS= read -r tab; do
    [[ -n $tab ]] || continue
    if herdr tab close "$tab" >/dev/null 2>&1; then n=$((n + 1)); fi
  done <<<"$tabs"
  ((n == 0)) || log "resume: closed $n duplicate herd tabs in the agentbox workspace"
}

herd_tab_pane() {  # <agentbox workspace> <repo> <agent>: the plan's herd tab pane, opened if missing
  local ws=$1 repo=$2 agent=$3 tab
  tab=$(herdr tab list --workspace "$ws" |
        jq -r --arg l "herd $agent" '[.result.tabs[] | select(.label == $l)][-1].tab_id // empty') || return 1
  if [[ -n $tab ]]; then
    herdr pane list --workspace "$ws" |
      jq -re --arg t "$tab" '[.result.panes[] | select(.tab_id == $t)][0].pane_id'
  else
    herdr tab create --workspace "$ws" --cwd "$repo" --label "herd $agent" --no-focus |
      jq -re '.result.root_pane.pane_id'
  fi
}

resume_one() {  # <plan JSON line from resume.py>; counts in resume_plans' live_agents/max_live
  local line=$1 branch repo wt agent kind stage status auto pane ws cmd
  local -a args
  branch=$(jq -r .branch <<<"$line") repo=$(jq -r .repo <<<"$line") agent=$(jq -r .agent <<<"$line")
  kind=$(jq -r .kind <<<"$line") stage=$(jq -r .stage <<<"$line") status=$(jq -r .status <<<"$line")
  auto=$(jq -r 'if .permission_auto then "yes" else "no" end' <<<"$line")
  wt=$(realpath "$(jq -r .worktree <<<"$line")")
  mapfile -t args < <(jq -r '.agent_args[]' <<<"$line")
  log "resume $branch: stage $stage ($status), agent $agent, kind $kind, permission-mode auto: $auto"

  # A fresh start is what the cap refuses: without it every in-progress plan got
  # an agent, the ones prune had just stripped included, and the box was
  # OOM-killed on every start (2026-11-28). Restored agents are already counted.
  if herdr agent get "$agent" >/dev/null 2>&1; then
    log "resume $branch: agent $agent already exists, not starting another"
  elif ((live_agents >= max_live)); then
    log "resume deferred $branch: $live_agents plan agents running, the AGENTBOX_MAX_LIVE_AGENTS cap; left as is (README §Resume by hand)"
    return 0
  else
    if ! pane=$(worktree_pane "$repo" "$wt" "$agent"); then
      log "resume failed $branch: no herdr pane for $wt"; return 0
    fi
    if ! herdr agent start "$agent" --kind "$kind" --pane "$pane" --timeout "$AGENTBOX_AGENT_START_TIMEOUT" -- "${args[@]}" >/dev/null 2>&1; then
      log "resume failed $branch: agent start failed in pane $pane; not running herd plan -R (herdr agent read $agent)"
      return 0
    fi
    live_agents=$((live_agents + 1))
  fi

  if ! { ws=$(bootstrap_workspace) && pane=$(herd_tab_pane "$ws" "$repo" "$agent"); }; then
    log "resume failed $branch: could not open a herd tab in the agentbox workspace"; return 0
  fi
  printf -v cmd '%q ' "$AGENTBOX_LIB/resume-plan.sh" "$repo" "$branch"
  if ! herdr pane run "$pane" "$cmd" >/dev/null; then
    log "resume failed $branch: herdr pane run failed in $pane"; return 0
  fi
  printf '%s\n' "$pane" >>"$HERD_PANES"
  log "resume $branch: herd plan -R running in pane $pane"
}

resume_plans() {
  local plans line action ws agent live_agents=0 max_live=$AGENTBOX_MAX_LIVE_AGENTS
  # prune_sessions.py falls back to 6 on a value that isn't a number; so does the cap.
  [[ $max_live =~ ^[0-9]+$ ]] || max_live=6
  # Newest first, the order prune keeps live bindings in, so the cap keeps the same plans.
  if ! plans=$(python3 "$AGENTBOX_LIB/resume.py" scan --newest-first --root "$AGENTBOX_WT_ROOT" \
                 --args-dir "$AGENTBOX_PLAN_ARGS_DIR"); then
    log "resume failed: resume.py scan exited non-zero; nothing resumed"; return 0
  fi
  [[ -n $plans ]] || { log "resume: no herd plans under $AGENTBOX_WT_ROOT"; return 0; }
  if ws=$(bootstrap_workspace); then dedupe_herd_tabs "$ws"; fi
  # An agent herdr restored (one prune kept) costs its memory whether or not it
  # is resumed, so all of them count before any fresh start is weighed.
  while IFS= read -r agent; do
    if [[ -n $agent ]] && herdr agent get "$agent" >/dev/null 2>&1; then live_agents=$((live_agents + 1)); fi
  done < <(jq -r 'select(.action == "resume") | .agent' <<<"$plans")
  while IFS= read -r line; do
    action=$(jq -r .action <<<"$line")
    case $action in
      resume) resume_one "$line" ;;
      skip) log "resume skipped $(jq -r '"\(.branch // .worktree): \(.reason)"' <<<"$line")" ;;
      *) log "resume failed $(jq -r '"\(.branch // .worktree): \(.reason)"' <<<"$line")" ;;
    esac
  done <<<"$plans"
}

# --- 2d. build cache clean-up ---------------------------------------------------------
# On a claim (agentbox-hub, agentbox-pc) the caches outlive the pod and nothing enforces a
# size. Go drops build entries unused for five days by itself, which a busy week outgrows. So at
# each start, over AGENTBOX_CACHE_MAX_GB, the build entries (go-build/<two hex digits>/*) go,
# longest unused first (Go touches an entry it uses), until the folder fits. Still over with
# those gone, npm is emptied, and only if that is not enough go-mod, the slowest to fetch again.
# Go does not re-check an unpacked module, so part of one must never be left where Go looks:
# each goes as a whole, renamed to removing-* beside it and deleted there. A clean-up
# cut off half-way leaves that folder; the next start deletes it first, whatever the size.
# In the background, as one process, so shutdown() can end it. The folder is an argument and
# not a setting: main names the only one there is.
start_cache_trim() {  # <folder>: an absolute path with no link anywhere in it
  local dir=${1:-}
  if [[ -z $dir || ( -e $dir || -L $dir ) && $(realpath -e -- "$dir" 2>/dev/null) != "$dir" ]]; then
    log "cache: refused to clean up '$dir': not a plain absolute path"; return 0
  fi
  [[ -d $dir ]] || return 0
  nice -n 19 python3 - "$dir" "$AGENTBOX_CACHE_MAX_GB" 2>/dev/null <<'PY' &
import math, os, re, shutil, sys, time

root, limit = sys.argv[1:]


def say(text):
    print("agentbox: cache: " + text, flush=True)


def ls(path):  # never through a link
    try:
        with os.scandir(path) as it:
            return list(it)
    except OSError:  # gone, or not readable
        return []


def measure(entry):  # -> bytes on disk, in 4 KiB blocks, and the newest change
    try:
        st = entry.stat(follow_symlinks=False)
    except OSError:
        return 0, 0
    size, used = -(-st.st_size // 4096) * 4096, st.st_mtime
    if entry.is_dir(follow_symlinks=False):
        for child in ls(entry.path):
            more, when = measure(child)
            size, used = size + more, max(used, when)
    return size, used


def delete(path):  # -> whether the whole tree is gone; Go's module directories are read-only
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    for child in ls(path):
        try:
            if child.is_dir(follow_symlinks=False):
                delete(child.path)
            else:
                os.unlink(child.path)
        except OSError:
            pass
    try:
        os.rmdir(path)
    except OSError:  # it is in a removing-* folder: the next start tries again
        pass
    return not os.path.lexists(path)


def empty(name):  # -> whether it is gone from where Go or npm looks
    path, aside = os.path.join(root, name), os.path.join(root, f"removing-{name}-{time.time_ns()}")
    if os.path.islink(path) or not os.path.isdir(path):
        return False
    try:
        os.rename(path, aside)
    except OSError:
        return False
    delete(aside)
    return True


def main():
    try:
        most = float(limit) * 2**30
    except ValueError:
        most = 0
    if not (math.isfinite(most) and most > 0):
        return say("AGENTBOX_CACHE_MAX_GB is not a size in GiB; nothing cleaned up")
    done = []
    for top in ls(root):
        if top.name.startswith("removing-") and top.is_dir(follow_symlinks=False):
            gone = delete(top.path)
            done = ["finished a clean-up that was cut off" if gone else f"could not delete all of {top.name}"]
    total, builds = 0, []
    for top in ls(root):
        if top.name != "go-build" or not top.is_dir(follow_symlinks=False):
            total += measure(top)[0]
            continue
        for sub in ls(top.path):
            if not re.fullmatch("[0-9a-f]{2}", sub.name) or not sub.is_dir(follow_symlinks=False):
                total += measure(sub)[0]
                continue
            for entry in ls(sub.path):
                size, used = measure(entry)
                total += size
                builds.append((used, size, entry))
    if total <= most:
        return say(done[0]) if done else None
    before, removed = total, 0
    for used, size, entry in sorted(builds, key=lambda b: b[:2]):
        if total <= most:
            break
        try:
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path)
            else:
                os.unlink(entry.path)
        except FileNotFoundError:
            pass
        except OSError:
            continue
        total, removed = total - size, removed + 1
    if removed:
        done.append(f"removed {removed} oldest build entries")
    emptied = []
    for name in ("npm", "go-mod"):
        if total > most:  # by the count above; a build may be running, so measure again
            total = sum(measure(top)[0] for top in ls(root))
        if total > most and empty(name):
            emptied.append(name)
            total = sum(measure(top)[0] for top in ls(root))
    if emptied:
        done.append("emptied " + " and ".join(emptied))
    text = ", ".join([f"{before / 2**30:.1f} GiB, over the {limit} GiB limit; " + (", ".join(done) or "nothing could go"),
                      f"{total / 2**30:.1f} GiB left"])
    if total > most:
        text += "; still over (README §Build cache says how to empty the folder)"
    say(text)


try:
    main()
except Exception as e:
    say(f"WARNING the clean-up failed ({type(e).__name__})")
PY
  cache_trim_pid=$!
}

# --- 2e. t3code ----------------------------------------------------------------------
# T3 Code reads its policy from this one path and runs with NO limits when the file is not there,
# so the check here is what keeps a box without the mount from running it wide open.
t3code_policy_ok() {
  # One JSON value, and the answer itself: for an empty file jq 1.6 prints nothing and ends with 0.
  [[ $(jq -s 'length == 1 and (.[0] | .schemaVersion == 1 and .limits.connect == false
              and (.limits.maxRuntimeMode | IN("approval-required", "auto-accept-edits", "auto")))' \
         "$AGENTBOX_T3CODE_POLICY" 2>/dev/null) == true ]]
}

t3code_port_taken() {  # someone answers on the port, on the pod's address or on loopback
  local a
  for a in "$AGENTBOX_T3CODE_ADDR" 127.0.0.1; do
    # shellcheck disable=SC2016  # the $ are the inner bash's
    if timeout 2 bash -c 'exec 3<>"/dev/tcp/$1/$2"' _ "$a" "$AGENTBOX_T3CODE_PORT" 2>/dev/null; then return 0; fi
  done
  return 1
}

# Agents can write in T3 Code's folder. A pipe there would hold up whoever opens it, and a link could
# lead T3 Code's output, pairing link included, to the pod's log: only a plain file will do.
t3code_plain() {  # <file>: make it if there is nothing; false for a link, a pipe or a folder
  [[ ! -L $1 ]] && { [[ -e $1 ]] || (umask 077 && set -C && : >"$1"); } && [[ -f $1 ]]
}

t3code_output() {  # <file>: stdin into a 0600 file, kept to two files of AGENTBOX_T3CODE_LOG_MAX bytes
  local file=$1 line size fd="" LC_ALL=C
  umask 077
  # Kept open: written by name, a link put there later would be followed.
  t3code_log() { t3code_plain "$file" && exec {fd}>>"$file"; }
  t3code_log 2>/dev/null || { fd=""; log "t3code: cannot write its log; its output is dropped"; }
  size=$(stat -c %s "$file" 2>/dev/null) || size=0
  # -n: a line without an end can't fill the memory. A full disk loses lines, never T3 Code.
  while IFS= read -r -n 8192 line || [[ -n $line ]]; do
    [[ -n $fd ]] || continue
    if ((size > AGENTBOX_T3CODE_LOG_MAX)); then
      exec {fd}>&-
      mv -fT "$file" "$file.1" || rm -f "$file" || true
      t3code_log || { fd=""; continue; }
      size=0
    fi
    printf '%s\n' "$line" >&"$fd" || true
    size=$((size + ${#line} + 1))
  done 2>/dev/null
}

supervise_t3code() {  # <data dir>: run T3 Code in the foreground; restart it when it exits
  local dir=$1 pid="" rc i began version pause=$AGENTBOX_T3CODE_PAUSE
  trap 'if [[ -n $pid ]]; then
          kill -TERM "$pid" 2>/dev/null || true
          for ((i = 0; i < AGENTBOX_T3CODE_STOP * 10; i++)); do kill -0 "$pid" 2>/dev/null || break; sleep 0.1; done
          kill -KILL "$pid" 2>/dev/null || true
          { wait "$pid" || true; } 2>/dev/null  # collect it, or it stays as a zombie
          log "t3code stopped"
        fi; exit 0' TERM
  version=$(timeout 20 "$AGENTBOX_T3CODE_BIN" --version 2>/dev/null </dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+[0-9A-Za-z.-]*' | head -n1) || version=unknown
  # What herdr's panes have, not what start_tetherd added for tetherd alone; and no terminal's
  # name, or Tether ties T3 Code's threads to a pane they are not in.
  local -a environment=("${pane_env[@]}")
  if ((${#environment[@]} == 0)); then mapfile -d '' -t environment < <(env -0); fi
  while :; do
    began=$SECONDS
    # Not a pipe: $! has to be T3 Code's own pid. Its output holds a pairing link, so never here.
    env -i "${environment[@]}" env -u HERDR_PANE_ID -u TMUX_PANE -u TMUX -u HC_TERMINAL_ID \
      T3CODE_HOME="$dir" T3CODE_TELEMETRY_ENABLED=false T3CODE_NO_BROWSER=true \
      "$AGENTBOX_T3CODE_BIN" serve --host "$AGENTBOX_T3CODE_ADDR" --port "$AGENTBOX_T3CODE_PORT" \
      </dev/null > >(t3code_output "$dir/server.log") 2>&1 &
    pid=$!
    log "t3code started (pid $pid, version $version)"
    rc=0
    # bash itself reports a killed job on stderr, command and all: not in the pod's log.
    { wait "$pid" || rc=$?; } 2>/dev/null
    pid=""
    # Ran for ten minutes: a crash, not a start that keeps failing.
    if ((SECONDS - began > 600)); then pause=$AGENTBOX_T3CODE_PAUSE; fi
    log "t3code exited ($rc); restarting in ${pause}s"
    sleep "$pause" &
    wait $! || true
    pause=$((pause * 2 > 300 ? 300 : pause * 2))
  done
}

start_t3code() {
  if [[ $AGENTBOX_T3CODE != on ]]; then log "t3code off (AGENTBOX_T3CODE is not on)"; return 0; fi
  local dir=$HOME/.t3code-server
  if [[ ! ${AGENTBOX_T3CODE_ADDR:-} =~ ^[0-9]+(\.[0-9]+){3}$ || $AGENTBOX_T3CODE_ADDR == 0.0.0.0 ]]; then
    log "t3code not started: AGENTBOX_T3CODE_ADDR is not one IPv4 address"; return 0
  fi
  if [[ ! -x $AGENTBOX_T3CODE_BIN ]]; then log "t3code not started: no $AGENTBOX_T3CODE_BIN"; return 0; fi
  if ! t3code_policy_ok; then
    log "t3code not started: $AGENTBOX_T3CODE_POLICY is missing or does not turn full access and T3 Connect off"
    return 0
  fi
  if t3code_port_taken; then
    log "t3code not started: port $AGENTBOX_T3CODE_PORT is taken"; return 0
  fi
  if ! { (umask 077 && mkdir -p "$dir") && chmod 700 "$dir" && [[ -w $dir ]]; } 2>/dev/null; then
    log "t3code not started: cannot write $dir"; return 0
  fi
  if ! { t3code_plain "$dir/server.log" && chmod 600 "$dir/server.log"; } 2>/dev/null; then
    log "t3code not started: $dir/server.log is not a plain file"; return 0
  fi
  # The subshell must not run shutdown() on a signal: supervise_t3code sets its own trap.
  ( trap - TERM INT; supervise_t3code "$dir" ) &
  t3code_sup_pid=$!
}

# --- 5. shutdown ---------------------------------------------------------------------
shutdown() {  # [exit code]
  local code=${1:-0}
  trap - TERM INT
  stopping=1
  log "shutdown: stopping herd, agents, tetherd and herdr (up to ${AGENTBOX_STOP_TIMEOUT}s)"
  local p agent deadline=$((SECONDS + AGENTBOX_STOP_TIMEOUT))
  # Still installing LifeOS: nothing else runs yet, and the next start tries again.
  if [[ -n $lifeos_install_pid ]]; then kill -TERM "$lifeos_install_pid" 2>/dev/null || true; fi
  if [[ -n $cache_trim_pid ]]; then kill -TERM "$cache_trim_pid" 2>/dev/null || true; fi
  # A resume still in progress stops here; its plans keep their saved state. A
  # herdr call it leaves behind ends with the server below.
  if [[ -n $resume_pid ]] && kill -0 "$resume_pid" 2>/dev/null; then
    kill -TERM "$resume_pid" 2>/dev/null || true
  fi
  while IFS= read -r p; do
    [[ -n $p ]] && { herdr pane send-keys "$p" ctrl+c >/dev/null 2>&1 || true; }
  done < <(cat "$HERD_PANES" 2>/dev/null || true)
  # Every plan's agent, whatever its status: interrupt the turn in flight. The
  # transcript keeps it, and the next start resumes with --continue.
  while IFS= read -r agent; do
    [[ -n $agent ]] && { herdr agent send-keys "$agent" esc >/dev/null 2>&1 || true; }
  done < <(python3 "$AGENTBOX_LIB/resume.py" scan --root "$AGENTBOX_WT_ROOT" \
             --args-dir "$AGENTBOX_PLAN_ARGS_DIR" 2>/dev/null | jq -r '.agent // empty' 2>/dev/null || true)
  # sshd first: a herdr client on the PC then sees a closed connection, not a
  # server going away under it. Open sessions end with the herdr server below.
  if [[ -n $sshd_sup_pid ]]; then kill -TERM "$sshd_sup_pid" 2>/dev/null || true; fi
  # Before tetherd, so an agent's last hook call still gets an answer.
  if [[ -n $t3code_sup_pid ]]; then kill -TERM "$t3code_sup_pid" 2>/dev/null || true; fi
  if [[ -n $lifeos_pid ]]; then kill -TERM "$lifeos_pid" 2>/dev/null || true; fi
  if [[ -n $netbird_pid ]]; then kill -TERM "$netbird_pid" 2>/dev/null || true; fi
  if [[ -n $tetherd_pid ]]; then kill -TERM "$tetherd_pid" 2>/dev/null || true; fi
  if [[ -n $herdr_pid ]]; then herdr server stop >/dev/null 2>&1 || kill -TERM "$herdr_pid" 2>/dev/null || true; fi

  for p in $sshd_sup_pid $t3code_sup_pid $lifeos_pid $netbird_pid $tetherd_pid $herdr_pid; do
    while kill -0 "$p" 2>/dev/null && ((SECONDS < deadline)); do sleep 1; done
    if kill -0 "$p" 2>/dev/null; then log "shutdown: pid $p still running, killing it"; kill -KILL "$p" 2>/dev/null || true; fi
  done
  log "shutdown: done"
  if [[ -n $tail_pid ]]; then kill "$tail_pid" 2>/dev/null || true; fi
  exit "$code"
}

main() {
  trap shutdown TERM INT
  mkdir -p "$(dirname "$AGENTBOX_EVENTS")" "$AGENTBOX_PLAN_ARGS_DIR"
  (umask 077 && mkdir -p "$AGENTBOX_RUNTIME_DIR") && chmod 700 "$AGENTBOX_RUNTIME_DIR"
  touch "$AGENTBOX_EVENTS"
  tail -n0 -F "$AGENTBOX_EVENTS" 2>/dev/null &
  tail_pid=$!

  # herdr and every pane inherit this environment, so the NetBird setup key leaves it now.
  nb_key=${NB_SETUP_KEY:-}
  unset NB_SETUP_KEY
  prune_sessions
  install_lifeos || true
  lifeos_approvals || true
  setup_claude_hooks || true
  start_herdr || exit 1
  setup_git_ssh || true
  setup_forgejo_cli || true
  setup_browser_mcp || true
  setup_netbird || true
  mapfile -d '' -t pane_env < <(env -0) || true  # what herdr's panes have; start_tetherd exports more
  start_tetherd
  setup_forgejo_mcp || true
  start_sshd
  start_lifeos
  start_t3code || true
  start_cache_trim /var/cache/agentbox || true
  log "herdr Mobile Relay: not run in the pod (docs/agentbox.md, relay-in-pod)"
  : >"$HERD_PANES"
  # The subshell must not run shutdown() itself on a signal: only the parent does.
  ( trap - TERM INT; resume_plans ) &
  resume_pid=$!

  # `wait` returns early when a trapped signal arrives; shutdown() then exits.
  local rc=0
  wait "$herdr_pid" || rc=$?
  ((stopping)) || { log "herdr server exited ($rc); stopping"; shutdown 1; }
}

# Sourced (tests/test_image.py runs the functions), main does not run.
if [[ ${BASH_SOURCE[0]} == "$0" ]]; then main "$@"; fi
