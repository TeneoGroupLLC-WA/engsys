# Standalone code review

Add a dedicated review service after the initial CI rollout. It runs outside GitHub Actions with its own gateway credential and review workspace. GitHub shows a `Code review` check for the PR head alongside independent lint, test, and coverage results.

## Maintainer review

Review engsys changes with spotters and an independent reviewer. The spotters are locally hosted models. The reviewer comes from a different model family than the author. Codex, a GPT model, reviews changes that Claude wrote, and Claude reviews changes that Codex wrote. Spotters provide leads. The reviewer checks the changed files and tests, verifies or dismisses the leads, and reports its own findings. Keep all model paths and credentials configurable. This maintainer workflow is available independently of the later review service for enrolled repositories.

## Review contract

1. A trusted controller accepts a request only for a repository in the engsys enrollment inventory with review enabled. Look up the repository by GitHub ID so a rename or name reuse cannot enroll a different repository. Use the matching owner's authorized App installation. Resolve the full head SHA and merge base from GitHub, check contributor eligibility, and bind the input to repository, PR, head, and base. Use a capped diff and selected file context from that revision. Delimit code and PR text as data.
2. Send diff chunks to configured local spotters sequentially, with gateway-aware input and output budgets. Ask for a file and line, the suspected defect, and the input that would expose it. Capture timeout, offline, partial, and complete responses separately. Bound total work and prioritize actionable leads.
3. Invoke the configured reviewer from a trusted working directory against a read-only review snapshot. Load service-owned instructions and use a structured result. Keep source-supplied commands and configuration outside the execution path. The reviewer, such as Codex for an enrolled project, reads tests and code, verifies or rejects each lead, and records its own findings. Distinguish reviewer failure, incomplete review, and a completed review with zero findings. [Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode)
4. A deterministic publisher validates the report schema, paths, and line numbers, sanitizes annotations, and rechecks the current PR head and merge base before reporting. Key review attempts by repository, PR, head, merge base, and policy revision. Reconcile the visible check so a superseded attempt cannot overwrite a current result. Publish only verified findings and review completeness. [GitHub Check Runs API](https://docs.github.com/en/rest/checks/runs)

## Credentials and reporting

- Provision a dedicated gateway credential. Deliver it only to the spotter client. Deliver reviewer authentication only to the reviewer client. Keep credentials out of model prompts and keep credentials and raw input out of logs, GitHub annotations, and the CI runner's accessible paths. Document which repository owners opt in to sending the minimum needed review context to an external reviewer.
- Use a GitHub App scoped to selected repositories for the controller and publisher, with `Contents: read`, `Pull requests: read`, and `Checks: write` as needed. Keep the publisher's token and app key out of model processes. Use GitHub Checks for outcomes and annotations. Formal PR approval and merge remain with repository policy and authorized reviewers. [GitHub App check permissions](https://docs.github.com/en/rest/checks/runs)
- Record base and head SHA, model and prompt version, duration, verified findings, and each hint's disposition. Keep service-side metrics for adoption, false leads, missing responses, and stale reviews. Keep raw spotter responses local and retain them only as needed for the pilot.
- Test a clean diff, a known benign regression, both spotters unavailable, a truncated response, invalid Codex output, and a PR push during review. Verify that fabricated paths or line numbers are discarded and a failed run never displays as clean.

## Rollout

Pilot on one enrolled repository. Start with on-demand advisory reviews as the proposed default. Evaluate latency, spotter availability, and finding quality before changing triggers or protection rules. Fix issues in the shared review service and enrollment process, then extend review to more repositories without adding repo-specific reviewer instances.
