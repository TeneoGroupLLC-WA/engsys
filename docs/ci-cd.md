# CI/CD specification

Status: proposed. This page is the single contract for how engsys builds, tests, promotes, and deploys code. The pipeline below is engsys's own. Enrolled repositories follow the same rules and runner routing, and their [language profile](technical-design.md#standard-checks-and-outcomes) chooses their jobs. The pull request that implements this page also updates the [technical design](technical-design.md), [architecture](architecture.md), and [deployment](deployment.md) contracts where it changes them.

## The rule

**Code that has not been reviewed runs only on a runner that is destroyed after the job. Reviewed code may run on a persistent runner only in a private repository whose writers are all trusted.**

Running repository code includes more than tests. Building the package, `uv sync`, project scripts, test fixtures, and tool plugins that the repository's configuration names all run repository code. Every current CI job does. A pull request also controls its own workflow file, so a pull request job can run anything, whatever the workflow on the default branch does. Routing is therefore decided by the repository's visibility, the event, and whether the code is reviewed, never by what a step is meant to do.

## Runner classes

| Runner | Lifetime | Use it for |
| --- | --- | --- |
| GitHub-hosted | One job, then destroyed | The routing guard and the final gate. Windows and macOS jobs. Repositories outside an organization. A public repository's jobs during a [fallback](#fallback). |
| VM pool | One job, then destroyed | Every Linux job of a public repository. Every pull request job. Jobs that need root, a container engine, or netlink, which the host sandbox blocks. |
| Host pool | Persistent | Default-branch jobs of a private repository whose writers are all trusted. |

How many runners or VMs a host offers depends on its hardware and is set in its configuration. Nothing in this contract assumes a size. Each job takes one runner, and on the VM pool one VM boot. When jobs outnumber free runners, they queue. One VM pool can serve every configured organization, within its host's limits ([VM runner contract](vm-runners.md)).

## Routing

The first matching row applies. Anything not listed goes to the VM pool.

| Repository | Event | Runner |
| --- | --- | --- |
| Public | Any, while a fallback is active | GitHub-hosted |
| Outside an organization | Any | GitHub-hosted |
| Any | Pull request, from the same repository or a fork | VM pool. A fork's run starts after a maintainer approves it. |
| Public | Push, manual dispatch, schedule | VM pool |
| Private or internal, trusted writers | Push or manual dispatch on the protected default branch | Host pool |
| Private or internal | Schedule, or any other event | VM pool |

A guard job, `Deployed configuration`, picks the runner on a GitHub-hosted runner. On a pull request it checks out and runs the guard logic from the default branch, not from the pull request, so a pull request cannot change its own routing. It reads the repository's visibility, the event, and the Actions variables for the labels, groups, and fallback. It fails closed: a missing or invalid setting fails the run.

Runner groups enforce the routing on GitHub's side. The VM pool's group allows only the enrolled repositories and all of their workflows, because pull request runs use merge refs that a workflow restriction would not match. The host pool's group allows only the reviewed default-branch workflow, so a pull request that edits its own `runs-on` cannot reach a persistent runner.

Set the fork approval policy of every public repository to **Require approval for all external contributors**. That policy does not cover organization members and collaborators, whose pull requests run at once on the VM pool. Read a pull request's workflow and build changes before approving its run.

## Pipelines

### Pull request

Runs on every pull request to the default branch, on GitHub's merge revision. Where a merge queue is enabled, the same jobs also run on `merge_group`.

| Job | Gate |
| --- | --- |
| `Deployed configuration` | Picks the runner. |
| `Lint`, `Format`, `Type check`, `Config template`, `Static analysis`, `Dependency audit`, `Secret scan` | One job per tool, so the failing check names the cause. |
| `Unit tests` | Runs the tests once under coverage, then checks the 90% coverage threshold in the same job. |
| `Mutation tests` | Starts after `Unit tests` passes. Scores the changed functions against the 85% threshold. See [Mutation](#mutation). |
| `CI gate` | Runs always. Passes only when every job above passed, and fails on a skipped, cancelled, or missing job. |

Require `CI gate` on the default branch. The gate's list of jobs lives in the workflow, which a pull request can edit, so the gate is only as strong as the review of workflow changes. Require a code owner's approval for any change under `.github/`. A later release replaces this with a check that only an App can post after it verifies the run's workflow and results.

### Default branch

Runs after every push to the protected default branch, on the pushed commit, with the same jobs as the pull request pipeline. Mutation scores every mutant in the changed files. A weekly scheduled run scans dependencies and secrets again and scores the whole package. Scheduled runs never deploy.

### Mutation

The [mutation contract](mutation.md) owns the scope of each event, the shard plan, and the scoring rules. A shard is a batch of mutants, not one mutant. Each mutant takes seconds to test, while a job takes much longer to start, so a job per mutant would spend nearly all its time starting.

- **Shards per job** match the runner's vCPUs, read from an Actions variable for the current runner target.
- **Jobs** grow with the change, up to a configured maximum. A small change uses one job. A large one spreads its shards over several jobs, each on its own VM.
- An always-evaluated merge job checks every shard against the plan and computes the score. Until results are collected apart from the jobs that produced them, a score from a pull request run gates merging, not trust.

### Promotion

Promotion moves a verified default-branch commit to the deployment branch. The [deployment contract](deployment.md) has the full rules. In short:

1. The default-branch pipeline passes on the commit, including `CI gate`.
2. The promotion App verifies the latest push run for that exact commit: its workflow, its jobs, and their results. It checks that the commit is the tip of the default branch and descends from the last promoted commit, then posts `engsys / verified main commit` on it. The deployment branch's ruleset expects that check from that App only.
3. The App opens a pull request from the default branch to the deployment branch.
4. A code owner approves and merges it with a merge commit.

The deployment branch requires the pull request, a code-owner approval, `Unit tests`, `Mutation tests`, `CI gate`, and the App's check. Only an administrator may bypass them, in an emergency.

### Deployment

engsys deploys its own host services by pull. A root timer on each host, at a configured interval, fetches the deployment branch with a read-only App token. It checks that the branch moved forward and that its tree matches the promoted commit, then installs each component and records the outcome. A failed install holds that release until the branch moves, the settings change, or an operator retries it. A service that runs a container image deploys instead the image that CI built and scanned, by its digest. The [deployment contract](deployment.md) and [operations guide](operations.md) cover holds, retries, rollback, and metrics.

## Fallback

Public repositories fall back to GitHub-hosted runners when the self-hosted runners are down. Self-hosted runners are faster, and GitHub-hosted runners keep the work moving meanwhile. Private repositories have no fallback: their jobs wait until the self-hosted runners return.

1. A monitor checks the self-hosted runners: the VM controller and the host listeners. It runs as a scheduled workflow on GitHub-hosted runners, so it still runs when the host is down.
2. When a runner is down, the monitor sets the fallback variable in each public enrolled repository. The guard then routes every new run of that repository to GitHub-hosted runners. Job and check names stay the same, so required checks need no change.
3. At the same moment the monitor cancels that repository's runs that are waiting for a self-hosted runner and starts them again, so they move to GitHub-hosted runners at once.
4. When the runners have been healthy for a configured time, the monitor clears the variable. New runs go back to the self-hosted runners. Running jobs finish where they are.

The monitor's App can write Actions variables and rerun workflows. Its key lives in a deployment environment that only the default branch can use, so no pull request can read it. Every job of a public repository must run correctly on both kinds of runner: the same pinned tool versions, no host-only paths, and no reliance on a local cache.

## Job rules

- Check out the exact commit under test, with `persist-credentials: false`. Grant `contents: read` and nothing more. Pin every third-party action by full commit SHA.
- Keep credentials out of pull request reach. Put each secret in a deployment environment limited to the default branch, and never in repository secrets that a same-repository pull request can read. Jobs that hold deployment or release credentials run on GitHub-hosted runners, only on approved events and refs, and treat artifacts from pull request runs as untrusted data.
- Give each check its own job, so a failure names its cause without opening the logs.
- Keep each job's `timeout-minutes` below the VM lifetime cap minus the VM idle time.
- Carry no cache between jobs of different trust levels. VM jobs start without a download cache.
- Read parallelism from configuration. No workflow fixes a shard or worker count.
- Name checks once and keep the names stable. A rename needs a coordinated change to the rulesets that require it.

## Changes from today

| Today | Change |
| --- | --- |
| engsys's pull request jobs run on GitHub-hosted runners. Its default-branch Linux jobs run on persistent host runners, although engsys is public. | Route every engsys Linux job to the VM pool. Retire those host runners once the VM pool has carried a week of engsys runs. |
| The VM pool serves one organization. | Serve every configured organization ([#38](https://github.com/TeneoGroupLLC-WA/engsys/pull/38), in review). |
| Pull requests run only unit tests, coverage, and mutation. | Pull requests run the same jobs as the default branch. |
| `Coverage` is a separate job that sets up a second runner to read the report from `Unit tests`. | Check coverage inside `Unit tests`. Remove `Coverage` and `PR coverage` from the rulesets that require them. |
| Both pipelines score every mutant in the package, and the pull request workflow fixes four shards on one job. | Use the [mutation contract](mutation.md)'s scopes, read shard counts from configuration, and spread large runs over several jobs. |
| The guard runs code from the commit under test. | On pull requests, run the guard logic from the default branch. |
| No fallback exists. | Add the monitor and the fallback variable for public repositories. |
| The `Promotion source` workflow used `pull_request_target`, which GitHub blocks on public repositories by default. | Removed ([#37](https://github.com/TeneoGroupLLC-WA/engsys/pull/37)). The App's check proves where the promoted commit came from. |

## Decisions

- Each static check stays its own job, so the failing check names the cause.
- Mutation scope follows the [mutation contract](mutation.md).
- No pool size is assumed. Each host's capacity is set in its configuration.
- Pull request jobs always run on single-use runners.
- Public repositories fall back to GitHub-hosted runners automatically when the self-hosted runners are down, and waiting runs restart there. Private repositories wait.
