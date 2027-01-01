# Set up the CI pipeline

This guide gives a recommended CI setup for a GitHub repository, with starter workflows in [examples/ci](examples/ci/). It follows the [CI/CD guidance](ci-cd.md), and [How engsys follows the CI/CD guidance](ci-cd-engsys.md) records engsys's own setup. The starter files use fictional names, such as `example-host-pool` and `example / main CI verified`. Replace each one with your own.

The starters are smaller than engsys's workflows. engsys does the same steps with tested Python scripts in `ci/`, and its workflows say where they are stricter.

## Use this guide with an agent

You can give this guide to a coding agent in another repository and ask it to set up the pipeline. The agent can write the files, open the pull requests, and check the results. Some steps change who can do what in GitHub or on a host, so a person must do them. Tell the agent to follow these rules:

1. Read this guide, the [CI/CD guidance](ci-cd.md), and the repository's existing workflows before it changes anything.
2. Ask the maintainer for each name it needs: the organization, the runner groups and labels, the Apps, the branches, and the maintainers. Never guess a name.
3. Make every change to the repository through a pull request. Never push to `main` or `prod`.
4. Give the maintainer each administrator step one at a time, with the exact page or command, and make sure that the step worked before it gives the next one. Administrator steps are the Apps, rulesets, Actions policies, runner groups, environments, and host settings.
5. Never ask the maintainer to paste a private key, a token, or a secret into the conversation. The maintainer puts each secret in GitHub or on the host directly.
6. Never give an App or a bot a bypass on a ruleset.
7. When a check fails, read its log and fix the cause. Do not remove the check or lower a threshold to make it pass.
8. Follow the [recommended test plan](ci-cd.md#test-plan-by-event): changed functions on a pull request, no mutation on a push to `main`, and the full suite on the release pull request's own commit. Tell the maintainer where the starter files differ from it.

## What the pipeline does

[The gates](gates.md) explains the whole design, each gate, and each check for a pull request, a push and a release. Read it first.

A change reaches production in two steps, and each step has its own checks:

1. A pull request into `main`. Two workflows test it. `PR file checks` reads the pull request's files without running them. `Tests and quality` runs the pull request's code and measures its tests. The `main` ruleset requires each workflow's gate, so a pull request merges only when both gates pass.
2. A pull request from `main` into `prod`, which is a release. The starter files run no tests on it, because `Tests and quality` already ran on `main` for the same commit, and `Release check` makes sure that this run passed and posts one check as an App. We recommend instead that the release pull request runs every check, mutation over all of the code included, on its own merge commit, and that `Release check` accepts only that run. The [test plan by event](ci-cd.md#test-plan-by-event) explains why. [#180](https://github.com/TeneoGroupLLC-WA/engsys/issues/180) changes the starter files to do this. The `prod` ruleset requires that check, and a maintainer approves the release.

## Job names and definitions

A check's full name in GitHub is the workflow's name and the job's name, for example `PR file checks / Lint (Ruff)`. A job's name says what it does, and the tool in parentheses says what does the work.

### Workflows

| Workflow | File | What it does |
| --- | --- | --- |
| `PR file checks` | `pr-file-checks.yml` | Reads a pull request's files with the default branch's tools and configuration, and never runs them. |
| `Tests and quality` | `tests-and-quality.yml` | Runs the code's tests and measures how good they are, on each pull request and on each push to `main`. |
| `Release check` | `release-check.yml` | Makes sure that `main`'s CI passed for the commit to release, before a release to `prod`. |
| `Runner pool test` | `runner-pool-test.yml` | Proves that one runner pool can take a job and finish it. |

### Jobs

| Job | Workflow | Runner | What it does |
| --- | --- | --- | --- |
| `Choose runners` | All | GitHub-hosted | Picks the runner for the other jobs. Your own pull requests use your pools, and an outsider's pull request uses GitHub's runners. |
| `Lint (Ruff)` | `PR file checks` | Host pool | Finds code that breaks the lint rules. |
| `Format (Ruff)` | `PR file checks` | Host pool | Finds code that is not in the standard format. |
| `Security lint (Bandit)` | `PR file checks` | Host pool | Finds code patterns that often cause security bugs. |
| `Dependency vulnerabilities (pip-audit)` | `PR file checks` | Host pool | Makes sure that no locked dependency has a known vulnerability. |
| `Secret scan (Gitleaks)` | `PR file checks` | Host pool | Finds passwords, keys, and tokens in the pull request's commits. |
| `Threshold changes` | `PR file checks` | GitHub-hosted | Fails if the pull request lowers a quality threshold without a maintainer's approval. |
| `File checks gate` | `PR file checks` | GitHub-hosted | Passes only if every job in `PR file checks` ran and passed. |
| `Type check (mypy)` | `Tests and quality` | VM pool | Finds type errors in the code. |
| `Example configuration check` | `Tests and quality` | VM pool | Makes sure that the committed example configuration is valid. engsys only. |
| `Unit tests` | `Tests and quality` | VM pool | Runs the tests and records which lines they ran. |
| `Coverage threshold` | `Tests and quality` | GitHub-hosted | Fails if the tests ran less than the threshold of lines, 90% in the starter. |
| `Mutation test plan` | `Tests and quality` | GitHub-hosted | Splits the mutation tests into parts. engsys only: the starter runs one part. |
| `Mutation tests (part n)` | `Tests and quality` | VM pool | Runs one part of the mutation tests. The starter's single job is `Mutation tests`. |
| `Mutation score threshold` | `Tests and quality` | GitHub-hosted | Fails if the tests caught less than the threshold of mutations, 85% in the starter. |
| `Tests and quality gate` | `Tests and quality` | GitHub-hosted | Passes only if every required job in `Tests and quality` ran and passed. |
| `Make sure that main's CI passed` | `Release check` | GitHub-hosted | Finds `main`'s `Tests and quality` run for the commit to release, and posts the release App's check. |
| `Refuse a fork's release` | `Release check` | GitHub-hosted | Fails a release from a fork, which can never get the release App's check. |
| `Runner pool test (pool)` | `Runner pool test` | The named pool | Runs one trivial job on the named pool. |

A mutation test changes the code on purpose, for example it turns a `<` into a `<=`, and then runs the tests. If a test fails, the tests caught the mutation. The mutation score is the share of mutations that the tests caught.

### Checks that Apps post

An App's check is not a workflow job. A program that holds the App's private key posts it, and GitHub records which App posted each check. A ruleset can require a check from one App only, so nothing else can post a check that counts, not even a workflow job with the same name.

| Check | App | What it means |
| --- | --- | --- |
| `example / main CI verified` | The release App | The commit to release is `main`'s tip, and `main`'s full CI run for that commit passed. |

## Runners

The pipeline uses three kinds of runner:

| Runner | What it is | What runs on it |
| --- | --- | --- |
| GitHub-hosted | GitHub's own runners. They are slower, and a private repository pays for their minutes. | Small jobs that hold a token or decide a merge, every report reader, and every job of an outsider's pull request. |
| Host pool | Your ordinary self-hosted runners, often called regular runners. Each one is a listener that stays up between jobs. | Jobs that only read files, for your own pull requests. |
| VM pool | Your self-hosted runners that start a fresh virtual machine for each job, and delete it after the job. | Jobs that run code, for your own pull requests and for `main`. |

The pools make your own work faster. An outsider's pull request always uses GitHub's runners, for two reasons. First, anyone can open many pull requests, and on your pools they could take all of the capacity. Second, a job on the host pool can read the runner's own credentials, because the runner stays up between jobs. So only people with write access, and their bots, may use the host pool.

`Choose runners` gives this result only if the pull request leaves the workflow alone. `PR file checks` always runs the default branch's copy, but `Tests and quality` runs the pull request's own copy, so a fork can edit `runs-on` to name one of your pools. Two settings stop that. The host pool's runner group accepts only the default branch's copy of a workflow, so an edited copy cannot use it. For the VM pool, GitHub holds every run of an outside contributor's pull request until a maintainer approves it, so a maintainer reads the fork's changes to `.github/` and `ci/` before any of its jobs start.

Some jobs always use GitHub's runners, even for your own work:

- A report reader, such as `Coverage threshold`, must not run where the pull request's code ran, because that code could change the machine.
- A job that holds a token, or that decides a merge, runs on a machine that no other job used.
- These jobs are small, and on the VM pool each would wait for a virtual machine to start.

If your pools stop working, set the variable `ENGSYS_FALLBACK_FORCE` to any value, and every job uses GitHub's runners. Delete the variable to use the pools again. engsys's [monitor](ci-cd.md#the-monitor) sets `ENGSYS_FALLBACK` on its own when a pool is down and deletes it when the pool recovers, and the starters read both. Run `Runner pool test` on a pool first, to make sure that it works. In a private repository, GitHub's runners use your account's included minutes, and minutes beyond them cost money.

### Choose where each job runs

The right pool depends on who can open a pull request and what the job does. The [routing rules](ci-cd.md#routing) give the full order. In short:

| Repository | Jobs that only read files | Jobs that run code | Jobs that need root, a container engine, or netlink |
| --- | --- | --- | --- |
| Public, private, or internal, in an organization | Host pool | VM pool | VM pool |
| Under a personal account | GitHub-hosted | GitHub-hosted | GitHub-hosted |

Every repository also runs these jobs on GitHub's runners: the control jobs (`Choose runners` and the gates), the report readers, the release check, Windows and macOS jobs, and every job of a pull request from a fork.

The reasons:

- In a public repository, anyone can open a pull request, so code from a pull request runs only where it cannot reach anything else. A VM is created for one job and deleted after it, so code that changes the machine cannot affect a later job.
- A private or internal repository follows the same rule. Only its writers can open a pull request, but a host runner stays up between jobs, so a job that runs code could leave something behind for the next one. One rule for every repository is also simpler to set up and review.
- A host runner stays up between jobs, so keep it for jobs that are small and quick, such as lint and format checks. Long jobs that use a lot of CPU or memory, such as mutation tests, belong on the VM pool, where the pressure limits below can hold them back.
- The VM pool registers its runners in an organization, so a repository under a personal account cannot use it. Such a repository runs on GitHub's runners.
- Never share one host runner account across organizations, and keep public and private repositories on separate listeners.

## Size the pools

Size each pool from measurements on the host that runs it. This guide assumes no size. Mutation tests are usually the largest jobs, so size the pools for them:

1. Run the full mutation tests once on the host, outside CI, with as many shards as the VM has virtual CPUs. A shard is one process that tests a batch of mutants, so it keeps about one CPU busy. More shards than CPUs make no job faster, but each extra shard uses more memory.
2. While it runs, record the peak memory of all its processes together. Use the proportional set size (`Pss` in `/proc/<pid>/smaps_rollup`), not the resident size. The shard processes are forked and share memory, so adding up their resident sizes counts the shared part more than once.
3. Measure on the same kind of CPU as the host, for example x86-64. The memory use of the same code can differ on another kind of CPU.
4. Set the VM memory to the measured peak plus room for the guest's own system and the runner, about 1 GB. A VM that runs out of memory kills a test process, and the job fails in a way that is hard to read.
5. Set the shards per job to the VM's virtual CPUs, and set the most mutation jobs per run. More jobs finish a large run sooner, but they hold more VMs, so other jobs wait longer.
6. Set the most VMs at once so that each VM's memory plus its overhead (`ENGSYS_VM_MEMORY_OVERHEAD_MIB`, for QEMU and the host kernel), times the number of VMs, plus the host's reserve, fits in the host's memory after its own services and runners. The VM controller refuses settings whose VMs and reserve do not fit in the host's total memory. On a reload, it keeps the last valid settings and reports the error.
7. Set the largest disk of each VM (`ENGSYS_VM_DISK_GIB`) so that this size times the number of VMs, plus the disk reserve (`ENGSYS_FREE_BYTES`), fits in the filesystem that holds the VM disks, which is the one with the VM image unless the `slots` folder next to the image is a mount of its own. Before each start, the VM pool counts every VM at its largest disk, even though a VM's disk grows only as its job writes. A disk size that is too large for the filesystem therefore stops the last VMs from ever starting. Measure how much a full mutation job writes, from the filesystem's free space while it runs, and choose a size several times larger. It cannot be smaller than the base image's disk. The VM controller refuses settings whose disks and reserve do not fit in the filesystem, as it does for memory.
8. Set the most host jobs at once, across all the host's listeners. engsys sets it with `ENGSYS_RUNNER_SLOTS` (see [Limit concurrent jobs across the host](installation.md#limit-concurrent-jobs-across-the-host)). When host jobs only read files, they usually finish in seconds, so this limit can be smaller than the VM limit, for example half of it. In a private or internal repository whose code jobs run on the host pool, size this limit from those jobs instead, as for the VMs.
9. Give each repository one host listener. A listener runs one job at a time, so the repository's file checks run one after another. They are small and usually finish before the VM jobs do. If a repository's file checks wait in the queue for long, add a second listener, as in [Give a repository more than one listener](installation.md#give-a-repository-more-than-one-listener). The host limit still caps the total across all listeners. Listeners do not scale on their own: the VM pool starts a runner for each waiting job, but a host listener is one runner that you register once.

engsys's VM pool starts a VM only for a waiting job. It starts one only if the host's free memory covers the new VM, room for each running VM to grow to its full size, and the reserve. Otherwise the job waits in the queue. A [pressure governor](vm-runners.md#pressure-governor) also lowers the number of VMs when the host is short of memory, and running VMs finish their jobs. So a limit that is too high, but still valid, makes jobs wait, and it does not make the host run out of memory.

Check the sizes again after a few weeks of real runs, from the queue times and the host's memory and CPU use.

### The recommended capacity model

These choices keep the setup simple and still protect the host:

- One limit for host jobs and one for VMs. engsys does not share one budget between the two pools. Host jobs are small, and the VM pool has its own memory checks and pressure limits, so two separate limits are enough.
- No limit per repository on the VM pool. All repositories share the VMs. The controller starts VMs for the oldest waiting jobs first, but GitHub decides which waiting job of an organization a new runner takes. A per-repository limit would need a separate VM runner group for each repository, because a VM's runner can take a job from any repository of its organization.
- Let one run's mutation tests use every VM. Mutation tests are the jobs that use the most CPU and memory for the longest time, and two repositories seldom run them at the same time. So set the most mutation jobs per run to the number of VMs, and a large run finishes sooner. While it runs, other VM jobs wait for a free VM.
- Shards per job equal to the VM's virtual CPUs, and VM memory from a measured run, as above.
- Keep the safe start rule and the pressure limits. A VM starts only if the host's free memory covers every running VM at its full size, so the host does not run out of memory when all VMs are busy at once. The cost is that a job may wait while memory is short.
- One host listener per repository, as above. Add a second only when that repository's file checks wait in the queue for long. To remove extra listeners, see [Retire a listener](installation.md#retire-a-listener).
- Mutation tests wait for the unit tests and the coverage threshold. A run that fails either one cannot pass, so its mutation jobs would only hold VMs that other jobs need. The wait adds about a minute to a passing run. The other checks still start at once, so a failing run still reports every independent result.

How the two pools scale:

| Pool | How it gets more runners | What limits it |
| --- | --- | --- |
| VM pool | The VM controller registers a single-use runner for each waiting job, starts a VM for it, and deletes both after the job. You never register VM runners by hand. GitHub's list of runners shows one VM runner for each VM that is starting, waiting for its job or running one. A VM that gets no job stops after its idle time. A registration that GitHub refused to remove stays listed until a later pass removes it. | The most VMs at once, the memory check before each start, and the pressure limits. |
| Host pool | It does not. Each listener is one runner that you register once, and it runs one job at a time. | The number of listeners, and the host's limit on jobs across all listeners. That limit only caps the total, and it never adds a runner. |

## Gates

Each workflow ends with one gate job, and the rulesets require only the gates. A gate passes only if every job that it covers ran and passed. A ruleset could require each check instead, but that has a gap: GitHub counts a skipped job as a passed required check. A job is skipped when a job that it needs fails, when a newer push cancels the run, or when its condition is false. A pull request can also add a false condition to a job in its own copy of `Tests and quality`. The gate counts every skip as a failure, so a job that did not run cannot pass.

GitHub cannot make one gate for two workflows, because a job can wait only for jobs in its own workflow. The two workflows cannot be one, because they need different events. `PR file checks` uses `pull_request_target`, so GitHub runs the default branch's copy of the file, and a pull request cannot change it. `Tests and quality` uses `pull_request`, so GitHub runs the pull request's copy, because it tests the pull request's code. So each workflow has its own gate, and the `main` ruleset requires both.

The `File checks gate` uses its own `needs` list, because a pull request cannot change that file. The `Tests and quality gate` reads its list of required jobs from the default branch's `ci/required-jobs.json`. If a pull request removes a job from its copy of the workflow, the gate fails, because the default branch's list still names that job. A job that the list does not name yet may pass too, so one pull request can add a job to the workflow, to its `needs`, and to the list.

A gate is pass or fail, so it does not show a slow decline, for example a mutation score that falls from release to release while it stays above the threshold. We recommend that you also record each gate's result and each job's time as [gate metrics](ci-cd.md#gate-metrics), and watch them on a dashboard. To keep a higher bar, raise a threshold in a pull request when the score leaves room. Do not block a release on a comparison with the last one.

## Run the full mutation tests every week

Mutation tests on every pull request can take long. A faster plan tests only what changed, and adds one full run each week:

| Event | What the mutation tests cover |
| --- | --- |
| A pull request into `main` | The functions that the pull request changes, and never more than the diff. A change to the tests, the test settings or the lockfile adds no mutants. The run passes if only one mutant survives and the pull request exempts no mutant. A mutant that the pull request exempts counts toward that one, and a timeout or a crash is not a survivor. The result names every mutant left and every exemption that the pull request adds, with its reason. |
| A push to `main` | Nothing. The release scores all of the code before `prod` gets it. |
| A release, the pull request into `prod` | All of the code, on the release's own merge commit. |
| The weekly schedule, or a manual run from `main` | All of the code. |

This is the [recommended test plan](ci-cd.md#test-plan-by-event). The [mutation contract](mutation.md) defines each scope. A changed-code run scores only the mutants that it selects, so only a full run measures the score of the whole code. The weekly run rechecks that score, and it finds drift that no single change shows, for example a new version of a tool that the lockfile does not pin.

The starter workflow tests all of the code on every run, so it needs no weekly run. To test only what changed, you need more than a new trigger. The plan, the score check, the gate, and the release check must accept a run that selects no mutants, which the starter's score check refuses. engsys's mutation commands and workflow do this, and another Python repository can [install the commands](#score-changed-functions-with-engsys). The [mutation contract](mutation.md) defines the rules: what is in scope, when a whole file is, and when one surviving mutant is allowed. Read `src/engsys/scope.py` and `src/engsys/mutation.py` for the details.

To add the weekly run:

1. Add a `schedule` trigger with a cron line, for example `- cron: "23 7 * * 1"` for each Monday at 07:23 UTC. GitHub runs a schedule only from the default branch.
2. Add `workflow_dispatch`, so that a maintainer can start a full run by hand. Refuse a manual run from any branch except the default branch, because GitHub runs the copy of the workflow on the branch that the run starts from.
3. Give each event its own concurrency group. The starter's group uses the commit for every event except a pull request, so a manual run on the same commit would replace a waiting scheduled or push run. engsys uses `format('{0}-{1}', github.event_name, github.ref)` for every event except a pull request. A group holds one waiting run, so a third push replaces a second push run that is still waiting. The replaced push gets no mutation run on its changed files, only its pull request's narrower run. A release runs its own full run, so a replaced push run does not weaken a release.
4. Watch the run. GitHub can start a scheduled run late or skip it at busy times, and it turns off the schedules of a public repository after 60 days without activity. A failed scheduled run blocks nothing. GitHub notifies only the person who last changed the cron line, or who last turned the workflow back on, and only if that person's notification settings allow it. That person may be a bot. engsys's [monitor](ci-cd.md#the-monitor) warns when a workflow has no successful scheduled run within a set age. The monitor covers public, private, and internal repositories in an organization, and its App must be installed on the repository with the permissions that the monitor section lists. Add the workflow to `ENGSYS_MONITOR_SCHEDULED`, for example `example-org/example-repo:tests-and-quality.yml`. Its default age, 14 days, warns after two missed weeks. Set `ENGSYS_MONITOR_SCHEDULE_MAX_AGE_SEC` lower to warn after one.

## Setup

Do these steps in order. The steps for Apps, rulesets, policies, and runner groups change who can do what, so an administrator does them.

### Copy the files

1. Copy each workflow from [examples/ci](examples/ci/) into `.github/workflows/`.
2. Copy [required-jobs.json](examples/ci/required-jobs.json) and [thresholds.json](examples/ci/thresholds.json) into `ci/`.
3. Add the tool configuration that `PR file checks` reads from the default branch: `ci/ruff.toml`, `ci/bandit.yml`, and `ci/gitleaks.toml`.
4. Add `ci/tools-requirements.txt`, with the exact version and hash of each tool, for example from `uv pip compile --generate-hashes`.
5. In the Gitleaks step, put the SHA-256 of the release file from the Gitleaks release page.
6. Replace `./ci/run-mutation-tests` with your mutation tool. It must write `mutation.json` with the counts `killed` and `total`.
7. In `.github/CODEOWNERS`, make the maintainers the owners of `.github/` and `ci/`.

Pin every action by its full commit SHA, as the starters do, and update the pins with a tool such as Dependabot.

### Set up the runners

1. Make one runner group for the host pool and one for the VM pool, for example `example-host-group` and `example-vm-group`. The VM pool's group must have the name in the controller's `ENGSYS_VM_RUNNER_GROUP`, in every organization that it serves.
2. Limit each group to the repositories that use it.
3. Limit the host pool's group to the default branch's copy of each workflow that uses it, for example `example-org/example-repo/.github/workflows/pr-file-checks.yml@refs/heads/main`. A pull request's own copy of a workflow runs from another ref, so it cannot use the host pool.
4. At Settings → Actions → General, choose Require approval for all external contributors. Then GitHub holds each run of a fork's pull request until a maintainer approves it. Before you approve a run, read the fork's changes to `.github/` and `ci/`. If a change names one of your pools, or changes what a job runs, do not approve the run.
5. Register the repository's host listener on the host, in the host pool's group, with the steps in [Install the host runner](installation.md). A repository in an organization uses [an organization group](installation.md#enroll-a-public-repository-through-an-organization-group).
6. Enroll the repository in the VM pool:
   1. Install the VM registrar App on the organization, with access to the repository.
   2. Add the repository to `ENGSYS_VM_REPOSITORIES` in the controller's settings, as `organization/name`.
   3. Make sure that the controller's log shows no polling error for the organization after the next reload. [VM runners](vm-runners.md)
7. Set the repository variables. Each runner variable holds a JSON `runs-on` value:

| Variable | Example | Use |
| --- | --- | --- |
| `CI_HOST_RUNNER` | `{"group": "example-host-group", "labels": ["self-hosted", "example-host-pool"]}` | The host pool. |
| `CI_VM_RUNNER` | `{"group": "example-vm-group", "labels": ["self-hosted", "example-vm-pool"]}` | The VM pool. |
| `ENGSYS_FALLBACK_FORCE` | Not set | Set it to use GitHub's runners for every job. |
| `ENGSYS_FALLBACK` | Not set | The monitor sets and deletes it. Do not set it by hand. |
| `CI_THRESHOLD_APPROVERS` | `example-maintainer` | Comma-separated logins whose approval lets a pull request lower a threshold. |

If you have no pools yet, leave `CI_HOST_RUNNER` and `CI_VM_RUNNER` unset, and every job uses GitHub's runners.

### Allow pull_request_target for two workflows

GitHub blocks `pull_request_target` in a public repository unless an Actions policy allows it. At Settings → Actions → Policies, make one policy:

- Enforcement: Active.
- Workflows: `.github/workflows/pr-file-checks.yml` and `.github/workflows/release-check.yml`, each by its exact path.
- Restrict events: `pull_request_target` and `workflow_run`. `Release check` also runs on `workflow_run`, so that a rerun of `main`'s CI updates its check.

Do not choose every workflow. The list of events is an allowlist, so the policy would block every other event for each workflow that it names.

### Make the release App

1. Make a GitHub App, for example `example-release-app`. Give it checks read and write, actions read, contents read, and pull requests read. Turn off its webhook.
2. Install it on the repository only.
3. Make a deployment environment named `release`, and limit it to the `main` branch. GitHub runs a `pull_request_target` workflow with the default branch as its ref, even for a pull request into `prod`, so an environment limited to `prod` would refuse the job.
4. In the environment, add the App's private key as the secret `RELEASE_APP_KEY`, and the App's ID as the variable `RELEASE_APP_ID`.

Keep the key only in the environment. Do not put it in repository secrets, because a pull request from a branch of the repository can read those. A pull request's own workflow runs on its merge ref, which the environment refuses. Any workflow on `main` could use the environment if it named it, so CODEOWNERS must cover `.github/`, and only `release-check.yml` may name the environment.

### Make the rulesets

Make a ruleset for `main`:

- Require a pull request, with one approval. Dismiss stale approvals when new commits are pushed, and require approval of the most recent push.
- Require the checks `File checks gate` and `Tests and quality gate`, from GitHub Actions. No other workflow may have a job with either name, because a ruleset matches a required check by its job name.
- Require code owner review.
- Block force pushes and deletion.

Make a ruleset for `prod`:

- Require a pull request. Name the maintainers as required reviewers for every file, dismiss stale approvals, and require approval of the most recent push.
- Allow merge commits only.
- Require the check `example / main CI verified`, from the release App only.
- Block force pushes and deletion.

Give an administrator a bypass on each ruleset for emergencies. Do not give a bypass to any App or bot.

## Score changed functions with engsys

A Python repository can install engsys and score only the functions that a pull request changes. These steps replace the starter's coverage and mutation jobs. [The mutation contract](mutation.md) says what is scored, and engsys's own [workflow](../.github/workflows/ci.yml) is a full example. [`harness_tests/test_installed_engsys.py`](../harness_tests/test_installed_engsys.py) installs engsys this way and scores a small repository.

**Limits.** The `Mutation tests` jobs run the pull request's code and report their own results, so this suits reviewed contributors only. Tests inside a source folder, such as `src/app/tests`, and modules at the root of the repository aren't supported yet.

### The files

In this example the code is in `lib/` and its tests are in `checks/`.

1. Pin engsys to a full commit SHA in `pyproject.toml`, then run `uv lock`. The `mutation` extra brings the mutation engine at the version that engsys needs.

   ```toml
   [dependency-groups]
   dev = [
     "engsys[mutation] @ git+https://github.com/TeneoGroupLLC-WA/engsys@<full commit SHA>",
     "coverage>=7.12,<8",
     "pytest>=9,<10",
   ]
   ```

2. Name your folders in `ci/engsys.toml`. **List a test folder in `also_copy` too, unless it is named `tests` or `test`.** The engine copies only those two by itself, and without its tests every mutation run fails.

   ```toml
   [mutation]
   source_folders = ["lib"]
   test_folders = ["checks"]
   also_copy = ["pyproject.toml", "checks"]
   ```

3. Give the engine the same lists in `pyproject.toml`. The check fails if they differ, or if the table has another key.

   ```toml
   [tool.mutmut]
   source_paths = ["lib"]
   pytest_add_cli_args_test_selection = ["checks"]
   also_copy = ["pyproject.toml", "checks"]
   pytest_add_cli_args = ["-p", "no:cacheprovider"]
   ```

4. Set the thresholds in `ci/gates.toml`, and what coverage measures in `ci/coverage.toml`.

   ```toml
   # ci/gates.toml
   [thresholds]
   coverage = 90
   mutation = 85
   ```

   ```toml
   # ci/coverage.toml
   [tool.coverage.run]
   source = ["lib"]
   ```

   The starter's `Threshold changes` check reads only `ci/thresholds.json`, so it doesn't protect the thresholds in `ci/gates.toml`: a pull request that lowers them passes it. Only a required maintainer's approval for `ci/**` protects them.

### The jobs

Every job that scores installs engsys from a checkout of the default branch in `trusted/`, with that branch's lockfile, and reads the settings there. The pull request is checked out into `subject/` with its full history, and the command runs inside it. So a pull request can't change the pin, the engine or a threshold for its own score.

| Job | Runs in | Command |
| --- | --- | --- |
| `Unit tests` | The pull request's checkout and environment | `uv run --locked engsys unit --report <coverage.json>` |
| `Coverage threshold` | `subject/`, with the default branch's engsys | `uv run --locked --project ../trusted engsys coverage --report <coverage.json> --trusted ../trusted` |
| `Mutation test plan` | `subject/`, with the default branch's engsys | `uv run --locked --project ../trusted engsys mutation-plan --plan <plan.json> --min-mutants <n> --shards-per-job <n> --max-jobs <n> --trusted ../trusted` |
| `Mutation tests` | The pull request's checkout and environment, once for each job number in the plan's `jobs` output | `uv run --locked engsys mutation-job --plan <plan.json> --job <n> --shards-per-job <n> --report <job.json>` |
| `Mutation score threshold` | `subject/`, with the default branch's engsys | `uv run --locked --project ../trusted engsys mutation-merge --plan <plan.json> --fragments <folder of job reports> --scope <scope> --base <base> --report <mutation.json> --trusted ../trusted` |

- Install `trusted/` with `uv sync --locked --dev --project trusted`.
- `mutation-plan` prints `scope`, `base`, `mutants` and `jobs` for the later jobs. Leave out `--base` when `base` is empty.
- When `jobs` is `[]`, `mutation-merge` still runs. Create the empty folder of job reports first.
- Pass `--scope full` to `mutation-plan` on every event but a pull request, and still run every job. Without it, a push to the default branch fails or scores only what the push changed. A release needs the full score, and the starter's release check passes only a push run whose jobs all passed.
- On a pull request, `mutation-plan` needs the merge commit checked out, and the event's head and base commits in `ENGSYS_PR_HEAD_SHA` and `ENGSYS_PR_BASE_SHA`.
- Make the gate pass only if each job ran and passed. Let `Mutation tests` be skipped only when `jobs` is `[]`.

### Add it in two pull requests

1. Add the pin, the lockfile, the settings files and the workflow, without making the checks required. This pull request can't pass them, because the default branch has no settings yet.
2. After it merges, make the checks required.

Require a maintainer's approval for the workflows, `ci/**`, `pyproject.toml` and `uv.lock`. A pull request that can edit its own workflow can skip the check, and the pin and the lockfile decide which engsys and which engine score the next one.

## Move from an existing CI

If the repository already has CI, move to this pipeline in two main pull requests, with one more for each new check that step 3 needs, so that the old checks protect `main` until the new ones are proven:

1. In the first pull request, add the new workflows and the files in `ci/`, but leave out the `push` trigger of `Tests and quality`, so that the old CI alone still tests `main`. Keep every trigger of `release-check.yml`, including `workflow_run`. Its new gates cannot pass, because `PR file checks` runs the default branch's copy of its workflow, and the `Tests and quality` gate reads its list of jobs from the default branch, and neither exists there yet. Merge it under the old required checks.
2. On the next pull request, make sure that both gates pass. Then add `File checks gate` and `Tests and quality gate` to the `main` ruleset, next to the old required checks.
3. For each old required check, find the job in the new workflows that tests the same thing, and make sure that its gate requires that job: the `File checks gate` through its `needs`, and the `Tests and quality gate` through `ci/required-jobs.json`. If an old check has no match, add the job and require it in a pull request of its own, before the second pull request. A new file check runs only after its workflow is on `main`. Before step 6, make sure that each of these jobs ran and passed on a pull request.
4. Open the second pull request, which removes the old workflows and adds the push trigger, and the schedule and manual triggers if you use them.
5. Before it merges, make sure that the host pool's runner group allows the new workflow files at `refs/heads/main`, and that the Actions policy allows `workflow_run` for `release-check.yml`. Without the policy, the release check fails to start when `main`'s CI finishes, with the result `startup_failure`.
6. When both gates pass on the second pull request, and it has every approval and code owner review that the ruleset requires, an administrator merges it with the ruleset bypass, because its old required checks can no longer run. Then remove the old checks from the `main` ruleset at once. Until then, every pull request waits for checks that never come, which blocks merges but lets nothing through.
7. Make sure that the first push run on `main` passes. Open a release pull request, and make sure that the release check runs without `startup_failure` when that pull request's run finishes.
8. Open a release pull request from `main` into `prod` as a draft, which GitHub cannot merge, and make sure that the release App's check passes on it. The release check posts its passing check for a commit that an open release pull request names, so this is the first proof that the App, its key, and the environment work. Mark it ready for review only after the next step.
9. Switch each `prod` ruleset to require only the release App's check. Do not release anything between the merge and this switch.
10. Remove the old workflow files from the host pool's runner group, and add the weekly workflow to the monitor.

Things that can go wrong:

- A ruleset can belong to the repository or to the organization. If a ruleset is not in the repository's Settings → Rules → Rulesets, look in the organization's settings.
- A ruleset's list of checks may not offer a check that GitHub has not seen lately, such as the release App's check before the first release. Type its exact name, and choose the App as its source.
- Save each ruleset change with the button at the bottom of the page. A change that is not saved looks the same on the page.
- Read each setting back after you change it, from the GitHub page or API, before you do the next step.

## Test the setup

1. Open a pull request from a branch of the repository. Make sure that the file checks run on the host pool, the code jobs run on the VM pool, and both gates pass.
2. Open a pull request from a fork. Make sure that GitHub holds its `Tests and quality` run until a maintainer approves it, and that every job then runs on GitHub's runners.
3. Open a pull request from a fork that names the VM pool in a job's `runs-on`. Make sure that GitHub holds the run, so that no job reaches the pool unless a maintainer approves it.
4. Open a pull request that lowers a threshold in `ci/thresholds.json`. Make sure that `Threshold changes` fails. A maintainer approves the current commit, and then reruns `PR file checks`, because an approval does not start a new run. Make sure that `Threshold changes` and `File checks gate` then pass.
5. Merge a pull request, and make sure that `Tests and quality` runs on the push to `main`.
6. Open a release pull request from `main` into `prod`. Make sure that the release App posts `example / main CI verified`.
7. Push a new commit to `main` while the release pull request is open. Make sure that the pull request cannot merge until the check passes for the new commit. The release check runs again when `main`'s CI finishes, so a check that ran before CI finished is replaced.
8. Keep the same release pull request open, and wait for its check to pass for the new commit. Rerun all jobs of `main`'s `Tests and quality` run for that commit. Make sure that the check fails once the rerun starts, and then follows the rerun's result. Merge the release only after the check passes. A rerun after the release pull request closes can turn the check red but never green again.
9. Run `Runner pool test` for each pool from the Actions tab.
10. If you added the weekly run, start a manual run from `main`, and make sure that the mutation tests cover all of the code. Start one from another branch, and make sure that it fails before it checks anything out.
11. Make sure that the monitor reports the weekly workflow, and that its warning clears after the first successful scheduled run.

## Add a layer on top

This pipeline does not need any other tool, but a tool can add a layer on top of it. For example, an automated reviewer can post a third required check on `main`, such as `example / automated review`, as its own App. It reviews a pull request only after every other check passes, and it posts the check on the pull request's current commit, so a new push needs a new review. The `main` ruleset then requires this check, from the review App only. engsys does not include such a tool, and its setup is outside this guide.
