# Deployment configuration

Use the [example environment file](../.env.example) as a template for a Git-ignored `.env` at the repository root. `engsys config` reads the `.env` in the current folder unless the operator explicitly supplies another path. The root `.env` can be a symlink to a protected deployment file so both locations use the same settings. Installed services receive an explicit environment-file path or an operator-provided environment from their service manager. [Project-root dotenv convention](https://pypi.org/project/python-dotenv/)

Use a strict Python parser for plain `NAME=value` assignments. Reject interpolation, shell syntax, duplicate keys, and missing required values before provisioning. Resolve the default `.env` and `.env.example` against the current folder, so run `engsys config` from the root of the repository whose settings you mean. Require service-owned inputs for the installed promoter and deployer. When following an operator-owned `.env` symlink, resolve its target and open each resolved path component without following links. Check ownership, file type, and permissions on the opened descriptor. Setting values here does not install a runner or register a repository.

| Setting | Purpose |
| --- | --- |
| `ENGSYS_SSH_HOST`, `ENGSYS_SSH_USER`, `ENGSYS_SSH_PORT` | Management endpoint and SSH identity, separate from the runtime account. |
| `ENGSYS_RUNNER_USER`, `ENGSYS_RUNNER_GROUP` | Configured non-login account and private primary group. Use a distinct UID and GID for each registration. |
| `ENGSYS_RUNNER_NAME`, `ENGSYS_RUNNER_WORKSPACE` | Deployment-assigned GitHub runner name and working directory when supplied. |
| `ENGSYS_RUNNER_INSTANCE` | Stable host name for each listener in a repository or organization pool. Use 1–31 lowercase ASCII letters, digits, and interior hyphens. Keep this empty for an existing owner-named installation. |
| `ENGSYS_RUNNER_LABEL`, `ENGSYS_GITHUB_RUNNER_GROUP` | GitHub scheduler label and organization runner group. Set the group in the host settings and repository Actions variables for organization registration. |
| `ENGSYS_RUNNER_OPERATORS` | Retired with the pilot workflow: no workflow reads it, and #135 removes it. It listed the GitHub logins allowed to trigger or rerun the pilot's public runner jobs. |
| `ENGSYS_GITHUB_REPOSITORY` | Target repository for a repo-scoped registration. Keep the full enrollment inventory in the private deployment workspace. |
| `ENGSYS_GITHUB_APP_ID`, `ENGSYS_GITHUB_APP_KEY_FILE` | Optional registrar App identity and a path to its protected credential, used only by the registrar. For manual registration, submit a short-lived token through a protected operator prompt or credential channel. |
| `ENGSYS_REVIEW_ENABLED`, `ENGSYS_MODEL_GATEWAY_URL`, `ENGSYS_MODEL_GATEWAY_KEY_FILE` | Later review-service settings. When enabled, keep model selections and review authorization in private configuration. |
| `ENGSYS_DEPLOY_ENABLED`, `ENGSYS_DEPLOY_SOURCE_BRANCH`, `ENGSYS_DEPLOY_TARGET_BRANCH` | Enable pull deployment and select the protected promotion source and destination. |
| `ENGSYS_PROMOTION_APP_ID`, `ENGSYS_PROMOTION_APP_KEY_FILE` | Separate App identity and protected key path for the service-owned promotion entry point. |
| `ENGSYS_DEPLOY_USER`, `ENGSYS_DEPLOY_GROUP`, `ENGSYS_DEPLOY_WORKSPACE`, `ENGSYS_DEPLOY_CONTAINER_SERVICE` | Separate deployment identity, workspace, and container service. Keep deployment and promotion credential references in the operator's private inventory. |
| `ENGSYS_DEPLOY_REPOSITORY`, `ENGSYS_DEPLOY_APP_ID`, `ENGSYS_DEPLOY_APP_KEY_FILE` | For the [engsys host deploy service](deployment.md#deploy-the-engsys-host-services): the repository as `OWNER/REPOSITORY`, the ID of a GitHub App with only `Contents: read` on it, and the path of that App's root-only private key, under `/etc`. Set them in `/etc/engsys/deploy/deploy.env`. |
| `ENGSYS_DEPLOY_INTERVAL_MIN` | Minutes between the end of one deploy run and the start of the next. Default `5`, range 1–99. The deploy service defaults the source and target branches to `main` and `prod`. |
| `ENGSYS_RUNNER_DRAIN_SEC` | Seconds an in-place listener upgrade waits for the listener's running job to finish before it gives up and leaves the listener unchanged. Default `3600`, range 1–999999. Set it in the listener's settings, which the deploy service reads from `/etc/engsys/deploy/runner-NAME.env`. |
| `ENGSYS_RUNNER_QUIET_SEC` | Seconds an upgrade keeps the listener paused before its last checks. It must exceed GitHub's job poll, so a job that GitHub was handing over shows as busy. Default `90`, range 60–9999. |
| `ENGSYS_RUNNER_STATUS_APP_ID`, `ENGSYS_RUNNER_STATUS_APP_KEY_FILE` | The runner status App, which an upgrade asks whether GitHub has given the listener a job before it stops a running listener. The App has one permission: read self-hosted runners on the organization, for a listener in a runner group, or administration read on the repository otherwise. The key file is under `/etc`, owned by root with mode `0600`. Without them, an upgrade still updates a stopped listener but refuses to stop a running one. |
| `ENGSYS_RUNNER_SLOTS` | Host-wide limit on jobs executing across all engsys listeners. Default `1` when host admission is installed. Set it in the operator's private `.env`. |
| `ENGSYS_MUTATION_SHARDS_PER_RUNNER` | Retired with the pilot workflow, like the next two: no workflow reads it, and #135 removes it. It set the concurrent shard workers of the pilot's mutation job. Default `1`. |
| `ENGSYS_MUTATION_SHARDS` | Retired. The pilot's total shard count for its mutation job. Defaults to the requested concurrency and must be at least that large. |
| `ENGSYS_MUTATION_MAX_PARALLEL_SHARDS` | Retired. The pilot's ceiling on concurrent shard workers for its mutation job. Default `8`. |
| `ENGSYS_METRICS_TEXTFILE_DIR` | Root-owned, canonical textfile directory read by the existing node exporter. Required by the optional [metrics installer](operations.md#install-local-runner-telemetry). |
| `ENGSYS_LOG_RETENTION_DAYS`, `ENGSYS_LOG_MAX_BYTES`, `ENGSYS_LOG_BACKUP_COUNT` | Deployment retention preferences for applicable logs. Apply equivalent limits to runtime-owned logs and hosted artifacts using their native settings. |

### Host runner settings

Choose a stable Linux-safe service user and primary group for each registration, such as `example-project-ci` for a repository runner or `engsys-example-org` for an organization runner. Reserve `engsys:engsys` for a future host-level service. Keep each runner out of shared groups so its files remain private to that registration.

Keep one private configuration per registration. Set `ENGSYS_DATA_MOUNT`, the independently recorded `ENGSYS_DATA_UUID`, and `ENGSYS_DNS_RESOLVER`. Specify any site-private routes with `ENGSYS_PRIVATE_NETWORKS`, a comma-separated list of IPv4 and IPv6 CIDRs. Configure the name displayed in GitHub with `ENGSYS_RUNNER_NAME` and the repo scope with `ENGSYS_GITHUB_REPOSITORY`. Verify the intended GitHub registration scope before supplying a token.

Set a unique `ENGSYS_RUNNER_INSTANCE` for each new listener in a pool. For owner `example-person` and instance `example-project`, the service is `engsys-example-person--example-project-runner.service`, and the runner lives under `<mount>/runners/example-person/example-project`. The installer uses the same registration key for the control directory, firewall table, and metrics collector. The owner part of `ENGSYS_GITHUB_REPOSITORY` accepts letters, digits, and single interior hyphens. A blank instance keeps the owner-named service, control directory, firewall table, and metrics collector, with the workspace named by `ENGSYS_RUNNER_NAME`. Keep that setting blank for an existing owner-named registration.

Use the same repository and label for each listener in a repository pool. For an organization pool, use the same organization runner group and label. The number of matching listeners controls how many jobs GitHub can assign to that pool at once. The separate host limit controls how many assigned jobs can execute across all pools. [Add a listener](installation.md#give-a-repository-more-than-one-listener)

Set `ENGSYS_MEMORY_HIGH_BYTES`, `ENGSYS_MEMORY_MAX_BYTES`, and `ENGSYS_FREE_BYTES` when the defaults need tuning for the host. Defaults are 3 GiB soft memory pressure, 4 GiB hard memory, and an 8 GiB disk-space reserve. The configured byte values remain stable when the host's memory allocation varies. See the [host runbook](installation.md).

Set `ENGSYS_PRIVATE_LOOPBACK=true` on listeners whose jobs need isolated test servers. The default is `false`. This is a host setting for each registration. Apply it to each eligible listener in the pool before a workflow requires `engsys-loopback`. Each isolated command can use `127.0.0.1`, `::1`, and the non-loopback test address `198.18.0.1`. [Enable private loopback](installation.md#enable-private-loopback-for-tests)

### VM runners and pressure

These host settings apply when `ENGSYS_VM_ENABLED=true`, which is off by default. Set `ENGSYS_VM_LABEL` and `ENGSYS_VM_RUNNER_GROUP` as repository Actions variables too, because routing happens before a VM exists. The values below are starting defaults. Calibrate them with the governor's observe-only run. [VM runner contract](vm-runners.md)

| Setting | Default | Purpose |
| --- | --- | --- |
| `ENGSYS_VM_ENABLED` | `false` | Install and run the VM controller. |
| `ENGSYS_VM_UID_BASE`, `ENGSYS_VM_GROUP` | none | First of 16 reserved UIDs, one per VM slot, that run QEMU, and the group of those UIDs that alone can open `/dev/kvm`. Each UID in the range belongs to the account `engsys-vm-slot<N>`, and no other account belongs to the group. |
| `ENGSYS_VM_LABEL`, `ENGSYS_VM_RUNNER_GROUP` | none | Label and runner group for single-use VM runners. Use a pool label starting with `engsys-`, separate from the host pool's. |
| `ENGSYS_VM_REPOSITORIES`, `ENGSYS_VM_ORGANIZATION` | none | Comma-separated enrolled repositories whose queued VM jobs the controller serves, each `organization/name` or a bare name, and the organization of bare names. The pool serves every listed organization, and each registers its own VM runners. |
| `ENGSYS_VM_HOST_ID` | short host name | 1–12 lowercase letters, digits, and hyphens that start this host's VM runner names. Set it explicitly to a neutral ID, such as `vm1`, and differently on each host that runs a VM controller in the same organization. Runner names appear in CI logs, which are public for a public repository, so the default would publish the host's name. If the host is renamed while the ID is unset, the controller no longer recognizes its earlier registrations. |
| `ENGSYS_VM_MAX` | `2` | Most VMs running at once. This is also the `vm` pool's ladder maximum. |
| `ENGSYS_VM_MEMORY_MIB`, `ENGSYS_VM_VCPUS`, `ENGSYS_VM_DISK_GIB` | `8192`, `4`, `40` | Fixed memory, virtual CPUs, and largest overlay for each VM. The overlay is at least 16 GiB, the size of the built base image. `ENGSYS_VM_MAX` times `ENGSYS_VM_DISK_GIB`, plus `ENGSYS_FREE_BYTES`, must fit in the filesystem that holds the VM overlays (the `slots` folder next to the image), or the controller refuses the settings. |
| `ENGSYS_VM_MEMORY_OVERHEAD_MIB` | `1024` | Memory each VM may use on the host above its guest memory, for QEMU and the kernel. The VM's memory cap is `ENGSYS_VM_MEMORY_MIB` plus this, and admission counts both. From 256 to 16384; it takes effect on a restart. |
| `ENGSYS_VM_HOST_RESERVE_MIB` | `6144` | Memory that must stay available to the host after a VM's full size, guest memory plus overhead, is counted. |
| `ENGSYS_VM_IMAGE`, `ENGSYS_VM_IMAGE_SHA256` | none | Base image path on the data mount, outside home directories and readable by `ENGSYS_VM_GROUP`, and its expected checksum. |
| `ENGSYS_VM_BUILD_CLOUD_IMAGE_URL`, `ENGSYS_VM_BUILD_CLOUD_IMAGE_SHA256` | none | HTTPS URL of the Ubuntu cloud image the image builder starts from, and its SHA-256 digest from the release's checksum file. Only the builder reads `ENGSYS_VM_BUILD_` settings. |
| `ENGSYS_VM_BUILD_PACKAGES` | none | Extra Ubuntu packages, separated by spaces or commas, that the builder adds to the base image, such as the toolchains adopting workflows need. |
| `ENGSYS_VM_SUBNET`, `ENGSYS_VM_DNS_RESOLVERS` | none | Private IPv4 subnet, /16 to /27, for the isolated bridge, and one to three IPv4 resolvers outside it that guests may query. |
| `ENGSYS_VM_UPLINK`, `ENGSYS_VM_UPLINK_GATEWAY` | none | Optional host interface on an isolated network that guest traffic leaves by, and the IPv4 gateway on that network. Set both or neither. When unset, guest traffic leaves by the host's main routes. Both take effect on a restart. See [VM runners, Uplink](vm-runners.md#uplink). |
| `ENGSYS_VM_POLL_SEC`, `ENGSYS_VM_IDLE_MIN`, `ENGSYS_VM_MAX_LIFETIME_MIN` | `15`, `10`, `360` | Demand polling interval, how long a guest waits for a job, and the hard lifetime cap from boot. Set VM jobs' `timeout-minutes` below the cap minus the idle time. |
| `ENGSYS_PRESSURE_POOLS` | `vm` | Pools under the governor. Add `host` only when host admission adopts it. |
| `ENGSYS_PRESSURE_SAMPLE_SEC` | `5` | Signal sampling interval. |

Each pool `<POOL>` in `ENGSYS_PRESSURE_POOLS` has its own ladder settings, named `ENGSYS_PRESSURE_<POOL>_<NAME>`. The defaults below are for `vm`. A `host` pool would need its own values.

| `<NAME>` | Default | Purpose |
| --- | --- | --- |
| `FLOOR` | `0` | Lowest limit that the ladder can reach. |
| `HIGH_PCT`, `HIGH_WINDOW` | `1.0`, `60` | Memory pressure `some` percentage, and the averaging window in seconds (10, 60, or 300), that counts as High. |
| `LOW_AVAILABLE_MIB` | `6144` | Pressure counts as High only while `MemAvailable` is below this value. Swap-in counts regardless. At most total memory minus the full VM pool. |
| `SWAPIN_PAGES_PER_SEC` | `256` | Swap-in rate that counts as High over the high window and blocks Resume and All clear over the calm window. |
| `RESUME_PCT`, `CLEAR_PCT`, `CALM_WINDOW` | `0.5`, `0.1`, `300` | Pressure at or below which Resume and All clear apply, and their averaging window. |
| `DOWN_HOLD_SEC`, `DRAIN_HOLD_SEC` | `60`, `300` | How long High must last before a step down, and how long to wait after the running count falls to the limit before the next step down. |
| `RESUME_HOLD_SEC`, `CLEAR_HOLD_SEC` | `300`, `600` | How long Resume or All clear must last before each step up. |
| `REPEAT_WINDOW_SEC`, `HOLD_MAX_SEC` | `1800`, `3600` | High within this window after a step up doubles the step-up holds, up to the cap. |

### Fallback monitor

The [fallback monitor](ci-cd.md#the-monitor) runs on the monitoring host. To install it from these settings and `ENGSYS_METRICS_TEXTFILE_DIR`, run `PYTHONPATH=src python3 -B -m install.install_monitor --env-file <file> --apply` from the root of an engsys checkout, as an ordinary operator: the installer invokes sudo itself. Leave out `--apply` to preview. The deploy service also installs it, from `/etc/engsys/deploy/monitor.env`. The installer copies only `ENGSYS_MONITOR_` keys to the root-only `/etc/engsys/monitor/settings.env`. Write each workflow as `owner/name:file.yml`, comma-separated.

| Setting | Default | Purpose |
| --- | --- | --- |
| `ENGSYS_MONITOR_APP_ID`, `ENGSYS_MONITOR_APP_KEY_FILE` | none | The monitor App's ID and the path of its private key, under `/etc`, root's, mode `0600`, in folders only root can change. Each pass checks the key and never logs its path. |
| `ENGSYS_MONITOR_REPOSITORIES` | none | `all` for every repository the App is installed on, or `owner/name` entries that narrow them. Public, private, and internal repositories are all covered. Each pass reads every listed repository and changes nothing if one cannot be read. The monitor reads each GitHub list to its end. A list of more than 10,000 entries is an error, not a shorter list. GitHub gives at most 1,000 runs for a run list filtered by status, such as the queued runs. When it leaves runs out, the pass logs how many, counts an error and goes on with the runs that it read. A private or internal repository's fallback uses the account's GitHub-hosted minutes. |
| `ENGSYS_MONITOR_RESTART` | none | The check workflows whose waiting runs the monitor may restart. Never list release, deployment, or promotion workflows. |
| `ENGSYS_MONITOR_SCHEDULED` | none | Workflows whose last successful `schedule` run must be newer than `ENGSYS_MONITOR_SCHEDULE_MAX_AGE_SEC`. |
| `ENGSYS_MONITOR_VM_METRICS`, `ENGSYS_MONITOR_HOST_METRICS` | none | Each pool's metrics endpoints, comma-separated `http` or `https` URLs. A pool without endpoints is not monitored. |
| `ENGSYS_MONITOR_VM_LABEL`, `ENGSYS_MONITOR_HOST_LABEL` | none | Each monitored pool's runner label. |
| `ENGSYS_MONITOR_VM_CANARY`, `ENGSYS_MONITOR_HOST_CANARY` | none | Each monitored pool's canary workflow, in a public, private, or internal repository. The monitor dispatches it on the repository's default branch with the input `pool` set to `vm` or `host`. |
| `ENGSYS_MONITOR_ACT` | `false` | `false` only reports: the monitor changes no variable, restarts no run, and starts no canary. Set `true` to act. |
| `ENGSYS_MONITOR_POLL_SEC` | `60` | Seconds between the end of one pass and the start of the next. |
| `ENGSYS_MONITOR_FALLBACK_AFTER_SEC`, `ENGSYS_MONITOR_STALE_SEC`, `ENGSYS_MONITOR_QUEUE_SEC`, `ENGSYS_MONITOR_RECOVER_SEC` | `300`, `120`, `600`, `900` | The [down conditions'](ci-cd.md#when-a-pool-is-down) thresholds. |
| `ENGSYS_MONITOR_CANARY_INTERVAL_SEC` | `900` | How often a down pool's canary runs. A canary that has not finished by the next one counts as failed and is cancelled. |
| `ENGSYS_MONITOR_SCHEDULE_MAX_AGE_SEC` | `1209600` | Two weeks. |

For planned maintenance, an operator forces a fallback in every covered repository with `sudo /usr/bin/python3 -I /etc/engsys/monitor/monitor.py force --on`, and ends it with `--off`. Without `--apply`, the command only lists the repositories it would change. It uses the monitor's App and settings, whatever `ENGSYS_MONITOR_ACT` says, and writes only `ENGSYS_FALLBACK_FORCE`. A monitor pass never writes that variable.

### Workflow routing

Register a private pilot directly to an approved repository, or use a dedicated organization runner group with selected repositories. A public pilot requires a dedicated group that allows exactly the intended repository and reviewed workflow on its protected default branch. Enable public access only on that group and, when VM runners are enabled, on the separate [VM runner group](vm-runners.md#routing-for-a-public-repository). Set the same group and label on the host and in the repository's Actions variables. `Choose runners` sends a public repository's code jobs to the VM pool on every event. It sends its data checks to the host pool only for a push, schedule, or manual run on the protected default branch, and for `data-checks.yml`'s pull request jobs, which read files as data. A fork's pull request, and every run during a [fallback](ci-cd.md#fallback), uses GitHub-hosted runners instead. The canary is the exception: it ignores the fallback, because it tests the pool itself. [GitHub runner group access](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/manage-access)

Set `ENGSYS_RUNNER_LABEL` as a repository or organization Actions variable before enabling a consumer workflow. Verify that it matches the registered runner label at enrollment. A runner's `.env` loads after scheduling and cannot control this choice. Use a dedicated `engsys-` pool label and keep hostnames, user names, and credentials out of routing variables. The hosted `Choose runners` job checks the event, the ref, the labels and groups, and the mutation settings before routing any work. Every runner handles one job at a time, and concurrent jobs on different runners each get their own shard allocation. `Example configuration check` separately checks the example. [GitHub Actions workflow syntax](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idruns-on) · [GitHub Actions contexts](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts)

### CI lane settings

The lanes in [How engsys follows the CI/CD guidance](ci-cd-engsys.md) read these repository Actions variables. Their values are deployment settings: they belong in the repository's variables and the private deployment inventory, not in examples.

| Variable | Purpose |
| --- | --- |
| `ENGSYS_VM_LABEL`, `ENGSYS_VM_RUNNER_GROUP` | The VM pool's label and runner group. They must differ from the host pool's. |
| `ENGSYS_HOSTED_LABEL` | The exact GitHub-hosted image for fallback and report jobs, the same release as the VM image. Required in every repository: the guard fails every run without it, because a fallback or a fork's pull request can need it at any time. |
| `ENGSYS_FALLBACK`, `ENGSYS_FALLBACK_FORCE` | Absent, empty, or `true`. The monitor sets and deletes the first; an operator sets the second to force a fallback. Either sends every job to GitHub-hosted runners, in a public, private, or internal repository. |
| `ENGSYS_MUTATION_SHARDS_PER_JOB`, `ENGSYS_HOSTED_MUTATION_SHARDS_PER_JOB` | Shards one mutation job runs at once on a self-hosted runner, and on a GitHub-hosted runner. Positive whole numbers. |
| `ENGSYS_MUTATION_MAX_JOBS` | The most mutation jobs one run starts. A positive whole number, at most 256. |
| `ENGSYS_MUTATION_MIN_MUTANTS_PER_SHARD` | The fewest mutants worth a shard of their own. A positive whole number. |
| `ENGSYS_THRESHOLD_APPROVERS` | Comma-separated logins of the maintainers whose approval of a pull request's head clears a protected change: a lowered threshold or a change to a protected path. List people only. The check refuses a bot's login and skips a bot's review. |

The route guard fails a run if a setting it needs is missing or invalid, so set them before enabling `ci.yml`. The fallback flags may be unset, which means off. The `Protected changes` check reads `ENGSYS_THRESHOLD_APPROVERS` when a pull request lowers or removes a threshold, or changes a path in `ci/protected.toml`. Size the shard and job values from measured runner capacity; nothing in the code assumes a pool size.

The gate and tool settings are files in the repository, not variables: `ci/gates.toml` holds the coverage and mutation thresholds as whole percentages, and `ci/ruff.toml`, `ci/bandit.ini`, `ci/mypy.ini`, and `ci/coverage.toml` configure the checks. `ci/checks/uv.lock` pins the data-only tools. All of them are restricted paths. `coverage` and the mutation scoring commands read `ci/gates.toml` from the checkout that `--trusted` names, never from beside engsys's own code. In CI that is a checkout of the default branch.

The pilot's variables `ENGSYS_RUNNER_OPERATORS`, `ENGSYS_MUTATION_SHARDS_PER_RUNNER`, `ENGSYS_MUTATION_SHARDS`, and `ENGSYS_MUTATION_MAX_PARALLEL_SHARDS` are retired. No workflow reads them since the cutover removed `pilot-ci.yml`, so setting them changes nothing. `engsys config` still validates the three shard variables, and #135 removes all four. Size mutation with the per-job variables above.

### Private inputs

- Keep repository identities, App installation mappings, SSH and network details, system paths, and rollout evidence in the private workspace. Commit only documentation-safe examples and synthetic fixtures here.
- Store secret values in an operator-managed credential store or protected files outside both source checkouts. Supply references from `.env` and grant access only to the service that needs each credential. Keep provider and registrar credentials out of job environments, logs, summaries, and artifacts.
- Keep the populated `.env` readable only by its owner or the designated service. Configure the host and account names through this file or the operator's private inventory. Treat ignore rules as a safeguard against accidental staging.
