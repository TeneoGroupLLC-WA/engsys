# engsys repository guidance

Use [requirements](docs/requirements.md) for intended behavior, [architecture](docs/architecture.md) for system decisions, and [technical design](docs/technical-design.md) for implementation contracts. Update the affected document when a change alters its contract. The [tool inventory](docs/tooling.md) records local precedents and candidate tools.

Product management owns scope and acceptance. The architect owns system decisions and reviews the design. Technical design owns workflow, runner, and report contracts. Record decisions and open questions in the corresponding repository document.

Treat all changes in this repository as publication-ready. Use fictional placeholders in committed examples. Keep hostnames, account and group names, repository enrollments, infrastructure details, service endpoints, credentials, and private migration evidence in deployment configuration or a private workspace. Review the [configuration contract](docs/configuration.md) and job trust boundary before changing runner routing, workflow triggers, permissions, or deployment access.

Implement engsys logic in Python. Shell launchers may pass arguments to Python entry points. Require at least 90% line coverage and an 85% mutation score for engsys-owned Python code. Use local models as spotters to point out potential defects. A reviewer from a different model family than the author independently reviews each change and verifies those leads. Codex, a GPT model, reviews work that Claude wrote, and Claude reviews work that Codex wrote. Share only source files approved for that review. This maintainer review practice applies before the optional enrolled-repo review service exists.
