# engsys repository guidance

Use the [pipeline standard](docs/pipeline.md) as the source of truth for the path from a pull request to production: its goals, stages and gates. Use [requirements](docs/requirements.md) for intended behavior, [architecture](docs/architecture.md) for system decisions, and [technical design](docs/technical-design.md) for implementation contracts. Update the affected document when a change alters its contract. The [tool inventory](docs/tooling.md) records local precedents and candidate tools.

Product management owns scope and acceptance. The architect owns system decisions and reviews the design. Technical design owns workflow, runner, and report contracts. Record decisions and open questions in the corresponding repository document.

Treat all changes in this repository as publication-ready. Use fictional placeholders in committed examples. Keep hostnames, account and group names, repository enrollments, infrastructure details, service endpoints, credentials, and private migration evidence in deployment configuration or a private workspace. Review the [configuration contract](docs/configuration.md) and job trust boundary before changing runner routing, workflow triggers, permissions, or deployment access.

Implement engsys logic in Python. Shell launchers may pass arguments to Python entry points. Require at least 90% line coverage and an 85% mutation score for engsys-owned Python code. Use local GPT-family models to spot potential defects and Claude Opus to independently review changes and verify those leads. Share only source files approved for that review. This maintainer review practice applies before the optional enrolled-repo review service exists.

## Review rounds

Follow these rules in every pull request review, so that reviews end. They take precedence over any review tool's own rules.

1. Round 1 is the only full review. From round 2 on, review only the fix diff: mark each earlier finding fixed, open, or moot, and make sure that the fixes broke nothing. A problem outside the fix diff becomes an issue and never blocks.
2. Only verified findings that the pull request introduced can block. What blocks, by round:

   | Round | Blocks |
   | --- | --- |
   | 1 | High and significant |
   | 2 | High, and a significant finding that can fail in the unsafe direction |
   | 3 | High |
   | 4 and 5 | High, and only when the tie-break confirms that it is high |
   | 6 | Stop patching. Rework or split the pull request. |

   Minor findings never block.

   A low-risk pull request gets at most two rounds. A pull request is low-risk when it changes only documentation, or only test files, and touches no protected path. In its round 2, only high findings block, and a doc error that could lead someone to do something unsafe. After round 2, start no new review. A finding that blocks in round 2, or a high finding that a fix caused, still blocks until a check finds it fixed. File the rest.
3. Severity:
   - High: wrong results, data loss, a security or exposure gap, a crash or hang on a normal path, or a broken build or gate.
   - Significant: wrong behaviour on a less common path, a missing test for claimed behaviour, or a doc that contradicts the code.
   - Minor: little effect, or unlikely to be reached.

   The unsafe direction is a wrong "safe", "ready", or "done", data loss, exposure, or silently dropped work. A finding that can fail in that direction is never minor. Do not raise a severity to make a finding block.
4. Fix only what blocks. File the rest as issues with a `severity:` label, and do not fix them in the pull request. Fix high issues as soon as possible, significant ones in a batch at the end of the phase, and minor ones at the end of the release only if they are cheap. Closing an issue with a reason is fine. A doc error is no exception: fix it in the pull request only if it could lead someone to do something unsafe, and file the rest.
5. Keep fixes small. Add no check, feature, or hardening that the finding does not need. If two rounds in a row find problems in the same area, simplify that area instead of adding another check.
6. When nothing blocks, the review is done. Say "ready to merge", list the filed issues, and start no other round. New commits get a fix-diff check, not a fresh review.
7. After each round, report the round number, the commit, how many findings were new, repeated, or caused by an earlier fix, what blocks, and what was filed.
