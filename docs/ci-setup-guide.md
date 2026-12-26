# Set up the CI pipeline

This guide gives a recommended CI setup for a GitHub repository, with starter workflows in [examples/ci](examples/ci/). It follows the [CI/CD guidance](ci-cd.md), and [How engsys follows the CI/CD guidance](ci-cd-engsys.md) records engsys's own setup. The starter files use fictional names, such as `example-host-pool` and `example / main CI verified`. Replace each one with your own.

The starters are smaller than engsys's workflows. engsys does the same steps with tested Python scripts in `ci/`, and its workflows say where they are stricter.

## What the pipeline does

A change reaches production in two steps, and each step has its own checks:

1. A pull request into `main`. Two workflows test it. `PR file checks` reads the pull request's files without running them. `Tests and quality` runs the pull request's code and measures its tests. The `main` ruleset requires each workflow's gate, so a pull request merges only when both gates pass.
2. A pull request from `main` into `prod`, which is a release. It runs no tests, because `Tests and quality` already ran on `main` for the same commit. `Release check` makes sure that this run passed and posts one check as an App. The `prod` ruleset requires that check, and a maintainer approves the release.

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
| Host pool | Your self-hosted runners that stay up between jobs. | Jobs that only read files, for your own pull requests. |
| VM pool | Your self-hosted runners that start a fresh virtual machine for each job, and delete it after the job. | Jobs that run code, for your own pull requests and for `main`. |

The pools make your own work faster. An outsider's pull request always uses GitHub's runners, for two reasons. First, anyone can open many pull requests, and on your pools they could take all of the capacity. Second, a job on the host pool can read the runner's own credentials, because the runner stays up between jobs. So only people with write access, and their bots, may use the host pool.

`Choose runners` gives this result only if the pull request leaves the workflow alone. `PR file checks` always runs the default branch's copy, but `Tests and quality` runs the pull request's own copy, so a fork can edit `runs-on` to name one of your pools. Two settings stop that. The host pool's runner group accepts only the default branch's copy of a workflow, so an edited copy cannot use it. For the VM pool, GitHub holds every run of an outside contributor's pull request until a maintainer approves it, so a maintainer reads the fork's changes to `.github/` and `ci/` before any of its jobs start.

Some jobs always use GitHub's runners, even for your own work:

- A report reader, such as `Coverage threshold`, must not run where the pull request's code ran, because that code could change the machine.
- A job that holds a token, or that decides a merge, runs on a machine that no other job used.
- These jobs are small, and on the VM pool each would wait for a virtual machine to start.

If your pools stop working, set the variable `CI_FALLBACK` to any value, and every job uses GitHub's runners. Delete the variable to use the pools again. Run `Runner pool test` on a pool first, to make sure that it works.

## Gates

Each workflow ends with one gate job, and the rulesets require only the gates. A gate passes only if every job that it covers ran and passed. A ruleset could require each check instead, but that has a gap: GitHub counts a skipped job as a passed required check. A job is skipped when a job that it needs fails, when a newer push cancels the run, or when its condition is false. A pull request can also add a false condition to a job in its own copy of `Tests and quality`. The gate counts every skip as a failure, so a job that did not run cannot pass.

GitHub cannot make one gate for two workflows, because a job can wait only for jobs in its own workflow. The two workflows cannot be one, because they need different events. `PR file checks` uses `pull_request_target`, so GitHub runs the default branch's copy of the file, and a pull request cannot change it. `Tests and quality` uses `pull_request`, so GitHub runs the pull request's copy, because it tests the pull request's code. So each workflow has its own gate, and the `main` ruleset requires both.

The `File checks gate` uses its own `needs` list, because a pull request cannot change that file. The `Tests and quality gate` reads its list of required jobs from the default branch's `ci/required-jobs.json`. If a pull request removes a job from its copy of the workflow, the gate fails, because the default branch's list still names that job. A job that the list does not name yet may pass too, so one pull request can add a job to the workflow, to its `needs`, and to the list.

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

1. Make one runner group for the host pool and one for the VM pool, for example `example-host-group` and `example-vm-group`.
2. Limit each group to the repositories that use it.
3. Limit the host pool's group to the default branch's copy of each workflow that uses it, for example `example-org/example-repo/.github/workflows/pr-file-checks.yml@refs/heads/main`. A pull request's own copy of a workflow runs from another ref, so it cannot use the host pool.
4. At Settings → Actions → General, choose Require approval for all external contributors. Then GitHub holds each run of a fork's pull request until a maintainer approves it. Before you approve a run, read the fork's changes to `.github/` and `ci/`. If a change names one of your pools, or changes what a job runs, do not approve the run.
5. Set the repository variables. Each runner variable holds a JSON `runs-on` value:

| Variable | Example | Use |
| --- | --- | --- |
| `CI_HOST_RUNNER` | `{"group": "example-host-group", "labels": ["self-hosted", "example-host-pool"]}` | The host pool. |
| `CI_VM_RUNNER` | `{"group": "example-vm-group", "labels": ["self-hosted", "example-vm-pool"]}` | The VM pool. |
| `CI_FALLBACK` | Not set | Set it to use GitHub's runners for every job. |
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

## Add a layer on top

This pipeline does not need any other tool, but a tool can add a layer on top of it. For example, an automated reviewer can post a third required check on `main`, such as `example / automated review`, as its own App. It reviews a pull request only after every other check passes, and it posts the check on the pull request's current commit, so a new push needs a new review. The `main` ruleset then requires this check, from the review App only. engsys does not include such a tool, and its setup is outside this guide.
