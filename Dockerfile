# agentbox image: herdr + herd + Claude Code + Gemini CLI + Copilot CLI + Antigravity CLI + tetherd, plus the tools the agents use.
# homelab-gitops docs/agentbox.md §Image. Built by .forgejo/workflows/build.yml on the
# in-cluster buildkitd, which passes the Forgejo read token as a BuildKit secret:
#
#   buildctl build --frontend dockerfile.v0 --local context=. --local dockerfile=. \
#     --secret id=forgejo_read_token,src=<file> ...
#
# Pins (homelab-gitops docs/agentbox.md §Decisions): Go, herdr, fj, forgejo-mcp, kubectl, ... as
# version + sha256 ARGs in the toolchains stage. How to bump one, and what else moves
# with it (VERSION, the StatefulSet's image tag in homelab-gitops): README §Bumping.
#
# /home/agent is the PVC, so nothing the image provides lives there: tools go in
# /usr/local and /opt, and first-run setup of $HOME is the entrypoint's job.
# apt packages come from trixie (and PGDG, for PostgreSQL 16 only) as of the build; the
# base digest pins the rest. Every Debian FROM is the same digest (debian base-image in §Decisions).
#
# A stage that downloads with curl first copies `curlrc` to /root/.curlrc, so one dropped
# download is retried instead of failing the build. Stages built FROM it inherit the file.

# --- node: Node, shipped in the final image. Its own stage so the final image's npm install
# (which needs only node) doesn't rerun when any of the other downloads changes.
FROM debian:trixie-20261104-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2 AS node
ARG NODE_VERSION=26.13.0
ARG NODE_SHA256=d28a96af6c38596f6d9d97c0ee531c13d238d757742387d1928de822d959e997
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl xz-utils \
 && rm -rf /var/lib/apt/lists/*
COPY curlrc /root/.curlrc
WORKDIR /dl
RUN curl -fsSLo node.txz "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" \
 && echo "${NODE_SHA256}  node.txz" | sha256sum -c - \
 && mkdir /opt/node && tar -xJf node.txz -C /opt/node --strip-components=1 \
 && rm -rf /dl/*

# --- toolchains: Go (also shipped in the final image), plus single binaries.
FROM debian:trixie-20261104-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2 AS toolchains
ARG GO_VERSION=1.27.3
ARG GO_SHA256=65efbc80fdc1fa2cd2631cad5b481777a68e8725f34e89f50fc6ac714e379b40
ARG HERDR_VERSION=0.9.5
ARG HERDR_SHA256=14d9e8bc8b4a9e0118d77c32266f76d461f09b40342eb23752960bd89f59929d
ARG FJ_VERSION=0.7.0
ARG FJ_SHA256=6803c12eed17bfadb40ba95da2a6ab58f9b4a7dc10eabfe3512fce7e2fe6216f
# forgejo-mcp, the Forgejo MCP server Claude Code runs over stdio (README §forgejo-mcp). 0.0.7:
# 2025-10-28. The release ships a bare binary and a .sha1 companion (a sha1, not a sha256), so
# the sha256 is of the downloaded asset, taken after its sha1 matched the companion. A bump
# also redoes tests/fixtures/forgejo-mcp-tools.json (tests/capture_forgejo_mcp_tools.sh).
ARG FORGEJO_MCP_VERSION=0.0.7
ARG FORGEJO_MCP_SHA256=4ff3f2a7deee8a986cf134317dcf9eef8dee28c8dc9d46ccf7f36d5597b832d1
# Antigravity CLI (agy), which tether starts by bare command name. 1.6.1: 2026-12-18, so UNDER the
# two-week rule: it is the only build pinnable by URL (the release path carries a build id, and the
# manifest lists only the latest). The sha256 is of cli_linux_x64.tar.gz, taken after its sha512
# matched the release manifest (antigravity-cli-auto-updater-974169037036.us-central1.run.app/
# manifests/linux_amd64.json). The tarball holds one file, `antigravity`; it is installed as agy.
ARG AGY_VERSION=1.6.1
ARG AGY_BUILD=5833254750781440
ARG AGY_SHA256=773d7e6bdcd48d5d522e09ffa100b56d3247a95d570f41ad72fe4ce4dd2f963b
# The k3s2 server version.
ARG KUBECTL_VERSION=1.36.2
ARG KUBECTL_SHA256=1e9045ec32bea85da43de85f0065358529ea7c7a152eca78154fba5b58c27d82
# The 1Password CLI, so `op read` works once a credential is provided. No credential or
# service-account token is in the image (README §1Password CLI). The sha256 is of the
# downloaded zip, hashed from cache.agilebits.com on 2026-12-09. The zip holds `op` and `op.sig`.
ARG OP_VERSION=2.43.0
ARG OP_SHA256=bf8618bc435d44f024459f31c7e6c55f7497dcc4f05caf0168c59edd1facc751
# NetBird client, for the optional join to the prod-k3s overlay (README §NetBird). Pinned to
# the version homelab-gitops scripts/prod-bootstrap/netbird-ci-join.sh uses.
ARG NETBIRD_VERSION=0.81.3
ARG NETBIRD_SHA256=cbdea310068e35449f034544d5137fefee8f6d948fffd020883ffc8b3bab63b1
# bun, which LifeOS's tools, hooks and Pulse run on (README §LifeOS). 1.4.4: 2026-10-22,
# at least two weeks old at pinning time. The sha256 is bun-linux-x64.zip's line in the
# release's SHASUMS256.txt.
ARG BUN_VERSION=1.4.4
ARG BUN_SHA256=bf8ccbfb2b0b80159e0f9a6d15c55317add8077534dbc6130a3edb52fccb395c
# uv and uvx, which jarvis-voice's `make deps` and `make test` run (README §jarvis-voice tests).
# 0.13.8: 2026-11-12, at least two weeks old at pinning time. The sha256 is the release's
# uv-x86_64-unknown-linux-gnu.tar.gz.sha256. The jarvis-testenv stage bakes its cache with this
# same binary, so a bump here means a rebake (same VERSION bump).
ARG UV_VERSION=0.13.8
ARG UV_SHA256=5acfd9177cfecf0bf87578f059728215ccc884388988f55f7a65041b57387d91
# actionlint, for linting any repo's workflows without uvx. 1.7.12: 2026-03-30. The sha256 is
# the line in the release's actionlint_1.7.12_checksums.txt.
ARG ACTIONLINT_VERSION=1.7.12
ARG ACTIONLINT_SHA256=8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8
# kustomize, conftest and kubeconform, which homelab-gitops' `make test` runs (README §homelab-gitops tests).
# Versions and sha256s are its tools.versions, so the pod matches its CI; each sha256 is of the
# linux amd64 release tarball, as its scripts/tdd/install-tools.sh checks. Bump with that file.
ARG KUSTOMIZE_VERSION=5.4.3
ARG KUSTOMIZE_SHA256=3669470b454d865c8184d6bce78df05e977c9aea31c30df3c669317d43bcc7a7
ARG CONFTEST_VERSION=0.56.0
ARG CONFTEST_SHA256=620f41640d63bbde1646a108ce2816ba54c980466ceebb7e754dda2d508e8cd5
ARG KUBECONFORM_VERSION=0.6.7
ARG KUBECONFORM_SHA256=95f14e87aa28c09d5941f11bd024c1d02fdc0303ccaa23f61cef67bc92619d73
# Temurin JDK 17, the JDK jarvis-voice's Android build uses (README §jarvis-voice tests; no
# Android SDK). 17.0.21+9: 2026-10-22 (17.0.21.1+2 was under two weeks old at pinning time).
# The sha256 is the release's .tar.gz.sha256.txt and the Adoptium API's checksum.
ARG JDK_VERSION=17.0.21+9
ARG JDK_SHA256=8b9b611d917e3dfd8419d3566b5949226f69b052fed7e109c1368add1dfe8711
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl libatomic1 unzip xz-utils \
 && rm -rf /var/lib/apt/lists/*
COPY curlrc /root/.curlrc
WORKDIR /dl
RUN curl -fsSLo go.tgz "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz" \
 && echo "${GO_SHA256}  go.tgz" | sha256sum -c - \
 && tar -xzf go.tgz -C /usr/local \
 && mkdir -p /out/bin \
 && curl -fsSLo /out/bin/herdr "https://github.com/herdrdev/herdr/releases/download/v${HERDR_VERSION}/herdr-linux-x86_64" \
 && echo "${HERDR_SHA256}  /out/bin/herdr" | sha256sum -c - \
 && curl -fsSLo /out/bin/forgejo-mcp "https://github.com/raohwork/forgejo-mcp/releases/download/v${FORGEJO_MCP_VERSION}/forgejo-mcp.linux.amd64" \
 && echo "${FORGEJO_MCP_SHA256}  /out/bin/forgejo-mcp" | sha256sum -c - \
 && curl -fsSLo agy.tgz "https://storage.googleapis.com/antigravity-public/antigravity-cli/${AGY_VERSION}-${AGY_BUILD}/linux-x64/cli_linux_x64.tar.gz" \
 && echo "${AGY_SHA256}  agy.tgz" | sha256sum -c - \
 && tar -xzf agy.tgz -O antigravity > /out/bin/agy \
 && chmod 0755 /out/bin/agy \
 && curl -fsSLo /out/bin/kubectl "https://dl.k8s.io/release/v${KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
 && echo "${KUBECTL_SHA256}  /out/bin/kubectl" | sha256sum -c - \
 && curl -fsSLo op.zip "https://cache.agilebits.com/dist/1P/op2/pkg/v${OP_VERSION}/op_linux_amd64_v${OP_VERSION}.zip" \
 && echo "${OP_SHA256}  op.zip" | sha256sum -c - \
 && unzip -q -j op.zip op -d /out/bin \
 && curl -fsSLo netbird.tgz "https://github.com/netbirdio/netbird/releases/download/v${NETBIRD_VERSION}/netbird_${NETBIRD_VERSION}_linux_amd64.tar.gz" \
 && echo "${NETBIRD_SHA256}  netbird.tgz" | sha256sum -c - \
 && tar -xzf netbird.tgz -C /out/bin netbird \
 && curl -fsSLo bun.zip "https://github.com/oven-sh/bun/releases/download/bun-v${BUN_VERSION}/bun-linux-x64.zip" \
 && echo "${BUN_SHA256}  bun.zip" | sha256sum -c - \
 && unzip -q -j bun.zip bun-linux-x64/bun -d /out/bin \
 && curl -fsSLo uv.tgz "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-x86_64-unknown-linux-gnu.tar.gz" \
 && echo "${UV_SHA256}  uv.tgz" | sha256sum -c - \
 && tar -xzf uv.tgz -C /out/bin --strip-components=1 uv-x86_64-unknown-linux-gnu/uv uv-x86_64-unknown-linux-gnu/uvx \
 && curl -fsSLo actionlint.tgz "https://github.com/rhysd/actionlint/releases/download/v${ACTIONLINT_VERSION}/actionlint_${ACTIONLINT_VERSION}_linux_amd64.tar.gz" \
 && echo "${ACTIONLINT_SHA256}  actionlint.tgz" | sha256sum -c - \
 && tar -xzf actionlint.tgz -C /out/bin actionlint \
 && curl -fsSLo kustomize.tgz "https://github.com/kubernetes-sigs/kustomize/releases/download/kustomize%2Fv${KUSTOMIZE_VERSION}/kustomize_v${KUSTOMIZE_VERSION}_linux_amd64.tar.gz" \
 && echo "${KUSTOMIZE_SHA256}  kustomize.tgz" | sha256sum -c - \
 && tar -xzf kustomize.tgz -C /out/bin kustomize \
 && curl -fsSLo conftest.tgz "https://github.com/open-policy-agent/conftest/releases/download/v${CONFTEST_VERSION}/conftest_${CONFTEST_VERSION}_Linux_x86_64.tar.gz" \
 && echo "${CONFTEST_SHA256}  conftest.tgz" | sha256sum -c - \
 && tar -xzf conftest.tgz -C /out/bin conftest \
 && curl -fsSLo kubeconform.tgz "https://github.com/yannh/kubeconform/releases/download/v${KUBECONFORM_VERSION}/kubeconform-linux-amd64.tar.gz" \
 && echo "${KUBECONFORM_SHA256}  kubeconform.tgz" | sha256sum -c - \
 && tar -xzf kubeconform.tgz -C /out/bin kubeconform \
 && chmod 0755 /out/bin/* \
 && rm -rf /dl/*
# fj on its own, so a failure here does not redo the downloads above. In the build of 0.4.77
# codeberg.org cancelled three tries in a row (curl exit 92), the first after about 38 seconds,
# so starting over can fail the same way again. Each pass resumes where the last one stopped
# (-C -); --retry 0 because curl's own retry would throw away what that pass got. The sha256 of
# the joined file decides.
RUN for attempt in 1 2 3 4 5 6 7 8; do \
      curl --retry 0 -C - -fsSLo fj.tgz "https://codeberg.org/forgejo-contrib/forgejo-cli/releases/download/v${FJ_VERSION}/forgejo-cli-x86_64-linux.tar.gz" && break; \
      echo "fj attempt $attempt stopped at $(stat -c %s fj.tgz 2>/dev/null || echo 0) bytes" >&2; sleep 5; \
    done; \
    echo "${FJ_SHA256}  fj.tgz" | sha256sum -c - \
 && tar -xzf fj.tgz -C /out/bin fj \
 && chmod 0755 /out/bin/fj \
 && rm -rf /dl/*
# The JDK's tag is jdk-<version> and its file name uses _ for the +. lib/src.zip (the JDK's
# own sources, 50 MB) is for IDEs; jmods stays, because the Android Gradle plugin runs jlink.
RUN jdk_tag="jdk-$(printf %s "$JDK_VERSION" | sed 's/+/%2B/')" \
 && jdk_file="OpenJDK17U-jdk_x64_linux_hotspot_$(printf %s "$JDK_VERSION" | tr + _).tar.gz" \
 && curl -fsSLo jdk.tgz "https://github.com/adoptium/temurin17-binaries/releases/download/${jdk_tag}/${jdk_file}" \
 && echo "${JDK_SHA256}  jdk.tgz" | sha256sum -c - \
 && mkdir /opt/jdk-17 && tar -xzf jdk.tgz -C /opt/jdk-17 --strip-components=1 \
 && rm -f /opt/jdk-17/lib/src.zip \
 && /opt/jdk-17/bin/java -version \
 && rm -rf /dl/*
COPY --from=node /opt/node /opt/node
ENV PATH=/usr/local/go/bin:/opt/node/bin:$PATH \
    GOTOOLCHAIN=local \
    GOPROXY=https://proxy.golang.org

# --- sources: the private repos, cloned with the read token from a BuildKit secret.
# One stage per repo, so a new TETHER_REF or HERD_REF redoes only that clone and what builds
# from it. The token is mounted for each RUN only, so it never lands in a layer, and it goes
# in a -c header, so it is never in a URL or .git/config.
# SOURCE_BASE is the host: git.apj.dev by default (the Forgejo build, a LAN address). The GitHub
# form is a hand-run break-glass build, no workflow runs it: pass
# SOURCE_BASE=https://github.com/lordmuffin and put in the forgejo_read_token secret a GitHub
# token with Contents: read on lordmuffin/tether, lordmuffin/herd and lordmuffin/homelab-gitops,
# sent as git's basic auth. A repo cloned here must exist on GitHub and be in that token's list,
# or the build fails with "repository not found".
FROM toolchains AS sources
RUN apt-get update \
 && apt-get install -y --no-install-recommends git make \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src

FROM sources AS tether-src
ARG TETHER_REF=3408f49675d0f74158fa623beaa1616f04441890
ARG SOURCE_BASE=https://git.apj.dev/lordmuffin
RUN --mount=type=secret,id=forgejo_read_token,required=true \
    tok="$(cat /run/secrets/forgejo_read_token)" \
 && case "$SOURCE_BASE" in \
      https://github.com/*) auth="Authorization: basic $(printf 'x-access-token:%s' "$tok" | base64 -w0)" ;; \
      *) auth="Authorization: token $tok" ;; \
    esac \
 && git -c http.extraHeader="$auth" clone --quiet "$SOURCE_BASE/tether.git" tether \
 && git -C tether -c advice.detachedHead=false checkout --quiet "${TETHER_REF}"

FROM sources AS herd-src
ARG HERD_REF=2ef10464961304364e1f47dfcf7190c84f719a0f
ARG SOURCE_BASE=https://git.apj.dev/lordmuffin
RUN --mount=type=secret,id=forgejo_read_token,required=true \
    tok="$(cat /run/secrets/forgejo_read_token)" \
 && case "$SOURCE_BASE" in \
      https://github.com/*) auth="Authorization: basic $(printf 'x-access-token:%s' "$tok" | base64 -w0)" ;; \
      *) auth="Authorization: token $tok" ;; \
    esac \
 && git -c http.extraHeader="$auth" clone --quiet "$SOURCE_BASE/herd.git" herd \
 && git -C herd -c advice.detachedHead=false checkout --quiet "${HERD_REF}"

# --- tetherd: the PWA bundle embedded in a static Go binary. tether's own tests (npm test,
# typecheck, go test) run in tether's CI, not here: `make web-embed` builds just the bundle,
# and `-o web` keeps `build` from running its `web` prerequisite (npm ci, typecheck, tests).
# The cache mounts speed up a warm buildkitd and never land in a layer.
FROM tether-src AS tetherd
WORKDIR /src/tether
# ARGs don't carry into a child stage, so the version is read from the checkout.
RUN --mount=type=cache,target=/root/.npm \
    --mount=type=cache,target=/root/.cache/go-build \
    --mount=type=cache,target=/root/go/pkg/mod \
    make web-embed \
 && CGO_ENABLED=0 make -o web build VERSION="$(git rev-parse HEAD)" \
 && install -Dm755 bin/tetherd /out/bin/tetherd

# --- gomod: tether's Go module cache, in GOPROXY's on-disk layout (README §Go module cache).
# The pod's modules come from proxy.golang.org through an IP-range egress rule that drifts
# (deploy/k8s/base/networkpolicy.yaml), and GOMODCACHE is an emptyDir, so a restart or a
# drifted range leaves `make test` unable to download. The final image serves this tree as a
# file:// GOPROXY ahead of the real one, so the modules are there with no network at all.
# Same TETHER_REF as the tetherd stage, so a bump of it rebakes the cache with it.
FROM tether-src AS gomod
WORKDIR /src/tether
RUN GOMODCACHE=/tmp/gomod go mod download \
 && mkdir -p /out/go-mod-seed \
 && cp -a /tmp/gomod/cache/download/. /out/go-mod-seed/ \
 && test -d /out/go-mod-seed/github.com

# --- herd: bin/herd plus its personas under /usr/local/share/herd.
FROM herd-src AS herd
WORKDIR /src/herd
RUN make install PREFIX=/usr/local DESTDIR=/out

# --- testenv: homelab-gitops' test prerequisites (docs/agentbox.md §Test environment).
# The pod has no PyPI egress, so `make test` needs its pinned tools and a wheelhouse
# baked in here, where the build has network. scripts/tdd/prebake.sh in a checkout of
# homelab-gitops pinned to a main commit does it; `agentbox-build` needs Read on that repo,
# and the hand-run GitHub build needs the repo on GitHub plus Contents: read on it (§sources).
# HOMELAB_GITOPS_REF must be a commit on main: a GitHub copy carries branches, not loose commits.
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
# install-tools.sh sets no curl timeout or retry of its own; its curl reads the .curlrc this
# stage inherits from toolchains. The loop still bounds each pass, pip's downloads included: a
# finished tool is skipped on the next pass (its sha256 is already recorded), so a retry
# resumes, not restarts.
RUN for attempt in 1 2 3 4; do \
      TDD_PREBAKED=/opt/homelab-test-env timeout 120 scripts/tdd/prebake.sh && exit 0; \
      echo "prebake attempt $attempt failed; retrying" >&2; sleep 5; \
    done; exit 1

# --- jarvis-testenv: jarvis-voice's Python test dependencies (README §jarvis-voice tests).
# PyPI is not on the pod's egress allowlist, so the pod's `uv sync` can only install from a
# cache baked here, where the build has network. It is filled by the `uv sync --frozen` that
# jarvis-voice's `make deps` runs, for server/ and linux/, plus the actionlint-py its
# `make lint-workflows` runs through uvx, then proven complete by an offline sync of a copy at
# another path (the editable builds resolve hatchling again there). linux/ syncs with
# --all-extras: `uv run` re-validates the lock across every extra, so without piper-tts (the
# optional `speech` extra) in the cache the offline run cannot resolve. A frozen sync installs
# from the lock's URLs and never fetches the index pages `uv run` resolves from (the lock's
# python>=3.15 fork needs piper-tts's), so linux/ also runs `uv run --all-extras` online.
# Python is uv's own 3.12
# (server/.python-version), so the cached cp312 wheels match the interpreter the pod's uv
# picks. jarvis-voice is public on GitHub, so the clone needs no token, and both builds reach
# github.com. JARVIS_VOICE_REF must be a commit on the GitHub mirror's main. Bump it and VERSION
# together when server/uv.lock, linux/uv.lock or server/.python-version change; until then uv
# in the pod fails on a changed dependency (network disabled, not in the cache).
# The Makefile runs actionlint-py unpinned; an offline resolve settles on the version in the
# cache, so the pin here (the same actionlint as ACTIONLINT_VERSION) is what the pod runs.
# hatchling, the editable builds' backend, is whatever is latest at build time.
FROM toolchains AS jarvis-testenv
ARG JARVIS_VOICE_REF=197da25bb9f8c824e7e8ebf60b8cd32cc230ae56
ARG JARVIS_VOICE_REPO=https://github.com/lordmuffin/jarvis-voice.git
ARG ACTIONLINT_PY_VERSION=1.7.12.25
RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
ENV PATH=/out/bin:$PATH \
    UV_CACHE_DIR=/opt/uv/cache \
    UV_PYTHON_INSTALL_DIR=/opt/uv/python \
    UV_LINK_MODE=copy
WORKDIR /src
RUN git clone --quiet "$JARVIS_VOICE_REPO" jarvis-voice \
 && git -C jarvis-voice -c advice.detachedHead=false checkout --quiet "${JARVIS_VOICE_REF}"
WORKDIR /src/jarvis-voice
RUN uv python install --no-bin "$(cat server/.python-version)" \
 && (cd server && uv sync --frozen) \
 && (cd linux && uv sync --frozen --all-extras && uv run --all-extras pytest --version) \
 && uvx --from "actionlint-py==${ACTIONLINT_PY_VERSION}" actionlint -version \
 && cp -a /src/jarvis-voice /tmp/jv-offline \
 && rm -rf /tmp/jv-offline/server/.venv /tmp/jv-offline/linux/.venv \
 && (cd /tmp/jv-offline/server && UV_OFFLINE=1 uv sync --frozen && UV_OFFLINE=1 uv run ruff --version) \
 && (cd /tmp/jv-offline/linux && UV_OFFLINE=1 uv sync --frozen && UV_OFFLINE=1 uv run pytest --version) \
 && UV_OFFLINE=1 uvx --from actionlint-py actionlint -version \
 && rm -rf /tmp/jv-offline

# --- lifeos: LifeOS's release, installed on a home volume that has none by the entrypoint
# (README §LifeOS). Public on GitHub, MIT, so no token. Pinned to the commit of the tag
# v8.761.0. Do NOT take v10 or later as it is: it dropped LIFEOS_SYSTEM_PROMPT.md, which the
# `lifeos` command needs. Fetched at depth 1 by commit: the full history is over 500 MB. Only the
# LifeOS/ directory (about 50 MB) goes on, without .git. The modes are set here because the
# installer copies them: `agent` can read the tree and, not owning it, never write it.
FROM sources AS lifeos
ARG LIFEOS_VERSION=8.761.0
ARG LIFEOS_REF=fb9aef4640a73feae4c2e6483b26f58491ce2665
ARG LIFEOS_REPO=https://github.com/danielmiessler/LifeOS.git
RUN git init --quiet lifeos \
 && git -C lifeos fetch --quiet --depth 1 "$LIFEOS_REPO" "${LIFEOS_REF}" \
 && git -C lifeos -c advice.detachedHead=false checkout --quiet FETCH_HEAD \
 && test "$(git -C lifeos rev-parse HEAD)" = "${LIFEOS_REF}" \
 && test "$(tr -d '[:space:]' < lifeos/LifeOS/install/LIFEOS/VERSION)" = "${LIFEOS_VERSION}" \
 && test -f lifeos/LifeOS/install/LIFEOS/LIFEOS_SYSTEM_PROMPT.md \
 && test -f lifeos/LifeOS/Tools/InstallAll.ts \
 && mkdir -p /out \
 && cp -r lifeos/LifeOS /out/lifeos \
 && rm -rf /out/lifeos/.git \
 && chmod -R u=rwX,go=rX /out/lifeos

# --- t3code: T3 Code's server, off unless a box turns it on (README §T3 Code). A stage of its own, so a
# bump downloads nothing else again. The sha256 is the file's line in the release's SHA256SUMS. The Mac's
# app updates itself and must speak the server's protocol, so this pin follows the app, not the two-week rule.
FROM debian:trixie-20261104-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2 AS t3code
ARG T3CODE_VERSION=0.1.18
ARG T3CODE_SHA256=f0e117ca1fd9319a6161db432f99db7f51ef26d59e1efdb5dd3001eab97f75b2
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*
COPY curlrc /root/.curlrc
WORKDIR /dl
RUN curl -fsSLo t3.tgz "https://github.com/pingdotgg/t3code/releases/download/v${T3CODE_VERSION}/t3-${T3CODE_VERSION}-linux-x64.tar.gz" \
 && echo "${T3CODE_SHA256}  t3.tgz" | sha256sum -c - \
 && mkdir -p /out/t3code \
 && tar -xzf t3.tgz -C /out/t3code --strip-components=1 --no-same-owner \
 && chmod -R u=rwX,go=rX /out/t3code \
 && rm -rf /dl/*

# --- pgdg: the PostgreSQL Global Development Group's apt repo, for postgresql-16 (Debian trixie
# ships 17 only; jarvis-voice's tests want 16's pg_dump and server). The key is fetched here and
# accepted only if it is the one key with PGDG's published fingerprint; the final stage gets
# the dearmored keyring and a sources entry, nothing else. The entry is http, as Debian's own
# are: the final stage has no CA certificates at its first `apt-get update`, and apt checks
# every index against Signed-By either way.
FROM debian:trixie-20261104-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2 AS pgdg
ARG PGDG_FINGERPRINT=B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
 && rm -rf /var/lib/apt/lists/*
COPY curlrc /root/.curlrc
RUN export GNUPGHOME="$(mktemp -d)" \
 && curl -fsSLo /tmp/pgdg.asc https://www.postgresql.org/media/keys/ACCC4CF8.asc \
 && fprs="$(gpg --batch --with-colons --show-keys /tmp/pgdg.asc | awk -F: '$1 == "pub" { p = 1; next } p && $1 == "fpr" { print $10; p = 0 }')" \
 && echo "pgdg key fingerprint(s): ${fprs}" \
 && test "$fprs" = "$PGDG_FINGERPRINT" \
 && mkdir -p /out \
 && gpg --batch --dearmor -o /out/apt.postgresql.org.gpg /tmp/pgdg.asc \
 && printf '%s\n' 'Types: deb' 'URIs: http://apt.postgresql.org/pub/repos/apt' \
      'Suites: trixie-pgdg' 'Components: main 16' 'Signed-By: /usr/share/keyrings/apt.postgresql.org.gpg' \
      > /out/pgdg.sources

# --- the image.
FROM debian:trixie-20261104-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2
# Claude Code 2.1.354 (2026-12-21) is NOT two weeks old: unlike the other tools pinned below,
# it was taken the day it came out, on purpose, because the user chose to. It is the first
# release where the `opus` and `sonnet` aliases mean Opus 5.6 and Sonnet 5.6. (Was 2.1.325,
# 2026-11-13.)
ARG CLAUDE_CODE_VERSION=2.1.354
# Gemini CLI and Copilot CLI (tether #75 runs them by bare command name). Both at least
# two weeks old at pinning time (0.66.0: 2026-10-27, 1.0.105: 2026-10-28).
ARG GEMINI_CLI_VERSION=0.66.0
ARG COPILOT_CLI_VERSION=1.0.105
# Railway CLI, for managing and deploying to Railway projects. 5.76.0: 2026-11-26, at least two
# weeks old at pinning time. No Railway token is in the image: log in or set RAILWAY_TOKEN.
ARG RAILWAY_CLI_VERSION=5.76.0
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
# inspection and YouTube ingestion. postgresql-16 and postgresql-client-16 (from PGDG) are
# jarvis-voice's test database, run by agentbox-pg, and its pg_dump/pg_restore 16
# (README §PostgreSQL for tests); the server package is installed last, once
# postgresql-common's create_main_cluster is off, so its postinst makes no cluster in the image.
# ssl-cert (a postgresql-common dependency) generates a snakeoil key pair; it is deleted, like
# the ssh host keys, and nothing here uses it (agentbox-pg runs without TLS on loopback).
# python3-pytest is for jarvis-voice's `make lint`, which runs pytest on the system python3.
COPY --from=pgdg /out/apt.postgresql.org.gpg /usr/share/keyrings/apt.postgresql.org.gpg
COPY --from=pgdg /out/pgdg.sources /etc/apt/sources.list.d/pgdg.sources
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bash bsdextrautils ca-certificates chromium curl ffmpeg fonts-liberation fonts-noto-color-emoji \
      gh git imagemagick jq libatomic1 libssl3t64 make openssh-client openssh-server python3 python3-pip python3-venv python3-yaml ripgrep shellcheck tmux util-linux \
      postgresql-common postgresql-client-16 python3-pytest \
      xz-utils yt-dlp zlib1g \
 && rm -f /etc/ssh/ssh_host_* \
 && sed -ri 's/^#?\s*(create_main_cluster)\s*=.*$/\1 = false/' /etc/postgresql-common/createcluster.conf \
 && grep -qx 'create_main_cluster = false' /etc/postgresql-common/createcluster.conf \
 && apt-get install -y --no-install-recommends postgresql-16 \
 && test ! -e /etc/postgresql/16/main \
 && rm -f /etc/ssl/private/ssl-cert-snakeoil.key /etc/ssl/certs/ssl-cert-snakeoil.pem \
 && rm -rf /var/lib/apt/lists/*
# Layer order is by how often an input changes: the npm install needs only node, so it comes
# first and a bump of anything copied after it (tetherd and herd change most) leaves it cached.
# Nothing copied after it may put a file in /usr/local/bin that the npm install also puts there
# (claude, gemini, copilot, railway, playwright-mcp, playwright-core), or it would silently win.
COPY --from=node /opt/node /opt/node
# UV_OFFLINE: PyPI is unreachable from the pod, and online uv revalidates cached index pages
# and fails when it can't, instead of using them, so every uv command works from the cache
# alone. UV_LINK_MODE=copy: the cache and the checkouts are on different filesystems.
ENV PATH=/usr/local/go/bin:/opt/node/bin:/opt/jdk-17/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    JAVA_HOME=/opt/jdk-17 \
    UV_CACHE_DIR=/opt/uv/cache \
    UV_PYTHON_INSTALL_DIR=/opt/uv/python \
    UV_OFFLINE=1 \
    UV_LINK_MODE=copy \
    GOTOOLCHAIN=local \
    GOPROXY=file:///opt/go-mod-seed,https://proxy.golang.org \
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
      "@railway/cli@${RAILWAY_CLI_VERSION}" \
      "playwright-core@${PLAYWRIGHT_CORE_VERSION}" "@playwright/mcp@${PLAYWRIGHT_MCP_VERSION}" \
 && npm cache clean --force \
 && claude --version \
 && gemini --version \
 && copilot --version \
 && railway --version \
 && playwright-mcp --version \
 && node --version
# Rarely changing copies: Go, the single binaries, the JDK and the test environments.
COPY --from=toolchains /usr/local/go /usr/local/go
COPY --from=toolchains /out/bin/ /usr/local/bin/
COPY --from=toolchains /opt/jdk-17 /opt/jdk-17
# Root-owned and read-only; `make deps` / `make tools` install from it offline.
COPY --from=testenv /opt/homelab-test-env /opt/homelab-test-env
# yamllint for homelab-gitops' `make lint`, at its requirements-dev.txt pin, in a venv of its
# own (Debian's python3 refuses a system-wide pip install), from the wheelhouse just copied,
# so the build needs no PyPI here either. Bump with that file (README §homelab-gitops tests).
ARG YAMLLINT_VERSION=1.35.1
RUN python3 -m venv /opt/yamllint \
 && /opt/yamllint/bin/pip install --quiet --no-index --find-links /opt/homelab-test-env/wheelhouse "yamllint==${YAMLLINT_VERSION}" \
 && ln -s /opt/yamllint/bin/yamllint /usr/local/bin/yamllint
# jarvis-voice's baked uv state (README §jarvis-voice tests). uv's Python stays root-owned; its
# cache must be writable, because uv takes a lock in it and adds entries even when every wheel
# is already there, so it belongs to `agent` and its writes land in the container's own layer
# (the agent container's root filesystem is writable; they are gone at the next restart).
COPY --from=jarvis-testenv /opt/uv/python /opt/uv/python
COPY --from=jarvis-testenv --chown=1000:1000 /opt/uv/cache /opt/uv/cache
# tether's Go modules as a file:// proxy (GOPROXY above; README §Go module cache). Root-owned.
COPY --from=gomod /out/go-mod-seed /opt/go-mod-seed
# LifeOS's release, for the entrypoint's install_lifeos (README §LifeOS). Root-owned.
COPY --from=lifeos /out/lifeos /opt/lifeos
# T3 Code (README §T3 Code). Root-owned, and not on PATH: entrypoint.sh and agentbox-t3-pair name it.
COPY --from=t3code /out/t3code /opt/t3code
# Often changing copies, last.
COPY --from=herd /out/usr/local/ /usr/local/
COPY --from=tetherd /out/bin/tetherd /usr/local/bin/tetherd
# Every check that needs a copied binary, in one RUN after the last copy.
RUN chromium --version \
 && herdr --version \
 && agy --version \
 && herd -h >/dev/null \
 && tetherd version \
 && fj version \
 && forgejo-mcp --help >/dev/null \
 && kubectl version --client \
 && op --version \
 && kustomize version && conftest --version && kubeconform -v && yamllint --version \
 && netbird version \
 && bun --version \
 && ffmpeg -version >/dev/null && magick -version >/dev/null && gh --version >/dev/null && yt-dlp --version \
 && uv --version && uvx --version && actionlint -version \
 && uv --no-cache python find 3.12 \
 && java -version \
 && pg_dump --version | grep -q '(PostgreSQL) 16\.' && pg_restore --version | grep -q '(PostgreSQL) 16\.' \
 && psql --version && /usr/lib/postgresql/16/bin/postgres --version \
 && python3 -m pytest --version \
 && /opt/t3code/t3 --version \
 && go version

# `require('agentbox-browser')` and the `agentbox-browser` command; see README §Browser testing.
COPY --chmod=0755 browser /opt/agentbox/browser
COPY --chmod=0755 entrypoint.sh resume.py prune_sessions.py resume-plan.sh agentbox-plan.sh fj-reauth.sh /opt/agentbox/
# Optional NetBird join and its ssh ProxyCommand helper (README §NetBird).
COPY --chmod=0755 netbird-join.sh socks5-connect.py /opt/agentbox/
# LifeOS's core services, run by the entrypoint when LifeOS is on the home volume, and the
# `lifeos` command, which launches Claude with LifeOS's system prompt (README §LifeOS).
COPY --chmod=0755 lifeos-services.sh lifeos /opt/agentbox/
# `agentbox-pg`, the throwaway PostgreSQL 16 for test suites (README §PostgreSQL for tests).
COPY --chmod=0755 agentbox-pg.sh /opt/agentbox/
# `forgejo-mcp-agentbox`, the command Claude Code runs as the forgejo MCP server (README §Forgejo MCP).
COPY --chmod=0755 forgejo-mcp-agentbox.sh /opt/agentbox/
# `agentbox-t3-pair`, which prints a pairing link for this box's T3 Code (README §T3 Code).
COPY --chmod=0755 agentbox-t3-pair.sh /opt/agentbox/
# The read tools the entrypoint allows in Claude's settings; generated from the tools fixture.
COPY --chmod=0644 forgejo-mcp-read-tools.txt /opt/agentbox/
# tetherd's Claude Code hooks, merged into ~/.claude/settings.json on every start (README §Claude hooks).
COPY --chmod=0644 claude-hooks.json /opt/agentbox/
# Root-owned and read-only for `agent`, so an agent can't loosen it. COPY --chmod also
# gives the directory it creates 0644, which nobody can enter (sshd then can't read
# the file, and the kubelet can't mount the authorized key under it), hence the chmod.
COPY --chmod=0644 sshd_config /etc/agentbox/sshd_config
RUN chmod 0755 /etc/agentbox \
 && ln -s /opt/agentbox/agentbox-plan.sh /usr/local/bin/agentbox-plan \
 && ln -s /opt/agentbox/fj-reauth.sh /usr/local/bin/fj-reauth \
 && ln -s /opt/agentbox/lifeos /usr/local/bin/lifeos \
 && ln -s /opt/agentbox/agentbox-pg.sh /usr/local/bin/agentbox-pg \
 && ln -s /opt/agentbox/agentbox-t3-pair.sh /usr/local/bin/agentbox-t3-pair \
 && ln -s /opt/agentbox/forgejo-mcp-agentbox.sh /usr/local/bin/forgejo-mcp-agentbox \
 && ln -s /opt/agentbox/browser /usr/local/lib/node_modules/agentbox-browser \
 && ln -s /opt/agentbox/browser/cli.cjs /usr/local/bin/agentbox-browser \
 && groupadd -g 1000 agent \
 && useradd -u 1000 -g 1000 -d /home/agent -m -s /bin/bash agent
USER 1000:1000
WORKDIR /home/agent
ENV HOME=/home/agent
ENTRYPOINT ["/opt/agentbox/entrypoint.sh"]
