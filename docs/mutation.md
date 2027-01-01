# Diff-scoped mutation testing

Use Python to plan, execute, and score `mutmut` runs. Keep `Mutation tests` separate from `Unit tests`, which also checks coverage, in GitHub. The posture for engsys-owned Python code is at least 90% line coverage and 85% mutation score, measured on their documented scopes. Use a repository-wide mutation run to establish the baseline and recheck it on a schedule and on every release. The PR gate uses changed functions so unchanged, well-tested code cannot hide weak tests for a change.

| Event | Mutation scope |
| --- | --- |
| Pull request | Use the validated PR merge revision and its first parent as the two sides of the diff. Verify source and base against the PR event: the second parent is the event's head, and the first parent contains the event's base, since GitHub may build the merge on a newer base. Run mutants from the changed functions and methods, including changes to decorators, definitions, and functions that only lost lines. Treat added and renamed modules as whole files. A deleted module has no mutants. A one-mutant allowance applies: the run passes, whatever the score, if one mutant survives and the pull request exempts no mutant. A timeout or a crash is not a survivor. An exempted mutant is one that the mutation engine makes without the `pragma: no mutate` comments, but not with them. Each function in scope counts the exempted mutants that it has beyond those it had at the base, so an exemption that an edited function already had does not count, and one that moves to another function does. The result names every mutant left, and every function that gains exempted mutants, with their number and the comments' reasons, even when the run passes. |
| Push to `main` | Run no mutation. Every change reached `main` through a pull request that scored its changed functions, and the release scores the whole package before `prod` gets it. |
| Release (a pull request into `prod`) | Cover all eligible first-party Python, on the release's own run. The release check requires that run, and no earlier run counts. |
| Scheduled or explicit full run | Cover all eligible first-party Python. Report this score separately from diff-scoped runs. |

A pull request never tests more than its diff. A change to the tests, a `conftest.py` in any folder, `pyproject.toml`, the lockfile, example settings, or the interpreter pin adds no mutants. Such a change can weaken every test, so the reviewer checks it, `Protected changes` requires a maintainer's approval for the shared test settings, and the release's full run scores every mutant. An added or removed import at a module's top level adds nothing. An import inside a function or a class changes that function or that class like any other line. A removed function has no mutants left. When a module's code outside its functions changes, or a change to its `pragma: no mutate` lines changes which mutants exist without changing the syntax tree, the scope is that one whole file, and the plan prints the reason. On a release, only the score counts: the one-surviving-mutant allowance does not apply.

## Plan, run, and score

1. Parse the two-sided Git diff with diff drivers and text conversions disabled, and map ranges through Python syntax spans in both versions. Include affected functions when definitions move or their bodies lose lines. Fall back to whole-file scope if executable edits or generated mutants cannot be attributed confidently. If file identity or revision evidence is missing, fail the plan. Pin the mutmut toolchain and use its generated mutant IDs. Use coverage contexts and test timings from the same verified revision to improve test selection and cost estimates once parity with a wide run is established. When context evidence is unavailable, keep a broader test selection.
2. Write one immutable plan containing source and base SHAs, scope, tool versions, run ID and attempt, mutant IDs, and the shard partition. Start with a deterministic count-based partition. Rebalance later using per-function test durations and measured setup costs. Pack each GitHub worker job with a bounded batch of shard subprocesses. Give every shard a fresh workspace and validate that unchanged code passes using the same test and fixture setup. Bound both the number of parallel shards per worker and mutmut child processes to avoid multiplying concurrency.
3. Have an always-evaluated merge job compare every shard with the expected plan digest, revision, and attempt. Reject missing, duplicate, unexpected, timed-out, or mismatched reports, and check that every planned mutant has one outcome. Pass at 85% only if 100 × killed is at least 85 × eligible, using summed counts across all shards. Include survived, no-test, and individually timed-out mutants in the denominator and give them zero credit. An interrupted or incomplete shard produces an error. Reject skipped mutants in pilot evidence. The standalone `mutation-score` command requires the same scope and base as the producer. It rebuilds the plan from the checkout or verified commit and validates plan digest, total, and findings before evaluating the score. A scoped report with no eligible mutants must match a rebuilt empty plan. Distinguish a verified zero-scope diff from missing evidence, and surface code that the mutation tool cannot cover.
4. Exercise insertions, deletions, decorators, moves, renames, new files, unmappable changes, zero scope, stale reports, lost shards, and killed/timeout classification in tests for the planner. Demonstrate that changing the partition preserves the score and that the PR gate and a whole-file run explain any scope-driven difference.

Plan creation scans the source snapshot and rejects literal references to `MUTANT_UNDER_TEST`, `mutmut`, `mutants/`, or the `.meta` suffix in files under `tests/` or any `conftest.py`. Keep tests that knowingly exercise mutation engine internals in `harness_tests/`. The regular unit and coverage runs execute both suites. The planner also checks the snapshot's mutmut configuration so the engine selects only `tests/` and leaves the harness suite out of its workspace.

The persistent pilot executes reviewed tests and consumes their mutmut output under the same OS identity. The source check catches direct references. Dynamically assembled names and indirection through helpers or imports remain outside its scope. Plan verification detects incomplete and mismatched evidence. For untrusted contributor code, isolate execution from a separately trusted result collector before using the score for authorization. Re-running a sample with the same privilege cannot establish that boundary.

## The settings file

To set up another repository, follow [Score changed functions with engsys](ci-setup-guide.md#score-changed-functions-with-engsys).

`ci/engsys.toml` names what engsys scores. Its one table, `[mutation]`, has three lists, and each needs at least one path:

- `source_folders`: the folders whose Python code is scored.
- `test_folders`: the folders whose tests the engine runs.
- `also_copy`: what else those tests need in the engine's copy of the repository.

A local `unit` or `coverage` run, outside GitHub Actions, ties its coverage evidence to a digest of the working folder. In a checkout with this file, the digest also covers the Python files in its source and test folders, and everything in `also_copy` except Python and pytest caches. So an edit there makes earlier evidence stale.

`mutation`, `mutation-plan`, `mutation-merge` and `mutation-score` require `--trusted <checkout>`, a checkout of the default branch. In the workflow that is `trusted/`, never the pull request's checkout. In a local run, `--trusted .` uses the checkout's own copy. `mutation-job` takes no such option: it runs the commit's own code and tests, so it reads the commit's copy, and the score job rebuilds the plan with both.

The score's threshold comes from `ci/gates.toml` in the same trusted checkout, so that file must be there. `coverage` requires `--trusted` too, and reads its threshold there.

For `ci/engsys.toml`, two copies count: the trusted checkout's, and the one in the commit being scored.

- **The scored folders are both lists together.** A pull request can add a source folder, and its changed files are scored at once. It can't take its own files out of scope: the plan fails if a file in scope is in no source folder of the pull request's copy. A renamed folder passes, because no file is left under the old name.
- **The engine's own settings** in `pyproject.toml` must match the pull request's copy exactly.
- **The search for engine internals** covers the test folders of both copies, every `conftest.py`, and `also_copy`, except `pyproject.toml`, which has to name the engine.

The check fails when a copy of the file is missing or has a missing, empty or unknown key. A path must be inside the repository and in its plain form, without `.` or `..`. No path may be listed twice in a list, and no source or test folder may be inside another. Every folder in the pull request's copy must exist. A pull request's score also names each changed Python file that no source or test folder of either copy holds, leaving out `conftest.py`. Nothing scores those files, but they don't fail the check. So tests inside a source folder, such as `src/app/tests`, and modules at the root of the repository aren't supported yet.

## Capacity

Begin with static, operator-configured caps on runner slots and shard subprocesses. Preserve headroom for shared host workloads. Measure wall-clock time, runner setup cost, memory peaks, and the overhead of sharding before increasing parallelism. A later controller can use CPU load, available memory, memory pressure, and sustained swap activity to admit more work under the configured ceiling or delay new mutation shards. Apply hysteresis and reserve resources for ordinary checks and deployment. Count swap as a pressure signal. Keep measurement and gate scope independent of how much capacity is available.
