# engsys

`engsys` defines a CI/CD standard for new and existing projects using self-hosted GitHub Actions runners. GitHub coordinates jobs and displays separate results for lint, unit tests, coverage, validation, security, mutation, and builds. The pilot design runs an Actions listener directly on Ubuntu under a dedicated Linux UID and GID.

The first implementation runs the Python quality checks locally and supplies a manual pilot workflow for a self-hosted Linux runner. The rollout starts with one private pilot, then adds projects one at a time. Standalone AI code review is a later addition.

## Run the pilot checks locally

The checkout uses Python 3.13 and a locked `uv` environment. Install Gitleaks 8.30.1 from its official release and verify the published checksum before placing it on the runner's `PATH`. The secret scan checks both the current source tree and the available history, so it requires a full checkout. [Gitleaks release](https://github.com/gitleaks/gitleaks/releases/tag/v8.30.1)

```text
uv sync --locked --dev
uv run --locked engsys lint
uv run --locked engsys format
uv run --locked engsys type
uv run --locked engsys config --example
uv run --locked engsys static-analysis
uv run --locked engsys dependency-audit
uv run --locked engsys secret-scan
uv run --locked engsys unit --report .engsys/coverage.json
uv run --locked engsys coverage --report .engsys/coverage.json
uv run --locked engsys mutation --report .engsys/mutation.json
```

Run unit tests before coverage to create fresh evidence. The thresholds are 90% line coverage and 85% mutation score. A full mutation run works on a copy of the source checkout. For a committed diff, run `engsys mutation --scope functions --base <full-base-sha> --report .engsys/mutation.json`. Use `--scope files` for the whole-changed-file backstop. Use the same scope and base with `mutation-score` to recompute the plan before reading a saved report. `--shards` and `--parallel` default to one.

The manual `Pilot CI` workflow runs the same commands as separately named checks. Two lightweight GitHub-hosted jobs validate routing and report the aggregate `CI gate`. The work jobs run on the self-hosted runner. Hosted jobs draw from the included GitHub Actions allowance in private repositories. [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions) Configure `ENGSYS_RUNNER_LABEL` and confirm runner access before dispatching it from the reviewed default branch. Set `ENGSYS_MUTATION_SHARDS_PER_RUNNER` as an Actions variable to control concurrent shards inside the mutation job. If you set a separate `ENGSYS_MUTATION_SHARDS` count, keep it at least as high as that concurrency limit. Coverage uses the report from the same workflow run and revision, so the coverage job can be rerun on its own. The first manual dispatch follows merge to the reviewed default branch.

## Install the pilot runner

The [host installation design](docs/installation.md) specifies the pilot service, its workspace, and the verification required before registration. The replacement host installer is follow-up work. The existing installer entry points are for the earlier nested-guest design.

## Project documents

- [Product requirements and pilot acceptance](docs/requirements.md)
- [Runner architecture and decisions](docs/architecture.md)
- [Deployment configuration](docs/configuration.md)
- [Workflow contracts and implementation sequence](docs/technical-design.md)
- [Fast-forward promotion and pull deployment](docs/deployment.md)
- [Diff-scoped mutation testing](docs/mutation.md)
- [Prometheus metrics and log retention](docs/operations.md)
- [CI tool inventory](docs/tooling.md)
- [Standalone code review with local models and Codex](docs/code-review.md)

## Working on engsys

Use the [repository guidance](AGENTS.md) for design and implementation changes. Local Codex sessions can delegate to `product-management`, `architect`, or `technical-design`. Ask for a specific role by name. [Codex subagent configuration](https://learn.chatgpt.com/docs/agent-configuration/subagents)

Use the [example environment file](.env.example) as the template for a Git-ignored `.env` at the checkout root. Keep credentials, inventory, and private project notes in a separate deployment workspace. A root `.env` can point to an owner-only file in that workspace.
