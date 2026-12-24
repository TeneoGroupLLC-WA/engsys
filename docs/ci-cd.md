# CI/CD specification

Status: proposed. This page is the single contract for how engsys builds, tests, promotes, and deploys code. It applies to engsys itself and is the default for enrolled repositories. Where it changes an earlier contract, the [technical design](technical-design.md) and [architecture](architecture.md) are updated to match.

## The rule

**A job that runs code from the repository runs on a runner that is destroyed after the job, unless the repository is private and the code is reviewed.**

Running repository code includes more than tests. Building the package, `uv sync`, project scripts, test fixtures, and tool plugins that the repository's configuration names all run repository code. In practice, almost every CI job does. Only these steps read the repository purely as data:

- the secret scan, which reads files;
- a dependency audit that reads the lockfile without installing it;
- App actions that call the GitHub API, such as posting a check or opening a pull request.

Splitting jobs by step therefore gains little. Routing is decided by the repository's visibility and by whether the code has been reviewed.

## Runner classes

| Runner | Lifetime | Use it for |
| --- | --- | --- |
| GitHub-hosted | One job, then destroyed | Short control jobs that run before a VM exists or after the work ends: the routing guard and the final gate. Windows and macOS jobs. |
| VM pool | One job, then destroyed | Every Linux job of a public repository, on every event. Every pull request job of a private repository whose contributors are not all trusted. |
| Host pool | Persistent | Default-branch jobs of a private repository whose writers are all trusted. |

The VM pool serves any number of organizations from one host, with one shared memory budget and pressure limit. See the [VM runner contract](vm-runners.md).

## Routing

| Repository | Event | Runner |
| --- | --- | --- |
| Public | Pull request, push, manual dispatch | VM pool |
| Private, trusted writers | Push or manual dispatch on the protected default branch | Host pool |
| Private, trusted writers | Pull request from the same repository | Host pool only when a push ruleset protects the CI paths. Otherwise VM pool. |
| Any | Pull request from a fork | VM pool, after a maintainer approves the run |

A hosted guard job, `Deployed configuration`, picks the runner. It reads the repository's visibility and the Actions variables for the host and VM labels and groups. It fails closed: a missing or invalid setting fails the run, and no job falls back to another pool. The VM pool's runner group allows public repositories and all of their workflows. The host pool's group allows only the reviewed default-branch workflow, so a pull request that edits its own `runs-on` cannot reach a persistent runner.

Set the fork approval policy of every public repository to **Require approval for all external contributors**. An approved run starts on the VM pool with no further check, so read the pull request's workflow and build changes before approving.

## Pipelines

### Pull request

Runs on every pull request to the default branch, on GitHub's merge revision. Its jobs:

| Job | Runs | Gate |
| --- | --- | --- |
| `Deployed configuration` | Hosted | Picks the runner. |
| `Static checks` | VM | Lint, format, type check, config template, static analysis, dependency audit, and secret scan, as separate steps in one job. Every tool runs even after one fails, and the job fails if any did. |
| `Unit tests` | VM | Runs the tests once under coverage, then checks the 90% coverage threshold in the same job. |
| `Mutation tests` | VM | Starts after `Unit tests` passes. Scores the functions the pull request changes against the 85% threshold. |
| `CI gate` | Hosted | Passes only when every job above passed. |

Require `CI gate` on the default branch. A pull request needs no other check, because the gate fails on any failed, skipped, cancelled, or missing job.

### Default branch

Runs after every push to the protected default branch, on the pushed commit. It has the same jobs as the pull request pipeline, so the first time a check runs on a change is never after it merged. Mutation scores the whole package rather than the changed functions.

### Promotion

Promotion moves a verified default-branch commit to the deployment branch. The [deployment contract](deployment.md) has the full rules. In short:

1. The default-branch pipeline passes on the commit, including `CI gate`.
2. The promotion App checks that the commit is the tip of the default branch and descends from the last promoted commit. It then posts the check `engsys / verified main commit` on it. Only the App can post that check.
3. The App opens a pull request from the default branch to the deployment branch.
4. A code owner approves and merges it with a merge commit.

The deployment branch requires the pull request, a code-owner approval, the default-branch pipeline's checks, and the App's check. No one bypasses these except an administrator in an emergency.

### Deployment

A root timer on each host fetches the deployment branch every five minutes with a read-only App token. It checks that the branch moved forward and that its tree matches the promoted commit, then installs each component and records the outcome. A failed install holds that release until the branch moves again. The [deployment contract](deployment.md) and [operations guide](operations.md) cover rollback, holds, and metrics.

## Job rules

- Check out the exact commit under test, with `persist-credentials: false`. Grant `contents: read` and nothing more. Pin every third-party action by full commit SHA.
- Give pull request jobs no secrets. Jobs that hold deployment or release credentials never run on the VM pool or the host pool.
- On a VM, keep the number of jobs small. Each job boots its own VM, so a pipeline of many small jobs waits for many boots and fills the pool. Combine steps that share a setup into one job, and report each tool as its own step.
- Keep each job's `timeout-minutes` below the VM lifetime cap minus the VM idle time.
- Carry no cache between jobs of different trust levels. VM jobs start without a download cache.
- Name checks once and keep the names stable. A rename needs a coordinated change to the rulesets that require it.

## Changes from today

| Today | Change |
| --- | --- |
| engsys pull requests run on GitHub-hosted runners. Its default-branch jobs run on two persistent host runners, although engsys is public. | Route every engsys Linux job to the VM pool. Retire the two host runners once the VM pool has carried a week of engsys runs. |
| The VM pool served one organization. | It serves any number of organizations. This needs the registrar App installed in each organization, and the runner group created in each. |
| Pull requests run only unit tests, coverage, and mutation. | Pull requests run the same jobs as the default branch. |
| `Coverage` is a separate job that sets up a second runner to read the report from `Unit tests`. | Check coverage inside `Unit tests`. Remove `Coverage` and `PR coverage` from the rulesets that require them. |
| Seven static checks each run as their own job. | Run them as steps of one `Static checks` job. |
| Pull request and default-branch mutation both score the whole package. | Score changed functions on pull requests and the whole package on the default branch. |
| The `Promotion source` workflow used `pull_request_target`, which GitHub blocks on public repositories. | Removed. The App's check proves the promoted commit's origin. |

## Decisions for the product owner

1. **One `Static checks` job, or seven.** One job saves six VM boots per pipeline but shows a single check in the pull request. The failing tool appears in the job's steps and summary. Recommended: one job.
2. **Mutation scope on pull requests.** Changed functions are fast. Mutants that a change makes newly surviving outside its changed functions are caught only after merge, by the default-branch run, before promotion. Recommended: changed functions.
3. **VM pool size.** Two VMs are shared with other organizations' jobs. A pipeline needs two VMs at its widest point. Raise the cap once the memory telemetry supports it.
