# Build and release guidance

How work should move from a feature branch, through review and merge, into a dispatched release that publishes Docker images and pins the action definitions to their digests.

> **Releasing now?** Use the [release runbook](#release-runbook) on `main`.
> One dispatch prepares the images and waits. An AI-Platform Admin must run the command in the
> **prepare** summary **before** approving `release-promotion`. Do not rerun a legacy workflow.

## Contents

- [Recommended strategy](#recommended-strategy)
- [Required GitHub settings](#required-github-settings)
- [Delivery flow](#delivery-flow)
- [Pull requests](#pull-requests)
- [Merging](#merging)
- [The Release workflow](#the-release-workflow)
- [How and when to version](#how-and-when-to-version)
- [Release runbook](#release-runbook)
- [Tag semantics and consumer guidance](#tag-semantics-and-consumer-guidance)
- [Failure response](#failure-response)
- [Known gaps and recommended hardening](#known-gaps-and-recommended-hardening)
- [Evidence and scope](#evidence-and-scope)

## Recommended strategy

**Use a mainline workflow with a dispatched release.** Branch from `main`, open a PR back to `main`, run the relevant tests and both Docker builds before merge, merge only reviewed green work, then run the `Release` workflow manually. Merging does not start a release.

One dispatch coordinates three steps: the runner prepares a pinned release branch, an authorized
maintainer publishes the Git tags and GitHub Release, and the approved job promotes the same
image digests in GHCR. The runner never writes Git tags. A consumer pinned to a release tag
pulls a fixed image instead of building a Dockerfile at job start.

| Status | Guidance |
| --- | --- |
| ✅ Use now | Short-lived branch → PR to `main` → validated merge → `Release` workflow dispatch. |
| ⚠️ Know this | The release commit lives only on `release/<version>` and is never merged back, so `main` always carries `image: Dockerfile`. |
| ❌ Do not do | Do not pre-create a release branch, tag or GitHub Release. Never disable tag rules or reuse an exact version to retry. |

## Required GitHub settings

Maintain these **Active** [tag rulesets](https://github.com/equinor/ai-platform-actions/settings/rules).
Evaluate only records violations. Matching rules apply together; the team exception on creation
does not allow a published exact tag to be overwritten.

| Target | Restriction | Always allow |
| --- | --- | --- |
| `v*` | Restrict creations | AI-Platform Admins only |
| `v*` | Restrict deletions | Nobody |
| `v1` | Restrict updates and block force pushes | AI-Platform Admins only |
| `v*` excluding **only** `v1` | Restrict updates and deletions, block force pushes | Nobody |

Before introducing another major, cover its specific alias (for example `v2`) with the team-only
promotion rule **before** excluding it from immutability. Do not exclude `v1.*`.

Under **Settings > Environments**, configure `release-promotion` for the selected **branch** `main`
only, with AI-Platform Admins (`ai-platform-admins`) as required reviewer. Disable administrator
bypass and allow self-review so the dispatching maintainer can approve after publishing.
Check this configuration before the first dispatch; just naming an environment does not set up approval.

`prepare` needs `contents: write` for the release branch and `packages: write` for candidate images.
`promote` needs `contents: read` and `packages: write`. Give the repository Actions write access to
both GHCR packages. Neither `GITHUB_TOKEN` nor environment approval grants the runner the maintainer's
team membership. No personal token, bot exemption or new GitHub App is needed.

## Delivery flow

| Stage | Step | What happens |
| --- | --- | --- |
| 01 | Branch | Start from current `main`. Keep scope reviewable and commits understandable. |
| 02 | PR | Target `main`. Document what, why, compatibility, and validation. |
| 03 | Merge | Merge reviewed, tested work. Nothing is built or published. |
| 04 | Dispatch | Run the `Release` workflow with a version and a source ref. |
| 05 | Prepare | The runner builds candidates and pushes `release/<version>` with both action definitions pinned. |
| 06 | Publish | An AI-Platform Admin runs the helper locally to create the exact tag, publish the release and promote the eligible Git major. |
| 07 | Approve | The reviewer approves `release-promotion`. The runner verifies Git publication before copying and verifying image tags. |

> **Trigger boundary**
> Start one `workflow_dispatch` per release. Do not start another dispatch while one is waiting for approval.

## Pull requests

**Recommended:** use short-lived branches from `main`.

### Start and push a branch

```powershell
git fetch origin
git switch main
git pull --ff-only
git switch -c feature/<short-description>

# Make the change, then validate it.
git status --short
git add <intentional-paths>
git commit -m "Describe the behavior change"
git push --set-upstream origin HEAD
```

### Validation before requesting review

No checked-in PR workflow runs these tests, and neither does the release workflow. The author must run the suites relevant to the changed action and report the result in the PR. This is the only point in the delivery flow where the test suites are guaranteed to run at all.

```powershell
Push-Location inner-loop
uv sync --locked
uv run --with pytest pytest -q
Pop-Location

Push-Location outer-loop
uv sync
uv run --with pytest pytest -q
Pop-Location

docker build --tag aip-inner-loop:pr ./inner-loop
docker build --tag aip-outer-loop:pr ./outer-loop
```

### Create the PR

Target `main`. A useful PR body has four parts: what changed, why it changed, a concise change list, and exact validation evidence. Use a body file for multiline text.

```powershell
$Body = Join-Path $env:TEMP "ai-platform-actions-pr.md"
@'
## What
One-sentence outcome.

## Why
Problem and motivation.

## Changes
- Important implementation change
- Compatibility or documentation change

## Validation
- `...`: passed
- Docker builds: passed
'@ | Set-Content -Path $Body

gh pr create --base main --title "<clear title>" --body-file $Body
gh pr checks --watch
```

### PR checklist

- [ ] Branch was created from current `main`.
- [ ] Relevant Python tests pass locally.
- [ ] Changed Docker contexts build successfully.
- [ ] Action metadata, entrypoints, and Typer signatures remain synchronized.
- [ ] README and examples reflect public behavior.
- [ ] PR explains compatibility and release impact.

## Merging

Follow the active `Protect main` ruleset. Recent repository history uses merge commits.

**Recommended:** continue with merge commits until the team explicitly chooses a different history policy. This preserves PR boundaries and matches recent history. Do not mix methods casually within one release.

### Merge gate

1. At least one human has reviewed changes that affect runtime or release behavior.
2. CodeQL is green.
3. The PR reports local Python tests and Docker builds.
4. The branch is up to date enough that the tested result represents the merge result.
5. Breaking changes and release-version implications are called out.

### After merge

A merge updates source on `main`. It does not build or push images and does not change GHCR image tags; only a `Release` workflow dispatch does. Delete the feature branch manually because automatic deletion is disabled.

```powershell
git switch main
git pull --ff-only
git branch -d feature/<short-description>
git push origin --delete feature/<short-description>
```

## The Release workflow

The [Release workflow](../.github/workflows/release.yaml) serializes runs, including the wait for approval.
It uses the [release script](../.github/scripts/release.py) for checks shared with the
[maintainer helper](../.github/scripts/publish-release.ps1).

### Inputs

| Input | Required | Default | Meaning |
| --- | --- | --- | --- |
| `version` | yes | — | Unused `vMAJOR.MINOR.PATCH` or prerelease, for example `v1.8.0-rc1`. |
| `source-ref` | yes | `main` | `main` at dispatch, a merged branch name, or the full tested commit SHA reachable from `main`. |
| `update-major-tag` | no | `true` | Promote the Git major and eligible image aliases. `false` opts out of **all** rolling channels, including GitHub Latest. |

### Step order and what each step commits you to

1. `prepare` validates the version and source, checks remote refs, GitHub Releases and exact image tags,
   and builds both candidates under `candidate-<source SHA>-<run ID>`. It pins the action definitions,
   pushes the release branch and uploads a `release-record` artifact. No Git tag or stable image alias moves.
2. The maintainer helper checks the run, branch tip, source parent, two pin-only changes and image digests.
   It creates the annotated exact tag, publishes with `--verify-tag` and updates the eligible annotated Git
   major using a lease on its previous remote tag object. It does not use or rewrite local tags.
3. The approved job checks the publication and Git targets again, then copies both exact image tags
   from the pinned digests. Only after both match does it update eligible floating image tags.
   The job summary records the checked refs and digests.

Runner is `ubuntu-latest` and no platform list is configured, so images are single-platform `linux/amd64`.

### Image tags produced

The namespace is `ghcr.io/equinor/ai-platform-actions`, and both loops always receive the same tag set.

| Version dispatched | Tags pushed for each loop |
| --- | --- |
| `v1.2.3` (newest stable overall) | `v1.2.3`, `v1`, `latest` |
| `v1.2.3` (newest in v1 with a newer major available) | `v1.2.3`, `v1` |
| `v1.2.3` with `update-major-tag=false` | `v1.2.3` only |
| `v1.2.3-rc1` | `v1.2.3-rc1` only |

### What does not publish anything

- Pushing a feature branch, or opening or updating a PR.
- Merging a PR into `main`.
- Creating a Git tag or GitHub Release outside the helper does not run a build or promote images.

### Digest pinning

[`.github/scripts/pin_action_image.py`](../.github/scripts/pin_action_image.py) rewrites the `runs.image` line of an action definition on the release branch only.

```yaml
# on main
runs:
  using: docker
  image: Dockerfile

# on release/v1.1.2
runs:
  using: docker
  image: docker://ghcr.io/equinor/ai-platform-actions/inner-loop@sha256:<digest>
```

The script rejects any reference that is not `ghcr.io/<path>@sha256:<64 hex>`, and rejects any file whose `runs.image` is not currently exactly `Dockerfile`. Together these guards mean a release cannot pin to a mutable tag and cannot re-pin an already pinned file.

> A candidate image can exist without a release. Git and GHCR are separate systems, not one
> transaction. If publication or approval is interrupted, use [Failure response](#failure-response).

## How and when to version

Use one repository-wide semantic version because one dispatch builds, tags, and releases both loops together. The workflow enforces `vMAJOR.MINOR.PATCH` with an optional prerelease suffix and fails before any build if the string does not match.

| Change | Version | Examples in this repository |
| --- | --- | --- |
| Patch | `v1.1.1` → `v1.1.2` | Bug fix, dependency/security update, documentation correction with no contract change. |
| Minor | `v1.1.1` → `v1.2.0` | New backward-compatible verb/subject, new optional input, or new output. |
| Major | `v1.1.1` → `v2.0.0` | Removed or renamed input, changed requiredness, incompatible output, or changed command semantics. |

### Prereleases

Dispatch a version such as `v1.2.0-rc1`. The workflow pushes only that exact image tag, marks the GitHub Release as a prerelease, and skips the major-tag move. `latest` and `v1` are left untouched, so a prerelease is safe to publish while stable consumers sit on floating tags.

### Release when

- The intended set of changes is already merged into `main`.
- The exact `source-ref` has passed the relevant tests and both Docker builds. **The release workflow runs no tests**; validation is entirely the operator's responsibility.
- Public action-contract changes are documented.
- The version number is unused. For an interrupted preparation, resume the original run instead.
- Someone is available to watch the run and respond to a mid-run failure.

### Do not release merely because

- A PR was merged. Accumulate compatible changes if there is no delivery need.
- A version number was reserved. Versions should identify validated source, not planned work.
- One loop passed while the other loop is unverified. One dispatch publishes both.

## Release runbook

Use **PowerShell 7.3+** in the repository root with Git, Python 3.11+, `uv`, Docker Buildx and
GitHub CLI. An AI-Platform Admin with repository write access must be available. Verify the signed-in
account, [repository settings](#required-github-settings) and that there is no other release in progress.

```powershell
gh api user --jq .login
docker buildx version
gh run list --workflow release.yaml --limit 3
```

### 1. Choose the SemVer increment

Review changes since the latest release.

```powershell
git fetch --no-tags origin main
$Previous = gh release view --json tagName --jq .tagName
git fetch --no-tags origin "refs/tags/$Previous"
$PreviousSource = git rev-parse 'FETCH_HEAD^{commit}^'
git log --first-parent "$PreviousSource..origin/main"
git diff --stat "$PreviousSource..origin/main"
```

This compares the parent of the previous pinning commit with `main`. Use the previous stable tag
of the target major instead for a backport. Do not rely on a locally cached `v1`.

### 2. Validate the source ref locally

The release workflow runs no tests. Validate the exact commit you are about to release.

```powershell
git switch main
git pull --ff-only
git status --short
$Source = git rev-parse HEAD

Push-Location inner-loop
uv sync --locked
uv run --with pytest pytest -q
Pop-Location

Push-Location outer-loop
uv sync
uv run --with pytest pytest -q
Pop-Location

docker build --tag aip-inner-loop:candidate ./inner-loop
docker build --tag aip-outer-loop:candidate ./outer-loop
```

The working tree should be clean and both suites green before you continue.

### 3. Confirm the release refs are free

The workflow checks this as well, but checking first avoids burning a run.

```powershell
$Version = Read-Host 'Enter an unused version (for example v1.8.0)'
git ls-remote --tags origin "refs/tags/$Version"
git ls-remote --heads origin "refs/heads/release/$Version"
```

Both commands must succeed and print nothing. If either ref exists, stop and check
[Failure response](#failure-response). Do not reuse the abandoned `v1.6.0` images or branch.

### 4. Dispatch the Release workflow

```powershell
gh workflow run release.yaml `
  --repo equinor/ai-platform-actions `
  --ref main `
  --raw-field "version=$Version" `
  --raw-field "source-ref=$Source" `
  --raw-field update-major-tag=true
```

Always select **main** in the workflow branch selector, even if releasing an earlier merged commit.
Use `--raw-field update-major-tag=false` when the release must not become the head of its major line.
Prereleases skip all aliases automatically.

### 5. Publish as a team member, then approve

```powershell
gh run list --workflow release.yaml --limit 5
$RunId = Read-Host 'Enter the run ID for this version'
gh run view $RunId --web
```

Wait for **prepare** to succeed. **Waiting for approval is expected. Do not approve yet.**
In the run summary, compare the version and source SHA with `$Version` and `$Source`.
Check the pinned commit, digests and intended aliases. From a trusted, current `main` checkout,
run the command shown in that summary as a member of `ai-platform-admins`:

```powershell
pwsh -File .github\scripts\publish-release.ps1 -RunId $RunId -Version $Version
if ($LASTEXITCODE -ne 0) { throw 'Publication did not finish. Do not approve.' }
```

The helper uses your signed-in `gh` account, not `github-actions[bot]`. It downloads only the
release record; it does not execute code from the artifact. After it confirms publication,
choose **Review deployments > release-promotion > Approve and deploy** on the **same run**.

```powershell
gh run watch $RunId --exit-status
```

### 6. Verify the published result

```powershell
$Major = $Version.Split('.')[0]
gh release view $Version
git ls-remote origin "refs/heads/release/$Version" "refs/tags/$Version^{}" "refs/tags/$Major^{}"
git fetch --no-tags origin "refs/tags/$Version"
foreach ($Loop in 'inner-loop','outer-loop') {
  git show "FETCH_HEAD:${Loop}/action.yaml" | Select-String 'image:'
  docker buildx imagetools inspect "ghcr.io/equinor/ai-platform-actions/${Loop}:$Version" |
    Select-String '^Digest:'
}
```

Compare each action pin with its top-level image digest. The branch and peeled exact tag (`^{}`)
must match. Compare the peeled major only when promoted. Check the summary for the corresponding
image aliases. Annotated tag object IDs themselves differ even when they point to the same commit.

### 7. Replace the generated release notes

The helper publishes `--generate-notes` output starting from the preceding stable version. Review it
and add user-visible changes, breaking changes, migration steps and the validation performed in step 2.

```powershell
gh release edit $Version --repo equinor/ai-platform-actions --notes-file release-notes.md
```

### 8. Smoke-test a consumer pin

Run a real workflow against `equinor/ai-platform-actions/inner-loop@$Version` and confirm the job pulls the pinned image instead of building a Dockerfile. That step log is the proof that pinning took effect.

## Tag semantics and consumer guidance

| Reference | Moves when | Recommended use |
| --- | --- | --- |
| `v1.2.3` Git tag | Created once by the helper on the `release/v1.2.3` commit. The no-exception ruleset prevents updates and deletion. | Preferred source pin. `uses: equinor/ai-platform-actions/inner-loop@v1.2.3` loads a digest-pinned image. |
| `v1` Git tag | Moved by the maintainer after publishing an eligible stable release. | Rolling major source channel. |
| `release/v1.2.3` branch | Created once, never updated, never merged into `main`. | Audit trail for exactly what a release contained. Do not branch feature work from it. |
| `main` source ref | Every merge or push. `runs.image` is `Dockerfile` here. | Development only. Every consuming job rebuilds the image. |
| `v1.2.3` image tag | The promotion job rejects conflicting digests. Git rules do not protect GHCR tags. | Direct GHCR consumers should pin a digest. |
| `v1` image tag | Promoted after the matching Git major and both exact images are verified. | Rolling major compatibility channel. |
| `latest` image tag | Promoted only for the newest eligible stable release across all majors. | Development only; avoid for controlled production rollouts. |

> **Git tags and image tags move at different times**
> The Git major moves before approval. Its action definitions already point to available digests.
> Direct image aliases catch up after approval. Verify both systems if promotion is interrupted.

### Recommended consumer pins

| Consumer | Production preference | Development preference |
| --- | --- | --- |
| GitHub Action source | Exact release tag, for example `@v1.1.1`. It resolves to a digest-pinned image and skips the Docker build entirely. A full commit SHA on the release branch is equivalent. | `@main` when deliberately testing unreleased behavior; expect a Docker build in every job. |
| Direct GHCR image | Digest, then exact release tag. | `v1` or `latest` when automatic updates are acceptable. |

> **Older releases are not pinned**
> Only releases cut by the current workflow carry digest-pinned action definitions. Before relying on a pin, confirm it: `git show <tag>:inner-loop/action.yaml | Select-String "image:"` should print a `docker://...@sha256:` reference, not `Dockerfile`.

## Failure response

### PR checks fail

1. Do not merge.
2. Reproduce locally where possible.
3. Push a focused fix to the same branch.
4. Update the PR validation record and wait for checks.

### The release run failed

Inspect the run, remote Git refs, GitHub release and GHCR digests before acting. A failed job
does **not** roll back earlier steps. Keep the same run ID, version and source for a retry.

| Failed at | What already exists | Recovery |
| --- | --- | --- |
| Invalid version or source | No new publication. | Correct the inputs. If the version is taken, locate the existing run rather than re-cutting the version. |
| Build or pin | Candidate images may exist. | Re-run the failed job for transient errors. No rolling tags should have moved. |
| Branch pushed but record upload failed | Pinned branch and candidates. | Re-run the failed job in the **same run**. It verifies the matching preparation and skips builds. |
| Helper: `GH013` creating the tag | The branch and images can exist even though the tag was rejected. | Verify `gh api user --jq .login`, team membership and the creation rule. Run the helper as the authorized user, not in Actions. |
| Helper: exact tag exists, release missing | The exact tag is permanent. | Re-run the helper. It checks the existing tag's commit before publishing. |
| Helper: major not moved | Release published, rolling Git tag stale. | Verify major rule coverage and check for a newer release. Re-run the helper only for the intended target. Never override a stale lease. |
| Approved too early | Promotion stops before writing image tags. | Complete the helper, then **Re-run failed jobs** and approve again. |
| Image copy interrupted | Some image tags may already match. | **Re-run failed jobs** and approve. Matching tags are skipped. If an exact digest conflicts, stop and investigate. |

If the record is missing, the run was cancelled, or the branch belongs to another run, stop and
reconcile the release with an administrator. A legacy **Create release branch and tag** failure
is not a preparation from the new workflow. Do not re-run that workflow or assume the branch is free.
Check for both exact and rolling GHCR tags; the old job pushed them before Git publication.

> ❌ **Do not delete a published exact tag in order to retry**
> Consumers may already resolve it, and the image under that version tag has already been pushed. Fix forward with a new patch version.

### Bad release was published

1. Mark the release status clearly in its notes.
2. Fix forward with a new patch version dispatched through the workflow.
3. Confirm the corrective release moved the `latest` and `v<major>` image tags and the `v<major>` Git tag.
4. Do not reuse an exact SemVer version for different content.

## Known gaps and recommended hardening

These are repository findings, not prerequisites for understanding the current flow. They are the highest-value improvements to make the documented strategy enforceable.

| Priority | Gap | Recommended change |
| --- | --- | --- |
| P0 | The release workflow checks ancestry but does not run the action suites. | Gate builds on both test suites or require a green check on the source ref. |
| P0 | A release spans Git, GitHub and GHCR. | Monitor waiting deployments and verify every final digest before announcing a release. |
| P0 | No pull-request workflow. `release.yaml` is the only workflow in the repository. | Add a PR workflow for inner tests, outer tests, and both Docker builds, and make it required. |
| P1 | Release commits and candidate tags accumulate. | Define a retention policy. Never remove a digest referenced by a published action. |
| P2 | Python package versions do not track releases. | Use the Git tag as the version of record for GitHub Actions. |

## Evidence and scope

GitHub settings change independently of this file. Re-check the active rulesets, environment
and GHCR permissions when changing release policy. Run the release tests with:

```powershell
python -m unittest discover -s .github\scripts -p test_release.py -v
```

- [Release workflow](../.github/workflows/release.yaml): dispatch inputs, permissions, validation, build order, pinning, tagging, and release publication.
- [Digest pinning script](../.github/scripts/pin_action_image.py): the reference format and the `Dockerfile`-only precondition.
- [Inner-loop action metadata](../inner-loop/action.yaml) and [outer-loop action metadata](../outer-loop/action.yaml): `runs.image` on `main`.
- [Inner-loop Dockerfile](../inner-loop/Dockerfile) and [outer-loop Dockerfile](../outer-loop/Dockerfile): image builds.
- [Ruleset layering](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/about-rulesets#about-rule-layering) and [deployment approvals](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/review-deployments).
- [CONTRIBUTING.md](../CONTRIBUTING.md): SemVer intent and general PR contribution guidance.
- [README.md](../README.md#branching-strategy): mainline branching and release strategy.
- [GitHub Releases](https://github.com/equinor/ai-platform-actions/releases): release tags, dates, and notes.
- [Release workflow runs](https://github.com/equinor/ai-platform-actions/actions/workflows/release.yaml): dispatch history and job summaries.

> **Scope limit**
> GHCR package metadata was not enumerated through the Packages API. The workflow definition establishes which tags a release attempts to publish; operators should still inspect GHCR after each release, especially after a failed run.
