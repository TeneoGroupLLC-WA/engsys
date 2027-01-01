# Metrics and log retention

Publish Prometheus metrics through the site's existing exporter. When it offers a Linux textfile collector, have the Python metrics collector write a complete `.prom` snapshot atomically to a configured directory. Keep the collector path and scrape target in deployment configuration. Use the host's existing CPU, memory, disk, memory pressure, and swap metrics. Restrict write access to the collector's identity. [Prometheus instrumentation](https://prometheus.io/docs/practices/instrumentation/) · [Node exporter textfile collector](https://github.com/prometheus/node_exporter#textfile-collector)

## Install local runner telemetry

Set `ENGSYS_METRICS_TEXTFILE_DIR` in the runner's owner-only `.env` to the existing node exporter's root-owned textfile directory. Use the operator account to preview and apply the collector.

```bash
PYTHONPATH=src python3 -B -m install.install_metrics --env-file .env
PYTHONPATH=src python3 -B -m install.install_metrics --env-file .env --apply
```

The installer writes a bounded systemd oneshot and a 30-second timer. It publishes a separate file for each runner and uses the runner's journal namespace. When `ENGSYS_METRICS_TEXTFILE_DIR` is set, `install.install_runner --apply` installs or refreshes the collector for that listener, so every listener reports its health and its current runner version. An upgrade also reinstalls the collector when its installed files differ from the listener's settings or this release, such as after a change of the directory. Nothing removes the file in the old directory. After the collector is reinstalled, delete `<unit>.prom` there, where `<unit>` is the listener's unit name without `.service`. Otherwise an exporter that still reads that directory keeps publishing the last values, which can show a stopped listener as active. For a listener registered before this change, run the metrics installer with `--apply` to add the new labels and series. Check the existing exporter endpoint and the central Prometheus query for `engsys_metrics_generated_timestamp_seconds`. Confirm that `node_textfile_scrape_error` stays at zero. No additional scrape target is required.

The [metric schema](../install/metrics.py) defines the names, help text, and samples below. Each series has these labels:

- `runner`: the configured unit name;
- `pool`: the runner's scheduling label;
- `repository` for a repository registration, or `owner` for an organization registration.

| Gauge | Meaning |
| --- | --- |
| `engsys_metrics_generated_timestamp_seconds` | Unix time of the snapshot. Use `time() - engsys_metrics_generated_timestamp_seconds` to detect stale collection. |
| `engsys_runner_service_active` | Local runner service state, with `1` for active. |
| `engsys_runner_policy_active` | Local runner network policy state, with `1` for active. |
| `engsys_data_mount_ready` | Whether the configured writable ext4 filesystem is mounted with the expected UUID. |
| `engsys_data_free_bytes` | Available bytes on the expected filesystem. The series is absent if the mount fails validation. |
| `engsys_data_reserve_bytes` | Minimum available bytes required to start a runner job. |
| `engsys_runner_memory_bytes`, `engsys_runner_memory_limit_bytes`, `engsys_runner_memory_peak_bytes` | Memory charged to the runner service and its jobs, its hard limit, and its peak since the service started, from the unit's cgroup. These are absent while the service is stopped, and the limit is absent when the service has none. |
| `engsys_runner_oom_kills_total` | Counter of processes the kernel killed at the runner's memory limit. It resets when the service restarts. |
| `engsys_runner_info` | `1`, with a `version` label holding the installed runner version. |
| `engsys_runner_registered_timestamp_seconds` | Unix time of the runner's registration marker. |

## Install the pressure governor

The [pressure governor](vm-runners.md#pressure-governor) publishes ladder limits for the VM pool. It can run before VM runners exist. In that observe-only mode it reports the limits it would set and the memory signals behind them, so you can calibrate the thresholds against the host's real workload. Set `ENGSYS_METRICS_TEXTFILE_DIR` and any `ENGSYS_PRESSURE_*` or `ENGSYS_VM_MAX`, `ENGSYS_VM_MEMORY_MIB`, and `ENGSYS_VM_HOST_RESERVE_MIB` values in the operator's `.env`. The installer checks the settings against the host's memory. Then preview and apply the governor.

```bash
PYTHONPATH=src python3 -B -m install.install_pressure --env-file .env
PYTHONPATH=src python3 -B -m install.install_pressure --env-file .env --apply
```

The installer copies only the governor's keys to `/etc/engsys/pressure/settings.env` and runs `engsys-pressure.service`. It writes `engsys-pressure.prom` to the textfile directory. When only the settings change, the installer reloads the running governor. When the program changes, it restarts the governor, which resumes from its saved state. If the governor rejects reloaded settings, it keeps its previous settings and logs the error to its journal, the bounded `engsys-pressure` namespace: `journalctl --namespace=engsys-pressure`. Check `engsys_pressure_generated_timestamp_seconds` for freshness, and `engsys_pressure_state` for the ladder's condition.

## Watch the deploy service

When `deploy.env` sets `ENGSYS_METRICS_TEXTFILE_DIR`, each run of the [deploy service](deployment.md#deploy-the-engsys-host-services) writes `engsys-deploy.prom`:

| Metric | Meaning |
| --- | --- |
| `engsys_deploy_runs_total{outcome}` | Runs by outcome: `deployed`, `current` (nothing new), `held` (skipped a held release), `failed` (a check or apply failed, so the release is now held), and `error` (a fetch or staging failure, retried next run) |
| `engsys_deploy_outcome{outcome}` | `1` for the last run's outcome |
| `engsys_deploy_held` | `1` while a release is held |
| `engsys_deploy_last_success_timestamp_seconds` | When a release last deployed |
| `engsys_deploy_generated_timestamp_seconds` | When the last run ended. A stale value means the timer stopped, or a run is waiting for VM jobs to drain. |

## Additional planned observations

| Area | Metrics |
| --- | --- |
| Runner availability and queue | `engsys_runner_slots`, `engsys_runner_online`, `engsys_runner_busy`, `engsys_jobs_queued`, `engsys_oldest_queued_timestamp_seconds`, `engsys_job_queue_duration_seconds` histogram |
| Check outcomes and speed | `engsys_checks_total{check,outcome}`, `engsys_check_duration_seconds{check}` histogram, `engsys_last_success_timestamp_seconds{component}` |
| Mutation workload and capacity | `engsys_mutation_shards_total{outcome}`, `engsys_mutation_shards_active`, `engsys_mutation_shard_duration_seconds` histogram, `engsys_mutants_total{scope,outcome}`, `engsys_admission_deferrals_total{reason}`, `engsys_mutation_parallelism_limit` |
| Promotion and container deployment | `engsys_promotions_total{outcome}`, `engsys_deployments_total{outcome}`, `engsys_deployment_duration_seconds` histogram, `engsys_deployment_healthy`, `engsys_deployment_held` |
| Export, logging, and maintenance | `engsys_metrics_generated_timestamp_seconds`, `engsys_log_bytes{component}`, `engsys_log_rotation_total{outcome}`, `engsys_last_rotation_timestamp_seconds`, `engsys_log_maintenance_timestamp_seconds` |

Report local unit health separately from GitHub's runner online state. The hosted `Choose runners` job validates the routing Actions variables and the event's ref. The operator checks live registration in GitHub during the pilot. When automated GitHub observations are enabled, run the metrics collector under its own identity with a read-only credential. Use Actions read access for job observations and the registration scope's runner-list read permission for runner state. Keep the credential outside the CI service. Leave those observations missing until their source is configured. [GitHub Actions workflow jobs](https://docs.github.com/en/rest/actions/workflow-jobs) · [Self-hosted runners API](https://docs.github.com/en/rest/actions/self-hosted-runners)

Use bounded labels for check type, scope, outcome, and reason. Enrolled identities from deployment configuration, such as the runner unit, pool label, repository, and owner, may appear as label values. Keep SHAs, run IDs, branch and job names, model prompts, URLs, and user input out of series labels. Name every metric and label generically, with the `engsys_` prefix, and keep deployment names to label values. Define duration buckets from measured job timing. Derive queue and execution timing from trustworthy event timestamps and record unavailable measurements as missing. Deduplicate job observations by run, attempt, and job ID in private collector state. Store counters durably or accept normal process resets and query rates. Alert on stale export, old queue entries without free slots, repeated shard errors, held or unhealthy deployment, failed rotation, missed maintenance, and low disk. Express age in PromQL from exported timestamps. Check disk, available RAM, CPU and memory pressure, and swap-in/out rates together before raising concurrency. Host job admission stays static during the pilot. VM runners publish their [pool and pressure metrics](vm-runners.md#metrics).

## Rotate all logs

Every local log stream must have one owner and a configured size or file-count bound, with a retention policy. Inventory both writable log directories and provider-managed logs before enabling a service. Separate persistent deployment state and metrics from disposable logs.

| Log stream | Rotation or retention policy |
| --- | --- |
| Python service, registrar, deploy, and metrics logs | Write stdout and stderr to a bounded service journal where available. Apply equivalent size and age limits with the OS logging facility. If a file sink is required, give rotation to one writer and use Python's rotating handler or the system rotator with a supported reopen mechanism. |
| Runner service, diagnostics, and transient work logs | Use a runner journal namespace with its own size and age limits. Keep runner diagnostics on the dedicated data mount. Run diagnostic expiry under the owner's UID, keep it within the configured filesystem, and avoid traversing symlinks or removing active files. Limit closed diagnostics and work logs by age and total size. Export bounded diagnostics before retiring a runner. [systemd journal namespaces](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#LogNamespace=) |
| Container stdout/stderr and app logs | Configure a rotating container logging driver with explicit size and file-count bounds. Send service logs to stdout/stderr or assign any application-owned files an explicit rotation policy. Retain the previous healthy image independently of log pruning. [Docker local logging driver](https://docs.docker.com/engine/logging/drivers/local/) |
| engsys host services | Each installer gives its services their own journal namespace, bounded by `ENGSYS_LOG_MAX_BYTES` × (`ENGSYS_LOG_BACKUP_COUNT` + 1) and `ENGSYS_LOG_RETENTION_DAYS`, rotates its files daily, and restarts that namespace's journal only when the limits change. The size limit always holds. journald applies the age limit when it rotates, which needs a write, so a namespace that has been silent for days can keep its last entries longer. The pressure governor uses `engsys-pressure`, host job admission uses `engsys-job-slots`, the VM controller, VM network, and VM consoles use `engsys-vm`, and the deploy service uses `engsys-deploy`. Rerun an installer after changing the log settings. Host job admission moves its logs into its namespace on the next `--refresh`, and applies changed limits on any apply. Read a namespace with `journalctl --namespace=<name>`. |
| VM guest logs | Kept on the guest's overlay, capped by `ENGSYS_VM_DISK_GIB`, and deleted with the VM. Guest consoles go to the `engsys-vm` namespace. |
| CI reports, artifacts, and hosted logs | Set the shortest useful retention in the workflow or repository settings and cap generated log sizes. Treat exported archives and later review transcripts as separate retained streams with age and size limits. |

Exercise rotation in the pilot by producing enough synthetic output to cross the configured threshold. Verify active writers keep working, secrets stay redacted, disk use stays bounded, and rotation failures show up in the scrape. Record a log path or source, owner, limit, and verification evidence for every production stream in the private deployment inventory.

Reserve a configured amount of free space on the shared data disk. Check it before starting each job, fail the job with an explicit infrastructure result when it is below the reserve, and alert on free space during jobs. Drain runners and reclaim space when needed. The pilot uses a free-space reserve and log expiry. Per-owner filesystem quotas are a later capacity decision.
