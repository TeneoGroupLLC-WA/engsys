# engsys

`engsys` is a Python toolkit and deployment standard for running CI/CD on machines that you control. It moves as many GitHub Actions jobs as it can to your own runners, because they are faster and cost less, and GitHub still shows each result. Your own work and your releases run on your runners. A pull request from a fork always runs on GitHub's runners. The [overview](docs/overview.md) explains what engsys does and why.

engsys has two runner pools. Host runners stay up between jobs, and each runs one job at a time under its own Linux account, workspace, and network policy. VM runners start a fresh virtual machine for each job. A public repository runs its code only on VM runners, because anyone can open a pull request to it. Lint, formatting, type checks, security scans, unit tests, coverage, and mutation tests each report as a separate check. Mutation testing can run several shards inside one job and split the shards across jobs, and it can test only the changed functions. Several repositories registered under a personal GitHub account can share one host and its job limit.

This public repository publishes the tooling and reference design. Use repository-scoped runners for approved private repositories. Public repositories require a dedicated organization runner group restricted to the reviewed workflow on the protected default branch. Keep credentials, host configuration, and enrollment records in your private deployment workspace. [Runner access and deployment configuration](docs/configuration.md)

A release is a pull request from the source branch into the deployment branch. A release check makes sure that the source branch's CI passed for that exact commit, and a maintainer approves the release. Each host then fetches the deployment branch with a read-only credential and installs it. Standalone model-assisted code review is planned as a separate service.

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

Public pull requests require `PR unit tests`, `PR coverage`, and `PR mutation score` before merge. They run in order on standard GitHub-hosted runners. A failed check blocks merge. `PR coverage` still runs after a failed `PR unit tests`, and fails if no report exists. `PR mutation score` runs only after `PR coverage` passes. [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions)

The `Pilot CI` workflow runs after each push to protected `main` and supports manual dispatch from the same branch. GitHub hosts routing validation and the aggregate `CI gate`. The self-hosted runner reports each work job separately. `Unit tests` must pass before `Coverage` checks the 90% threshold. When coverage passes, `Mutation tests` checks the 85% score. Promotion requires all three checks on the candidate commit. [Deployment branch protection](docs/deployment.md#protect-the-deployment-branch)

Configure `ENGSYS_RUNNER_LABEL` and confirm runner access before enabling the workflow. Use the Actions variables to [set mutation concurrency, total shards, and the ceiling](docs/configuration.md#override-mutation-shard-defaults). Coverage uses the report from the same workflow run and revision, so the coverage job can be rerun on its own. Hosted jobs draw from the included GitHub Actions allowance in private repositories. [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions)

## Install a runner for an enrolled repository

Use the [host installation runbook](docs/installation.md) to preview, prepare, and register the pilot service. The preparation step verifies the sandbox before registration starts.

## Project documents

- [Product requirements and pilot acceptance](docs/requirements.md)
- [Runner architecture and decisions](docs/architecture.md)
- [Deployment configuration](docs/configuration.md)
- [Workflow contracts and implementation sequence](docs/technical-design.md)
- [Fast-forward promotion and pull deployment](docs/deployment.md)
- [Diff-scoped mutation testing](docs/mutation.md)
- [Overview](docs/overview.md)
- [CI/CD guidance](docs/ci-cd.md), [how engsys follows it](docs/ci-cd-engsys.md), and [a CI setup guide with starter workflows](docs/ci-setup-guide.md)
- [Prometheus metrics and log retention](docs/operations.md)
- [CI tool inventory](docs/tooling.md)
- [Standalone code review with local models and Codex](docs/code-review.md)

## Working on engsys

Use the [repository guidance](AGENTS.md) for design and implementation changes. Local Codex sessions can delegate to `product-management`, `architect`, or `technical-design`. Ask for a specific role by name. [Codex subagent configuration](https://learn.chatgpt.com/docs/agent-configuration/subagents)

Use the [example environment file](.env.example) as the template for a Git-ignored `.env` at the checkout root. Keep credentials, inventory, and private project notes in a separate deployment workspace. A root `.env` can point to an owner-only file in that workspace.

Contribute by forking this repository and opening a pull request against `main`.

## License

[MIT](LICENSE).
