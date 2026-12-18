# Runner architecture

## Decision 1 · GitHub coordinates, self-hosted runners execute

Use GitHub Actions for events, scheduling, check results, and links to logs. Use the official self-hosted runner in an isolated Linux VM on an operator-managed host. Start with one VM and one active job for the pilot. A repo-scoped registration creates the initial access boundary. Measure a single runner's capacity before adding a scheduler or cluster.

GitHub currently charges no compute for self-hosted runners. Private GitHub-hosted workloads have an included allowance and can incur overage. Treat GitHub artifact and cache storage as separate usage to monitor. Budget local CPU, RAM, disk, and uptime as part of running the service. [GitHub Actions billing](https://docs.github.com/en/actions/concepts/billing-and-usage)

```mermaid
flowchart LR
    Repo[Approved private repository] --> Actions[GitHub Actions]
    subgraph Host[Operator-managed host]
        VM[Isolated Linux runner guest]
        Review[Standalone review service]
    end
    VM <-->|Outbound HTTPS session| Actions
    Actions --> Results[Checks and reports]
    Review --> Results
    Review --> Gateway[Local model gateway]
    Review --> Reviewer[Configured reviewer]
```

## Decision 2 · Protect the host and control what can queue

- Read host, OS account, group, paths, and runner settings from the [deployment configuration](configuration.md). Prefer KVM/libvirt if an administrator confirms virtualization support. Give the runner its own service home and workspace. Keep interactive login, `sudo`, and host container sockets out of the job identity. Set CPU, memory, disk, and log limits before registration. Keep other workloads, operator checkouts, SSH and GitHub App credentials, and production secrets outside the guest.
- Enforce network isolation on the host side with a libvirt startup guard independent of the host nftables ruleset. The pilot denies IPv6, private IPv4 ranges, and non-default host routes present at provisioning. It allows outbound HTTP(S) to other public IPv4 destinations via the configured uplink and allows DHCP and DNS through the guest bridge. This policy permits traffic to arbitrary public web endpoints, so only trusted jobs may use the runner. Recheck policy before adding private routes that use public address space. [Self-hosted runner networking and operation](https://docs.github.com/en/actions/reference/runners/self-hosted-runners)
- Register the pilot only in a private repository where every writer and write-enabled bot is trusted and GitHub's **Run workflows from fork pull requests** setting is disabled. A repo-scoped runner is reachable by any workflow in that repository. The pilot registers only a dedicated custom label. A small hosted job checks the exact default branch and routing values before queueing work. A repository writer who controls a workflow can change its conditions, so repository trust is required. Where supported, restrict the runner group to the approved workflow path and ref. The runner binaries and settings are read-only to its job user, and each workflow job receives a fresh home directory. Runner work, action, and tool directories can persist. The listener and jobs still share read access to runner-local credentials. If the target cannot enforce that boundary, register only with a trusted validation repository and run public or fork PR checks on separate isolated compute. Keep `pull_request_target` workflows out of the runner pool. [GitHub Actions repository settings](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/enabling-features-for-your-repository) · [GitHub secure use reference](https://docs.github.com/en/actions/reference/security/secure-use)
- Use a dedicated GitHub App for runner management if provisioned for the pilot. The registrar holds the key outside the guest under a separate controller identity and requests short-lived installation and registration credentials. Scope installation to selected repos. GitHub requires repository `Administration: write` for repository-level registration APIs. Organization registration uses `Self-hosted runners: write` instead. If the App is pending, use a repository administrator's short-lived registration token to bootstrap. Jobs use the caller's `GITHUB_TOKEN`. Prefer a private runner-management App per owner where needed, since a private GitHub App can only be installed on its owning account. [Runner registration permissions](https://docs.github.com/en/rest/actions/self-hosted-runners) · [GitHub App visibility](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/making-a-github-app-public-or-private)

## Decision 3 · Use reproducible workflows and keep deployment separate

Start with repo-scoped runner registrations and immutable workflow versions. Private callers need access to any private reusable workflows. A same-owner called workflow uses the caller's available runners, so each consumer must have access to a suitable runner. For cross-owner enrollment, use a versioned vendored workflow or an approved same-owner mirror where needed. Record the source SHA for updates. [Reusable workflow access and runner routing](https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations)

Build, scan, and test with `contents: read` and checkout credentials disabled. Keep existing target-side pull deployments and promotion of the exact verified commit. For new Actions-driven deployments, use a separate release identity and a runner group restricted to an approved workflow and ref, or a dedicated release repository. Verify that the GitHub plan supports the selected controls. For artifact-based delivery, promote the scanned digest and retain it for rollback. [Ruleset availability](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/about-rulesets) · [Environment protection availability](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)

## Decision 4 · Design for one host going offline

GitHub queues a job when no matching runner is available. Expose runner online status, queue age, and guest resource usage to an operator outside the guest. Use two short hosted jobs for admission and the final result so they can report independently of the pilot runner. Keep manual recovery for work jobs. If the host cannot recover within the pilot's operating window, an operator can restore the recorded pre-cutover workflow and check policy or explicitly approve an equivalent hosted run and its billing. A gate that remains required keeps its pending or failed result until a valid run completes. [GitHub runner routing and queue behavior](https://docs.github.com/en/actions/reference/runners/self-hosted-runners)

Each runner handles one Actions job at a time. The first release uses GitHub's queues with one runner slot per participating owner. Repositories in one organization can share an approved runner group. Separate owner registrations on the same machine have independent scheduling, with a fixed combined slot budget set by the operator. Keep supersedable CI concurrency groups per ref so activity in one repository or branch does not cancel work in another. [Runner groups](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/manage-access) · [Workflow concurrency](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)

Revisit a unified cross-owner queue and concurrent dispatch in V2 or V3. Use observed queue age, contention, and host capacity to decide whether that work is warranted.

For the single trusted-repo pilot, a persistent guest can be rebuilt from a known image on failure or drift. Treat a workspace cleanup as hygiene only. Before sharing capacity between repositories, use a clean guest or reverted image for every job, one-job ephemeral registration, host-side leases and cleanup, and logs retained outside the guest. Provision groups with selected repository/workflow access where the organization supports it. Keep separate registrars and VM pools for different trust domains. Adopt a more elaborate scheduler only if measured demand warrants one. [Runner groups](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/manage-access) · [Ephemeral runner guidance](https://docs.github.com/en/actions/reference/runners/self-hosted-runners)

## Decision 5 · Run code review outside the build pipeline in a later release

Any enrolled repository can opt in to the standalone spotter-then-reviewer flow when automated code review is added. The service runs independently of GitHub Actions workers and publishes a separate check for the reviewed commit. It uses a deployment-configured gateway and dedicated credentials and network access. The CI guest uses a separate filesystem and cannot inherit those credentials. See the [code review contract](code-review.md).

## Deployment preflight

- Verify host capacity, virtualization, guest startup, network isolation, and availability of the configured service identity. Record inventory, measurements, and provisioning evidence in the private deployment workspace.
- On GitHub, verify repository visibility, billing and protection features, fork-workflow policy, runner permissions, private workflow sharing, and which checks currently gate merges.
