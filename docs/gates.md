# The gates

This page explains the checks that a change must pass in engsys before it reaches production, and why each one exists. It is how engsys implements the [pipeline standard](pipeline.md), which sets the goals, the stages and the 27 gates that every repository adopts. Where this page and the standard differ, the standard is the target. The [setup guide](ci-setup-guide.md) tells you how to install it. Names on this page are engsys's own, and your repository chooses its own.

## Terms

The page uses these GitHub terms:

- A workflow is a file in `.github/workflows/` that GitHub runs on an event, such as a pull request or a push. A workflow is made of jobs, and each job reports a check on the commit.
- A ruleset is a set of rules that GitHub applies to a branch, for example that a change needs a pull request and that some checks must pass.
- A GitHub App is a separate identity with its own permissions. Only that App can post a check under its own name.
- An Actions variable is a named value in the repository's settings that workflows read, for example a runner label.
- A code owner is a person whom the repository's `CODEOWNERS` file names for a path. A change to a restricted path, such as a workflow or the scripts in `ci/`, needs a code owner's approval.

## The plan

A change reaches production in two steps. First, a pull request into `main` tests the change. Then a pull request from `main` into `prod`, which is a release, tests everything again on the exact commit that `prod` will get.

Between the two steps, each push to `main` runs most checks again, so that a broken merge shows at once. A weekly run tests everything again, so that problems that no single change causes, such as a new security advisory, also show.

### Two lanes

The checks are in two groups, called lanes, because they need different protection.

The data lane reads files and never runs them. Examples are the linter, the formatter, and the secret scan. Because it runs nothing from the change, it can use persistent runners on the organization's own hosts, called the host pool. Its tools and settings always come from `main`, so a pull request cannot change how its own files are checked.

The code lane runs the change's code: the unit tests, the type check, and the mutation tests. Code from a pull request is not trusted yet, so each job runs in a new virtual machine that is destroyed after the job. These machines are the VM pool.

A pull request from a fork runs both lanes on GitHub's own runners instead, so that outsiders cannot use the organization's runners.

### One workflow and one gate for each lane

Each lane is one GitHub workflow, and each workflow runs for every event:

| Lane | Workflow | Gate |
| --- | --- | --- |
| Data | `File checks` (`data-checks.yml`) | `File checks gate` |
| Code | `Tests and quality` (`ci.yml`) | `Tests and quality gate` |

A gate is the last job of a workflow. It passes only if every other job of the workflow ran and passed. The rulesets require only the gates, not each check, for this reason: GitHub counts a skipped check as passed. A job is skipped when a job that it needs fails, when a newer push cancels the run, or when its condition is false. The gate counts each skip as a failure, unless the workflow names that job as allowed to skip for that event. So a check that did not run cannot pass by accident.

The two lanes cannot share one gate, because GitHub lets a job wait only for jobs in its own workflow. They cannot be one workflow, because they need different triggers. The data lane uses `pull_request_target`, so GitHub runs `main`'s copy of the workflow, and a pull request cannot change it. The code lane uses `pull_request`, so GitHub runs the pull request's copy, because it must test the pull request's code.

### Why a pull request cannot weaken a gate

A pull request can edit the code lane's workflow, because the code lane runs the pull request's copy. These controls stop that edit from weakening a gate:

- The gate runs `main`'s copy of its script, `ci/gate.py`. That script lists the jobs that each gate must always see. A pull request that removes one of those jobs fails its own gate.
- The coverage and mutation thresholds come from `main`'s `ci/gates.toml`, not from the pull request.
- A change to a workflow, to `ci/`, or to the coverage and mutation code needs a code owner's approval.
- A pull request that lowers a threshold, or changes a protected file such as a workflow, a gate script, the test settings or a test tool's version, fails `Protected changes` until a person whom the repository names for this, in an Actions variable, approves its current commit. The list of protected files comes from `main`, so a pull request cannot shorten it.

One limit is known. `Protected changes` accepts an approval that GitHub shows as a listed person's. An App that acts with that person's user token posts reviews as that person, so the check cannot tell such a review from one that the person made. Keep the approvers' user tokens away from automated reviewers.

Because the gate runs `main`'s copy of the script, removing a job takes two pull requests. The first removes the job from the script's list. After it merges, the second removes the job from the workflow.

### A release trusts no earlier result

A release runs every check again on its own pull request. It does not use the result of the pull request into `main`, or of the push to `main`, for these reasons:

- A pull request into `main` tests only what it changed. Mutation testing covers only its changed functions, so a weakness in other code can pass.
- A push run can be days older than the release, and the tools and advisories can change since then.
- A result that the release did not make can be the result for a different commit.

So the release's own runs are the only runs that count. They take longer than a pull request's runs, mostly because they score every mutant.

## The checks, event by event

These tables show what each check does on the three events. "Runs" means that the check must run and pass. "Skipped" means that the gate allows the skip for that event.

### File checks gate

`File checks` reads files as data. On a pull request it reads the pull request's head commit. On a push, the weekly run and a manual run, it reads that commit of `main`.

| Check | What it does | Pull request into `main` | Push to `main` | Release, pull request into `prod` |
| --- | --- | --- | --- | --- |
| `Choose file check runners` | Chooses the runners for the other jobs, and refuses a run that is not a pull request and does not start from `main` | Runs | Runs | Runs |
| `Lint (Ruff)` | Finds code that breaks the lint rules. On a pull request, it also lists each new `# noqa` or `# nosec` comment, so that the reviewer sees each warning that the change turns off. | Runs | Runs | Runs |
| `Format (Ruff)` | Finds code that is not in the standard format | Runs | Runs | Runs |
| `Security lint (Bandit)` | Finds code patterns that often cause security bugs | Runs | Runs | Runs |
| `Dependency vulnerabilities (pip-audit)` | Makes sure that no locked dependency has a known vulnerability. It reads the lockfile and installs nothing. | Runs | Runs | Runs |
| `Secret scan (Gitleaks)` | Finds passwords, keys and tokens. On a pull request it scans the files and each of the pull request's commits, so that a secret that a later commit removed is still found. On another event it scans the whole history. | Runs | Runs | Runs |
| `Protected changes` | Fails if the change lowers or removes a threshold in `ci/gates.toml`, or adds, edits, deletes or renames a path in `main`'s `ci/protected.toml`, unless a person whom the repository names for this approved the current commit | Runs | Skipped, because a push carries changes that already passed it | Skipped, for the same reason |
| `File checks gate` | Passes only if every job above passed, or was skipped where the table allows it. On a release its name is `Release file checks gate`. | Runs | Runs | Runs |

### Tests and quality gate

`Tests and quality` runs the code. On a pull request it tests the merge commit, which is the result of merging the pull request into its base branch.

| Check | What it does | Pull request into `main` | Push to `main` | Release, pull request into `prod` |
| --- | --- | --- | --- | --- |
| `Choose runners` | Chooses the runners for the other jobs, and refuses a run that is not a pull request and does not start from `main` | Runs | Runs | Runs |
| `Type check (mypy)` | Finds type errors | Runs | Runs | Runs |
| `Example configuration check` | Makes sure that the example configuration files are valid | Runs | Runs | Runs |
| `Unit tests` | Runs the tests and measures which lines they cover | Runs | Runs | Runs |
| `Coverage threshold` | Makes sure that the tests cover at least 90% of the lines. It runs even when a test failed, so that both results show. | Runs | Runs | Runs |
| `Mutation test plan` | Lists the mutants to test. A mutant is a copy of the code with one small change, for example `<` in place of `<=`. On a pull request into `main`, it lists only the mutants in the changed functions, and never more than the diff. A change to the tests, the test settings or the lockfile adds none, and neither does a deleted file or an import at a module's top level. When a module's code outside its functions changes, it lists that one whole file, and says why. On a release its name is `Full mutation test plan`, and it lists every mutant. | Runs, changed functions | Skipped | Runs, every mutant |
| `Mutation tests (part n)` | Runs the tests against each mutant. A test that fails against a mutant kills it. The plan splits the mutants into parts that run at the same time. | Runs. Skipped when the plan has no mutants. | Skipped | Runs |
| `Mutation score threshold` | Makes sure that the tests killed at least 85% of the mutants, and that every planned mutant has exactly one result. On a pull request into `main`, it also passes when only one mutant survives and the pull request exempts no mutant, whatever the score, because one mutant can sink the score of a tiny change. A timeout or a crash is not a survivor. It names every mutant left and every exemption that the pull request adds, with its reason, even when it passes. It names that mutant for the reviewer. A release gets no such allowance | Runs | Skipped | Runs |
| `Tests and quality gate` | Passes only if every job above passed, or was skipped where the table allows it. On a release its name is `Release tests gate`. | Runs | Runs | Runs |

A push to `main` runs no mutation, because each change already scored its own functions in its pull request, and the release scores everything before `prod` gets it. The push run warns early when a merge broke something. Nothing waits for it.

### The release check

A release also needs one check that only the promotion App can post: `engsys / main CI verified`. In another repository, the check has that repository's own prefix. The job `Make sure that main's CI passed`, in `Release check` (`promotion.yml`), posts it. GitHub runs `main`'s copy of that workflow, so a pull request cannot change it. The job runs nothing from the pull request. It passes only if all of these are true:

- The pull request's head is the current tip of `main`, from a branch of this repository and not from a fork.
- The release pull request's own runs of `Tests and quality` and `File checks` each finished with success on their latest attempt.
- Each of those runs tested this release against `prod`'s current commit. A run from before `prod` moved does not count.
- Every expected job of both runs succeeded, `Full mutation test plan` and each file check included. A release may skip only `Protected changes`, and a mutation part when the plan has no mutants.

The check reruns when either workflow's run is rerun or finishes, so the check always follows the newest result. A pull request into `prod` from a fork gets `Refuse a fork's release`, which fails it.

On a release, each gate job has its own check name, `Release file checks gate` and `Release tests gate`, which no push, weekly or manual run posts. Gate names can still be imitated, because any workflow can give a job any of these names. The App's check closes that gap: it accepts only `main`'s reviewed tip as the head, so any job with a gate's name on that commit is reviewed code.

### The weekly run

Each Monday, both workflows run on `main` for every check, with mutation over all of the code. The weekly run finds drift that no single change shows, for example a new advisory for a locked dependency or a tool version that the lockfile does not pin. It blocks nothing. GitHub can stop a schedule, for example in a public repository after 60 days without activity. So engsys's monitor, a service that watches the runner pools, warns when either workflow had no successful weekly run for two weeks.

## The rulesets

| Branch | The ruleset requires |
| --- | --- |
| `main` | A pull request, `File checks gate`, `Tests and quality gate`, and one approval. A code owner approves a change to a restricted path, such as a workflow, `ci/`, or the coverage and mutation code. |
| `prod` | A pull request from `main`, `engsys / main CI verified` from the promotion App, and a maintainer's approval. Merge commits only. |

Both rulesets block force pushes and deletion. An administrator can bypass each ruleset in an emergency. No App or bot has a bypass. The maintainer's approval of the release is the only human approval in a release: after the merge, each host pulls `prod` and installs it.

## Thresholds

The thresholds are in `main`'s `ci/gates.toml`: 90% line coverage and an 85% mutation score. A gate is pass or fail on its own run. It does not compare a release with the last release, because a score moves for reasons that are not defects. For example, the score falls when well-tested code is deleted. A gate that blocks a good release teaches people to bypass it.

To keep a higher bar, raise a threshold in a pull request when the score leaves room. After that the gate holds the new level, and a pull request that lowers it needs the approval of a maintainer whom the repository names for this.

## Watching trends

A gate does not show a slow decline, for example a mutation score that falls from release to release but stays above the threshold. So record each gate's results as metrics, and look at them on a dashboard. The metrics never block anything. Record at least these:

- The mutation score, with the counts of killed, surviving, untested and timed-out mutants.
- Line coverage, and the number of tests and of skipped tests.
- Each job's time in the queue and time to run, kept apart, and the time of mutation as a whole.
- What started the run: a pull request, a push, a release or the weekly run. A release takes much longer than a pull request, so keep them on separate lines.

When a metric moves the wrong way, look at it. engsys's plan for these metrics is in [#179](https://github.com/TeneoGroupLLC-WA/engsys/issues/179).

## When a check fails

If a check fails, read its log and fix the cause. Do not remove the check or lower its threshold to make it pass. Each check reports on its own, so the list of checks on the pull request shows which one failed. The gate's log names each job that did not pass, with its result.

A newer push to a pull request cancels its older runs, and the gate of a cancelled run fails. That failure goes away with the new run.

If you change the Python version or the version of the mutation engine, `mutmut`, keep that pull request to the version change alone. `pyproject.toml` names the engine's version twice, in the `mutation` extra and in the `dev` group, so change both together. It then changes no source, so it has no mutants and needs no bypass. If it also changes a source file, its mutation jobs fail, because they must use the same versions as `main`'s planner. Split such a pull request.

## When a runner pool is down

If the host pool or the VM pool is down, the monitor sets the Actions variable `ENGSYS_FALLBACK` to `true`. Every new run then uses GitHub's own runners, with the same job and check names, so the gates need no change. When the pool is healthy again, the monitor removes the variable. A busy pool is not down: its jobs wait in the queue for a runner. An operator can also force this for planned maintenance with `ENGSYS_FALLBACK_FORCE`. The [CI/CD guidance](ci-cd.md#fallback) has the full rules.

## Time limits

Each job has a time limit, `timeout-minutes`. Time that a job waits in the queue for a runner does not count against that limit. GitHub starts the clock when a runner takes the job, and a VM takes its job after it starts. So a busy VM pool makes checks wait, but it does not make them fail. GitHub fails a job that waits in the queue for 24 hours. A VM also has a maximum lifetime. Keep each job's time limit below that lifetime minus the VM's idle limit, so that GitHub ends a stuck job before the VM is stopped.

## More detail

- [CI/CD guidance](ci-cd.md): the rules that every repository follows.
- [CI/CD for engsys](ci-cd-engsys.md): how engsys meets those rules, job by job.
- [Mutation contract](mutation.md): how mutants are chosen and scored.
- [Setup guide](ci-setup-guide.md): how to install the pipeline in another repository. Its starter files do not run the file checks on a release yet. [#180](https://github.com/TeneoGroupLLC-WA/engsys/issues/180) tracks that change.
