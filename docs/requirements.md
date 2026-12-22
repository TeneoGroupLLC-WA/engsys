# Product requirements

Move as many GitHub Actions jobs as possible onto operator-managed runners, starting with private projects. Choose the runner type by repository visibility. Private repositories, where every writer is trusted, use persistent host listeners, which start jobs at once and add little overhead. Public repositories use single-use VMs for their Linux jobs. A VM costs more for each job: boot time, a fixed memory reservation, and a fresh dependency cache. In exchange, the job's code runs on its own kernel. GitHub continues to orchestrate jobs, show results, and apply repository rules. Individual projects retain control of what they test and what blocks a merge. Existing deployment owners retain control of release credentials and promotion.

`engsys` owns the versioned standard. Adoption can include rewriting an existing pipeline around its profiles and check names. Repositories supply stack-specific commands and declare exceptions to the standard. Existing workflows provide evidence about behavior and risks during migration.

## First release

| Requirement | Acceptance |
| --- | --- |
| Run private-project checks on self-hosted runners | The pilot's workload checks report the expected self-hosted runner. The two lightweight GitHub-hosted control jobs, `Deployed configuration` and `CI gate`, draw from the private repository owner's included compute allowance. Record hosted compute, GitHub storage, and local resource use separately. [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions) |
| Maximize local execution | Inventory every Actions job in an adopting repo and record its current runner, proposed destination, and any blocker. Move all eligible jobs, including lightweight and scheduled jobs, and track local job share by count and compute time. |
| Separate registration identities | Each registration has a dedicated unprivileged UID, primary GID, systemd unit, private workspace, and firewall policy. Multiple repositories under one personal account can be enrolled independently while existing listeners remain online. Runner-management credentials stay with the registrar. Jobs use short-lived, limited credentials for their repository. |
| Keep scheduling simple | Start with one repo-scoped listener, one active job, and up to four requested mutation workers. The configurable shard ceiling defaults to eight. GitHub queues work for each eligible registration. A configurable host-wide queue limits executing jobs when additional listeners are online. Measure host headroom before increasing either limit. |
| Report each check separately | GitHub shows independent outcomes for eligible checks. A PR can show `Lint` passed, `Unit tests` passed, and `Coverage` failed. An optional aggregate gives branch protection a stable result while the individual outcomes stay visible. |
| Enroll projects through one interface | Record repository identity, profile version, runner scope, check policy, and enabled capabilities. Prove the enrollment with one project, fix issues in the standard, and use the same process to add later projects. |
| Establish a common standard | New projects use the published profile defaults. Existing projects can migrate check names, policies, and job structure through a reviewed cutover. Each deviation has an owner, reason, and review date. |
| Verify engsys implementation quality | Implement logic in Python. Require at least 90% line coverage and an 85% mutation score across engsys-owned Python. Report coverage and mutation independently. |
| Preserve project policy | On the same revision, the pilot produces equivalent pass/fail results for the baseline and migration. Preserve existing thresholds, scoring, event cadence, and required check names at cutover, unless the project explicitly adopts a change. |
| Make failures actionable | A developer can identify the failing check and revision from GitHub and reproduce it using the same project command. Report missing, interrupted, and incomplete checks as failures when required. |
| Protect the host and other workloads | Fork PRs cannot route jobs to the pilot runner. Verify that the runner service can reach its approved destinations while host management, unrelated services, and operator credentials stay outside its access. CI resource limits leave existing workloads healthy under peak pilot load. |
| Operate and recover | Show an actionable signal when the runner is offline or its queue grows. Exercise an offline event, recovery, cancellation, and a rollback before switching any required checks. |
| Monitor capacity and bound logs | Scrape runner, queue, check, mutation, and deployment metrics from the existing Prometheus integration. Verify rotation or expiry for every local and hosted log stream. Start with static concurrency for host jobs. VM runners use the [pressure governor](vm-runners.md#pressure-governor), and host jobs can adopt it later. |
| Promote and deploy a verified revision | Allow only the authorized promoter to fast-forward the configured deployment branch to a verified commit from the configured source branch. A local deploy runner syncs that exact revision, reloads the container, and records success after health checks pass. |
| Give isolated tests private networking | On an opted-in listener, each `engsys-loopback` command can use its own `127.0.0.1`, `::1`, and one non-loopback IPv4 test address, so tests that probe interface addresses run unchanged. Tests that enumerate interfaces through netlink, as `getifaddrs` does, run in the [VM pool](vm-runners.md), because host listeners block netlink. The same tests give the same results, and the same mutation score, on the self-hosted and GitHub-hosted paths. The command cannot reach host services or other destinations. |
| Run untrusted jobs in single-use VMs | On a host with hardware virtualization, Linux jobs from a public repository in an organization, pull requests included, run in a fresh VM per job, which is destroyed afterwards. A guest cannot reach the host, other guests, or private networks, and holds no long-lived credential. The number of concurrent VMs is configured. A pressure governor lowers it one step at a time under sustained memory pressure or swap-in, and raises it again only after separate Resume and All clear periods. The governor never stops a running job; only the configured VM lifetime cap does. Every limit, threshold, and hold time is a setting. The governor supports more pools, so host jobs can join it later. [VM runners](vm-runners.md) |
| Make onboarding repeatable | A second private repository can adopt a pinned shared workflow with repository-owned policy and scoped runner access. |

## Rollout

1. Use the first private repository for the full pilot. Smoke-test the runner with a fixture, then exercise separate check outcomes and prove resource limits, trust boundaries, reporting, and recovery.
2. Enroll a second project and shadow its current checks on the same revisions. Confirm trusted writers and live rules at migration time. Preserve the exact-commit promotion and deployment path during initial parity.
3. Expand to scheduled security, shell checks, selected coverage floors, and container verification. Evaluate Python and shell mutation in separate jobs. Compare current required gates to documented project policy before changing either.
4. Add a Node profile with coverage, Playwright, and Stryker. Move eligible release packaging, policy checks, and automation as profiles mature. Require a separate trust boundary for new GitHub Actions deployment routes.

### Later capability · Standalone code review

Any enrolled repository can opt in to [standalone code review](code-review.md) when the service is available. Pilot that capability on one enrolled repo, resolve issues, and then extend it to more. The review service uses a local model gateway and Codex, and reports the reviewed revision in a separate GitHub check. The first CI release covers deterministic checks and runner operation.

## Pilot measurements

- Compare results for a passing baseline and isolated fixtures that fail lint, tests, coverage, a scanner, and mutation. Verify that a coverage-only regression produces passing lint and unit-test checks alongside a failed coverage check. Verify that a missing or incomplete report also fails the gate.
- Record queue time, execution time, CPU, memory, and disk on cold and warm runs. Compare normal and peak load with the health of other workloads on the host. Set latency targets after observing the baseline.
- Push two revisions quickly and verify that a superseded run cannot satisfy the newer revision. Exercise runner offline and resume behavior, fork routing, and rollback.
- Check GitHub usage for the migrated job names and review report storage. Measure equivalent work on the reference pipeline before claiming savings.
