# CI tool inventory

## Tools by adoption stage

| Stage | Tools | Use |
| --- | --- | --- |
| Runner pilot | GitHub Actions runner, Ubuntu, systemd, operator registration token | Register and supervise a host service with a dedicated UID and primary GID per registration. Verify mount dependency, access boundaries, and capacity before enrollment. A dedicated runner-management App can automate registration later. |
| Workflow maintenance | GitHub CLI, `actionlint`, ShellCheck | Authenticate authorized developer actions using the App. Validate workflow and shell changes locally and in CI. |
| Python pilot | pip or `uv`, Ruff, mypy, pytest, coverage.py/pytest-cov, mutmut | Run separate lint, format, type, test, coverage, and mutation checks. Reuse project-owned commands and establish coverage and mutation baselines. |
| Configuration and shell | yamllint, Home Assistant CLI validator, `python -m json.tool`, ShellCheck, PowerShell/pwsh, project-owned shell coverage and mutation tools | Validate configuration with fixture secrets, check Bash and extensionless shell scripts, and adopt the coverage harness once an unchanged specimen passes in its mutation workspace. |
| Security expansion | Gitleaks CLI, pip-audit, Trivy as needed | Redacted secrets reports, dependency advisory audit, and repository-selected image/config scanning. The CLI avoids the GitHub Action's organization license requirement. [Gitleaks CLI](https://github.com/gitleaks/gitleaks) · [Gitleaks Action](https://github.com/gitleaks/gitleaks-action) |
| Container and release | Docker/Compose in the separate deployment environment, Trivy, registry or artifact transport when needed | Validate Compose, build once, scan and package the exact build, and pass a verifiable digest when results cross jobs. Keep daemon access with the approved build or deploy identity. |
| Node profile | `npm ci`, existing project linter, Vitest/V8 coverage, Playwright/Chromium, Stryker | Lockfile-backed installs, project tests, browser checks, and bounded mutation runs. |
| Later standalone review | Local model gateway, reviewer CLI, GitHub Checks | Reuse local-model routing and hint accounting. Give the configured reviewer a bounded snapshot and publish its verified findings for the PR head. See [code review](code-review.md). |
| Per-project options | Bandit, diff-cover, CodeQL, project-specific build and static-site tools | Enable where needed by the repository. Keep CodeQL/GitHub code scanning optional when private-repo entitlement is unavailable. [Private code scanning availability](https://docs.github.com/en/code-security/reference/code-scanning/troubleshoot-analysis-errors/private-repository-enablement) |
| Operations | Prometheus-compatible telemetry, runner diagnostics, GitHub job and billing data | Track queue, resource use, uptime, recovery, and storage or fallback costs. |

## Workload placement standard

| Workload | Target placement |
| --- | --- |
| PR and push checks, routine policy checks, unit and integration tests, browser tests, coverage, scans, mutation, config checks | Self-hosted CI runners wherever repository trust and tool compatibility allow. |
| Scheduled rechecks, dependency audit, housekeeping, report generation | Self-hosted runners. Use a distinct identity or pool for jobs that need write access or broader network reach. |
| AI-assisted code review | Standalone review service. Local spotters use a configured gateway and a trusted publisher reports the result to GitHub. |
| Packaging, builds, image scanning, release artifacts and publishing | Self-hosted build or release runners with explicit credential boundaries and artifact lineage. |
| Existing target-side deployment, provider-managed builds, approval and merge rules | Keep the project or provider's execution path. Migrate any GitHub-hosted Actions jobs around that path where eligible. |
| Fork or public PR code, unsupported OS or hardware, jobs available only as a managed service | Use an approved isolated or managed execution route. Record the restriction, owner, and conditions for local adoption. |
