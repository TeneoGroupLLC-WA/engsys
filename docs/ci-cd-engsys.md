# How engsys follows the CI/CD guidance

Status: proposed. This page records how engsys, a public repository, follows the [CI/CD guidance](ci-cd.md). Nothing here is built yet unless it says so. [Changes from today](#changes-from-today) lists the order of work.

## Jobs

engsys has two workflows that run a pull request's checks, `PR file checks` (`data-checks.yml`) and `Tests and quality` (`ci.yml`). Each starts with its own guard job, `Choose runners`. A third, `Release check` (`promotion.yml`), runs on pull requests into `prod`, starts the release's full run, and checks again when `main`'s CI is rerun or finishes, and a fourth, `Runner pool test` (`canary.yml`), runs a trivial job on one pool.

| Job | Lane | Workflow and events | Runner |
| --- | --- | --- | --- |
| `Choose runners` | Control | `data-checks.yml`: `pull_request_target` | GitHub-hosted |
| `Lint (Ruff)`, `Format (Ruff)`, `Security lint (Bandit)`, `Dependency vulnerabilities (pip-audit)`, `Secret scan (Gitleaks)` | Data-only | `data-checks.yml` | Host pool |
| `Threshold changes` | Control | `data-checks.yml` | GitHub-hosted |
| `File checks gate` | Control | `data-checks.yml` | GitHub-hosted |
| `Choose runners` | Control | `ci.yml`: `pull_request`, `push` to `main`, weekly `schedule`, and `workflow_dispatch` on `main` | GitHub-hosted |
| `Lint (Ruff)`, `Format (Ruff)`, `Security lint (Bandit)`, `Dependency vulnerabilities (pip-audit)`, `Secret scan (Gitleaks)` | Data checks on `main` | `ci.yml`, on `push`, `schedule`, and `workflow_dispatch` on `main` only | Host pool |
| `Type check (mypy)` | Code | `ci.yml` | VM pool |
| `Example configuration check` | Code | `ci.yml` | VM pool |
| `Unit tests` | Code | `ci.yml` | VM pool |
| `Coverage threshold` | Report reader | `ci.yml` | GitHub-hosted |
| `Mutation test plan` | Control | `ci.yml`, on every event but a `push` | GitHub-hosted |
| `Mutation tests (part n)` | Code | `ci.yml`, one job per planned group of shards | VM pool |
| `Mutation score threshold` | Report reader | `ci.yml`, on every event but a `push` | GitHub-hosted |
| `Mutation regression` | Report reader | `ci.yml`, on `workflow_dispatch` only | GitHub-hosted |
| `Tests and quality gate` | Control | `ci.yml` | GitHub-hosted |
| `Start the full mutation run` | Control, holds the promotion App's key | `promotion.yml`: `pull_request_target` into `prod`, when it opens, reopens, or its head changes | GitHub-hosted |
| `Make sure that main's CI passed` | Control, holds the promotion App's key | `promotion.yml`: `pull_request_target` into `prod`, and `workflow_run` when a rerun of `main`'s `ci.yml` push or manual run starts or such a run finishes | GitHub-hosted |
| `Refuse a fork's release` | Control | `promotion.yml`, for a fork's pull request only | GitHub-hosted |

The runners above are for engsys's own pull requests, from its own branches, and for `main`. Every job of a pull request from a fork runs on GitHub-hosted runners instead, so outsiders' pull requests cannot take the pools' capacity ([decision 7](architecture.md#decision-7--run-outsiders-pull-requests-on-github-hosted-runners)). During a [fallback](ci-cd.md#fallback), every job that would use the host pool or the VM pool runs on GitHub-hosted runners too.

On engsys's own pull request, the static checks run in `data-checks.yml`, on the host pool, without executing anything from the pull request. On `main`, `ci.yml` runs the same checks as ordinary jobs on the host pool, because they read the files without executing them. Every job that executes engsys's code runs on the VM pool, on every event, `main` included. These `main` jobs install their tools the way the data-only lane does, from `ci/checks/uv.lock`, so no build backend or project code runs on the host. The check names are the same in both workflows, but only the gates are required.

`Type check (mypy)` runs mypy, whose configuration can load plugins that run code, so it is a code-lane job. `Example configuration check` runs engsys's own configuration validator, so it is too.

`Unit tests` runs the tests under coverage and uploads the report. It does not check the threshold, so a coverage shortfall never hides behind a failed `Unit tests` job. `Coverage threshold` checks the uploaded report on a GitHub-hosted runner with `main`'s threshold, and `Tests and quality gate` relies on it. So a failed `Unit tests` means a test failed or its report could not be made or uploaded, and its log says which. A failed `Coverage threshold` means the threshold was not met, the report was missing, old or unreadable, or its own setup failed, and its log says which. `Coverage threshold` runs whatever `Unit tests` concluded, so both results show. Only a failed `Choose runners` or a cancelled run skips it. A run is cancelled when a newer push to the same pull request supersedes it, or when someone cancels it. `Tests and quality gate` then fails. It accepts only the report that `Unit tests` made for the same run and commit, and fails, never skips, when that report is missing, old or unreadable, because GitHub counts a skipped required check as passed. A rerun of `Coverage threshold` alone reads the report from the attempt of `Unit tests` that made it. It never reruns the tests or runs the commit's code. Its job summary shows the total, the threshold, and the ten files with the most uncovered lines. `Mutation test plan` is its own job on a GitHub-hosted runner, which never runs engsys's code: it runs `main`'s planner over the pull request's files as data and outputs the list of mutation jobs.

The weekly `schedule` run rescans dependencies and secrets against the latest advisories, and scores mutation over the whole package. It does not run `Mutation regression`, and it never deploys. The monitor alerts when the last successful scheduled run is older than two weeks, because GitHub disables schedules in inactive public repositories.

## The data-only lane

`data-checks.yml` meets the [data-only rules](ci-cd.md#data-only-lane) this way:

1. **Workflow.** It runs only on `pull_request_target`, so GitHub loads it from `main`. Its concurrency group is the pull request's number, and a new push cancels the older run.
2. **Tools.** Each job checks out `main` into `trusted/` at the workflow's commit, with `persist-credentials: false`, and installs the tools there from their own hash-pinned lockfile, `ci/checks/uv.lock`, without installing engsys. That lockfile is a restricted path, so a code owner approved every tool that executes on the host. Ordinary dependency updates to the project's `uv.lock` need no person. No job runs `uv`, a script, or an action from the pull request's files.
3. **Settings.**
   - `ruff check` and `ruff format --check` use `--config trusted/ci/ruff.toml`, `--no-cache`, and `--no-respect-gitignore`, so the pull request's settings and ignore files are not read.
   - `bandit` uses `--ini trusted/ci/bandit.ini`, so no `.bandit` file in the pull request is read. Its report template prints each finding's file, line, test ID, and severity, never the message or the source line, since some messages quote a literal from the source. Its warnings can quote a comment, so the lane prints only how many warning lines it wrote. The log does not copy the pull request's text.
   - `gitleaks` uses its built-in rules from a policy the job writes, an empty ignore path, `--ignore-gitleaks-allow`, and `--redact=100`, so the pull request's settings, ignore file, and allow comments are not used. `trusted/ci/install_gitleaks.py` provides the pinned release on any runner: it downloads the release and checks the same SHA-256 that the runner installer pins before reading it. It never uses a `gitleaks` found on `PATH`, since nothing proves that copy is the pinned release.
   - `Dependency vulnerabilities (pip-audit)` parses `subject/uv.lock` as data with `trusted/ci/lock_audit.py`. The reader fails on any package whose source is not the public registry, writes each pinned version with its hashes, and passes the list to `pip-audit --disable-pip --require-hashes --no-deps`, which looks the versions up without resolving or installing anything.

   The engsys checks run from `trusted/ci/data_lane.py`, with the tools' directory, the trusted tree, and `subject/` as arguments. A step in `Lint (Ruff)`, `trusted/ci/suppressions.py`, lists each inline suppression the pull request adds, such as `# noqa` and `# nosec`, by file, line, and kind, never the line's text. The list is for the reviewer, who sees each suppression that the pull request adds.
4. **Inert files.** A script from `trusted/` fetches the pull request's head commit into a fresh repository, with `GIT_CONFIG_NOSYSTEM=1` and `GIT_CONFIG_GLOBAL=/dev/null`. It lists the tree with `git ls-tree -r -l` and fails if any entry has mode `120000`, a symbolic link, or `160000`, a submodule, or if the files' total size exceeds its limit, before it reads any file. It then writes the regular files into `subject/` from Git objects, without filters, text conversion, or LFS, and checks `subject/` for links again; on any failure it removes `subject/`. The fetch itself is bounded only by the job's timeout and the runner's disk, as for any checkout. `Secret scan (Gitleaks)` scans the files, then the commits from the merge base to the head in the same repository, including each merge's changes, so a secret added and removed within the pull request is still found. It runs both scans and fails if either finds anything.
5. **Authority.** The workflow sets `permissions: {}`. Jobs that fetch grant themselves `contents: read`. No job has a secret or an environment.
6. **Runner state.** Job processes cannot read the listener's registration or credentials. Today's host runner installation still lets them, until step 3 below closes that. Meanwhile the host pool reads only pull requests from a branch of engsys itself, which needs write access, because a fork's pull request runs on GitHub-hosted runners ([decision 7](architecture.md#decision-7--run-outsiders-pull-requests-on-github-hosted-runners)). Each job gets a fresh home and temporary directory, and the runner's tool cache is off.
7. **Gate.** `File checks gate` runs `trusted/ci/gate.py`, which requires `success` from every job the gate needs: the routing job, the five lane jobs, and `Threshold changes`. It is required on `main`. `Threshold changes`, a GitHub-hosted job, compares the pull request's `ci/gates.toml` with `main`'s and fails if a threshold is lowered or removed, unless a maintainer listed in `ENGSYS_THRESHOLD_APPROVERS` has approved the current head. A maintainer who approves after it failed re-runs it. It also fails, with no approval able to clear it, if `main`'s file is missing or either file holds a value that is not a whole percentage from 1 to 100.
8. **Policy.** An Actions policy on the repository targets `.github/workflows/data-checks.yml` and `.github/workflows/promotion.yml` only, by exact path, and allows `pull_request_target` and `workflow_run`. `data-checks.yml` has no `workflow_run` trigger, so allowing that event changes nothing for it.

## Routing

The guard is a standalone script, `ci/route.py`, that uses only the standard library. On a pull request each guard checks out `main` into `trusted/` and runs `python3 -I trusted/ci/route.py`. Event fields reach it through `env:`. It is engsys Python, so it has the same unit tests, coverage, and mutation gates as the rest. It reads these Actions variables:

| Variable | Use |
| --- | --- |
| `ENGSYS_RUNNER_LABEL`, `ENGSYS_GITHUB_RUNNER_GROUP` | The host pool |
| `ENGSYS_VM_LABEL`, `ENGSYS_VM_RUNNER_GROUP` | The VM pool |
| `ENGSYS_HOSTED_LABEL` | The exact GitHub-hosted image, the same release as the VM image. It must be x86-64 Linux, the platform of the pinned Gitleaks build |
| `ENGSYS_FALLBACK` | Set and deleted by the monitor; absent means no fallback |
| `ENGSYS_FALLBACK_FORCE` | Set by an operator to force a fallback; absent means none |
| `ENGSYS_MUTATION_SHARDS_PER_JOB`, `ENGSYS_HOSTED_MUTATION_SHARDS_PER_JOB`, `ENGSYS_MUTATION_MAX_JOBS`, `ENGSYS_MUTATION_MIN_MUTANTS_PER_SHARD` | The mutation layout |
| `ENGSYS_THRESHOLD_APPROVERS` | Maintainer logins whose approval of the current head clears `Threshold changes`, comma-separated |

The values of the labels, groups, and mutation settings are deployment settings. They live in the repository's Actions variables and the private deployment inventory, not on this page.

The host pool's runner group lists three workflows exactly: `data-checks.yml`, `ci.yml`, and `canary.yml`, each at `refs/heads/main`. A pull request's `ci.yml` runs from a merge ref and never matches. Neither workflow is reusable, and each host-pool job fails at once on an event its workflow does not allow. The VM pool's group allows engsys and its other enrolled repositories, with all workflows.

## Review and rulesets

engsys follows the guidance's [oversight model](ci-cd.md#human-oversight).

**Restricted paths**, listed in `CODEOWNERS` and owned by the maintainers:
- `.github/**` and `ci/**`, including the routing guard and the data-only lane's scripts;
- `ci/checks/uv.lock`, the trusted tools' lockfile;
- `ci/gates.toml`, the gate settings: the thresholds and check configuration, moved out of `pyproject.toml`;
- the code that computes coverage and mutation results;
- the promotion and deployment code: `install/propose_gates.py`, `install/deploy.py`, `install/deploy_apply.py`, and `install/install_deploy.py`.

These are restricted because engsys is public: a malicious change to a workflow or CI script would run in trusted jobs after merge, on the host pool or with the promotion App's authority. A change to the rest of `install/` and `src/` needs one maintainer's approval, and a person still approves it at release.

| Branch | Requires |
| --- | --- |
| `main` | A pull request; code owner review; `File checks gate`; `Tests and quality gate`; the threshold check; one approval; stale approvals dismissed and the most recent push approved; review dismissal limited to the maintainers |
| `prod` | A pull request from `main`; the maintainers as required reviewers for every file; stale approvals dismissed and the most recent push approved (today `prod` has the first, not the second); `engsys / main CI verified` from the promotion App; merge commits only |

Both block direct pushes, force pushes, and deletion. The `main` row is *proposed* until the tests in step 10 pass.

A maintainer approves every pull request to `main`, and a code owner approves each change to a restricted path. This setup does not include an automated reviewer. A reviewer is a layer that a repository can add on top, and the [CI/CD guidance](ci-cd.md#human-oversight) gives the rules that it must then meet.

`Tests and quality gate` runs always and calls `trusted/ci/gate.py`, which expects `success` from every job the gate needs: on a pull request, `Type check (mypy)`, `Example configuration check`, `Unit tests`, `Coverage threshold`, `Mutation test plan`, every planned `Mutation tests` job, and `Mutation score threshold`. A skipped or missing job fails it unless the run names it as allowed to skip: the static checks on a pull request, every mutation job on a `push`, `Mutation tests` when `Mutation test plan` found no mutants, and `Mutation regression` on every event but `workflow_dispatch`. A job added to the workflow is required as soon as the gate needs it. On `push`, `schedule`, and `workflow_dispatch`, it also expects the five static checks. For every event except a pull request, `Choose runners` fails a run that does not start from `main`. It checks this before it checks anything out, because such a run would take its trusted code from the wrong commit. A manual run uses the workflow file of the branch it starts from, so the check holds only where that branch's `ci.yml` has it. The host pool's runner group admits workflows only at `refs/heads/main`, so another branch's workflow never reaches the host pool. It can reach the VM pool, as a pull request's jobs do, where each job gets its own VM.

A pull request can edit `ci.yml`, including `Tests and quality gate`, and could add a job with a gate's name. `ci.yml` is a restricted path, so a code owner approves every such change. For `prod`, the control is the promotion App's check, `engsys / main CI verified`. `promotion.yml` posts it, on a GitHub-hosted runner, for every pull request into `prod`. GitHub runs `main`'s copy of that workflow on `pull_request_target`, even for a pull request into `prod`, so a pull request cannot change it, and the job runs nothing from the pull request. Its script, `ci/verify_promotion.py`, makes sure that the pull request's head is `main`'s current tip from a branch of engsys, that the latest `push` run of `ci.yml` on `main` for that exact commit finished with success on its latest attempt, and that every job of that attempt succeeded, each expected job included. Only a mutation job may be skipped, when the plan has no mutants. Any other result, or an error, posts a failing check. The check belongs to the commit, so a later rerun of `main`'s CI must reach it too: the workflow also runs on `workflow_run`, when a rerun of `main`'s `ci.yml` push run starts and when such a run finishes, and verifies that run's commit again. GitHub sends no `requested` event for a rerun, so the rerun's start is its `in_progress` event. Between the request and that event, which is usually seconds, the earlier result stays. While a rerun runs, its latest attempt has not finished, so the check fails, and when it finishes, the check follows its result. On these events a success is posted only while an open pull request from `main` into `prod` has that commit as its head, so a commit that no release names never gets a success. A failure is always posted. That job runs only for `main`'s own push runs of `ci.yml`, from `main`'s copy of the workflow, and runs nothing from a pull request. The concurrency group is the commit only for events that can verify it, so a fork's pull request at the same commit cannot cancel a verification. The `prod` pull request runs no other check, because `main`'s push run already ran the full set on the same commit. Only the App can post the check. A fork's pull request into `prod` gets no check: the job that holds the App's key never runs for a fork, and a separate job without the key fails it. Approving the `prod` pull request is the only human approval in a release: each host then pulls `prod` and installs it.

## Mutation

The [mutation contract](mutation.md) sets the scope of each event and its rules for widening scope, for example when a `conftest.py`, the lockfile, or configuration changes. `Mutation test plan` runs the planner from `trusted/`, `main`'s code, and divides the mutants into shards and the shards into jobs by the [guidance's arithmetic](ci-cd.md#mutation). It chooses the scope from the event: the changed functions of a pull request's merge commit against its first parent, and the whole package on `schedule` and `workflow_dispatch`. A `push` to `main` runs no mutation. On a pull request it also checks that the merge commit's second parent is the event's head and that its first parent contains the event's base. It outputs the job list and uploads the plan.

`Choose runners` pins one commit of `main` for the run, and every GitHub-hosted job checks out that commit, so the planner and the score checker use the same code and settings even if `main` moves. A rerun keeps the pin and the plan: artifacts are named by the plan's attempt, and the score checker accepts a plan from an earlier attempt of the same run.

Each `Mutation tests` job runs its share of the shards with `engsys mutation-job`, each shard in its own workspace, and uploads one report. A job refuses to run if its Python minor version or mutation engine version differs from the plan's. `Mutation score threshold` runs `engsys mutation-merge` from `trusted/` on a GitHub-hosted runner. It rebuilds the plan from the commit, checks that it matches the uploaded one, verifies that every planned mutant has exactly one result, and scores by the contract with the threshold in `main`'s `ci/gates.toml`. `Tests and quality gate` lets `Mutation tests` be skipped only when the plan has no jobs.

The tests that produce the results run the pull request's code, so the score gates merging only. Promotion relies on the release's full run instead, after review.

### The release's full run

When a release pull request from `main` into `prod` opens, reopens, or its head changes, `Start the full mutation run` starts a `workflow_dispatch` run of `ci.yml` on `main`, if the head is `main`'s tip and no such run exists for that commit. It uses the promotion App's token, because a run started with the job's own token might not start `promotion.yml` again when it finishes. To retry a failed full run, rerun it. The run scores the whole package, and `Mutation score threshold` uploads the report as `mutation-report-N` for 90 days, but only when the score passed.

`Mutation regression` then finds the last release: the second parent of `prod`'s tip, the `main` commit that the last release merged. It downloads that commit's full report from its own `workflow_dispatch` run and fails if a mutant that the last release killed now survives or has no test, in a function whose code, file structure, and `no mutate` lines are unchanged since then. A pull request scores only the functions that it changes, so this is where a weakened test of untouched code shows. Timeouts do not count.

The check fails closed. It fails when the last release has no full report: for the first release that it runs on, and when the last report expired after 90 days. It fails when the two reports used another Python or mutation engine version, because their mutants can differ. In each case a maintainer reads the run, and merges the release with the ruleset bypass if the failure is only the missing or incomparable report.

`engsys / main CI verified` requires both runs on the release's exact commit: the `push` run, whose mutation jobs are skipped, and the latest `workflow_dispatch` run, with every job present and successful, `Mutation regression` included.

**Toolchain updates use the bypass.** Because workers must run the plan's toolchain, and `main`'s planner makes the plan, a pull request that changes the Python minor version or the mutation engine's version fails `Mutation tests` until `main` has the same versions. That pull request is a planned break-glass case. Keep it to the version change alone, explain the bypass in its description and in a comment beside the changed pin, and merge it with the ruleset bypass after review. The next run on `main` plans and tests with the new toolchain. Workers never install a toolchain other than their own, and the gate never accepts a mismatch.

## Fallback

The [fallback](ci-cd.md#fallback) applies to engsys as to every covered repository, whatever its visibility. engsys builds [the monitor](ci-cd.md#the-monitor) as a shared component, `install/monitor.py`, with its own installer, `install/install_monitor.py`, tests, and gates. It runs on the monitoring host, on hardware separate from the runners. Its [settings](configuration.md#fallback-monitor) start with `ENGSYS_MONITOR_ACT=false`, which only reports, so its decisions can be checked before it acts.

As a repository the monitor covers, engsys provides what the guidance lists. Its restartable check workflows are `ci.yml` and `data-checks.yml`. engsys also holds the canary workflow, `canary.yml`, which runs on `workflow_dispatch` only, takes the pool to test as an input, and checks out nothing. It runs on the guard's `data-runner` for the host pool and its `privileged-runner` for the VM pool.

## Promotion and deployment

engsys promotes `main` to `prod` and deploys by pull, as the [deployment contract](deployment.md) describes. A root timer on each host fetches `prod` with a read-only App token, checks that it moved forward, and installs each component. No CI runner holds a deployment credential, so engsys has no deployment exception.

## Repository setup

| Item | engsys |
| --- | --- |
| Actions variables | As in [Routing](#routing) |
| Runner groups | A VM pool group in engsys's organization, public repositories allowed; the existing host pool group, restricted to `data-checks.yml`, `ci.yml`, and `canary.yml` on `main` |
| VM pool enrollment | engsys added to the VM pool's settings as `organization/name` |
| Apps | The VM registrar, installed on engsys's organization; the promotion App, with checks read and write, actions read and write, contents read, and pull requests read, on engsys only. It needs actions write to start the release's full run; the deployment App, contents read on engsys only; the monitor App |
| Rulesets | As in [Review and rulesets](#review-and-rulesets) |
| Code owners | The restricted paths in [Review and rulesets](#review-and-rulesets) |
| Actions settings | Fork approval for all external contributors; the data-only lane's Actions policy; no secrets or write tokens for fork workflows |
| Secrets | One: the promotion App's key, as `PROMOTION_APP_KEY` in the `promotion` environment, limited to `main`. `promotion.yml` reads it, with the variable `PROMOTION_APP_ID`, to get a token that can only write checks, and in `Start the full mutation run` a token that can only start workflow runs. GitHub runs the default branch's copy of a `pull_request_target` or `workflow_run` workflow, even for a pull request into `prod`, and the run's ref is `main`, so the environment must allow `main`. Any workflow that runs on `main` could then use the environment if it named it. Only `promotion.yml` names it, and a change to any workflow needs a code owner's approval before it reaches `main`. A pull request's own workflow runs on its merge ref, which the environment refuses. This is the recorded exception that the [CI/CD guidance](ci-cd.md) requires for a secret in a `pull_request_target` job. The deployment and monitor keys stay on their hosts. |

## Exceptions

None. Every host component, the host runner listeners included, is deployed by pull.

## Changes from today

Today, pull requests run unit tests, coverage, and mutation on GitHub-hosted runners, and pushes to `main` run every check on the host runners, including the ones that execute engsys's code. Those move to the VM pool. Every required check stays green through the change, so new checks run beside the old ones before any ruleset changes. In order:

1. *Done:* merge the multi-organization VM pool (#38) and drop the `Promotion source` workflow (#37).
2. Set up the organization: install the VM registrar App, create the VM pool's runner group, enroll engsys in the VM pool, and set the new Actions variables.
3. Make the host runner's registration and credentials unusable by job processes, and prove it with a test job. Planned as single-use host runners (#115), after step 11. Until then only writers' pull requests reach the host pool, because forks' pull requests run on GitHub-hosted runners ([decision 7](architecture.md#decision-7--run-outsiders-pull-requests-on-github-hosted-runners)).
4. *Done:* add `ci/route.py` with its tests (#40).
5. Move the trusted tools to `ci/checks/uv.lock` and the gate settings to `ci/gates.toml`. Add the threshold check, the data-only lane's scripts, the gate script, and the planner and score commands. The existing workflows check this change, because the new ones need these commands on `main` first.
6. Add `ci.yml` beside `pr-quality.yml` and `pilot-ci.yml`, on `pull_request` only, with code-lane jobs on the VM pool and the planner and score checker from `trusted/`. Add `canary.yml`. `pilot-ci.yml` still owns `push` to `main`, so no commit carries two checks with one name.
7. Add `data-checks.yml` and the Actions policy, and add `data-checks.yml` at `refs/heads/main` to the host pool's runner group if that group restricts workflows. Test it with a pull request from a branch of engsys, which runs on the host pool, and one from a fork, which runs on GitHub-hosted runners, including a symbolic link, a submodule, a hostile `.gitattributes`, and a non-registry lockfile entry.
8. Add `promotion.yml` and `ci/verify_promotion.py`, which check `ci.yml`'s `push` run, and turn them on in step 11's change window by setting the variable `ENGSYS_PROMOTION_VERIFIER` to `true`. Until then only `pilot-ci.yml` runs on `push`, so a verifier that expects `ci.yml` could verify no candidate. GitHub runs `main`'s copy of `promotion.yml`, so the workflow takes effect for every promotion once it merges into `main`, the first one included. The verifier reads the latest attempt's jobs only, so rerun all jobs of a failed `main` run, not only the failed ones. The check runs when the promotion pull request changes, when a rerun of `main`'s `ci.yml` push run starts, and when such a run finishes, so a check that ran before CI passed is replaced once CI finishes. After this merges, add `workflow_run` to the Actions policy's events, or GitHub blocks that trigger. In the same pull request, update the [deployment contract](deployment.md), the [VM runner contract](vm-runners.md), the [technical design](technical-design.md), and the [architecture](architecture.md).
9. This step is empty, so that the later step numbers stay the same. An automated reviewer is a layer on top of this setup, outside engsys, and its own project documents how to add it. Without one, every pull request waits for a maintainer. The maintainer review practice in the [repository guidance](../AGENTS.md), with an independent model as the reviewer, informs the maintainer's decision.
10. Narrow `CODEOWNERS` to the restricted paths. Switch the rulesets: on `main`, require code owner review and the new gates, and restrict review dismissal to the maintainers; on `prod`, add the maintainers as required reviewers for every file and require approval of the most recent push. Test a promotion that touches no restricted path and confirm that it waits for a maintainer. Only then remove the `*` entry.
11. In one pull request, remove `pr-quality.yml` and `pilot-ci.yml`, add `ci.yml`'s `push`, `schedule`, and `workflow_dispatch` triggers, and drop the gate script's old name `CI gate`. Before it merges, make sure that the host pool's runner group allows `ci.yml` at `refs/heads/main`, and remove `PR unit tests`, `PR coverage`, and `PR mutation score` from the `main` ruleset, because that pull request no longer runs them and `Tests and quality gate` already covers them. After it merges, set `ENGSYS_PROMOTION_VERIFIER` to `true`, and make sure that the first `push` run of `ci.yml` on `main` passes. Then switch the `prod` rulesets to require one check, `engsys / main CI verified` from the promotion App, in place of `engsys / verified main commit` and the pilot's `Unit tests`, `Coverage`, `Mutation tests`, and `CI gate`. Promote nothing between the merge and the switch. Then restrict the host pool's runner group to the three workflows. Add `OWNER/REPO:ci.yml` to the monitor's `ENGSYS_MONITOR_SCHEDULED`, so that the monitor alerts when the weekly run stops succeeding.
12. *Done:* deploy the host runner listeners by pull, like the other components. Each host's operator copies each registered listener's settings into the deploy settings folder, as the [deployment contract](deployment.md#deploy-the-engsys-host-services) describes.
13. Add the monitor on the monitoring host.
