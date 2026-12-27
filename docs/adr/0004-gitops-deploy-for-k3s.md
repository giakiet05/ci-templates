# 4. GitOps image tag bumps for K3s and ArgoCD deploys

- Status: accepted
- Date: 2026-12-20

## Context

Workloads migrated from Coolify to a K3s cluster managed by ArgoCD (`automated.selfHeal: true`),
where `k3s-infra` stores plain Kubernetes YAML manifests under `apps/<project>/`.

`service.yml` only supported `deploy: coolify | none`. Deploying to K3s needed a strategy that:

- Works with ArgoCD `selfHeal: true` (mutating live cluster objects via `kubectl` gets reverted).
- Avoids exposing K3s API credentials, Tailscale access, or self-hosted runners to GitHub Actions.
- Works directly with plain YAML manifests without forcing a Kustomize/Helm migration or running an
  extra `argocd-image-updater` controller on a small homelab cluster.
- Preserves `deploy: coolify` in case Coolify is used again in the future.

## Decision

- Add `deploy: gitops` alongside `coolify` and `none` in `.github/workflows/service.yml`, backed by
  a new composite action `actions/deploy-gitops`.
- On a `v*` release tag (after `promote` tags all service images to `:vX.Y.Z`), `deploy-gitops`
  checks out `gitops-repo` (using `secrets.GITOPS_TOKEN` scoped to `contents: write`), replaces the
  tag on every `image:` line under `gitops-path` whose repository matches `needs.resolve.outputs.all`,
  commits `chore(deploy): bump <app> to <version>`, and pushes with `git pull --rebase` retry.
- Manifest edits use stdlib-only line-based matching rather than YAML re-serialization so comments,
  key ordering, and multi-document formatting stay intact. Non-matching images (e.g. `busybox`) are
  untouched; zero matches fail the job fast.
- The same step sets every `APP_VERSION:` entry under `gitops-path` (normally one ConfigMap key that
  the services read) to the release version, so the version an app displays follows its tag. Repos
  without that entry are unaffected.
- Keep `deploy: coolify` and `actions/deploy-coolify` intact.

## Consequences

- `k3s-infra` remains the single source of truth: every release is one atomic commit (even for
  monorepos with many services), and rollbacks are a plain `git revert`.
- GitHub Actions runs entirely on `ubuntu-latest` with no cluster network access; ArgoCD pulls the
  new commit and reconciles K3s.
- Each release adds one bot commit to `gitops-repo`. When the number of services grows, callers can
  point `gitops-repo` at a dedicated deployments repository without changing `ci-templates`.
- The CI job finishes when the GitOps commit is pushed, not when Kubernetes Pods become Ready;
  rollout health is observed in ArgoCD and Grafana.
