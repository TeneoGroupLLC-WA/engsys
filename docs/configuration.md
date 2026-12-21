# Deployment configuration

Use the [example environment file](../.env.example) as a template for a Git-ignored `.env` at the repository root. Local commands use that file unless the operator explicitly supplies another path. The root `.env` can be a symlink to a protected deployment file so both locations use the same settings. Installed services receive an explicit environment-file path or an operator-provided environment from their service manager. [Project-root dotenv convention](https://pypi.org/project/python-dotenv/)

Use a strict Python parser for plain `NAME=value` assignments. Reject interpolation, shell syntax, duplicate keys, and missing required values before provisioning. Resolve the default `.env` against the engsys checkout even when operating on a consumer checkout. Require service-owned inputs for the installed promoter and deployer. When following an operator-owned `.env` symlink, resolve its target and open each resolved path component without following links. Check ownership, file type, and permissions on the opened descriptor. Setting values here does not install a runner or register a repository.

| Setting | Purpose |
| --- | --- |
| `ENGSYS_SSH_HOST`, `ENGSYS_SSH_USER`, `ENGSYS_SSH_PORT` | Management endpoint and SSH identity, separate from the runtime account. |
| `ENGSYS_RUNNER_USER`, `ENGSYS_RUNNER_GROUP` | Configured non-login account and private primary group. Use a distinct UID and GID for each registration. |
| `ENGSYS_RUNNER_NAME`, `ENGSYS_RUNNER_WORKSPACE` | Deployment-assigned GitHub runner name and working directory when supplied. |
| `ENGSYS_RUNNER_INSTANCE` | Stable host name for each listener in a repository or organization pool. Use 1–31 lowercase ASCII letters, digits, and interior hyphens. Keep this empty for an existing owner-named installation. |
| `ENGSYS_RUNNER_LABEL`, `ENGSYS_GITHUB_RUNNER_GROUP` | GitHub scheduler label and organization runner group. Set the group in the host settings and repository Actions variables for organization registration. |
| `ENGSYS_RUNNER_OPERATORS` | Comma-separated GitHub logins allowed to trigger or rerun public runner jobs. Include the accounts authorized to merge changes to the default branch. Set this as a repository Actions variable. |
| `ENGSYS_GITHUB_REPOSITORY` | Target repository for a repo-scoped registration. Keep the full enrollment inventory in the private deployment workspace. |
| `ENGSYS_GITHUB_APP_ID`, `ENGSYS_GITHUB_APP_KEY_FILE` | Optional registrar App identity and a path to its protected credential, used only by the registrar. For manual registration, submit a short-lived token through a protected operator prompt or credential channel. |
| `ENGSYS_REVIEW_ENABLED`, `ENGSYS_MODEL_GATEWAY_URL`, `ENGSYS_MODEL_GATEWAY_KEY_FILE` | Later review-service settings. When enabled, keep model selections and review authorization in private configuration. |
| `ENGSYS_DEPLOY_ENABLED`, `ENGSYS_DEPLOY_SOURCE_BRANCH`, `ENGSYS_DEPLOY_TARGET_BRANCH` | Enable pull deployment and select the protected promotion source and destination. |
| `ENGSYS_PROMOTION_APP_ID`, `ENGSYS_PROMOTION_APP_KEY_FILE` | Separate App identity and protected key path for the service-owned promotion entry point. |
| `ENGSYS_DEPLOY_USER`, `ENGSYS_DEPLOY_GROUP`, `ENGSYS_DEPLOY_WORKSPACE`, `ENGSYS_DEPLOY_CONTAINER_SERVICE` | Separate deployment identity, workspace, and container service. Keep deployment and promotion credential references in the operator's private inventory. |
| `ENGSYS_RUNNER_SLOTS` | Host-wide limit on jobs executing across all engsys listeners. Default `1` when host admission is installed. Set it in the operator's private `.env`. |
| `ENGSYS_MUTATION_SHARDS_PER_RUNNER` | Concurrent shard workers requested by one mutation job. Default `1`. |
| `ENGSYS_MUTATION_SHARDS` | Total shard count for one mutation job. Defaults to the requested concurrency and must be at least that large. |
| `ENGSYS_MUTATION_MAX_PARALLEL_SHARDS` | Ceiling on concurrent shard workers for one mutation job. Default `8`. Set the ceiling and requested concurrency to the runner's measured capacity. |
| `ENGSYS_METRICS_TEXTFILE_DIR` | Root-owned, canonical textfile directory read by the existing node exporter. Required by the optional [metrics installer](operations.md#install-local-runner-telemetry). |
| `ENGSYS_LOG_RETENTION_DAYS`, `ENGSYS_LOG_MAX_BYTES`, `ENGSYS_LOG_BACKUP_COUNT` | Deployment retention preferences for applicable logs. Apply equivalent limits to runtime-owned logs and hosted artifacts using their native settings. |

### Host runner settings

Choose a stable Linux-safe service user and primary group for each registration, such as `example-project-ci` for a repository runner or `engsys-example-org` for an organization runner. Reserve `engsys:engsys` for a future host-level service. Keep each runner out of shared groups so its files remain private to that registration.

Keep one private configuration per registration. Set `ENGSYS_DATA_MOUNT`, the independently recorded `ENGSYS_DATA_UUID`, and `ENGSYS_DNS_RESOLVER`. Specify any site-private routes with `ENGSYS_PRIVATE_NETWORKS`, a comma-separated list of IPv4 and IPv6 CIDRs. Configure the name displayed in GitHub with `ENGSYS_RUNNER_NAME` and the repo scope with `ENGSYS_GITHUB_REPOSITORY`. Verify the intended GitHub registration scope before supplying a token.

Set a unique `ENGSYS_RUNNER_INSTANCE` for each new listener in a pool. For owner `example-person` and instance `example-project`, the service is `engsys-example-person--example-project-runner.service`, and the runner lives under `<mount>/runners/example-person/example-project`. The installer uses the same registration key for the control directory, firewall table, and metrics collector. The owner part of `ENGSYS_GITHUB_REPOSITORY` accepts letters, digits, and single interior hyphens. A blank instance keeps the owner-named service, control directory, firewall table, and metrics collector, with the workspace named by `ENGSYS_RUNNER_NAME`. Keep that setting blank for an existing owner-named registration.

Use the same repository and label for each listener in a repository pool. For an organization pool, use the same organization runner group and label. The number of matching listeners controls how many jobs GitHub can assign to that pool at once. The separate host limit controls how many assigned jobs can execute across all pools. [Add a listener](installation.md#give-a-repository-more-than-one-listener)

Set `ENGSYS_MEMORY_HIGH_BYTES`, `ENGSYS_MEMORY_MAX_BYTES`, and `ENGSYS_FREE_BYTES` when the defaults need tuning for the host. Defaults are 3 GiB soft memory pressure, 4 GiB hard memory, and an 8 GiB disk-space reserve. The configured byte values remain stable when the host's memory allocation varies. See the [host runbook](installation.md).

Set `ENGSYS_PRIVATE_LOOPBACK=true` on listeners whose jobs need isolated test servers. The default is `false`. This is a host setting for each registration. Apply it to each eligible listener in the pool before a workflow requires `engsys-loopback`. Each isolated command can use `127.0.0.1`, `::1`, and the non-loopback test address `198.18.0.1`. [Enable private loopback](installation.md#enable-private-loopback-for-tests)

### Workflow routing

Register a private pilot directly to an approved repository, or use a dedicated organization runner group with selected repositories. A public pilot requires a dedicated group that allows exactly the intended repository and reviewed workflow on its protected default branch. Enable public access on that group alone. Set the same group and label on the host and in the repository's Actions variables. The hosted gate verifies the event is a push or manual dispatch, the branch is protected, and both the original and current actor are approved before publishing a routing target for a public job. [GitHub runner group access](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/manage-access)

Set `ENGSYS_RUNNER_LABEL` as a repository or organization Actions variable before enabling a consumer workflow. Verify that it matches the registered runner label at enrollment. A runner's `.env` loads after scheduling and cannot control this choice. Use a dedicated `engsys-` pool label and keep hostnames, user names, and credentials out of routing variables. The hosted `Deployed configuration` job checks the exact default ref, dedicated label, and shard limits before routing any work. Set the mutation values as Actions variables for the pilot workflow. Every runner handles one job at a time, and concurrent jobs on different runners each get their own shard allocation. `Config template` separately checks the example. [GitHub Actions workflow syntax](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idruns-on) · [GitHub Actions contexts](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts)

### Override mutation shard defaults

For the pilot workflow, set these under the repository's Actions variables. For local configuration validation, put the same keys and values in the private `.env` file. The workflow defaults to one requested worker and a ceiling of eight. The total defaults to the requested worker count.

For eight shards in parallel with the default ceiling, use this setting.

```dotenv
ENGSYS_MUTATION_SHARDS_PER_RUNNER=8
```

These values divide a run into 12 shards and limit concurrency to four.

```dotenv
ENGSYS_MUTATION_MAX_PARALLEL_SHARDS=4
ENGSYS_MUTATION_SHARDS_PER_RUNNER=4
ENGSYS_MUTATION_SHARDS=12
```

Set `ENGSYS_MUTATION_MAX_PARALLEL_SHARDS` to override the ceiling in either direction. The requested workers must fit both the configured ceiling and the total shard count. Changes to Actions variables apply to new runs.

```yaml
runs-on: ${{ fromJSON(needs.guard.outputs.runner-target) }}
```

### Private inputs

- Keep repository identities, App installation mappings, SSH and network details, system paths, and rollout evidence in the private workspace. Commit only documentation-safe examples and synthetic fixtures here.
- Store secret values in an operator-managed credential store or protected files outside both source checkouts. Supply references from `.env` and grant access only to the service that needs each credential. Keep provider and registrar credentials out of job environments, logs, summaries, and artifacts.
- Keep the populated `.env` readable only by its owner or the designated service. Configure the host and account names through this file or the operator's private inventory. Treat ignore rules as a safeguard against accidental staging.
