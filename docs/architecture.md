# Runner architecture

## Decision 1 · GitHub coordinates, self-hosted runners execute

Use GitHub Actions for events, scheduling, check results, and links to logs. Run the official Linux Actions listener as a dedicated `systemd` service on the existing Ubuntu host. Start with one repository-scoped pilot and one active job. The listener receives the job from GitHub, checks out the workflow's exact revision, runs the check, and reports its result over the Actions session. The workflow keeps lint, tests, coverage, scans, and mutation as separate jobs.

GitHub currently charges no compute for self-hosted runners. Private GitHub-hosted workloads have an included allowance and can incur overage. Treat GitHub artifact and cache storage as separate usage to monitor. Budget local CPU, RAM, disk, and uptime as part of running the service. [GitHub Actions billing](https://docs.github.com/en/actions/concepts/billing-and-usage)

```mermaid
flowchart LR
    Repo[Approved private repository] --> Actions[GitHub Actions]
    subgraph Host[Operator-managed host]
        Runner[Actions runner service per registration]
        Review[Standalone review service]
    end
    Runner <-->|Job dispatch and results over HTTPS| Actions
    Actions --> Results[Checks and reports]
    Review --> Results
    Review --> Gateway[Local model gateway]
    Review --> Reviewer[Configured reviewer]
```

## Decision 2 · Protect the host and control what can queue

- Use a distinct, unprivileged Linux UID and primary GID for each registration and reserve the configured pair for its runner and job processes. Keep accounts non-login, with no administrative or shared deployment groups. Give each registration a private workspace on the dedicated data mount. Restrict the service's file writes to its runtime directories and deny access to operator homes, other runner workspaces, host container sockets, and production credentials. Read names, paths, and limits from deployment configuration. [Deployment configuration](configuration.md) · [Linux process credentials](https://man7.org/linux/man-pages/man7/credentials.7.html) · [systemd service isolation](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html)
- Apply a default-deny outbound policy in a dedicated host nftables table. Match the runner's reserved UID in the output hook and preserve the host's existing networking for other accounts. Allow TCP ports 80 and 443 to public destinations. Exclude loopback, link-local and private networks, host addresses, and routes designated private, over IPv4 and IPv6. Apply the TCP and UDP port 53 exception for the configured DNS resolver before the private destination denies. When using `systemd-resolved`, permit the exact stub address the runner uses, such as `127.0.0.53`. The resolver service handles upstream DNS under its own identity. Verify GitHub, dependency, and artifact access from the runner service context. Require the policy before the listener starts and verify it after restart and reboot. [nftables expressions](https://netfilter.org/projects/nftables/manpage.html#_meta_expressions) · [systemd-resolved](https://www.freedesktop.org/software/systemd/man/latest/systemd-resolved.service.html)
- Register the persistent pilot only in a private repository where every writer and write-enabled bot is trusted and GitHub's **Run workflows from fork pull requests** setting is disabled. A writer who controls a workflow can change its conditions. The dedicated runner label and hosted default-branch guard route normal jobs, and repository access controls define who can submit work. Where supported, restrict the runner group to approved repositories and workflow refs. Keep `pull_request_target` workflows out of this pool. Persistent same-UID jobs can read runner-local registration state and may reach residue from previous jobs. Fresh workspaces and job homes improve repeatability. Untrusted jobs require a separate execution environment. [GitHub Actions repository settings](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/enabling-features-for-your-repository) · [GitHub secure use reference](https://docs.github.com/en/actions/reference/security/secure-use)
- Register the pilot with a repository administrator's short-lived registration token. If registration is automated later, a separate registrar uses a dedicated App to request short-lived credentials. Scope the App to approved repositories or the participating organization. Repository registration uses repository `Administration: write`, and organization registration uses `Self-hosted runners: write`. Keep the App key with the registrar. Jobs use the workflow's scoped `GITHUB_TOKEN`. [Runner registration permissions](https://docs.github.com/en/rest/actions/self-hosted-runners) · [GitHub App visibility](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/making-a-github-app-public-or-private)

Accept the shared-kernel risk for the trusted private pilot. Job code includes third-party dependencies and build tools, and a kernel privilege escalation could expose the host and its credentials. Mitigate this with the [unit hardening](technical-design.md#host-service-hardening) and egress rules, reviewed dependency locks with artifact hashes, and prompt kernel security updates and reboots. For Python, use `uv --locked` with the reviewed hashed lockfile or `pip --require-hashes` with reviewed pinned requirements. Reassess the execution environment before enrolling a repository whose writers, workflows, or dependency set fall outside the approved boundary. [uv locking](https://docs.astral.sh/uv/concepts/projects/sync/) · [GitHub secure use reference](https://docs.github.com/en/actions/reference/security/secure-use)

## Decision 3 · Use reproducible workflows and keep deployment separate

Start with repo-scoped runner registrations and immutable workflow versions. Private callers need access to any private reusable workflows. A same-owner called workflow uses the caller's available runners, so each consumer must have access to a suitable runner. For cross-owner enrollment, use a versioned vendored workflow or an approved same-owner mirror where needed. Record the source SHA for updates. [Reusable workflow access and runner routing](https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations)

Build, scan, and test with `contents: read` and checkout credentials disabled. Keep existing target-side pull deployments and promotion of the exact verified commit. For new Actions-driven deployments, use a separate release identity and a runner group restricted to an approved workflow and ref, or a dedicated release repository. Verify that the GitHub plan supports the selected controls. For artifact-based delivery, promote the scanned digest and retain it for rollback. [Ruleset availability](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/about-rulesets) · [Environment protection availability](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)

## Decision 4 · Design for one host going offline

GitHub queues a job when no matching runner is available and fails a job queued for more than 24 hours. Define an operator recovery window shorter than that queue limit. Expose runner online status, queue age, and host resource usage through the existing Prometheus scrape as observations become available. The hosted `Deployed configuration` and `CI gate` jobs report independently of the pilot service. If recovery exceeds the operating window, an operator can restore the recorded pre-cutover workflow and check policy or explicitly approve an equivalent hosted run and its billing. A gate that remains required keeps its pending or failed result until a valid run completes. [GitHub runner routing and queue behavior](https://docs.github.com/en/actions/reference/runners/self-hosted-runners)

Each listener handles one Actions job at a time. All enrolled listeners can stay online. GitHub assigns jobs independently for each registration. An optional host-wide queue limits how many assigned jobs can continue past the job-start hook, in the order their hooks join that queue. Each admitted mutation job uses its own configured shard workers. An organization runner can serve an approved set of private repositories through an eligible runner group. Each listener serving a personal repository registers to that repository and has its own service identity on the shared host. [Runner registration scopes](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/add-runners) · [Runner groups](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/manage-access)

Enable one listener on the shared host during the pilot. When enrolling more listeners, set a host job limit based on measured capacity. A repository can register multiple listeners with the same label and use any available host slots its pool can claim. The host limit applies to the combined work from all registrations. Keep supersedable workflow concurrency groups scoped to their own repository and ref. Centralized dispatch across registrations and adaptive capacity remain future work. [Repository listener pools](installation.md#give-a-repository-more-than-one-listener) · [Workflow concurrency](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)

When adding repositories to an organization runner, approve all their writers and eligible workflows as one trust boundary. Treat workspace cleanup as operational hygiene. Rebuild the service from reviewed pins if persistent state is suspect. Broader trust boundaries require isolated one-job execution and a separate registration lifecycle. [Ephemeral runner guidance](https://docs.github.com/en/actions/reference/runners/self-hosted-runners)

## Decision 5 · Run code review outside the build pipeline in a later release

Any enrolled repository can opt in to the standalone spotter-then-reviewer flow when automated code review is added. The service runs independently of GitHub Actions workers and publishes a separate check for the reviewed commit. Use a deployment-configured gateway, a dedicated review identity, and reviewer credentials outside runner-readable paths. See the [code review contract](code-review.md).

## Deployment preflight

- Verify the dedicated mount, unit startup, service identity, filesystem and network access, and host capacity. Record inventory, measurements, and provisioning evidence in the private deployment workspace.
- On GitHub, verify repository visibility, billing and protection features, fork-workflow policy, runner permissions, private workflow sharing, and which checks currently gate merges.
