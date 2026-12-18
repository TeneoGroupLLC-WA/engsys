# Technical design

## Repository and workflow contracts

| Component | Initial contract |
| --- | --- |
| Runner provisioning | An admin provisions the configured OS service account and validates guest isolation. Install the official runner from a recorded Linux image and register it to the private pilot with a short-lived token. Run it under `systemd` with the configured identity, label, and workspace. Record live values in the private deployment inventory. |
| Repository enrollment | Keep an operator-reviewed inventory keyed by immutable GitHub repository ID and current `owner/name`. Record the profile and source SHA, runner scope, trusted-contributor policy, required check mapping, and enabled optional capabilities. Use one enrollment contract regardless of repository owner. Resolve the runner registration and App installation for that owner during preflight. Keep credentials outside the inventory. |
| Smoke workflow | Manually dispatch the reviewed default-branch revision from the trusted repository. Enforce branch protection where available. Validate runner identity, guest isolation, a small build/test fixture, reporting, reboot recovery, and cancellation cleanup. Use a unique check name and no production secrets. Remove the smoke registration and rebuild the guest before moving the slot to a different repository. |
| Consumer workflow | Owns events, eligibility for calling the profile, and concurrency. Use `pull_request` for eligible same-repo PRs and `push` for the default branch. Add `merge_group` when required for a configured merge queue. Route only repositories whose server-side trust controls meet the [architecture decision](architecture.md#decision-2--protect-the-host-and-control-what-can-queue). |
| Reusable workflow | Publish a Python `workflow_call` profile inside `.github/workflows/`. Same-owner consumers pin its full commit SHA. Cross-owner consumers vendor the profile with its source SHA recorded or reference a private same-owner mirror. Called jobs use the [configured runner label](configuration.md#workflow-routing). The profile checks out the triggering caller revision, uses `contents: read`, disables checkout credential persistence, and pins third-party actions by full commit SHA. Use typed inputs for supported choices such as Python version and a dependency file path. Reject invalid paths and values. Delegate project-specific commands to reviewed repository entry points. |
| Project commands | Keep local and CI execution identical. Preserve the pilot's existing tool commands and gate logic before extracting duplication. Install from pinned tool versions and the repository's dependency inputs. If introducing a lockfile, verify it independently from the runner migration. |
| Job results | While comparing pipelines, use distinct shadow names and keep policy on the current approved checks. Preserve exact required check contexts at cutover or update protection in a coordinated change, using GitHub-reported names from real runs. Record the tested revision and reference revision explicitly. |

For a PR gate, build and test GitHub's PR merge revision. Use the PR head and base as explicit, verified inputs when a tool needs a diff. Fetch only the refs or history required by that tool. Scope concurrency by workflow and PR number or ref. Cancel superseded PR runs, while keeping independent scheduled or release workflows in different concurrency groups. GitHub can treat a skipped job as successful, and workflow-level path filters can leave checks pending. For new aggregate checks, ensure an always-evaluated final job inspects every mandatory result and fails on skipped, missing, or cancelled dependencies. An entirely cancelled or unscheduled workflow cannot publish a verified pass. Keep optional report-only work outside required dependencies. [Required check behavior](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks)

## Standard checks and outcomes

Each CI check is a distinct, named GitHub job. Job steps hold setup and diagnostic detail. Use branch rules to require individual CI jobs or the `Quality gate` rollup according to the adoption plan.

| GitHub check | Contract |
| --- | --- |
| `Lint`, `Format`, `Type check` | Run independently where the language profile supports them. Report each tool's exit status. |
| `Unit tests`, `Coverage` | Run the tests once. `Unit tests` reflects the test process and exports coverage evidence keyed to run, attempt, revision, and matrix entry. `Coverage` consumes that evidence and evaluates its own threshold. A valid report below the threshold fails `Coverage` while `Unit tests` can pass. A missing or invalid report fails with an explicit unavailable-evidence message. |
| `Config validation`, `Integration tests`, `Browser tests` | Use profile-specific jobs for each applicable validator or runtime. Give unrelated validators separate names when they can fail independently. |
| `Secret scan`, `Static analysis`, `Dependency audit` | Expose each scanner's result under its own job name. Keep redaction and policy configuration consistent across profiles. |
| `Mutation tests` | Report its independent outcome with completeness and score. Use an approved scope, worker budget, and event schedule. |
| `Container build`, `Container scan`, `Release package` | Give each stage a job result and pass the verified build digest across jobs. A missing prerequisite produces an explicit blocked or failed result for a required stage. |
| `Quality gate` | Optional stable rollup for the applicable mandatory jobs. Summarize failures and distinguish blocked jobs. During migration it can emit the previous status context. |

The versioned profile owns check names, required capabilities, event defaults, tooling versions, and gate behavior. Product repos choose the supported language, commands, dependency inputs, and approved threshold overrides. Version changes that alter status names, thresholds, or reporting contracts and document how consumers migrate.

engsys uses Python for provisioning, configuration validation, check orchestration, promotion, deployment, and reporting. Keep workflows declarative and shell launchers limited to invoking the Python entry point. Gate engsys-owned Python on 90% aggregate line coverage and an 85% aggregate mutation score. A score credits killed mutants and requires a complete run. Timeout and tool errors cannot convert a low score into a pass. Measure existing project baselines before changing their gates.

## Checks, cadence, and resource use

| Lane | Pilot behavior | Default for new adopters |
| --- | --- | --- |
| Fast checks | Use Ruff lint and formatting, mypy, and pytest for the engsys Python entry points. Compare cold and warm timing before adding another slot. | Run lint and tests on PR and default-branch push. Enable language-appropriate static analysis. |
| Configuration | Cover configured validators in their own jobs. Use synthetic fixtures inside the guest. | Keep real config validators separate from application tests and use fixture inputs. |
| Mutation | Run the complete Python mutation gate for the selected scope and measure execution cost. | Use changed functions on PRs, whole changed files after a source-branch push, and full runs on a schedule or before release. Bound workers and use the [shard and merge contract](mutation.md). Preserve existing adopter gates during migration. |
| Security scans | Validate scanning and redaction in the smoke fixture. | Scan relevant commits for secrets with redacted output. Recheck locked dependencies on relevant changes and weekly to catch advisory updates. Enable explicitly scoped full-history scans where required. |
| Container and release | Verify a fixture container deployment after the prerequisite checks. Preinstall build and validator tooling in the guest image or use a reviewed installation step. | Build once and scan that same image. Transfer an immutable image and verify its digest across jobs. Use the [promotion and deployment contract](deployment.md) for pull-based rollout. |
| Policy and scheduled automation | Inventory metadata checks, report generation, scheduled jobs, and other automation alongside tests. Move eligible workflows once any additional write access is scoped and reviewed. | Keep read-only policy checks on local execution where possible. Isolate jobs with write permissions from the standard read-only CI pool. |

Keep the first smoke and parity jobs cache-free to establish a baseline. Then cache package downloads only, by repository, trust lane, OS, architecture, runtime, and lockfile hash. Use a fresh checkout, Python environment, `node_modules`, and mutation state for every run. Share no writable build state across repositories. Set timeouts per job and command, restrict mutation process counts, and bound caches and logs by disk budget. Test both cold and warm runs before adopting a cache or adding parallel capacity.

## Reporting and failure handling

- Include check name, run ID and attempt, tested SHA, duration, tool version, and outcome in GitHub step summaries. Link bounded JUnit, coverage, or sanitized scan and mutation reports when they help diagnose failure. Start with a seven-day report retention proposal and omit raw secret matches and sensitive logs.
- Keep policy failure, infrastructure error, and intentional opt-out distinguishable. A required check succeeds only with complete evidence. Missing tools, dependency install failures, interrupted mutation, malformed reports, and unavailable audit data have explicit error outcomes. For new mutation profiles, count killed mutants as score credit, report timeouts separately, and reject incomplete data. Keep any existing adopter's score calculation during migration.
- Publish [operational metrics](operations.md) for queue age, duration, runner availability, guest capacity, and the last successful smoke run. Preserve bounded runner diagnostics outside the guest before teardown. Rotate or expire every log and diagnostic stream.
- For future ephemeral runners, maintain a bounded pool of fresh guests with one-job registration. Export logs, remove job overlays, and reconcile idle or stale registrations from the host. Keep release credentials in the deploy environment. Record artifact digest, build SHA, and the version a deployment can roll back to.

## Implementation and verification sequence

1. Inventory the configured host and live GitHub settings privately. Provision one isolated guest and run the first project's smoke and quality checks. Verify isolation, workload health, service restart, cancellation, and outage recovery with inert fixtures. Validate the deployment path on a disposable container.
2. Pin the second project's baseline and compare hosted and local outcomes on the same revisions. Split broad checks into standard named jobs with a compatibility rollup as needed. Confirm exact status contexts on both source and deployment branches and compare them to promotion tooling before updating enforcement. Treat any additional hosted comparison as an explicit pilot cost.
3. Record the pre-cutover workflow and check mapping, including whether either is absent. Rehearse rollback to that baseline. Restore existing workflows and check rules, or retire the new workflow and required-check rule if neither existed. Trigger a fresh event for the intended revision after changing workflow configuration. Once parity is recorded, adopt the standard check names by updating workflow, branch policy, and promotion logic together, or keep the legacy rollup until that change can be coordinated. [GitHub rerun behavior](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs)
4. Build the disposable guest lifecycle before sharing slots. Onboard additional projects, measure scanner and mutation workloads, and verify access isolation, diagnostics, and cleanup. Add Node and remaining eligible scheduled, policy, and release jobs.

Implement [standalone code review](code-review.md) after the first CI rollout. Reuse the repository enrollment inventory and pilot the optional `Code review` check on one repository before expanding.
