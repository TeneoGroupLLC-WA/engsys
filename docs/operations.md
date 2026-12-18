# Metrics and log retention

Publish Prometheus metrics through the site's existing exporter. When it offers a Linux textfile collector, have the Python controller write a complete `.prom` snapshot atomically to a configured directory. Keep the collector path and scrape target in deployment configuration. Use the host's existing CPU, memory, disk, memory pressure, and swap metrics. Restrict the metrics path to the exporter and operators. [Prometheus instrumentation](https://prometheus.io/docs/practices/instrumentation/) · [Node exporter textfile collector](https://github.com/prometheus/node_exporter#textfile-collector)

| Area | Metrics |
| --- | --- |
| Runner availability and queue | `engsys_runner_slots`, `engsys_runner_online`, `engsys_runner_busy`, `engsys_jobs_queued`, `engsys_oldest_queued_timestamp_seconds`, `engsys_job_queue_duration_seconds` histogram |
| Check outcomes and speed | `engsys_checks_total{check,outcome}`, `engsys_check_duration_seconds{check}` histogram, `engsys_last_success_timestamp_seconds{component}` |
| Mutation workload and capacity | `engsys_mutation_shards_total{outcome}`, `engsys_mutation_shards_active`, `engsys_mutation_shard_duration_seconds` histogram, `engsys_mutants_total{scope,outcome}`, `engsys_admission_deferrals_total{reason}`, `engsys_mutation_parallelism_limit` |
| Promotion and deployment | `engsys_promotions_total{outcome}`, `engsys_deployments_total{outcome}`, `engsys_deployment_duration_seconds` histogram, `engsys_deployment_healthy`, `engsys_deployment_held` |
| Export, logging, and maintenance | `engsys_metrics_generated_timestamp_seconds`, `engsys_log_bytes{component}`, `engsys_log_rotation_total{outcome}`, `engsys_last_rotation_timestamp_seconds`, `engsys_log_maintenance_timestamp_seconds` |

Use bounded labels for check type, scope, outcome, and reason. Keep repository names, SHAs, run IDs, model prompts, URLs, and user input out of series labels. Define duration buckets from measured job timing. Derive queue and execution timing from trustworthy event timestamps and record unavailable measurements as missing. Deduplicate job observations by run, attempt, and job ID in private collector state. Store counters durably or accept normal process resets and query rates. Alert on stale export, old queue entries without free slots, repeated shard errors, held or unhealthy deployment, failed rotation, missed maintenance, and low disk. Express age in PromQL from exported timestamps. Check disk, available RAM, CPU and memory pressure, and swap-in/out rates together before raising concurrency. Adaptive admission comes after the static pilot.

## Rotate all logs

Every local log stream must have one owner and a configured size or file-count bound, with a retention policy. Inventory both writable log directories and provider-managed logs before enabling a service. Separate persistent deployment state and metrics from disposable logs.

| Log stream | Rotation or retention policy |
| --- | --- |
| Python service, registrar, deploy, and metrics logs | Write stdout and stderr to a bounded service journal where available. Apply equivalent size and age limits with the OS logging facility. If a file sink is required, give rotation to one writer and use Python's rotating handler or the system rotator with a supported reopen mechanism. |
| Runner diagnostics and transient work logs | Use a Python maintenance task to expire closed diagnostic files by age and total size. Keep active logs intact and export bounded guest diagnostics before discarding a VM. |
| Container stdout/stderr and app logs | Configure a rotating container logging driver with explicit size and file-count bounds. Send service logs to stdout/stderr or assign any application-owned files an explicit rotation policy. Retain the previous healthy image independently of log pruning. [Docker local logging driver](https://docs.docker.com/engine/logging/drivers/local/) |
| CI reports, artifacts, and hosted logs | Set the shortest useful retention in the workflow or repository settings and cap generated log sizes. Treat exported archives and later review transcripts as separate retained streams with age and size limits. |

Exercise rotation in the pilot by producing enough synthetic output to cross the configured threshold. Verify active writers keep working, secrets stay redacted, disk use stays bounded, and rotation failures show up in the scrape. Record a log path or source, owner, limit, and verification evidence for every production stream in the private deployment inventory.
