# Diff-scoped mutation testing

Use Python to plan, execute, and score `mutmut` runs. Keep `Mutation tests` separate from `Coverage` and `Unit tests` in GitHub. The posture for engsys-owned Python code is at least 90% line coverage and 85% mutation score, measured on their documented scopes. Use a repository-wide mutation run to establish the baseline and recheck it on a schedule or before release. The PR gate uses changed functions so unchanged, well-tested code cannot hide weak tests for a change.

| Event | Mutation scope |
| --- | --- |
| Pull request | Use the validated PR merge revision and its first parent as the two sides of the diff. Verify source and base against the PR event. Run mutants from the changed functions and methods, including changes to decorators, definitions, and old-side deletions. Treat added and renamed modules as whole files. |
| Source-branch push | Use the event's exact before and after revisions. Run all mutants in changed files as a backstop for function selection. A branch bootstrap without a usable prior revision uses a full scope. An unexpected missing base is an error. |
| Scheduled, release, or explicit full run | Cover all eligible first-party Python. Report this score separately from diff-scoped runs. |

Changes to the tests, test configuration, lockfile, or interpreter pin widen a diff run to all engsys Python sources, including the installer scripts. Test-only changes can lower the mutation score even when no application function changed.

## Plan, run, and score

1. Parse the two-sided Git diff with diff drivers and text conversions disabled, and map ranges through Python syntax spans in both versions. Include affected functions when definitions move or their bodies lose lines. Fall back to whole-file scope if executable edits or generated mutants cannot be attributed confidently. If file identity or revision evidence is missing, fail the plan. Pin the mutmut toolchain and use its generated mutant IDs. Use coverage contexts and test timings from the same verified revision to improve test selection and cost estimates once parity with a wide run is established. When context evidence is unavailable, keep a broader test selection.
2. Write one immutable plan containing source and base SHAs, scope, tool versions, run ID and attempt, mutant IDs, and the shard partition. Start with a deterministic count-based partition. Rebalance later using per-function test durations and measured setup costs. Pack each GitHub worker job with a bounded batch of shard subprocesses. Give every shard a fresh workspace and validate that unchanged code passes using the same test and fixture setup. Bound both the number of parallel shards per worker and mutmut child processes to avoid multiplying concurrency.
3. Have an always-evaluated merge job compare every shard with the expected plan digest, revision, and attempt. Reject missing, duplicate, unexpected, timed-out, or mismatched reports, and check that every planned mutant has one outcome. Pass at 85% only if 100 × killed is at least 85 × eligible, using summed counts across all shards. Include survived, no-test, and individually timed-out mutants in the denominator and give them zero credit. An interrupted or incomplete shard produces an error. Review and document any exclusions. Distinguish a verified zero-scope diff from missing evidence, and surface code that the mutation tool cannot cover.
4. Exercise insertions, deletions, decorators, moves, renames, new files, unmappable changes, zero scope, stale reports, lost shards, and killed/timeout classification in tests for the planner. Demonstrate that changing the partition preserves the score and that the PR gate and a whole-file run explain any scope-driven difference.

## Capacity

Begin with static, operator-configured caps on runner slots and shard subprocesses. Preserve headroom for shared host workloads. Measure wall-clock time, runner setup cost, memory peaks, and the overhead of sharding before increasing parallelism. A later controller can use CPU load, available memory, memory pressure, and sustained swap activity to admit more work under the configured ceiling or delay new mutation shards. Apply hysteresis and reserve resources for ordinary checks and deployment. Count swap as a pressure signal. Keep measurement and gate scope independent of how much capacity is available.
