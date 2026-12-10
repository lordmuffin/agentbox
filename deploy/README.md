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
  k8s/base/          every namespaced object, no namespace
  k8s/components/    kubectl-readonly, alerts (k3s2 only); image-live, image-lab (the channel pins)
  k8s/agentbox/      k3s2, live channel
  k8s/agentbox-lab/  k3s2, lab channel: the same instance, the lab image
  k8s/agentbox-prod/ prod, live channel; values.yaml and egress.yaml hold every prod difference
  channel.py         the image input key and the pin, for the workflows
```

There is one agentbox per cluster, in namespace `agentbox`. On k3s2 the live and lab
overlays are the same instance with a different image, and both entries name their
Kustomization `agentbox`, so moving the k3s2 stub between channels changes a path and
prunes nothing.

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
