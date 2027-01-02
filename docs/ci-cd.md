# CI/CD guidance

Status: proposed. The [pipeline standard](pipeline.md) sets the stages, the goals and the 27 gates of the path from a pull request to production, and it wins if this page disagrees. This page sets the rules for runners, lanes and trust that every repository that engsys serves follows to build, test, promote, and deploy code. It says what must be true, not which jobs a repository has. Each repository records how it follows these rules in its own document. The pull request that implements this page updates the [technical design](technical-design.md), [architecture](architecture.md), [deployment](deployment.md), and [VM runner](vm-runners.md) contracts where it changes them.

## The rule

| Job | Runner |
| --- | --- |
| Executes repository code: a pull request's, or after merge the repository's own tests and builds | Single-use VM |
| Only reads the code, such as a linter or scanner, with trusted tools from the default branch | Persistent host runner |

The rule is the same in public, private, and internal repositories. Anyone can open a pull request to a public repository, and its code may be malicious, so **a repository's code never executes on a persistent runner**. In a private repository only its writers can open one, but the same rule applies: one rule is simpler to configure and review, and a job cannot leave residue on a persistent runner for the next one.

A job executes code when it runs tests, scripts, or a build, installs a project, or runs a tool that loads code its configuration names, such as a type checker's plugins. Installing a package counts too: a package can run code when it is built or installed, and a pull request chooses its own dependencies. Prevetted packages are the exception: a persistent runner may install a package pinned by hash in the default branch's lockfile. Reading a pull request's lockfile as data, for example to audit its dependencies, installs nothing and is allowed.

Trusted tooling does execute on a repository's persistent runners. That means the workflows, scripts, and tools from the default branch that the data checks use. Every change to them is on a [restricted path](#human-oversight), so a person approves it before it can run there. A repository's own tests and builds run on VMs even after merge. That is stricter than the rule needs, and keeps the line simple.

A pull request controls its own workflow file. A job in a `pull_request` workflow can therefore run anything, whatever the default branch's version of that job does. That is why the data-only lane uses workflows the pull request cannot edit.

## Human oversight

The pipeline works the same way for people only, for people with AI agents, and for AI agents only. The [ways of working](pipeline.md#ways-of-working) differ only in who reviews and which extra gates a repository adds. In every way of working, a person decides releases, protected changes, lower thresholds, exceptions, and the list of gates that do not apply. Human attention is scarce, so people approve only what is high-risk. The pipeline's own controls are mechanical: the gates, the threshold check, code owner review of restricted paths, and the release check. A repository can add an automated reviewer as a layer on top of the pipeline. engsys does not include one, and nothing in the pipeline depends on one. Without a reviewer, a person approves every pull request to the default branch. With one, the reviewer approves every pull request to the default branch, and a person is added on top of it for restricted paths and escalations, never instead of it. Otherwise a restricted change could merge with no review.

| Change | Who approves, without an automated reviewer | Who approves, with one |
| --- | --- | --- |
| Pull request to the default branch that touches no restricted path | A maintainer | The automated reviewer |
| Pull request to the default branch that touches a restricted path | A code owner | The automated reviewer and a code owner |
| Pull request that the automated reviewer escalates | Not applicable | The automated reviewer and a person |
| Release: pull request from the default branch to a deployment branch | A maintainer, always, whatever files it changes | The same |
| Deployment after that merge | Nobody: each host pulls the deployment branch and installs it | The same |

**Where a person must approve, they are a required reviewer**, through code owner review or a ruleset's required reviewers, so the change cannot merge without them. A ruleset bypass is never the normal path for such a change. Bypass is break glass, for emergencies only: only an administrator holds it, and each use is recorded and explained afterwards. A repository may name a planned break-glass case that its gates cannot pass by design. That pull request stays minimal and explains the bypass before it merges.

**Stale approvals.** On the default branch and every deployment branch, a new push dismisses earlier approvals, and the most recent push must be approved. An approval of one head never carries over to another.

**A sole maintainer.** Automated accounts author most changes, so the maintainer can approve them. GitHub never counts an author's own approval, so a change the maintainer authors needs a second maintainer, or a recorded emergency bypass.

**Restricted paths** are what a malicious change could use to reach trusted jobs. In a public repository, trusted jobs run the default branch's workflows, CI scripts, and tools on persistent runners, and with write tokens or the promotion App's authority. A change to them that merged would run there afterwards. The list is narrow, and each repository records its own:
- its workflows, CI scripts, and routing guard;
- the lockfile of the trusted tools;
- gate settings, meaning thresholds and check configuration;
- the code that computes gate results;
- promotion and deployment code;
- the automated reviewer's own rules, if the repository has a reviewer.

`CODEOWNERS` lists them, and the default branch requires code owner review, so the rule is mechanical, not the reviewer's judgement. Keep the list narrow: everything else still reaches a person at release.

**The release approval must not depend on which files changed.** A deployment branch shares `CODEOWNERS` with the default branch, so code owner review alone would let a release that touches no restricted path through without a person. The deployment branch's ruleset therefore requires the maintainers as reviewers for every file. Prove it with a test promotion that touches no restricted path.

**An automated reviewer**, if a repository adds one, must meet these conditions:
- It has its own identity, an App separate from the author's.
- It approves through a required check that only its App posts. The layer chooses the check's name. The default branch's ruleset requires that check with the App as its only accepted source. Approvals counted by number are not enough: GitHub counts any eligible approval, so one from a code owner alone would satisfy "an approval from the reviewer or a person". A workflow must never post the check, because a pull request can add a workflow job with the same name.
- The check passes only when the reviewer has approved the current head and a person has approved any escalation of that head. It fails closed: a new push, or a missing or incomplete review, makes it fail until the reviewer reviews again.
- It escalates by requesting changes and requesting a person's review. An escalated head stays blocked by the check even if the review request is removed. Restrict who can dismiss reviews, or anyone with write access can dismiss the requested changes: turn on the pull request rule's dismissal restriction and allow only the maintainers and the reviewer's App, which must dismiss its own requested changes. The check stays the binding control either way.
- It escalates every pull request from a fork, because a path rule cannot catch a malicious change elsewhere, such as in a lockfile.
- Its check counts on the default branch and never on a deployment branch.
- It leaves a record of each decision.

**Adding a reviewer** changes the default branch's ruleset in this order:
1. Narrow `CODEOWNERS` to the restricted paths. Today it may cover every file, and then code owner review would send every pull request to a maintainer.
2. Require code owner review, so a person still approves each change to a restricted path.
3. Require the reviewer's check, with its App as the only accepted source, and remove the general approval count. A reviewer that only posts a check gives no approval, so the count would still send every pull request to a person.
4. Restrict review dismissal to the maintainers and the reviewer's App.

To remove the layer, undo the steps in the opposite order. Restore the approval count before you remove the reviewer's check, so no pull request merges with neither.

*Proposed, pending the pilot:* these GitHub settings (the App-sourced check, review dismissal restrictions, and code owner review on restricted paths alongside it) are being piloted, in engsys and another repository. Treat them as proposed until the pilot's tests pass. The approval rule itself is settled. During the pilot, a repository may keep `CODEOWNERS` covering every file: that is a rollout step, not a conflict with this guidance.

This is safe because a pull request's code executes only on single-use runners, during review and after merge too. The trusted tooling that does execute on persistent runners is restricted. The other mechanical controls: gates fail when a threshold is lowered, and a release needs a check that only an App can post.

## Runners

| Runner | Lifetime | Use |
| --- | --- | --- |
| GitHub-hosted | One job, then destroyed | Control jobs, report readers, Windows and macOS jobs, repositories outside an organization, every job of a pull request from a fork, and every job during a [fallback](#fallback), in a public, private, or internal repository. |
| VM pool | One job, then destroyed | Every job that executes repository code, in a public, private, or internal repository, on every event except a fork's pull request, and any job that needs root, a container engine, or netlink, which the host sandbox blocks. |
| Host pool | Persistent | Data checks, which read files with trusted tools from the default branch, in a public, private, or internal repository. |

On the host pool, never share a runner account across organizations, and keep public and private repositories on separate listeners. A listener registered to an organization serves every repository its runner group allows, under one account, so those repositories' jobs may reach each other's leftover files. One account per repository is a later improvement.

How many runners or VMs a host offers depends on its hardware and is set in its configuration. This guidance assumes no size, and neither may a repository's workflows. Each job takes one runner, and on the VM pool one VM boot. When jobs outnumber free runners, they queue. Size each host when planning its deployment, from the pipelines it serves and its measured memory use.

## Lanes

Every job belongs to one lane. The lane decides where it runs.

| Lane | What the job does | Workflow | Runner |
| --- | --- | --- | --- |
| Control | Picks runners, or checks other jobs' results | Any | GitHub-hosted |
| Data-only | Reads a pull request's files as data, with tools and settings from the default branch | `pull_request_target` | Host pool |
| Code | Executes repository code: builds, tests, type checks with plugins, project scripts | `pull_request`, `push`, `schedule`, `workflow_dispatch` | See [Routing](#routing) |
| Report reader | Reads reports or artifacts that a code-lane run produced | Same workflow as the producer | GitHub-hosted |
| Release | Holds deployment or release credentials | Approved events and refs only | GitHub-hosted, or a dedicated runner (see [Exceptions](#exceptions)) |

Run the data lane's workflow for every event, not only pull requests: a push to the default branch, a pull request into a deployment branch, and the weekly run. On those events it reads the event's own commit, still without executing it. Each lane then has one workflow and one gate, and a check runs in one place only.

## Routing

A guard job runs first, on a GitHub-hosted runner, and picks the runner for each job that is not a control job. The first matching row applies. Anything not listed goes to the VM pool.

| Case | Runner |
| --- | --- |
| The job needs Windows or macOS | GitHub-hosted |
| Any repository, public, private, or internal, while a fallback is active | GitHub-hosted |
| A pull request from a fork, on any pull request event ([decision 7](architecture.md#decision-7--run-outsiders-pull-requests-on-github-hosted-runners)) | GitHub-hosted |
| A repository outside an organization | GitHub-hosted |
| The job needs root, a container engine, or netlink | VM pool |
| A data check: on `pull_request_target`, or on `push`, `schedule`, or `workflow_dispatch` on the protected default branch | Host pool |
| Any job that executes repository code, on any event | VM pool |

### Routing guard

The guard is one job at the start of every workflow that has lane jobs. engsys names it `Choose runners` in each workflow. A ruleset matches a required check by its job name alone, so two workflows' jobs with one name would satisfy one required check. That is safe for the guard only because no ruleset requires it. Give every required job a name that no other workflow uses.

- **Its code** is one standalone Python script that uses only the standard library, so it needs no `uv sync` and no import path. On a pull request, the guard checks out the default branch into its own directory and runs the script from there with `python3 -I`. It never runs code from the pull request.
- **Its inputs** are the event context and Actions variables: the repository's owner type, the event name, the ref and whether it is protected, the labels and runner groups of each pool, the fallback variables, and the mutation settings. Event fields reach the script through `env:`, never through `${{ }}` inside a `run:` step, because a branch name can carry shell commands.
- **Its outputs** are `runs-on` values, each a JSON string, and the mutation settings:

  | Output | Value | Present |
  | --- | --- | --- |
  | `data-runner` | `{"group": "<group>", "labels": "<label>"}` for a self-hosted pool, or `"<image>"` for GitHub-hosted. The VM pool on an event that is not a data-check event | Always |
  | `code-runner` | The same form, for jobs that execute repository code | Except on `pull_request_target` |
  | `privileged-runner` | The VM pool, or GitHub-hosted during a fallback, for jobs that need root, a container engine, or netlink | Except on `pull_request_target`, and in a repository that uses no VM pool |
  | `pull-request-source` | `same-repository` or `fork`, from the head and base repositories. A missing head repository, as from a deleted fork, counts as a fork | On pull request events |
  | `shards-per-job` | Mutation shards per job on the chosen code-lane runner | Always |
  | `max-jobs`, `min-mutants-per-shard` | The other mutation settings, validated | Always |

  A job that needs an output its run does not publish fails, so a misrouted job never runs. Windows and macOS jobs name their GitHub-hosted image directly.
- **Jobs read the answer** with `runs-on: ${{ fromJSON(needs.guard.outputs.code-runner) }}`, or `data-runner` in the data-only lane.
- **It fails closed.** It validates every setting on every run, not only those the run uses, so a bad value shows at once. A missing or invalid label, group, or mutation setting fails the guard, and every job that needs it fails with it. The fallback image must be a pinned GitHub-hosted image, never a floating or self-hosted label, and the two pools must not share a label or group. `ENGSYS_HOSTED_LABEL` is required on every run, because a fallback or a fork's pull request can need it at any time. An absent `ENGSYS_FALLBACK` or `ENGSYS_FALLBACK_FORCE` is normal and means no fallback. Any value other than `true` fails.

Runner groups enforce the routing on GitHub's side, apart from the guard:

- The host pool's group lists each allowed workflow exactly, as `organization/repository/.github/workflows/file.yml@refs/heads/<default branch>`, with no patterns. A `pull_request` workflow runs from a merge ref, so it never matches. A pull request that edits its own `runs-on` cannot get a persistent runner to execute its code.
- Host-pool workflows are never reusable. Each host-pool job also fails at once unless `github.event_name` is one its workflow allows, so a call from another workflow cannot use it.
- The VM pool's group lists its enrolled repositories and allows all of their workflows, because pull request runs use merge refs that a workflow restriction would not match. Release jobs never use it.

Before you rely on the restriction, check that a `pull_request_target` run matches its exact workflow entry. Compare the entry with the workflow's path and the default branch, and turn the group's workflow restriction on. Then open a test pull request from a branch of the same repository, with no [fallback](#fallback) active, and confirm that its data job started on the host pool. If the job stays queued, the entry is wrong. With the restriction off, the job reaches the pool whatever the entry says. A fork's pull request and a fallback send every job to GitHub-hosted runners. Neither case tests the entry.

## Data-only lane

The data-only lane runs short checks of a pull request on the persistent runners without executing anything from it. A job may join the lane only if every rule below holds:

1. **The workflow comes from the default branch.** Use `pull_request_target`, which always loads the workflow file from the base branch, so the pull request cannot change the job list, the steps, or the tools.
2. **The tools come from the default branch.** Check out the default branch into `trusted/` at the workflow's own commit. Install each tool there from the default branch's hash-pinned lockfile, with no package source the pull request names and without installing any project from the pull request. Never run `uv`, a build backend, a script, or an action from the pull request's files. A dependency audit parses the pull request's lockfile as data, refuses any source other than the registry, and installs nothing from it.
3. **The settings come from the default branch.** Pass every tool the default branch's settings explicitly, and turn off its discovery of settings and ignore files in the pull request's files. A pull request cannot silence its own findings unseen: the reviewer, a person or an automated reviewer, sees every inline suppression it adds, such as `noqa`, `nosec`, or an allow comment. A check lists them for the reviewer, or the tool ignores inline suppressions where existing code allows it.
4. **The files are inert.** Do not use a checkout action for the pull request's files. Fetch the pull request's commit into a fresh repository with Git's system and global settings disabled (`GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`). List its tree from Git objects, and refuse the run if the tree holds a symbolic link or a submodule. Write out only regular files, without filters, text conversion, or Git LFS, so no attribute in the pull request can make Git run a command. Check the written files for links again before any tool runs.
5. **The job has no authority.** Set `permissions: {}` for the workflow, and grant `contents: read` only to a job that needs it. Give the job no secrets and no deployment environment: a `pull_request_target` run's ref is the default branch, so an environment limited to the default branch would admit it.
6. **The job cannot reach the runner's own state.** Run job processes so that they cannot read the runner's registration or credentials. Give each job a fresh home and temporary directory, no cache, and bounded output. Run every tool that can print what it finds with redaction on.
7. **Its results are required.** One always-evaluated job, `File checks gate`, checks every lane job expected for the event and fails unless each one concluded `success`. A skipped job fails it too, because GitHub reports a skipped job as passing to a required check. Require it on the default branch.
8. **The event is allowed for the lane's workflows only.** GitHub blocks `pull_request_target` on affected public repositories by default, unless an Actions policy allows it. Create an Actions policy at the repository or organization, under **Settings → Actions → Policies**:
   - **Enforcement:** Active.
   - **Workflows:** each workflow file that uses `pull_request_target`, by its exact path: the lane's workflows, and any other check that runs from the default branch, such as a secret-holding check or a promotion check. Never target every workflow: the event list is an allowlist, and it would block every other event for the workflows it targets.
   - **Restrict events:** `pull_request_target`, plus every other event that a targeted workflow uses: `workflow_run` when a promotion check also runs again after CI is rerun or finishes, and `push`, `schedule` and `workflow_dispatch` when a lane's workflow also checks the default branch. A targeted workflow never runs on an event that the list leaves out. GitHub shows that run as a startup failure, but no check fails.

   An organization's existing policy may already apply, so check the policy in force for each repository.

Fork approval does not hold `pull_request_target` runs, so a fork's data-only run starts at once. Give each lane workflow a concurrency group per pull request that cancels superseded runs.

The remaining risk is that a tool mishandles a hostile file. Rule 6 limits what such a fault can reach.

## Report readers

A job that reads a report produced by a code-lane run reads data that the pull request's code produced. It never runs on the host pool. Run it on a GitHub-hosted runner in the same workflow, with its logic and thresholds from the default branch. A threshold checked inside the producing job, such as coverage right after the tests, only catches mistakes: the pull request's code ran in that job and could rewrite the result. Such a step may show a failure early, but the gate relies on the report reader. Inputs that decide what runs, such as a mutation plan, are computed by a job that never ran the code under test, from the files as data, with the default branch's code. Evidence that authorizes a release comes from the release pull request's own run. Its head must be the default branch's reviewed tip, so that run tests reviewed code. Evidence never comes from any other pull request's run. A report reader checks each report's run, attempt, and expected identity before it reads the content. Its result gates merging only. It is not evidence for any later trust decision until reports are collected apart from the jobs that produced them.

## Gates

A repository requires its gate jobs, not each job. Each gate runs always (`if: always()`), even when a job it depends on failed. It lists the jobs expected for its event, including each matrix entry, and fails unless each one concluded `success`: a failed, cancelled, skipped, neutral, or missing job fails it. GitHub reports a skipped job as passing to a required check, so a pull request that adds `if: false` to a job must not get past the gate. The only allowed skip is a mutation job when an independently verified plan has no mutants. A job that the event does not run, such as a pull-request-only check on a push, is not expected.

GitHub matches a required check by name, so any workflow in the repository can report a check with a gate's name. A pull request can add one to its own workflow. The gates therefore stop mistakes, not attacks:

- `File checks gate` comes from the default branch's workflow.
- The code lane's gate comes from the `pull_request` workflow, which the pull request can edit.

Against a pull request that edits or imitates a gate, the controls are code owner review, because workflows and gate settings are restricted paths, and a threshold check. The threshold check fails when a pull request lowers a coverage, mutation, or other quality threshold. A code owner's approval clears it, so a justified change can still merge. A later release adds a check that only an App can post, after it verifies the run's workflow, revision, attempt, and expected jobs. Promotion already relies on such a check.

## Mutation

The [mutation contract](mutation.md) owns the scope of each event, the shard plan, and the scoring rules. A shard is a batch of mutants, never one mutant: a mutant takes seconds to test, while a job takes far longer to start.

These Actions variables set the layout:

| Variable | Meaning |
| --- | --- |
| `ENGSYS_MUTATION_SHARDS_PER_JOB` | Shards one job runs in parallel on the self-hosted code-lane runner. Set it from that runner's measured CPU and memory. |
| `ENGSYS_HOSTED_MUTATION_SHARDS_PER_JOB` | The same, for GitHub-hosted runners during a fallback. |
| `ENGSYS_MUTATION_MAX_JOBS` | The most mutation jobs one run may start, at most 256, GitHub's matrix limit. |
| `ENGSYS_MUTATION_MIN_MUTANTS_PER_SHARD` | The fewest mutants worth a shard, so a small change does not pay for many shards. |

Each must be a positive whole number, or the guard fails. A planning job on a GitHub-hosted runner, which never runs the code under test, plans the run with the default branch's planner, reading the commit's files as data, and outputs the job list:

- With no mutants in scope, the plan records a verified empty scope and no mutation job starts. The merge job passes when the run scores only changed code, and fails when the run scores all of the code, where an empty plan means that something is wrong.
- Otherwise, shards = mutants ÷ `ENGSYS_MUTATION_MIN_MUTANTS_PER_SHARD`, rounded down, at least one, and at most shards per job × `ENGSYS_MUTATION_MAX_JOBS`. Every mutant goes to exactly one shard.
- Jobs = shards ÷ shards per job, rounded up.

Each mutation job runs its shards in parallel, each in its own workspace. An always-evaluated merge job, a report reader, checks that every planned mutant has exactly one result and computes the score.

## Fallback

Repositories fall back to GitHub-hosted runners when the self-hosted runners are down, whatever their visibility: public, private, and internal repositories wait on the same pools, so they fall back the same way. Self-hosted runners are faster, and GitHub-hosted runners keep work moving meanwhile. A public repository's GitHub-hosted jobs cost nothing. A private or internal repository's fallback uses the account's included GitHub-hosted minutes, and minutes beyond them are billed. [GitHub Actions billing](https://docs.github.com/en/actions/concepts/billing-and-usage)

1. A monitor runs on the monitoring host, the machine that already scrapes the pools' metrics, on hardware separate from the runners. It reads the metrics that the [operations guide](operations.md) defines and the GitHub API, and decides that a pool is down by the conditions below.
2. When a pool is down, the monitor sets the Actions variable `ENGSYS_FALLBACK` to `true` in each covered repository, public, private, or internal. The guard then routes every new run of that repository to GitHub-hosted runners. Job and check names stay the same, so required checks need no change.
3. The monitor then restarts waiting runs as described in [Restarting waiting runs](#restarting-waiting-runs).
4. While the fallback is active, the monitor runs a canary job on each pool at a configured interval. A pool is healthy again when its canary has passed and no down condition has held for `RECOVER_SEC` (default 900). The monitor then deletes `ENGSYS_FALLBACK`. Running jobs finish where they are.

An operator forces a fallback, for example for planned maintenance, by setting `ENGSYS_FALLBACK_FORCE` to `true`. The monitor never sets or deletes it.

A fallback needs `ENGSYS_HOSTED_LABEL`. When either fallback variable is `true` and the label is missing, the guard fails the run with an error that names the label, rather than send its jobs to the pool that is down.

### When a pool is down

Each threshold is a monitor setting. The defaults are starting points; calibrate them against the pools' observed behaviour.

| Pool | Down when any of these holds for `FALLBACK_AFTER_SEC` (default 300) |
| --- | --- |
| VM pool | The controller's metrics are stale: `engsys_vm_generated_timestamp_seconds` is older than `STALE_SEC` (default 120). |
| VM pool | Jobs wait while no job starts: `engsys_vm_oldest_demand_timestamp_seconds` is older than `QUEUE_SEC` (default 600), and no VM has taken a job in that time. This covers a pressure limit of zero, failing registrations, VMs that boot but never take a job, and a broken VM network. |
| VM pool | The host's metrics cannot be scraped. |
| Host pool | No listener of the pool's label is online: `engsys_runner_online` is zero for all of them, or GitHub reports them offline. |
| Host pool | The listeners' metrics are stale: `engsys_metrics_generated_timestamp_seconds` is older than `STALE_SEC`. |
| Host pool | A job has waited for the pool's label longer than `QUEUE_SEC` while no listener has taken a job. |
| Either | The pool's canary has failed. |

A busy pool is not down. Jobs that queue while runners are completing work wait for one; fallback is for failure, not overflow.

### Restarting waiting runs

Restarting is a recovery step, so it follows a fixed procedure:

1. It covers only the enrolled check workflows. It never touches release or deployment runs.
2. Before it cancels a run, the monitor records the run's ID, attempt, and head commit.
3. It cancels a run only if one of its jobs waits for a self-hosted runner. Cancelling stops the run's other jobs too; the restarted run repeats them.
4. After the cancel completes, the monitor reruns all of the run's jobs only if the pull request's head, or the branch's tip, is still the run's commit. Otherwise a newer run exists, and it does nothing. A full rerun repeats the guard, which now chooses GitHub-hosted runners.
5. Every step can be repeated, so a monitor that stops part way resumes from its record.

### The monitor

engsys builds the monitor as a shared platform component, with its own installer, tests, and gates. One monitor serves every repository that the pools serve, public, private, or internal.

**Its App** has these permissions and no others:

| Permission | Access | Use |
| --- | --- | --- |
| Repository: Variables | Read and write | Set and delete `ENGSYS_FALLBACK` |
| Repository: Actions | Read and write | Find waiting runs, cancel and rerun them, and start canary runs |
| Repository: Metadata | Read | Required by GitHub |
| Organization: Self-hosted runners | Read | See whether each pool's runners are online |

It is installed on the organizations whose repositories fall back, for the selected repositories only, of any visibility. Its key stays on the monitoring host, readable only by the monitor's account. GitHub grants variable access per repository, not per variable, so the guard validates every label, group, and mutation value it reads, and the monitor logs every change it makes.

**Its configuration** lives on the monitoring host:

- the repositories it covers: every repository its App is installed on, public, private, or internal, or a list of `organization/name` entries that narrows them;
- for each repository, the check workflows it may restart, by file name. A repository with none listed still falls back, but its waiting runs are not restarted;
- the canary repository and workflow for each pool;
- the pools' metrics endpoints and the thresholds above.

An operator can set or clear `ENGSYS_FALLBACK_FORCE` in every covered repository with one monitor command, for planned maintenance.

**How it decides** where the table above leaves a choice:

- A pool whose metrics come from several endpoints counts as stale or unscraped only when no endpoint has a fresh series. Losing one host of several loses capacity; it does not take the pool down.
- A host pool's series count only when their `pool` label is the pool's label.
- A job is taken when GitHub reports a job with the pool's label started in a covered repository, or, for the VM pool, when `engsys_vm_busy` rises.
- A canary that has not finished by the next canary interval counts as failed, and the monitor cancels it.
- When `ENGSYS_FALLBACK` is set and the monitor has no record of setting it, for example after its state was lost, it treats every pool as down until each pool's canary passes.
- A state file that is not valid does not stop the monitor. The monitor renames it to a new `state.json.invalid-<random>` file, so an earlier one is kept, counts one pass error, and goes on with no record, as after a lost state. Restarts that were still pending are not carried over, so check each of those files for runs that were cancelled and not rerun.
- In alert-only mode it runs no canary, so a pool's alert clears once no down condition has held for `RECOVER_SEC`.
- It reports through its journal and the `engsys_monitor_` metrics in the node exporter's textfile directory: each pool's state and conditions, the repositories with `ENGSYS_FALLBACK` set, pending restarts, pass errors, and each scheduled workflow's last success.

**Each repository provides:**

1. The App installed on it. Its visibility may be public, private, or internal.
2. A guard that reads `ENGSYS_FALLBACK` and `ENGSYS_FALLBACK_FORCE` and routes to GitHub-hosted runners when either is `true`, with `ENGSYS_HOSTED_LABEL` and `ENGSYS_HOSTED_MUTATION_SHARDS_PER_JOB` set. Without `ENGSYS_HOSTED_LABEL` the guard fails every run, in a public, private, or internal repository.
3. Jobs that pass on GitHub-hosted runners, as described below.
4. A list of its check workflows that the monitor may restart. Release, deployment, and promotion workflows are never on it.

The canary workflow lives in one repository the operator chooses, public, private, or internal. It runs on `workflow_dispatch` only, executes nothing from any pull request, and reports success when a runner of the pool takes it. It takes the host pool from the guard's `data-runner` output and the VM pool from its `privileged-runner` output, which name those pools in a repository of any visibility.

Every job of a covered repository must run correctly on both kinds of runner: the same pinned tool versions, the same operating system release, no host-only paths, and no reliance on a local cache.

## Test plan by event

We recommend this test plan, which follows the [pipeline standard](pipeline.md). [The gates](gates.md) explains it in full, with each check for each event. Each event runs what it needs, and a release trusts no earlier result:

| Event | What runs |
| --- | --- |
| A pull request into the default branch | Every check. Mutation covers only the functions that the pull request changes, and never more than the diff. A change to the tests, the test settings or the lockfile adds no mutants, so the reviewer checks it, and the release's full run scores every mutant. The run passes if only one mutant survives and the pull request exempts no mutant. A mutant that the pull request exempts counts toward that one, and a timeout or a crash is not a survivor. The result names every mutant left and every exemption that the pull request adds, with its reason. |
| A push to the default branch | Every check except mutation. It warns early when a merge broke something, but a release does not depend on it. |
| A pull request into a deployment branch, which is a release | Every check of both lanes, mutation over all of the code included. The code lane tests the merge commit that the deployment branch would get. |
| The weekly schedule | Every check, with mutation over all of the code. It finds drift that no single change shows, for example a new advisory or a tool version that the lockfile does not pin. |

The release's own run is the only run that the release check accepts. A pull request into `main` tests only what it changed, so an earlier run can miss a weakness in code that it did not touch, and a push run can be days older than the release. The release's run takes longer than a pull request's, because it scores every mutant, so start it when the release pull request opens.

The release gate is pass or fail on that run. Do not compare a release's score with the last release's to block it. The score moves for reasons that are not defects, for example when well-tested code is deleted, and a gate that blocks a good release teaches people to bypass it. To keep a higher bar, raise the threshold in the default branch's gate settings when the score leaves room. Lowering a threshold needs a maintainer's approval, so the higher bar holds.

### Gate metrics

Record each gate's result as metrics, and watch them on a dashboard. They do not block anything. Record at least:

- the mutation score, with killed, survived, no-test and timed-out counts;
- line coverage and the unit test count, with skipped tests;
- each job's queue wait and run time, kept apart, and the time of mutation all up;
- what started the run, a pull request, a release, a push or the weekly schedule, so that a release's longer run never shares a line with a pull request's.

A metric that drifts is a reason to look, for example a mutation score that falls from release to release while it stays above the threshold. engsys's plan for this is in [#179](https://github.com/TeneoGroupLLC-WA/engsys/issues/179).

## Promotion and deployment

Promotion moves a verified default-branch commit to a deployment branch through a pull request that a maintainer approves, whatever files it changes. The promotion App verifies the release pull request's own run for that exact commit, its workflow, jobs, and results, and posts a check that only it can post. A deployment branch requires a pull request from the default branch, that check, and a maintainer's approval through the ruleset's required reviewers from the first promotion on, and blocks direct pushes, force pushes, and deletion. The gates' names can be imitated, so a deployment branch relies on the App's check rather than on them. Only an administrator may bypass it, in an emergency. The [deployment contract](deployment.md) has the full rules.

With pull deployment, approving the pull request into the deployment branch is the only human approval in a release. Nothing after it waits for a person.

Prefer pull deployment: a timer on the target fetches the deployment branch with a read-only credential, checks that it moved forward to the promoted commit, and installs it. No CI runner then holds deployment credentials. A service that runs a container image deploys the image that CI built and scanned, by its digest.

## Job rules

- Set `permissions: {}` at the top of every workflow and grant each job only what it needs. Pin every third-party action by full commit SHA.
- Check out the exact commit under test, with `persist-credentials: false`.
- Pass event fields to scripts through `env:`, never through `${{ }}` inside a `run:` step.
- Never run a job that holds a secret for a pull request from a fork, on any event. GitHub withholds secrets from a fork's `pull_request` runs, but not from `pull_request_target` runs or environments. Such a job reads the guard's `pull-request-source` output and, for a fork, fails with a message asking a maintainer to scan the pull request, without receiving the secret. A maintainer clears it by running the scan from a manually triggered workflow, which fetches the pull request as data, runs on a GitHub-hosted runner, and posts the result on the pull request's head commit. Wherever a secret-holding check runs, it prints counts, never the matched text.
- Keep credentials out of pull request reach. Put each secret in a deployment environment, never in repository secrets, which a same-repository pull request can read. Require reviewers only on release credentials. Restrict the other environments to the branches or tags that need them, so no job waits for a person. An environment cannot restrict which workflow uses it: any workflow running on an allowed branch can. Where that matters, keep the credential outside GitHub and issue it through a broker that checks the job's OIDC token, including its `job_workflow_ref` and event. Give a secret to a `pull_request_target` job only as a recorded exception, for a check that must run before a same-repository pull request merges. Such a job never runs for a fork, takes its code from the default branch, and reads the pull request only as Git objects. Treat artifacts from pull request runs as untrusted data.
- Give each check its own job, with a name unique across the repository's workflows, so a failure names its cause without opening the logs. A threshold on a job's own output is a named step in that job.
- Keep each VM job's `timeout-minutes` below the VM lifetime cap minus the VM idle time.
- Carry no cache between jobs of different trust levels.
- Read all parallelism from configuration.
- Pin runner images to an exact operating system release, the same on the VM pool and GitHub-hosted runners.
- Keep check names stable. A rename needs a coordinated ruleset change.

## Repository setup

Each repository sets these up itself, and its CI/CD document records them. Organization, account, and runner group names stay in the private deployment inventory, not in committed documents.

| Item | Setting |
| --- | --- |
| Actions variables | `ENGSYS_RUNNER_LABEL` and `ENGSYS_GITHUB_RUNNER_GROUP` for the host pool; `ENGSYS_VM_LABEL` and `ENGSYS_VM_RUNNER_GROUP` for the VM pool; `ENGSYS_HOSTED_LABEL`, an exact GitHub-hosted image; the mutation variables. `ENGSYS_FALLBACK` belongs to the monitor and `ENGSYS_FALLBACK_FORCE` to operators. |
| Runner groups | The host pool's group: selected repositories, each allowed workflow listed exactly. Public and private repositories use separate host pool groups and listeners. The VM pool's group: public repositories allowed, the enrolled repositories selected, all workflows. |
| VM pool enrollment | The host operator adds the repository, as `organization/name`, to the VM pool's settings: every repository that the pools serve. |
| Apps | One App per duty, each with its own key: the VM pool's registrar, installed on the organization; the promotion App; the deployment App, with contents read on the deployed repository only; the monitor App. |
| Rulesets | *Proposed, pending the pilot.* The default branch requires a pull request, one approval, code owner review, `File checks gate`, the code lane's gate, and the threshold check. It dismisses stale approvals on a new push and requires approval of the most recent push. Only the maintainers may dismiss reviews. A repository that adds an automated reviewer changes this as [Human oversight](#human-oversight) describes. A deployment branch requires what [Promotion and deployment](#promotion-and-deployment) lists, with the maintainers as required reviewers for every file, stale approvals dismissed, and approval of the most recent push required. All block force pushes and deletion. |
| Code owners | `CODEOWNERS` lists the [restricted paths](#human-oversight) only. Keep gate settings in their own file, apart from ordinary project settings, so that a routine change to the latter needs no person. |
| Actions settings | Fork approval set to **Require approval for all external contributors**, the data-only lane's Actions policy, and no secrets or write tokens for workflows from forks. |
| Secrets | In deployment environments: release credentials with required reviewers, the rest restricted by branch or tag, and by an OIDC broker where the workflow must be checked too. |

## Exceptions

A repository records each exception in its own CI/CD document, with the reason and the control that replaces the rule. A runner that deploys from a deployment branch is the expected exception until the repository moves to pull deployment. It gets its own runner and runner group, restricted to the deployment workflow on the deployment branches, separate from every CI runner.
