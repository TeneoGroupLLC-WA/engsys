# CI/CD guidance

Status: proposed. This page sets the rules every repository that engsys serves follows to build, test, promote, and deploy code. It says what must be true, not which jobs a repository has. Each repository records how it follows these rules in its own document. [How engsys follows this guidance](ci-cd-engsys.md) is the reference example. The pull request that implements this page updates the [technical design](technical-design.md), [architecture](architecture.md), and [deployment](deployment.md) contracts where it changes them.

## The rule

**Code that has not been reviewed runs only on a runner that is destroyed after the job. Reviewed code may run on a persistent runner only in a private repository whose writers are all trusted. A persistent runner may read unreviewed files as data, only from a workflow and tools that the pull request cannot change.**

Running repository code includes more than tests. Building the package, `uv sync`, `uv run`, project scripts, test fixtures, and tool plugins that the repository's configuration names all run repository code.

A pull request controls its own workflow file. A job in a `pull_request` workflow can therefore run anything, whatever the default branch's version of that job does. "This job only reads files" holds only when the pull request cannot change the job. The [data-only lane](#data-only-lane) is built on that condition.

## Runners

| Runner | Lifetime | Use |
| --- | --- | --- |
| GitHub-hosted | One job, then destroyed | Control jobs, report readers, Windows and macOS jobs, repositories outside an organization, and a public repository's jobs during a [fallback](#fallback). |
| VM pool | One job, then destroyed | Jobs that run unreviewed code, jobs of a public repository that run code, and jobs that need root, a container engine, or netlink, which the host sandbox blocks. |
| Host pool | Persistent | The data-only lane, and default-branch jobs that run code in a private repository whose writers are all trusted. |

How many runners or VMs a host offers depends on its hardware and is set in its configuration. This guidance assumes no size, and neither may a repository's workflows. Each job takes one runner, and on the VM pool one VM boot. When jobs outnumber free runners, they queue. Size each host when planning its deployment, from the pipelines it serves and its measured memory use.

## Lanes

Every job belongs to one lane. The lane decides where it runs.

| Lane | What the job does | Workflow | Runner |
| --- | --- | --- | --- |
| Control | Picks runners, or checks other jobs' results | Any | GitHub-hosted |
| Data-only | Reads repository files as data, with tools and settings from the default branch | `pull_request_target` on pull requests; `push` on the default branch | Host pool |
| Code | Runs repository code: builds, tests, type checks with plugins, project scripts | `pull_request` or `push` | VM pool, or the host pool for reviewed code of a trusted private repository |
| Report reader | Reads reports or artifacts that a code-lane run produced | Same workflow as the producer | GitHub-hosted, or inside the producing job |
| Release | Holds deployment or release credentials | Approved events and refs only | GitHub-hosted, or a dedicated runner (see [Exceptions](#exceptions)) |

## Routing

A guard job runs first, on a GitHub-hosted runner, and picks the runner for each code-lane job. The first matching row applies. Anything not listed goes to the VM pool.

| Repository | Event | Code-lane runner |
| --- | --- | --- |
| Public | Any, while a fallback is active | GitHub-hosted |
| Outside an organization | Any | GitHub-hosted |
| Any | Pull request, from the same repository or a fork | VM pool |
| Public | Push, manual dispatch, schedule | VM pool |
| Private or internal, trusted writers | Push or manual dispatch on the protected default branch | Host pool |
| Private or internal | Schedule, or any other event | VM pool |

The guard fails closed: a missing or invalid setting fails the run. On a pull request, the guard runs its logic from the default branch, not from the pull request, so a pull request cannot change its own routing.

Runner groups enforce the routing on GitHub's side:

- The VM pool's group allows only enrolled repositories, and all of their workflows. Pull request runs use merge refs, which a workflow restriction would not match.
- The host pool's group allows only workflows loaded from the protected default branch. `pull_request_target` loads from there, so the data-only lane qualifies. A `pull_request` workflow does not, so a pull request that edits its own `runs-on` cannot reach a persistent runner.

Set the fork approval policy of every public repository to **Require approval for all external contributors**. That policy does not cover organization members and collaborators, whose pull requests run at once. Read a pull request's workflow and build changes before approving its run.

## Data-only lane

The data-only lane runs short checks on the fast persistent runners without running the pull request's code. A job may join the lane only if every rule below holds:

1. **The workflow comes from the default branch.** On pull requests, use `pull_request_target`, which always loads the workflow file from the base branch. The pull request cannot change the job list, the steps, or the tools.
2. **The tools come from the default branch.** Install each tool at the version pinned in the default branch's lockfile, in a directory separate from the pull request's files. Never run `uv`, a build backend, or any script from inside the pull request's tree.
3. **The settings come from the default branch.** Pass every tool the default branch's configuration explicitly, and stop it from discovering configuration in the pull request's tree. A tool that follows a path from configuration could read a host file. Allowlists and ignore files also come from the default branch, so a pull request cannot silence its own findings. A pull request's changes to tool settings take effect after it merges.
4. **The files are inert.** Before any tool runs, list the pull request's tree from Git objects. Refuse the run if the tree holds a symbolic link or a submodule. A symbolic link could point a scanner at the runner's credentials, and the scanner could print them into a public log. Check out without Git LFS and without filters.
5. **The job has no authority.** Set `permissions: contents: read` explicitly, because `pull_request_target` grants a write token by default. Give the job no secrets.
6. **Its results are required.** One always-evaluated gate job in the lane's workflow checks every lane job. Require that gate on the default branch. Because the workflow loads from the default branch, a pull request cannot edit what the gate checks.
7. **The event is allowed for the lane's workflows only.** GitHub blocks `pull_request_target` on public repositories by default, unless an Actions policy allows it. Write a policy that allows the event for the lane's workflow files only, listed by path or a naming pattern. An organization's existing policy may already apply, so check the policy in force for each repository.

What remains is the risk that a tool mishandles a hostile file. The host runner's sandbox limits the damage: it has no root, restricted network access, and its own account.

## Report readers

A job that reads a report produced by a code-lane run reads data that the pull request controlled. It cannot run on the host pool. Put the check inside the producing job when it is a threshold on that job's own output, such as coverage after the tests. Otherwise run it on a GitHub-hosted runner in the same workflow. Its result gates merging only: it is not evidence for any later trust decision until reports are collected apart from the jobs that produced them.

## Gates

A repository requires its gate jobs, not each job. Each gate runs always and fails on any failed, skipped, cancelled, or missing job:

- the data-only lane's gate, from the default branch's workflow, which a pull request cannot edit;
- the code lane's gate, from the `pull_request` workflow, which a pull request can edit. Its protection rests on a code owner reviewing every change to workflows and CI scripts. A later release replaces it with a check that only an App can post, after it verifies the run's workflow and results.

## Mutation

The [mutation contract](mutation.md) owns the scope of each event, the shard plan, and the scoring rules. A shard is a batch of mutants, never one mutant: a mutant takes seconds to test, while a job takes far longer to start.

- Shards per job match the runner's vCPUs, read from configuration for the current runner target.
- The number of jobs grows with the change, up to a configured maximum. A small change uses one job.
- An always-evaluated merge job checks every shard against the plan and computes the score. It is a report reader.

## Fallback

Public repositories fall back to GitHub-hosted runners when the self-hosted runners are down. Self-hosted runners are faster, and GitHub-hosted runners keep work moving meanwhile. Private repositories have no fallback: their jobs wait.

1. A monitor on a machine independent of the runner host checks the VM controller and the host listeners.
2. When a runner is down, the monitor sets a fallback variable in each public enrolled repository. The guard routes every new code-lane and data-only run to GitHub-hosted runners. Job and check names stay the same, so required checks need no change.
3. At the same moment, the monitor cancels the runs waiting for a self-hosted runner and starts them again.
4. When the runners have been healthy for a configured time, the monitor clears the variable. Running jobs finish where they are.

The monitor's App may write Actions variables, cancel and rerun workflows, and read the organization's self-hosted runners, and nothing more. Every job must run correctly on both kinds of runner: the same pinned tool versions, the same operating system release, no host-only paths, and no reliance on a local cache.

## Promotion and deployment

Promotion moves a verified default-branch commit to a deployment branch through a pull request that a code owner approves. The promotion App verifies the latest push run for that exact commit, its workflow, jobs, and results, and posts a check that only it can post. A deployment branch requires that check, the code owner's approval, and the default branch's gates. The [deployment contract](deployment.md) has the full rules.

Prefer pull deployment: a timer on the target fetches the deployment branch with a read-only credential and installs it, so no CI runner holds deployment credentials. A service that runs a container image deploys the image that CI built and scanned, by its digest.

## Job rules

- Check out the exact commit under test, with `persist-credentials: false`. Grant `contents: read` and nothing more. Pin every third-party action by full commit SHA.
- Keep credentials out of pull request reach. Put each secret in a deployment environment limited to the default branch or the deployment branches, never in repository secrets, which a same-repository pull request can read. Treat artifacts from pull request runs as untrusted data.
- Give each check its own job, so a failure names its cause without opening the logs. A threshold on a job's own output is a named step in that job.
- Keep each VM job's `timeout-minutes` below the VM lifetime cap minus the VM idle time.
- Carry no cache between jobs of different trust levels.
- Read all parallelism from configuration.
- Pin runner images to an exact operating system release, the same on the VM pool and GitHub-hosted runners.
- Name checks once and keep the names stable. A rename needs a coordinated ruleset change.

## Exceptions

A repository records each exception in its own CI/CD document, with the reason and the control that replaces the rule. A runner that deploys from a deployment branch is the expected exception until the repository moves to pull deployment. It gets its own runner and runner group, restricted to the deployment workflow on the deployment branches, separate from every CI runner.
