# agentbox image: herdr + herd + Claude Code + Gemini CLI + Copilot CLI + tetherd, plus the tools the agents use.
# homelab-gitops docs/agentbox.md §Image. Built by .forgejo/workflows/build.yml on the
# in-cluster buildkitd, which passes the Forgejo read token as a BuildKit secret:
#
#   buildctl build --frontend dockerfile.v0 --local context=. --local dockerfile=. \
#     --secret id=forgejo_read_token,src=<file> ...
#
# Pins (homelab-gitops docs/agentbox.md §Decisions). Bump one here and VERSION
# together; the workflow refuses to overwrite a tag. Then bump the StatefulSet's
# image tag in homelab-gitops, once the new tag exists on GHCR.
#
# /home/agent is the PVC, so nothing the image provides lives there: tools go in
# /usr/local and /opt, and first-run setup of $HOME is the entrypoint's job.
# apt packages come from trixie as of the build; the base digest pins the rest.
# Both Debian FROMs are the same digest (debian base-image in §Decisions).

# --- toolchains: Go and Node (also shipped in the final image), plus single binaries.
FROM debian:trixie-20261104-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2 AS toolchains
ARG GO_VERSION=1.27.3
ARG GO_SHA256=65efbc80fdc1fa2cd2631cad5b481777a68e8725f34e89f50fc6ac714e379b40
ARG NODE_VERSION=26.13.0
ARG NODE_SHA256=d28a96af6c38596f6d9d97c0ee531c13d238d757742387d1928de822d959e997
ARG HERDR_VERSION=0.9.5
ARG HERDR_SHA256=14d9e8bc8b4a9e0118d77c32266f76d461f09b40342eb23752960bd89f59929d
ARG FJ_VERSION=0.7.0
ARG FJ_SHA256=6803c12eed17bfadb40ba95da2a6ab58f9b4a7dc10eabfe3512fce7e2fe6216f
# The k3s2 server version.
ARG KUBECTL_VERSION=1.36.2
ARG KUBECTL_SHA256=1e9045ec32bea85da43de85f0065358529ea7c7a152eca78154fba5b58c27d82
# NetBird client, for the optional join to the prod-k3s overlay (README §NetBird). Pinned to
# the version homelab-gitops scripts/prod-bootstrap/netbird-ci-join.sh uses.
ARG NETBIRD_VERSION=0.81.3
ARG NETBIRD_SHA256=cbdea310068e35449f034544d5137fefee8f6d948fffd020883ffc8b3bab63b1
# bun, which LifeOS's tools, hooks and Pulse run on (README §LifeOS). 1.4.4: 2026-10-22,
# at least two weeks old at pinning time. The sha256 is bun-linux-x64.zip's line in the
# release's SHASUMS256.txt.
ARG BUN_VERSION=1.4.4
ARG BUN_SHA256=bf8ccbfb2b0b80159e0f9a6d15c55317add8077534dbc6130a3edb52fccb395c
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl libatomic1 unzip xz-utils \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /dl
RUN curl -fsSLo go.tgz "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz" \
 && echo "${GO_SHA256}  go.tgz" | sha256sum -c - \
 && tar -xzf go.tgz -C /usr/local \
 && curl -fsSLo node.txz "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" \
 && echo "${NODE_SHA256}  node.txz" | sha256sum -c - \
 && mkdir /opt/node && tar -xJf node.txz -C /opt/node --strip-components=1 \
 && mkdir -p /out/bin \
 && curl -fsSLo /out/bin/herdr "https://github.com/herdrdev/herdr/releases/download/v${HERDR_VERSION}/herdr-linux-x86_64" \
 && echo "${HERDR_SHA256}  /out/bin/herdr" | sha256sum -c - \
 && curl -fsSLo fj.tgz "https://codeberg.org/forgejo-contrib/forgejo-cli/releases/download/v${FJ_VERSION}/forgejo-cli-x86_64-linux.tar.gz" \
 && echo "${FJ_SHA256}  fj.tgz" | sha256sum -c - \
 && tar -xzf fj.tgz -C /out/bin fj \
 && curl -fsSLo /out/bin/kubectl "https://dl.k8s.io/release/v${KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
 && echo "${KUBECTL_SHA256}  /out/bin/kubectl" | sha256sum -c - \
 && curl -fsSLo netbird.tgz "https://github.com/netbirdio/netbird/releases/download/v${NETBIRD_VERSION}/netbird_${NETBIRD_VERSION}_linux_amd64.tar.gz" \
 && echo "${NETBIRD_SHA256}  netbird.tgz" | sha256sum -c - \
 && tar -xzf netbird.tgz -C /out/bin netbird \
 && curl -fsSLo bun.zip "https://github.com/oven-sh/bun/releases/download/bun-v${BUN_VERSION}/bun-linux-x64.zip" \
 && echo "${BUN_SHA256}  bun.zip" | sha256sum -c - \
 && unzip -q -j bun.zip bun-linux-x64/bun -d /out/bin \
 && chmod 0755 /out/bin/* \
 && rm -rf /dl/*
ENV PATH=/usr/local/go/bin:/opt/node/bin:$PATH \
    GOTOOLCHAIN=local \
    GOPROXY=https://proxy.golang.org

# --- sources: the private repos, cloned with the read token from a BuildKit secret.
# The token is mounted for this RUN only, so it never lands in a layer, and it goes
# in a -c header, so it is never in a URL or .git/config.
# SOURCE_BASE picks the host: git.apj.dev (Forgejo build, a LAN address) or
# github.com/lordmuffin (GitHub build, .github/workflows/build.yml). The secret id stays
# forgejo_read_token for both; on GitHub it holds a GitHub token with read access to
# lordmuffin/tether, lordmuffin/herd and lordmuffin/homelab-gitops, sent as git's basic auth.
# A repo cloned here must exist as a GitHub mirror and be in that token's Contents: read list,
# or the GitHub build fails with "repository not found".
FROM toolchains AS sources
ARG TETHER_REF=c5fa650393e9a42f275bab9d639ed7e866bba794
ARG HERD_REF=153051cb802de27a1fe0f18597e98fbe1c5a6b8e
ARG SOURCE_BASE=https://git.apj.dev/lordmuffin
RUN apt-get update \
 && apt-get install -y --no-install-recommends git make \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN --mount=type=secret,id=forgejo_read_token,required=true \
    tok="$(cat /run/secrets/forgejo_read_token)" \
 && case "$SOURCE_BASE" in \
      https://github.com/*) auth="Authorization: basic $(printf 'x-access-token:%s' "$tok" | base64 -w0)" ;; \
      *) auth="Authorization: token $tok" ;; \
    esac \
 && git -c http.extraHeader="$auth" clone --quiet "$SOURCE_BASE/tether.git" tether \
 && git -c http.extraHeader="$auth" clone --quiet "$SOURCE_BASE/herd.git" herd \
 && git -C tether -c advice.detachedHead=false checkout --quiet "${TETHER_REF}" \
 && git -C herd -c advice.detachedHead=false checkout --quiet "${HERD_REF}"

# --- tetherd: the PWA (npm ci, typecheck, test, build) embedded in a static Go binary.
FROM sources AS tetherd
WORKDIR /src/tether
# ARGs don't carry into a child stage, so the version is read from the checkout.
RUN CGO_ENABLED=0 make build VERSION="$(git rev-parse HEAD)" \
 && install -Dm755 bin/tetherd /out/bin/tetherd

# --- herd: bin/herd plus its personas under /usr/local/share/herd.
FROM sources AS herd
WORKDIR /src/herd
RUN make install PREFIX=/usr/local DESTDIR=/out

# --- testenv: homelab-gitops' test prerequisites (docs/agentbox.md §Test environment).
# The pod has no PyPI egress, so `make test` needs its pinned tools and a wheelhouse
# baked in here, where the build has network. scripts/tdd/prebake.sh in a checkout of
# homelab-gitops pinned to a main commit does it; `agentbox-build` needs Read on that repo,
# and the GitHub build needs the repo's GitHub mirror plus Contents: read on it (§sources).
# HOMELAB_GITOPS_REF must be a commit on main: the mirror pushes branches, not loose commits.
# Same base digest as the final image, so the wheels match its python3. Bump
# HOMELAB_GITOPS_REF and VERSION together when tools.versions or requirements-dev.txt change.
FROM toolchains AS testenv
ARG HOMELAB_GITOPS_REF=25fefc4726abbabbc97cad25c827cda2e56098dc
ARG SOURCE_BASE=https://git.apj.dev/lordmuffin
RUN apt-get update \
 && apt-get install -y --no-install-recommends git make python3 python3-pip python3-venv \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN --mount=type=secret,id=forgejo_read_token,required=true \
    tok="$(cat /run/secrets/forgejo_read_token)" \
 && case "$SOURCE_BASE" in \
      https://github.com/*) auth="Authorization: basic $(printf 'x-access-token:%s' "$tok" | base64 -w0)" ;; \
      *) auth="Authorization: token $tok" ;; \
    esac \
 && git -c http.extraHeader="$auth" clone --quiet "$SOURCE_BASE/homelab-gitops.git" homelab-gitops \
 && git -C homelab-gitops -c advice.detachedHead=false checkout --quiet "${HOMELAB_GITOPS_REF}"
WORKDIR /src/homelab-gitops
RUN TDD_PREBAKED=/opt/homelab-test-env scripts/tdd/prebake.sh

# --- the image.
FROM debian:trixie-20261104-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2
ARG CLAUDE_CODE_VERSION=2.1.325
# Gemini CLI and Copilot CLI (tether #75 runs them by bare command name). Both at least
# two weeks old at pinning time (0.66.0: 2026-10-27, 1.0.105: 2026-10-28).
ARG GEMINI_CLI_VERSION=0.66.0
ARG COPILOT_CLI_VERSION=1.0.105
# Browser testing: playwright-core drives Debian's Chromium (no Playwright browser download,
# which the pod couldn't do anyway); @playwright/mcp is the Claude Code MCP server for it.
# Both older than two weeks at pinning time (1.64.1: 2026-10-14, 0.0.84: 2026-10-31).
ARG PLAYWRIGHT_CORE_VERSION=1.64.1
ARG PLAYWRIGHT_MCP_VERSION=0.0.84
# bsdextrautils is util-linux's `column`, which herd needs; libssl3t64 and zlib1g are
# fj's; libatomic1 is node's. openssh-server is for the PC's herdr (sshd as `agent`,
# docs/agentbox.md §herdr machine). Its postinst generates host keys in /etc/ssh;
# they are deleted, so no image ships a private key: the entrypoint makes the pod's
# own on the home volume. python3-yaml is PyYAML, for the test suites agents run
# here (homelab-gitops tests/tdd, tests/test_image.py): the pod has no PyPI egress.
# python3-venv, python3-pip and xz-utils are what `make deps` / `make tools` need; the
# testenv stage bakes the wheelhouse they install from. chromium and the two font packages
# are for agents testing web apps (README §Browser testing) and for tetherd's Browser pane
# (README §Tether Browser pane; tetherd finds `chromium` on PATH): without fonts pages
# render boxes and screenshots are useless. ffmpeg, gh, imagemagick and yt-dlp are tools
# LifeOS's Doctor checks for (README §LifeOS): audio/video, the Work system, image
# inspection and YouTube ingestion.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bash bsdextrautils ca-certificates chromium curl ffmpeg fonts-liberation fonts-noto-color-emoji \
      gh git imagemagick jq libatomic1 libssl3t64 make openssh-client openssh-server python3 python3-pip python3-venv python3-yaml ripgrep tmux util-linux \
      xz-utils yt-dlp zlib1g \
 && rm -f /etc/ssh/ssh_host_* \
 && rm -rf /var/lib/apt/lists/*
COPY --from=toolchains /usr/local/go /usr/local/go
COPY --from=toolchains /opt/node /opt/node
COPY --from=toolchains /out/bin/ /usr/local/bin/
COPY --from=tetherd /out/bin/tetherd /usr/local/bin/tetherd
COPY --from=herd /out/usr/local/ /usr/local/
# Root-owned and read-only; `make deps` / `make tools` install from it offline.
COPY --from=testenv /opt/homelab-test-env /opt/homelab-test-env
ENV PATH=/usr/local/go/bin:/opt/node/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    GOTOOLCHAIN=local \
    GOPROXY=https://proxy.golang.org \
    DISABLE_AUTOUPDATER=1 \
    DISABLE_TELEMETRY=1 \
    DISABLE_ERROR_REPORTING=1 \
    AGENTBOX_LIB=/opt/agentbox \
    NODE_PATH=/usr/local/lib/node_modules \
    AGENTBOX_CHROMIUM=/usr/bin/chromium \
    TDD_PREBAKED=/opt/homelab-test-env
# Claude Code's postinstall links the native linux-x64 binary from the optional dependency.
RUN npm install -g --prefix /usr/local "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
      "@google/gemini-cli@${GEMINI_CLI_VERSION}" "@github/copilot@${COPILOT_CLI_VERSION}" \
      "playwright-core@${PLAYWRIGHT_CORE_VERSION}" "@playwright/mcp@${PLAYWRIGHT_MCP_VERSION}" \
 && npm cache clean --force \
 && claude --version \
 && gemini --version \
 && copilot --version \
 && chromium --version \
 && playwright-mcp --version \
 && herdr --version \
 && herd -h >/dev/null \
 && tetherd version \
 && fj version \
 && kubectl version --client \
 && netbird version \
 && bun --version \
 && ffmpeg -version >/dev/null && magick -version >/dev/null && gh --version >/dev/null && yt-dlp --version \
 && go version && node --version

# `require('agentbox-browser')` and the `agentbox-browser` command; see README §Browser testing.
COPY --chmod=0755 browser /opt/agentbox/browser
COPY --chmod=0755 entrypoint.sh resume.py prune_sessions.py resume-plan.sh agentbox-plan.sh fj-reauth.sh /opt/agentbox/
# Optional NetBird join and its ssh ProxyCommand helper (README §NetBird).
COPY --chmod=0755 netbird-join.sh socks5-connect.py /opt/agentbox/
# LifeOS's core services, run by the entrypoint when LifeOS is on the home volume, and the
# `lifeos` command, which launches Claude with LifeOS's system prompt (README §LifeOS).
COPY --chmod=0755 lifeos-services.sh lifeos /opt/agentbox/
# Root-owned and read-only for `agent`, so an agent can't loosen it. COPY --chmod also
# gives the directory it creates 0644, which nobody can enter (sshd then can't read
# the file, and the kubelet can't mount the authorized key under it), hence the chmod.
COPY --chmod=0644 sshd_config /etc/agentbox/sshd_config
RUN chmod 0755 /etc/agentbox \
 && ln -s /opt/agentbox/agentbox-plan.sh /usr/local/bin/agentbox-plan \
 && ln -s /opt/agentbox/fj-reauth.sh /usr/local/bin/fj-reauth \
 && ln -s /opt/agentbox/lifeos /usr/local/bin/lifeos \
 && ln -s /opt/agentbox/browser /usr/local/lib/node_modules/agentbox-browser \
 && ln -s /opt/agentbox/browser/cli.cjs /usr/local/bin/agentbox-browser \
 && groupadd -g 1000 agent \
 && useradd -u 1000 -g 1000 -d /home/agent -m -s /bin/bash agent
USER 1000:1000
WORKDIR /home/agent
ENV HOME=/home/agent
ENTRYPOINT ["/opt/agentbox/entrypoint.sh"]
