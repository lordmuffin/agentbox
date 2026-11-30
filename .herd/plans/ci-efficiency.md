# herd plan input: CI efficiency, agentbox side. Run the tests once per push, give every job a timeout, make tetherd bumps cheap to build, add the registry build cache, move the trivial jobs to the light lane and retire the GitHub mirror build (plan slug `ci-efficiency`)
#
#   Repository: lordmuffin/agentbox (this plan changes nothing in any other repository).
#   herd plan -r ~/git/agentbox chore/ci-efficiency .herd/plans/ci-efficiency.md -- --permission-mode auto
#
# WHAT THE USER ASKED (2026-11-29)
#   "Based on this repository and the repository for tether and the repository for herd and the
#   repository for [homelab-gitops], but all these repositories are running on similar constrained
#   CI/CD requirements, and I'd like to take a deeper look and analyze how the CICD is actually
#   written and what is most optimal. The fact of the matter is I have a handful of compute nodes.
#   How do I want to structure the agents, the runners, et cetera, to be most efficient?"
#
#   Read as: four plans, one per repository. The platform plan (homelab-gitops PR #1045,
#   `.herd/plans/ci-efficiency.md` on its branch chore/ci-efficiency-plan) builds the runner
#   lanes and allows the registry build cache; this plan assumes it has merged. Its outline for
#   agentbox: reorder the Dockerfile so a tetherd pin bump does not redo the global npm install,
#   build tetherd without re-running tether's web tests, use the registry cache, run the unit
#   tests once per push, add timeouts, move the release poll to `light`, and retire the GitHub
#   mirror build. The agentbox pod's placement and resources are out of scope: they live in
#   homelab-gitops (and, after the tenant swap, in deploy/ here), and this plan touches neither.
#
# WHAT WAS FOUND (2026-11-29, checked against origin/main 7dd95b9; each stage re-checks what it
# relies on)
#   - The repository has no Makefile and no CLAUDE.md. The test command is
#     `python3 -m unittest discover -s tests -t .` (README §Tests): 361 tests, OK, 30 skipped,
#     about 35 seconds. tests/test_image.py pins the Dockerfile and every workflow, including
#     today's triggers and `runs-on` values, so several stages must change a test on purpose.
#   - The unit tests run three times for one merge to main: test.yml (`push`, any branch),
#     the "Unit and static tests" step inside build.yml, and the GitHub mirror's build. On a PR
#     branch they run twice per push (test.yml on `push` and on `pull_request`), and tenant.yml
#     (homelab-gitops checkout, tool install, tests/deploy) also runs twice. Forgejo's task list
#     shows the pairs: #337/#338 on push and #339/#340 on pull_request for the same commit.
#   - No job in any workflow has `timeout-minutes`. Task #263 (a tether pin bump's image build)
#     held a runner for over a day (1d1h) before someone cancelled it.
#   - Image builds on Forgejo for tetherd pin bumps take 3 to 4.5 minutes, one took 10.5
#     (#328, tether v1.1.0), and a build with no image input change takes about 1 minute (the
#     ctx-<key> retag). The latest main build (#341, 7dd95b9, PR #85) FAILED after 3m34s. I did
#     not read its log; Stage 1 does.
#   - Dockerfile, final stage: apt, then COPY of Go, Node, the single binaries, tetherd, herd, the
#     two test environments and the JDK, then ONE `RUN npm install -g` of Claude Code, Gemini
#     CLI, Copilot CLI, playwright-core and @playwright/mcp, which also runs every tool's
#     `--version` check. Any change to tetherd (every tether pin bump, the most common change
#     here) changes the COPY above it, so the global npm install is redone every time.
#   - The `sources` stage clones tether and herd in one RUN, so a tether bump re-clones herd and
#     rebuilds the herd stage too. The `toolchains` stage downloads Node in the same RUN as Go,
#     herdr, fj, kubectl, netbird, bun, uv and actionlint, so a bun bump also refetches Node.
#   - The tetherd stage runs tether's `make build`, which depends on `web`:
#     `npm ci && npm run typecheck && npm test && npm run build`. tether already has
#     `web-embed` (`npm ci && npx vite build`, no typecheck or tests) at the pinned ref
#     c5fa650393 and on tether main. `make -o web build` then builds the binary with tether's
#     own LDFLAGS without remaking `web`.
#   - build.yml's buildctl has no --import-cache or --export-cache. buildkitd's local cache is an
#     emptyDir (platform plan), so a restarted buildkitd means a fully cold build.
#   - The registry needs sign-in (anonymous pull answers 401), but Forgejo gives a user's
#     packages that user's visibility, so every signed-in Forgejo account may be able to pull
#     git.apj.dev/lordmuffin/agentbox. A `mode=max` cache exports every intermediate stage,
#     including the clones of the private tether, herd and homelab-gitops sources. See Q1.
#   - release.yml's `promote` job polls deploy/lab for up to 30 minutes (60 x 30 s) on
#     `ubuntu-latest`, a full dind runner pod. build.yml's `move-lab` job is also trivial
#     (`deploy/channel.py pin`, a commit and a push). channel.py uses only the standard library.
#   - .github/workflows/build.yml builds ghcr.io/lordmuffin/agentbox:v<VERSION> on the GitHub
#     mirror. Nothing deployed pulls that image any more: homelab-gitops
#     apps/services/agentbox/statefulset.yaml pins git.apj.dev/lordmuffin/agentbox:v0.3.65@...,
#     and deploy/ here pins git.apj.dev too. Only homelab-gitops docs still name GHCR
#     (docs/architecture.md, docs/plans/flux-app-repo-ownership.md, docs/tether-proxy.md).
#   - The repository has the `review-me` label.
#
# OPEN QUESTIONS FOR THE USER (answer before running; each says what the plan assumes meanwhile)
#   Q1. Is the git.apj.dev/lordmuffin/agentbox package readable only by you, or by every
#       signed-in Forgejo user (friends included)? ASSUMED: readable by others. The registry
#       cache is exported with `mode=min`: it holds only the final image's layers, which the
#       image already ships, and no private source. The cost is that the intermediate stages
#       (toolchains, the clones, tetherd, the two test environments) are rebuilt after a
#       buildkitd restart. If you confirm the package is private to you, a one-line follow-up
#       switches to `mode=max`.
#   Q2. Is it fine for the image build to rely on tether's own CI for the PWA's typecheck and
#       tests? ASSUMED: yes. TETHER_REF is always a tether main commit, and tether's CI runs
#       `make test` (which includes `web`) on main. The image then builds with `make web-embed`
#       and `make -o web build`.
#   Q3. With the GitHub mirror build gone, is anything left that needs
#       ghcr.io/lordmuffin/agentbox, or the GitHub-side secrets SOURCE_READ_TOKEN and GHCR_TOKEN?
#       ASSUMED: no (see WHAT WAS FOUND). The plan keeps the Dockerfile's SOURCE_BASE switch, so
#       a hand-run break-glass build from the GitHub copies still works, and leaves the GHCR
#       package, the GitHub secrets and the mirror itself for you to delete or keep.
#   Q4. Should tests run on a branch push that has no pull request? ASSUMED: no, as in the tether
#       plan. test.yml and tenant.yml run on `pull_request` and by dispatch, and main is tested
#       by build.yml's test step. herd agents run the suite as their `verify:` before they push.
#
# HOW IT FITS (read these first): README.md (§Bumping, §Tests, §Actions secrets),
#   deploy/README.md (§Release flow, §Checks), Dockerfile, .dockerignore, deploy/channel.py,
#   tests/test_image.py (classes Dockerfile, BuildWorkflow, ReleaseWorkflow, TenantWorkflow,
#   GitHubBuildWorkflow, SourceClone, TestWorkflow, and the jarvis-testenv and PGDG classes that
#   read the final stage), every file in .forgejo/workflows/ and .github/workflows/.
#   From other repositories, read-only, never edited:
#     git -C ~/git/homelab-gitops fetch -q origin
#     git -C ~/git/homelab-gitops show origin/main:docs/ci-efficiency.md   (the platform contract;
#       if it is not on main yet, read .herd/plans/ci-efficiency.md on origin/chore/ci-efficiency-plan)
#     git -C ~/git/homelab-gitops show origin/main:docs/buildkit.md
#     git -C ~/git/tether show <TETHER_REF from the Dockerfile>:Makefile
#
# DESIGN DECISIONS (already made; don't reopen them):
#   - The platform contract this plan relies on: the `light` label, used only through the
#     repository variable `runs-on: ${{ vars.LIGHT_RUNNER || 'ubuntu-latest' }}` and never as a
#     bare `runs-on: light`, so every job still runs while the light pool is switched off or
#     the variable is unset; and the registry cache ref `<image>:buildcache`, here
#     `git.apj.dev/lordmuffin/agentbox:buildcache`.
#   - Heavy jobs keep `runs-on: ubuntu-latest`. No job moves to `self-hosted` or to a new label.
#   - The tests run once per event. Pull requests: test.yml and tenant.yml, on `pull_request`
#     only, with a concurrency group per PR that cancels the older run. Main: the
#     "Unit and static tests" step that build.yml already runs before it builds or retags.
#   - Timeouts, from the measured durations with margin (Stage 1 may raise them, never drop
#     one): test 15, tenant-lint 20, build-and-push-buildkit 45, move-lab 10, promote 40
#     (its poll alone can take 30 minutes).
#   - Dockerfile, final stage: everything that changes rarely first, the global npm install
#     next, then the COPYs that change often, tetherd and herd last. The tool checks that need
#     the copied binaries move to one RUN after them. Node gets a stage of its own, and tether
#     and herd are cloned in separate stages, so a pin bump rebuilds only its own stage.
#   - The tetherd stage runs `make web-embed`, then `make -o web build`: tether's LDFLAGS and
#     binary name stay tether's, and the PWA is still built from the pinned commit.
#   - agentbox keeps its own buildctl step. It does not use homelab-gitops' composite action
#     `.github/actions/buildkit-build/`: that is a private repository's action, and the
#     platform plan does not offer it to other repositories.
#   - The cache is `mode=min` (Q1), and neither a failed cache import nor a failed export may
#     fail the build.
#   - The GitHub mirror build is deleted. The mirror itself, the GHCR package and the
#     GitHub secrets are the user's to remove (Q3). The SOURCE_BASE build arg stays.
#   - Nothing under deploy/ changes, and the agentbox pod's placement and resources do not
#     change anywhere. No VERSION bump: a release is the user's call (README §Bumping).
#
# SAFETY RULE FOR EVERY STAGE: changes ship only through the pull request; the user merges.
# Never push to main, deploy/lab or deploy/live, never push a tag, never start a workflow run by
# dispatch, and never call the registry API to write. Read-only `fj actions tasks`, read-only
# Forgejo API calls and read-only git in other checkouts are fine. Never read or print a secret
# value or a token file. The image cannot be built from the agentbox pod (buildkitd admits only
# runner pods), so Dockerfile changes are proven by tests here and by the first build on main
# after merge; say so in the PR description. Conventional Commits; the last stage opens a draft
# PR labelled `review-me`; never merge.
#
# TEST RULE: every stage adds or updates tests in tests/ (mostly tests/test_image.py) in the
# same commit as the change they cover. When a stage changes a rule a test pins (a trigger, a
# `runs-on`, a step order), it changes that test on purpose and says why in the commit message.
# The suite stays green at the end of every stage. Record each stage in .herd/run/PROGRESS.md.

# CI efficiency: tests once per push, timeouts, a cheaper image build, the light lane, no GitHub build

## Stage 1: Run the unit tests once per push, and give every job a timeout
verify: python3 -m unittest discover -s tests -t .

First measure, read-only, and write the numbers to `.herd/run/ci-efficiency-baseline.md` (not
committed). Later stages and the PR description use them.

- `fj actions tasks -r lordmuffin/agentbox -p N` for the last 7 days: tasks per day by workflow,
  and median and worst duration of "Unit and static tests", "Tenant lint and deploy tests",
  "Build and push image (buildkitd)" (split into builds and retags where the summary shows it),
  "Move deploy/lab" and "Promote lab's image to live".
- Why task #341 (7dd95b9, the latest main build) failed. Use the Forgejo web or API log for
  that run if the token can read it; if it cannot, say so. Record the cause. Do not fix it in
  this plan unless it is caused by a file this plan changes anyway. If main's build is broken
  by the Dockerfile, say in PROGRESS.md which part, so Stage 2 does not touch it blindly.

Then the change:

- `.forgejo/workflows/test.yml`: triggers `pull_request` and `workflow_dispatch` only. Add
  `concurrency: { group: test-${{ github.event.pull_request.number || github.ref }},
  cancel-in-progress: true }` and `timeout-minutes: 15` on the job.
- `.forgejo/workflows/tenant.yml`: the same triggers, a concurrency group of its own
  (`tenant-...`), and `timeout-minutes: 20`. It keeps its secret, its pinned
  HOMELAB_GITOPS_SHA and its steps.
- `.forgejo/workflows/build.yml`: keep the "Unit and static tests" step where it is, as the one
  run on main. `timeout-minutes: 45` on build-and-push-buildkit and 10 on move-lab.
- `.forgejo/workflows/release.yml`: `timeout-minutes: 40` on promote. Leave the poll's length
  alone.
- If the baseline shows a job's worst successful run within 2x of its timeout, raise the
  timeout and say why in the commit message.
- Update the comment at the top of test.yml and tenant.yml to say when they run and that main
  is tested by build.yml.
- Tests in tests/test_image.py:
  - change `TestWorkflow.test_runs_on_every_push_and_pr_without_secrets` and
    `TenantWorkflow.test_runs_on_every_push_and_pr` to the new triggers (no `push`), on purpose;
  - every job in every file in .forgejo/workflows/ has an integer `timeout-minutes`;
  - for each event (a push to main, a pull_request), exactly one Forgejo job runs
    `unittest discover -s tests -t .`. Work this out from each workflow's triggers, so the
    test fails if a later change adds a second run;
  - build.yml's test step still comes before both "Build and push" and the retag step (the
    existing test stays).

## Stage 2: Dockerfile: a tetherd bump no longer redoes the npm install, and tetherd skips tether's web tests
verify: python3 -m unittest discover -s tests -t .

Read PROGRESS.md for Stage 1's note on build #341 first. Read the whole Dockerfile and every
test that reads it before moving anything: several tests read "the final stage's RUNs" or
"the final stage's COPYs" as a whole, and some check the order of commands inside one RUN.

- A new stage `node` FROM the same pinned Debian digest: curl, ca-certificates and xz-utils,
  then download Node with NODE_VERSION and NODE_SHA256 (moved here from `toolchains`) into
  /opt/node. `toolchains` gets it with `COPY --from=node /opt/node /opt/node` and keeps
  everything else it downloads. Every FROM stays pinned by digest
  (test_every_from_is_pinned_by_digest).
- Split `sources` in two: a base stage with git and make, then `tether-src` (TETHER_REF, the
  tether clone) and `herd-src` (HERD_REF, the herd clone), each a RUN of its own with the
  BuildKit secret mount, each with its own SOURCE_BASE ARG. Keep the clone command text the
  SourceClone test looks for, the token-as-header rule and both auth forms (Forgejo `token`,
  GitHub basic). `tetherd` builds FROM `tether-src` and `herd` FROM `herd-src`.
- The tetherd stage runs `make web-embed`, then `CGO_ENABLED=0 make -o web build
  VERSION="$(git rev-parse HEAD)"`, then installs bin/tetherd as today. Before relying on it,
  check in tether's Makefile at TETHER_REF that `web-embed` writes web/dist, which `build`
  embeds, and that `build` has no other prerequisite that runs tests. Add BuildKit cache
  mounts for npm (`/root/.npm`) and Go (`/root/.cache/go-build`, `/root/go/pkg/mod`) on that
  RUN; they speed up builds while buildkitd is warm and never land in a layer.
- The final stage, in this order:
  1. the PGDG COPYs and the apt RUN, unchanged;
  2. `COPY --from=node /opt/node /opt/node` and the ENV block (unchanged values);
  3. `RUN npm install -g ...` with the same pins and `npm cache clean --force`, checking only
     what it installed: `claude`, `gemini`, `copilot` and `playwright-mcp` `--version`, plus
     `node --version`;
  4. the COPYs that change rarely: Go, the toolchains binaries, the JDK, testenv,
     jarvis-testenv's Python and cache;
  5. the COPYs that change often: herd, then tetherd;
  6. one RUN with every other check that today sits in the npm RUN (chromium, herdr, herd,
     tetherd, fj, kubectl, netbird, bun, ffmpeg, magick, gh, yt-dlp, uv, uvx, actionlint, the
     uv Python, java, pg_dump and pg_restore 16, psql, postgres, pytest, go). No check may be
     dropped; the tests that look for them read all the final stage's RUNs.
  7. the browser, scripts and sshd_config COPYs and the user setup, unchanged.
  Check that no file the COPYs in 4 and 5 bring into /usr/local/bin has the name of one the
  npm install puts there, and that the npm install needs nothing from them.
- Fix the header comment that says "Bump one here and VERSION together; the workflow refuses
  to overwrite a tag": that was the GHCR flow. Point at README §Bumping.
- Tests in tests/test_image.py:
  - in the final stage, the `npm install -g` RUN comes before every `COPY --from=tetherd`,
    `COPY --from=herd`, `COPY --from=testenv`, `COPY --from=jarvis-testenv` and the JDK COPY,
    and after the COPY of /opt/node;
  - every version check that was in the npm RUN is still in some final-stage RUN, and none
    runs before the COPY that brings its binary;
  - the tetherd stage runs `make web-embed` and `make -o web build`, and no stage runs
    `npm test`, `npm run typecheck` or a bare `make build`;
  - tether and herd are cloned in different stages, each using the secret mount;
  - NODE_VERSION and NODE_SHA256 appear once, in the `node` stage.

## Stage 3: Registry build cache for the image
verify: python3 -m unittest discover -s tests -t .

Read homelab-gitops docs/ci-efficiency.md (or the platform plan's Stage 5) and docs/buildkit.md
first, and match their cache ref convention and flags exactly. If docs/ci-efficiency.md is on
main and says something different from this stage, follow it and say so in PROGRESS.md.

- `.forgejo/workflows/build.yml`, step "Build and push": add
  `--import-cache type=registry,ref=$IMAGE:buildcache` and
  `--export-cache type=registry,ref=$IMAGE:buildcache,mode=min,image-manifest=true,oci-mediatypes=true,ignore-error=true`.
  `mode=min` is the Q1 assumption: put a comment above the flags saying why, and what
  `mode=max` would add and leak. `image-manifest=true` is there because Forgejo's registry
  stores the cache as an ordinary OCI image; if the platform docs say otherwise, follow them.
  A missing cache on the first build only warns; `ignore-error=true` keeps a failed export
  from failing the build.
- The credentials the step already writes to `$RUNNER_TEMP/docker/config.json` cover the
  cache push; add no secret. The retag path and "Refuse to overwrite an existing tag" do not
  change. `buildcache` never matches the `sha-<7>`, `ctx-<key>` or `v<semver>` patterns those
  steps check; add a test that says so.
- Update the comment block at the top of build.yml: the cache, its tag, that the build still
  works with no cache, and that `buildcache` is not a deployable tag.
- Tests in tests/test_image.py (BuildWorkflow): the build step imports and exports
  `$IMAGE:buildcache`, the export is `mode=min` and has `ignore-error=true`, no other tag is
  used as a cache ref, and `buildcache` does not match deploy/channel.py's TAG pattern.

## Stage 4: The release poll and the deploy/lab move go to the light lane
verify: python3 -m unittest discover -s tests -t .

- `.forgejo/workflows/release.yml` job `promote` and `.forgejo/workflows/build.yml` job
  `move-lab`: `runs-on: ${{ vars.LIGHT_RUNNER || 'ubuntu-latest' }}`. Nothing else in those
  jobs needs to change if the light image has what they use. Check every step against the
  light lane's job image (read it in homelab-gitops docs/ci-efficiency.md, or
  apps/services/forgejo-runner/light-configmap.yaml on origin/main; the platform plan says the
  Harbor-proxied node:22-bookworm image): git, curl, awk, tr, base64, standard-library
  python3 and `actions/checkout@v4`. If one is missing, install nothing; add a guard step that
  fails with a clear message instead, and say in PROGRESS.md what is missing.
- The light lane's job cap is 0.5 CPU and 512 MB. Nothing in these jobs comes close; say so in
  a comment above each `runs-on`, with what the job does and why it may run there.
- Leave build-and-push-buildkit, test, and tenant-lint on `ubuntu-latest`.
- The poll's 60 x 30 s stays. `timeout-minutes: 40` from Stage 1 stays.
- Tests in tests/test_image.py:
  - change `BuildWorkflow.test_every_job_on_a_k3s2_runner_pod` and
    `ReleaseWorkflow.test_on_a_k3s2_runner_pod` on purpose: build-and-push-buildkit stays on
    `docker` or `ubuntu-latest` (buildkitd admits only k3s2 runner pods); move-lab and promote
    use exactly `${{ vars.LIGHT_RUNNER || 'ubuntu-latest' }}`;
  - no workflow uses a bare `runs-on: light`;
  - every job using `LIGHT_RUNNER` has `timeout-minutes` and no step that runs `buildctl`,
    `docker`, `unittest`, `pip install`, `npm` or `go`.

## Stage 5: Retire the GitHub mirror build, bring the docs up to date, open the draft PR
verify: python3 -m unittest discover -s tests -t .

- Delete `.github/workflows/build.yml`. Keep `.github/` in .dockerignore and in
  deploy/channel.py's NOT_INPUTS (harmless, and a later file there must still not change the
  image key). Keep the Dockerfile's SOURCE_BASE ARG and the GitHub auth form; rewrite the
  comments above the clone stages so they say the GitHub path is a hand-run break-glass build
  (with a GitHub token holding Contents: read on tether, herd and homelab-gitops), not a
  workflow.
- tests/test_image.py: remove the GitHubBuildWorkflow class and GH_WORKFLOW, keep IMAGE only
  if something else uses it, update the module docstring (no GHCR build), and add a test that
  .github/workflows/ holds no workflow file. Keep SourceClone.
- README.md: the image line (no GHCR), §Bumping, §Tests, and §Actions secrets (GHCR_TOKEN is
  no longer used anywhere in this repository). Add a short "CI" section: which workflow runs
  on which event, that tests run once per event, the timeouts, the registry cache and its
  `mode=min` reason, the light lane through `LIGHT_RUNNER`, and a link to homelab-gitops
  docs/ci-efficiency.md. deploy/README.md §Release flow and §Checks: the new triggers and the
  light lane. Change nothing else under deploy/.
- Push the branch and open a draft PR against main
  (`fj pr create --base main --head chore/ci-efficiency "WIP: ci: tests once per push, timeouts, cheaper image builds, light lane"`
  with a body file), then `fj pr edit <n> labels --add review-me`. Never merge. The PR
  description says:
  - what changes at merge: PR checks run once, every job has a timeout, the next main build
    uses the reordered Dockerfile and the cache (the first one is cold and fills the cache),
    no GHCR image is built any more;
  - that the Dockerfile change is proven only by that first main build, and what to watch:
    build-and-push-buildkit green, `agentbox:buildcache` present in the registry, then a
    tetherd pin bump whose build log shows the npm install step CACHED;
  - that move-lab and promote stay on full runner pods until the user sets the repository
    variable `LIGHT_RUNNER=light` (the platform cut-over runbook);
  - the Stage 1 baseline numbers, and the #341 finding;
  - Q1 to Q4 with what was assumed, and the cleanup left to the user: the GHCR package, the
    GitHub secrets SOURCE_READ_TOKEN and GHCR_TOKEN, and the homelab-gitops docs that still
    name ghcr.io/lordmuffin/agentbox (docs/architecture.md, docs/plans/flux-app-repo-ownership.md,
    docs/tether-proxy.md), which this plan does not edit.
