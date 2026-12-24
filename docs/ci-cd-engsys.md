# How engsys follows the CI/CD guidance

Status: proposed. This page records how engsys, a public repository, follows the [CI/CD guidance](ci-cd.md). Nothing here is built yet unless it says so. [Changes from today](#changes-from-today) lists the order of work.

## Jobs

engsys has two workflows that run checks. Each starts with its own guard job.

| Job | Lane | Workflow and events | Runner |
| --- | --- | --- | --- |
| `Route (data)` | Control | `data-checks.yml`: `pull_request_target` | GitHub-hosted |
| `Lint`, `Format`, `Static analysis`, `Dependency audit`, `Secret scan` | Data-only | `data-checks.yml` | Host pool |
| `Data-only gate` | Control | `data-checks.yml` | GitHub-hosted |
| `Route (code)` | Control | `ci.yml`: `pull_request`, `push` to `main`, weekly `schedule`, `workflow_dispatch` on `main` | GitHub-hosted |
| `Lint`, `Format`, `Static analysis`, `Dependency audit`, `Secret scan` | Data checks on `main` | `ci.yml`, on `push`, `schedule`, and `workflow_dispatch` only | Host pool |
| `Type check` | Code | `ci.yml` | VM pool |
| `Config template` | Code | `ci.yml` | VM pool |
| `Unit tests` | Code | `ci.yml` | VM pool |
| `Coverage` | Report reader | `ci.yml` | GitHub-hosted |
| `Mutation plan` | Control | `ci.yml` | GitHub-hosted |
| `Mutation tests` | Code | `ci.yml`, one job per planned group of shards | VM pool |
| `Mutation score` | Report reader | `ci.yml` | GitHub-hosted |
| `CI gate` | Control | `ci.yml` | GitHub-hosted |

During a [fallback](ci-cd.md#fallback), every job that would use the host pool or the VM pool runs on GitHub-hosted runners instead.

On a pull request, the static checks run in `data-checks.yml`, on the host pool, without executing anything from the pull request. On `main`, `ci.yml` runs the same checks as ordinary jobs on the host pool, because they read the files without executing them. Every job that executes engsys's code runs on the VM pool, on every event, `main` included. These `main` jobs install their tools the way the data-only lane does, from `ci/checks/uv.lock`, so no build backend or project code runs on the host. The check names are the same in both workflows, but only the gates are required.

`Type check` runs mypy, whose configuration can load plugins that run code, so it is a code-lane job. `Config template` runs engsys's own configuration validator, so it is too.

`Unit tests` has two named steps: the tests under coverage, and `Coverage ≥ 90%`, so a failed coverage check shows apart from failed tests. That step only catches mistakes, because the pull request's code ran in the same job. `Coverage` re-checks the uploaded report on a GitHub-hosted runner with `main`'s threshold, and `CI gate` relies on it. `Mutation plan` is its own job on a GitHub-hosted runner, which never runs engsys's code: it runs `main`'s planner over the pull request's files as data and outputs the list of mutation jobs.

The weekly `schedule` run rescans dependencies and secrets against the latest advisories, and scores mutation over the whole package. It never deploys. The monitor alerts when the last successful scheduled run is older than two weeks, because GitHub disables schedules in inactive public repositories.

## The data-only lane

`data-checks.yml` meets the [data-only rules](ci-cd.md#data-only-lane) this way:

1. **Workflow.** It runs only on `pull_request_target`, so GitHub loads it from `main`. Its concurrency group is the pull request's number, and a new push cancels the older run.
2. **Tools.** Each job checks out `main` into `trusted/` at the workflow's commit, with `persist-credentials: false`, and installs the tools there from their own hash-pinned lockfile, `ci/checks/uv.lock`, without installing engsys. That lockfile is a restricted path, so a code owner approved every tool that executes on the host. Ordinary dependency updates to the project's `uv.lock` need no person. No job runs `uv`, a script, or an action from the pull request's files.
3. **Settings.**
   - `ruff check` and `ruff format --check` use `--config trusted/pyproject.toml` and `--no-respect-gitignore`, so the pull request's settings and ignore files are not read.
   - `bandit` uses `-c trusted/pyproject.toml`.
   - `gitleaks` uses `trusted/.gitleaks.toml`, `main`'s ignore file, and `--redact`.
   - The dependency audit parses `subject/uv.lock` as data with a reader from `trusted/`. The reader fails on any package whose source is not the registry, writes a hashed requirements list, and passes it to `pip-audit --disable-pip --require-hashes`. Nothing from the lockfile is installed.

   A step lists the inline suppressions the pull request adds, such as `# noqa` and `# nosec`, for the automated reviewer, which escalates any it cannot justify.
4. **Inert files.** A script from `trusted/` fetches the pull request's head commit into a fresh repository, with `GIT_CONFIG_NOSYSTEM=1` and `GIT_CONFIG_GLOBAL=/dev/null`. It lists the tree with `git ls-tree -r` and fails if any entry has mode `120000`, a symbolic link, or `160000`, a submodule. It then writes the regular files into `subject/` from Git objects, without filters, text conversion, or LFS, and checks `subject/` for links again. `Secret scan` reads the commits from the merge base to the head from the same repository, so a secret added and removed within the pull request is still found.
5. **Authority.** The workflow sets `permissions: {}`. Jobs that fetch grant themselves `contents: read`. No job has a secret or an environment.
6. **Runner state.** Job processes cannot read the listener's registration or credentials. Each job gets a fresh home and temporary directory, and the runner's tool cache is off.
7. **Gate.** `Data-only gate` checks the five lane jobs and is required on `main`.
8. **Policy.** An Actions policy on the repository targets `.github/workflows/data-checks.yml` only and allows `pull_request_target`.

## Routing

The guard is a standalone script, `ci/route.py`, that uses only the standard library. On a pull request each guard checks out `main` into `trusted/` and runs `python3 -I trusted/ci/route.py`. Event fields reach it through `env:`. It is engsys Python, so it has the same unit tests, coverage, and mutation gates as the rest. It reads these Actions variables:

| Variable | Use |
| --- | --- |
| `ENGSYS_RUNNER_LABEL`, `ENGSYS_GITHUB_RUNNER_GROUP` | The host pool |
| `ENGSYS_VM_LABEL`, `ENGSYS_VM_RUNNER_GROUP` | The VM pool |
| `ENGSYS_HOSTED_LABEL` | The exact GitHub-hosted image, the same release as the VM image |
| `ENGSYS_FALLBACK` | Set and deleted by the monitor; absent means no fallback |
| `ENGSYS_FALLBACK_FORCE` | Set by an operator to force a fallback; absent means none |
| `ENGSYS_MUTATION_SHARDS_PER_JOB`, `ENGSYS_HOSTED_MUTATION_SHARDS_PER_JOB`, `ENGSYS_MUTATION_MAX_JOBS`, `ENGSYS_MUTATION_MIN_MUTANTS_PER_SHARD` | The mutation layout |

The values of the labels, groups, and mutation settings are deployment settings. They live in the repository's Actions variables and the private deployment inventory, not on this page.

The host pool's runner group lists two workflows exactly: `data-checks.yml` and `ci.yml`, each at `refs/heads/main`. A pull request's `ci.yml` runs from a merge ref and never matches. Neither workflow is reusable, and each host-pool job fails at once on an event its workflow does not allow. The VM pool's group allows engsys and its other enrolled repositories, with all workflows.

## Review and rulesets

engsys follows the guidance's [oversight model](ci-cd.md#human-oversight).

**Restricted paths**, listed in `CODEOWNERS` and owned by the maintainers:
- `.github/**` and `ci/**`, including the routing guard and the data-only lane's scripts;
- `ci/checks/uv.lock`, the trusted tools' lockfile;
- `ci/gates.toml`, the gate settings: the thresholds and check configuration, moved out of `pyproject.toml`;
- the code that computes coverage and mutation results;
- the promotion and deployment code: `install/propose_gates.py`, `install/deploy.py`, `install/deploy_apply.py`, and `install/install_deploy.py`;
- the automated reviewer's own rules.

These are restricted because engsys is public: a malicious change to a workflow or CI script would run in trusted jobs after merge, on the host pool or with the promotion App's authority. The rest of `install/` and `src/` goes to the automated reviewer alone. A person still approves it at release.

| Branch | Requires |
| --- | --- |
| `main` | A pull request; `reviewer approved`, from the reviewer's App only; code owner review; `Data-only gate`; `CI gate`; the threshold check; one approval; stale approvals dismissed and the most recent push approved; review dismissal limited to the maintainers and the reviewer's App |
| `prod` | A pull request from `main`; the maintainers as required reviewers for every file; stale approvals dismissed and the most recent push approved (today `prod` has the first, not the second); `engsys / verified main commit` from the promotion App; merge commits only |

Both block direct pushes, force pushes, and deletion. The `main` row is *proposed, pending the pilot*: engsys pilots this approval model itself, beside another repository, and the row is settled once both pass the tests in step 9.

The automated reviewer approves every pull request to `main`. A code owner is added for a restricted path, and a person for an escalation, never instead of the reviewer. It escalates every pull request from a fork.

`CI gate` runs always and expects `success` from each job: on a pull request, `Type check`, `Config template`, `Unit tests`, `Coverage`, `Mutation plan`, every planned `Mutation tests` job, and `Mutation score`. A skipped or missing job fails it; mutation jobs are skipped only when `Mutation plan` found no mutants. On `push`, `schedule`, and `workflow_dispatch`, it also expects the five static checks.

A pull request can edit `ci.yml`, including `CI gate`, and could add a job with a gate's name. `ci.yml` is a restricted path, so a code owner approves every such change. For `prod`, the control is the promotion App's check: it verifies the latest `push` run of `ci.yml` for the exact commit, its workflow file, attempt, and every expected job, and only the App can post it. Approving the `prod` pull request is the only human approval in a release: each host then pulls `prod` and installs it.

## Mutation

The [mutation contract](mutation.md) sets the scope of each event and its rules for widening scope, for example when tests, the lockfile, or configuration change. `Mutation plan` runs the planner from `trusted/`, `main`'s code, and divides the mutants into shards and the shards into jobs by the [guidance's arithmetic](ci-cd.md#mutation). `Mutation score` runs its checker from `trusted/` on a GitHub-hosted runner. It verifies that every planned mutant has exactly one result, from this run and attempt, and scores by the contract.

The tests that produce the results run the pull request's code, so the score gates merging only. Promotion relies on the score from the `push` run on `main`, after review.

## Fallback

engsys is public, so the [fallback](ci-cd.md#fallback) applies. engsys builds [the monitor](ci-cd.md#the-monitor) as a shared component, `install/monitor.py`, with its own installer, `install/install_monitor.py`, tests, and gates. It runs on the monitoring host, on hardware separate from the runners. Its [settings](configuration.md#fallback-monitor) start with `ENGSYS_MONITOR_ACT=false`, which only reports, so its decisions can be checked before it acts.

As a repository the monitor covers, engsys provides what the guidance lists. Its restartable check workflows are `ci.yml` and `data-checks.yml`. engsys also holds the canary workflow, `canary.yml`, which runs on `workflow_dispatch` only, takes the pool to test as an input, and checks out nothing.

## Promotion and deployment

engsys promotes `main` to `prod` and deploys by pull, as the [deployment contract](deployment.md) describes. A root timer on each host fetches `prod` with a read-only App token, checks that it moved forward, and installs each component. No CI runner holds a deployment credential, so engsys has no deployment exception.

## Repository setup

| Item | engsys |
| --- | --- |
| Actions variables | As in [Routing](#routing) |
| Runner groups | A VM pool group in engsys's organization, public repositories allowed; the existing host pool group, restricted to the two workflows on `main` |
| VM pool enrollment | engsys added to the VM pool's settings as `organization/name` |
| Apps | The VM registrar, installed on engsys's organization; the promotion App; the deployment App, contents read on engsys only; the monitor App |
| Rulesets | As in [Review and rulesets](#review-and-rulesets) |
| Code owners | The restricted paths in [Review and rulesets](#review-and-rulesets) |
| Actions settings | Fork approval for all external contributors; the data-only lane's Actions policy; no secrets or write tokens for fork workflows |
| Secrets | None in CI. The promotion App's key stays with its operator, and the deployment and monitor keys stay on their hosts. |

## Exceptions

| Exception | Reason | Replacement control |
| --- | --- | --- |
| Host runner listeners are updated by hand, not by pull deployment | The [deployment contract](deployment.md) does not yet deploy them | Step 12 of the changes below adds them to pull deployment |

## Changes from today

Today, pull requests run unit tests, coverage, and mutation on GitHub-hosted runners, and pushes to `main` run every check on the host runners, including the ones that execute engsys's code. Those move to the VM pool. Every required check stays green through the change, so new checks run beside the old ones before any ruleset changes. In order:

1. *Done:* merge the multi-organization VM pool (#38) and drop the `Promotion source` workflow (#37).
2. Set up the organization: install the VM registrar App, create the VM pool's runner group, enroll engsys in the VM pool, and set the new Actions variables.
3. Make the host runner's registration and credentials unreadable by job processes, and prove it with a test job.
4. Add `ci/route.py` with its tests (#40).
5. Move the trusted tools to `ci/checks/uv.lock` and the gate settings to `ci/gates.toml`, and add the threshold check.
6. Add `ci.yml` beside `pr-quality.yml` and `pilot-ci.yml`, with code-lane jobs on the VM pool and the planner and score checker from `trusted/`.
7. Add `data-checks.yml`, its fetch script and lockfile reader, and the Actions policy. Test it with a pull request from a fork, including a symbolic link, a submodule, a hostile `.gitattributes`, and a non-registry lockfile entry.
8. Update the promotion App's verifier to check `ci.yml`'s `push` run. In the same pull request, update the [deployment contract](deployment.md), the [VM runner contract](vm-runners.md), the [technical design](technical-design.md), and the [architecture](architecture.md).
9. Add the automated reviewer, meeting the [guidance's conditions](ci-cd.md#human-oversight), and its App-posted `reviewer approved` check. Test the check before relying on it:
   - it fails on a new push;
   - it fails on a missing or incomplete review;
   - an escalation stays blocked after the review request is removed;
   - a fork pull request is escalated;
   - a workflow job with the same name does not satisfy the ruleset.

   Until then, engsys has no automated reviewer. The maintainer review practice in the [repository guidance](../AGENTS.md), with an independent model as the reviewer, informs a person's decision, but it is ad hoc: it posts no check, does not run on every pull request, and leaves no fixed record. The person's approval is the control, so every pull request waits for a person, who approves only after that review.
10. Narrow `CODEOWNERS` to the restricted paths. Switch the rulesets: on `main`, require `reviewer approved` from the reviewer's App, code owner review, and the new gates, and restrict review dismissal; on `prod`, add the maintainers as required reviewers for every file and require approval of the most recent push. Test a promotion that touches no restricted path and confirm that it waits for a maintainer. Only then remove the `*` entry.
11. Remove `pr-quality.yml` and `pilot-ci.yml`, then restrict the host pool's runner group to the two workflows.
12. Deploy the host runner listeners by pull, like the other components.
13. Add the monitor on the monitoring host.
