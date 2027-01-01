# The pipeline standard

Status: approved. This page is the source of truth for the path of a change from a pull request to production: what the pipeline must achieve, what happens at each stage, and which gates run where. Every repository that uses engsys adopts it. [The gates](gates.md) shows how engsys implements it today, and the [CI/CD guidance](ci-cd.md) gives the runner and trust rules that every gate runs under. If another page disagrees with this one, this page wins, and the other page is wrong.

The pipeline does not depend on who writes the code. It works the same way for a person who works alone, for people who work with AI agents, and for AI agents that work alone. The [ways of working](#ways-of-working) section explains what changes between them: only who reviews, and which extra gates a repository adds.

## Words used on this page

| Word | Meaning |
| --- | --- |
| Pipeline | Everything that happens to a change between its pull request and production |
| Gate | A check that must pass before the change can move forward |
| `main` | The default branch, which holds every accepted change |
| Release | The step that ships the code. In engsys it is a pull request from `main` into `prod` |
| Diff | Only the code that the pull request changed |
| Coverage | The share of the code that the tests run |
| Mutation testing | A tool makes small deliberate bugs, called mutants, and looks for a test that fails on each one. The mutation score is the share of mutants that the tests catch |
| Protected change | A change that a person must approve, because it could weaken the pipeline itself |
| P50 and P90 | Half of all runs are faster than the P50 time. Nine of ten runs are faster than the P90 time |

## The path of a change

```mermaid
flowchart TB
    A[Author opens a<br/>pull request] --> B{Pull request gates<br/>diff in depth,<br/>everything lightly}
    B -- fail --> A
    B -- pass --> R{Review by someone<br/>other than the author}
    R -- changes requested --> A
    R -- approved --> M[Merge to main]
    M --> N{Main checks<br/>the combined product}
    N -- fail --> I1[Issue opened,<br/>main is fixed first]
    N -- pass --> L[A person starts a release<br/>for one exact commit]
    L --> G{Release gates<br/>everything in depth}
    G -- fail --> I2[Release blocked until<br/>a fix reaches main]
    G -- pass --> P[A person approves<br/>that exact commit]
    P --> D[Production installs<br/>the released version]
    D --> S{Smoke test}
    S -- fail --> B2[Roll back to the last<br/>version that passed]
    S -- pass --> Live[Live]
    W[Weekly run on main] -.-> I3[Issue opened<br/>on a failure]
```

`main` and production are always separate. A change that merges to `main` is accepted, but it is not live. Only a release moves code to production:

1. A person starts a release for one exact commit of `main`.
2. Every release check runs on that commit, because a release trusts no earlier result. The final gate (18) covers these checks. The approval, the install and the smoke test come after it, in this order.
3. A person approves the release. The approval counts only for that exact commit. A new commit cancels it, and the release gates run again.
4. Production installs only released versions. Nothing installs directly from `main`.
5. A smoke test makes sure that the installed version can do its main job. If it fails, production goes back to the newest version that passed its own smoke test on that target. If no such version exists, the target stops the new version, and a person decides what to do.

Releases are small and frequent. A small release is easier to approve and to undo, and it shows faster which change caused a problem. As a guideline, a repository releases at least once a week when `main` has something new to ship.

A weekly run repeats the release's checks on `main`, without the approval, the install and the smoke test. It finds problems that no change caused, such as a new security warning about a package, and it opens an issue when something fails.

## Goals

### Quality and safety

These goals are requirements. Every gate serves at least one of them.

| Goal | The pipeline must do this |
| --- | --- |
| A | Nothing reaches production unless every gate passed on that exact version of the code |
| B | New and changed code is well tested |
| C | No leaked secret and no known serious security hole ships |
| D | A pull request cannot weaken the gates that judge it |
| E | Someone other than the author reviews every pull request |
| F | `main` always works |
| G | A bad release can be undone |

### How much each stage must cover

Speed and coverage pull against each other, so each stage has a goal for both. A stage can skip something only if a later stage checks it. The release is the last stage, so it cannot skip anything that applies to the whole product.

| Stage | What it must cover | What it may miss | What finds that later |
| --- | --- | --- | --- |
| Pull request | The change, in depth: every changed line is reviewed, tested and scanned. The rest of the product, lightly: it still builds, and all of its unit tests pass | Weak tests in code that the pull request did not change. Slow end-to-end tests. New security warnings about packages that the repository already uses | `main`, the release and the weekly run |
| Merge to `main` | The combined product, lightly: it builds, its unit and end-to-end tests pass, and all of its files and packages are scanned | Weak tests anywhere, because mutation testing does not run | The release and the weekly run |
| Release | The whole product, in depth: every file that ships, every mutant, every package and every supported platform, whether it changed or not | Problems that no test or scan looks for | The smoke test and rollback, and then monitoring in production |
| Weekly | The same as the release, on `main` | The same as the release | The next release |

A gate cannot pass because it quietly looked at less than it must:

- An empty check passes only if trusted code from `main` confirms that there was nothing to check. For example, a pull request that changes no source file has no mutants, and the mutation gate passes only when `main`'s planner says so. A missing or broken plan fails.
- Coverage compares the files that it measured with the list of files that ship, at every stage, because a pull request's unit tests run in full. Mutation testing does the same at the release and in the weekly run, where its scope is the whole product. A shipped file that was not measured fails the gate, unless a person approved its exclusion with a reason.
- When a release gate is turned on, it checks its full scope from the first day. A new pull request gate may block at first only on the files that a change touched, because old code may not pass it yet. Leaked secrets, failing tests, and the coverage and mutation standard at a release always block.
- Each gate reports what it looked at, for example "12 of 12 changed functions" or "all 140 files", and fails when that is less than its goal. Every gate must do this, so it is its own piece of work in the [order of work](#order-of-work).

Reviews, and the other gates that judge a change, such as size, run only on the pull request. The release does not repeat them, because every change that reaches `main` already passed them.

### Speed

Speed goals are guidelines, not requirements. If a speed goal and a coverage goal conflict, the stage checks everything that it must and takes longer. Speed never fails a pull request or a release, but the dashboard measures it.

| Stage | P50 goal | P90 goal |
| --- | --- | --- |
| Pull request | 5 minutes | 10 minutes |
| Merge to `main` | 5 minutes | 10 minutes |
| Release | 30 minutes | 45 minutes |

Times run from the push to the final result, and include the wait for a machine. The pull request goal does not include review. Record the waiting time and the running time of each job separately, because they have different fixes: more machines, or faster checks. A repository can set its own speed goals, for example when its tests are slow. It writes down its goals, its measured times and the reason in its CI document.

If a stage is slow, the fixes are more machines, more checks in parallel, or faster tests. Checking less is not a fix. A change to what a gate covers is a protected change, so a person approves it.

### People's time

- Code decides whatever code can decide. An author who says "it passed" does not count, whether the author is a person or an agent.
- The author fixes a failed gate. Nobody else is asked.
- A person is needed only for a release, a protected change, a lower threshold, an exception, the list of gates that do not apply, or a real deadlock.

## The stages

| Stage | The question it answers | How it checks |
| --- | --- | --- |
| Pull request | Is this change good, and does it work with today's `main`? | Slow checks look only at the diff. Quick checks look at everything |
| Merge to `main` | Did the merge really leave `main` working? | The quick checks again, on everything |
| Release | Is the whole product fit to ship? | Every check runs again on the exact commit that ships. Slow is fine |

### Pull request

```mermaid
flowchart TB
    PR[Pull request opened or updated] --> SZ{Size gate<br/>runs first}
    SZ -- too large --> X[Blocked before it<br/>uses a machine]
    SZ -- ok --> DATA & CODE
    subgraph DATA ["Data lane: reads files, never runs them"]
        D1[Format and lint] --> DG
        D2[Secrets] --> DG
        D3[Security scan, new findings] --> DG
        D4[Packages that the pull<br/>request adds or updates] --> DG
        D5[Protected changes] --> DG
        DG{{File checks gate}}
    end
    subgraph CODE ["Code lane: runs the change in a new VM"]
        C1[Type check] --> CG
        C2[All unit tests] --> CG
        C3[Coverage: total, and the<br/>changed lines] --> CG
        C4[Mutation: changed<br/>functions only] --> CG
        CG{{Tests and quality gate}}
    end
    DG --> RV{Review and<br/>up to date with main}
    CG --> RV
    RV --> MG[Merge]
```

The size gate runs first, so an oversized pull request fails before it uses a machine. The unit tests run in full, because a change in one file often breaks something in another. The pull request must include the latest `main` before it merges, so the pipeline tests the real combination.

### Merge to `main`

This stage is a safety net, because the pull request already passed with the latest `main`, so a failure here is rare, for example a test that fails only sometimes. The change is already in, so this stage opens an issue and does not block anything itself.

### Release

```mermaid
sequenceDiagram
    actor Person
    participant Main as main
    participant CI as Release gates
    participant Check as Release check (App)
    participant Prod as Production
    Person->>Main: Start a release for commit X
    Main->>CI: Run every gate on X, in depth
    CI-->>Check: All results for X
    Check->>Check: Every required job passed on X?
    Check-->>Person: Ready for approval
    Person->>Check: Approve X
    Note over Person,Check: A new commit cancels the approval<br/>and starts the gates again
    Check->>Prod: Install X
    Prod->>Prod: Smoke test
    alt Smoke test fails
        Prod->>Prod: Go back to the last version that passed
    end
```

The release does not rely on earlier results, because pull requests ran mutation testing only on their own diffs, and new security warnings may exist since `main`'s last run. A separate identity, which no pull request can imitate, posts the release check. The order is fixed: the checks, then a person's approval, then the install, then the smoke test.

## The gates

There are 27 gates. Every repository adopts the full set, except a gate that does not apply. The first 18 apply to almost every repository. The other 9 apply when the repository has that kind of code.

"Does not apply" means that the repository has nothing for the gate to check, for example no database. It does not mean that the gate is hard, slow or not built yet. A repository lists each such gate in its CI document with the reason, and a person approves the list. If the repository later adds that kind of code, the gate applies from then on.

The tables below use three words for how much a gate looks at:

- Diff: the gate looks only at what changed, or blocks only on problems that the change added.
- Full: the gate looks at everything.
- No: the gate does not run at that stage.

### Every repository

| # | Gate | What it blocks | Goal | Pull request | Main | Release |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Size | More than 400 production lines, 10 production files or 1,000 lines in total | E | Diff | No | No |
| 2 | Format and lint | Code that is badly formatted, likely wrong, unused or too complex. Invalid configuration files. A warning turned off with no reason. Large or generated files that do not belong | F | Full | Full | Full |
| 3 | Type check | Code that uses the wrong type of data | F | Full | Full | Full |
| 4 | Clean build | A product that does not build and install on a clean machine | F | Full | Full | Full |
| 5 | Unit tests | A failed test, or a test skipped with no reason. On a pull request, new and changed tests run 10 times, to catch tests that fail only sometimes | B, F | Full | Full | Full |
| 6 | Coverage | Under 90% at a release. Under the repository's own goal on a pull request and on `main` | B | Diff, and the total | Full | Full |
| 7 | Mutation testing | A score under 85% at a release. Under the repository's own goal on a pull request | B | Diff: changed functions | No | Full: every mutant |
| 8 | Secrets | Passwords, keys and tokens | C | Files, and every commit in the pull request | Full history | Full history |
| 9 | Code security scan | Findings of medium severity or above | C | Diff: new findings | Full | Full |
| 10 | Packages with known holes | A package with a known security hole | C | Diff: packages that the pull request adds or updates | Full | Full: every critical hole, and high holes that have a fix |
| 11 | Package rules | A version that is not locked. A version under 14 days old, unless it is a security fix. A package that is not in the official registry, or a license that is not allowed | C | Diff | No | Full, except the 14 days |
| 12 | CI workflow security | A workflow with a security hole or more permissions than it needs | C, D | Full | Full | Full |
| 13 | Independent review | A pull request with no approval of its newest commit from someone other than the author, or with an open blocking comment | E | Diff | No | No |
| 14 | Protected changes | A change to a protected path without a person's approval of the current commit. A lower threshold, a removed gate or a gate that covers less, without a person's approval | D | Diff | No | No |
| 15 | Up to date with `main` | A pull request that was not tested together with the latest `main` | F | Yes | No | No |
| 16 | Smoke test and rollback | A release that cannot do its main job after it is installed. Production goes back to the newest version that passed its smoke test on that target | G | No | No | Full |
| 17 | Release approval | A release that no person approved for its exact commit, or that has no new version number and release notes | A | No | No | Yes |
| 18 | Final gate | A required check that failed, crashed, timed out, was skipped, measured nothing or is missing | A | Yes | Yes | Yes, on the exact commit that ships, before the approval |

### Only if the repository has it

| # | Gate | Needed when the repository has | What it blocks | Pull request | Main | Release |
| --- | --- | --- | --- | --- | --- | --- |
| 19 | End-to-end tests | User tasks that cross several parts, or links to other services | A main task or link that fails | Only if fast | Full | Full |
| 20 | Supported platforms | More than one supported system or language version | A failure on any of them | Only if fast | Full | Full |
| 21 | Breaking changes | A public API, command or file format | A break with no major version and migration note | Diff | No | No |
| 22 | Database changes | A database | A change that fails on realistic data, cannot be undone or loses data | Diff | No | Every change since the last release |
| 23 | Container and deployment scan | Containers or deployment files | High or critical problems that have a fix | Diff: new problems | Full | Full |
| 24 | Scan of the running app | A web app or API | A high finding | No | No | Full |
| 25 | Accessibility | Web pages | A page that fails the automated WCAG 2.1 AA checks | Changed pages | No | Full |
| 26 | Performance | A speed that users depend on | A key operation more than 10% slower than at the last release | No | No | Full |
| 27 | Parts list and signature | Software that other people install | A release with no list of its components, or no signed record of how it was built | No | No | Full |

### The test standard

The standard is 90% line coverage and an 85% mutation score. The two stages apply it differently:

- Release: the standard is the same for every repository. The whole product must reach 90% and 85%, or it does not ship.
- Pull request: each repository sets its own goals. A repository below the standard starts at its current goals and decides when to raise them. Lowering one is a protected change.

### Rules for some gates

Size (1):

- Production lines count toward the 400-line limit, and production files toward the 10-file limit. Tests and docs count only toward the 1,000-line total, so nobody gains by writing fewer tests.
- Added lines count toward every limit. Deleted lines count only toward the 1,000-line total, so a cleanup is not punished.
- Generated files, files that are deleted whole and files that are only moved do not count. The list of generated files comes from `main` and is a protected path, so a pull request cannot add its own files to it.
- The gate prints the numbers that it measured.
- A person can approve an exception for one pull request and one limit. Changes to the pipeline itself sometimes need one, because a workflow, its gate list, its tests and its docs must change together, or `main` breaks in between.

Coverage (6): the changed-lines goal does not apply when a pull request changes fewer than 20 production lines, because a percentage is unfair on a tiny change. The total still counts.

Mutation testing (7):

- A pull request never tests more than its diff. A change to the tests, the shared test settings or the lockfile adds no mutants. A change to the shared test settings or the lockfile can weaken every test at once, so those files are protected paths. A change to an ordinary test file is not protected: the coverage gate and the reviewer check it. The release's full run scores every mutant.
- A deleted file has no mutants. An added or removed import at a module's top level adds nothing to the scope; one inside a function or a class changes it like any other line. A function that changed, or only lost lines, is in scope.
- When a module's code outside its functions changes, the scope is that one whole file, and the plan says why.
- On a pull request that misses its score, the run can still pass if one mutant in total is left, exempted or not. In a very small change, one mutant can sink the score, and some mutants cannot be caught by any test. If a pull request has an exempted mutant and another survivor, the allowance is used up, and the pull request passes only if it reaches the score, with the exempted mutant left out of the score. Otherwise, the author catches the second mutant with a test, or a person approves an exemption for it. The result names every surviving mutant and every exemption, with its reason, even when the pull request passes. At a release, only the score counts, and there is no allowance.
- Trusted code from `main` works out the scope and the list of mutants, and the result is rejected unless every planned mutant has exactly one result.
- Tests that mention the inside of the mutation tool are rejected, because they could tell when they run against a mutant.
- An author can exempt one mutant that does not change what the program does, with a reason that the reviewer accepts. In an AI-only repository, that reviewer is the AI reviewer from a different model family. The AI reviewer cannot exempt a second mutant in the same pull request. Exempting a whole file needs a person's approval.
- If the run cannot finish within its time limit, it fails with the message "split the pull request".

Packages (10 and 11): a pull request can propose a new package version as soon as it is published. All of its tests run in a virtual machine that is destroyed afterwards and holds no secrets. Only the age rule stays red, so the pull request cannot merge until the version is 14 days old. A harmful package can run code when it is installed, so the age rule does not wait for the release. An administrator can use the emergency bypass in an urgent case, and a security fix never waits. At a release, a critical hole blocks even when no fix exists yet. Only an administrator's emergency bypass, which records each use, can release past it.

Protected changes (14): the list of protected paths is a file on `main`, and the gate reads `main`'s copy, so a pull request cannot shorten the list that judges it. The list covers itself, the workflows and CI scripts, the gate settings and thresholds, the shared test settings, the list of test tools and their versions, the list of generated files, and the code that releases and deploys. The test settings include every file that the test tool reads its settings from, in every folder where it looks for them, because a tool often looks in the test folder before the root. For pytest these are `conftest.py`, `pytest.toml`, `.pytest.toml`, `pytest.ini`, `.pytest.ini`, `pyproject.toml`, `tox.ini` and `setup.cfg`. The release and deploy code includes everything that the deploy service runs, and the code that reads the settings it deploys with. Ordinary test files are not on the list. A change to tests adds no mutants, and coverage can still pass when an assertion is weakened, so the reviewer is what catches a weakened test. Adding, editing, deleting and renaming a file all count, and a rename counts for its old and its new path. Only a person's approval of the current commit clears it. A missing, empty or unreadable list fails the gate.

Up to date with `main` (15): GitHub has a setting for this. While `main` is broken, every updated pull request fails its own tests, so nothing merges except the fix. A busy repository can use a merge queue instead.

## Ways of working

The gates are the same in every way of working. Only two things change: who reviews, and which extra gates a repository adds on top.

```mermaid
flowchart TB
    subgraph PO [People only]
        P1[A person writes] --> P2[Another person reviews]
    end
    subgraph PA [People with AI]
        H1[A person or an agent writes] --> H2[A person, or an AI reviewer<br/>that is not the author, reviews]
    end
    subgraph AO [AI only]
        A1[An agent writes] --> A2[An AI reviewer from another<br/>model family reviews]
    end
    P2 & H2 & A2 --> G[The same 27 gates]
    G --> D[A person decides releases, protected<br/>changes, lower thresholds, exceptions<br/>and the list of gates that do not apply]
```

| | People only | People with AI | AI only |
| --- | --- | --- | --- |
| Who writes | People | People, agents, or both | Agents |
| Who approves an ordinary pull request | A person who is not the author | A person, or an AI reviewer, who is not the author | An AI reviewer from a different model family than the author's |
| Who decides releases, protected changes, lower thresholds, exceptions and the list of gates that do not apply | A person | A person | A person |
| Extra gates | The repository's own, such as a container build | The repository's own, and AI checks where agents write | The repository's own, and AI checks |

A person working alone cannot be their own reviewer, so such a repository adds an AI reviewer, and then it works as "people with AI", or it asks a second person.

Gate 13 makes sure that an approval exists, that it is for the newest commit, and that it came from someone other than the author. It does not care whether the reviewer is a person or an AI. An AI reviewer has its own identity, separate from the author's, and posts its approval as a required check that only it can post. The [CI/CD guidance](ci-cd.md#human-oversight) gives the conditions that it must meet.

A script cannot decide these questions, so the reviewer answers them and records the answers:

- Does the pull request have one purpose, a description and a linked issue?
- Is the change correct?
- If it fixes a bug, does a test fail without the fix?
- Do the tests check real behavior? If a test was removed or weakened, is there a good reason?
- Do the docs match the change?
- If the new code fails in production, will we notice?
- If it touches sign-in, permissions, encryption, secrets or outside input, did a security reviewer approve it?
- If it uses personal data in a new way, did a privacy reviewer approve it?

An AI reviewer can almost always find one more thing, so an AI review needs an end. A repository with an AI reviewer can use this rule: in round 1, findings of medium severity and above block. In round 2, high findings block, and medium findings that can fail in the unsafe direction. From round 3, only high findings block. From round 6, a second model family must confirm them. Everything else becomes follow-up work.

## Adding gates

The 27 gates are a base. A repository adds gates for its own kind of product, and an AI layer adds gates for the risks of AI-written code. A repository can use stricter thresholds. It cannot remove or weaken a base gate without a person's approval.

```mermaid
flowchart LR
    Base[27 base gates<br/>every repository] --- Own[Product gates<br/>added by the repository,<br/>for example a container build]
    Base --- AI[AI gates<br/>added where agents write,<br/>for example an IP check]
    Own & AI --> F{{Final gate reads<br/>the list from main}}
    Base --> F
```

Before a repository adds a gate, it answers these questions in its CI document:

| Question | Rule |
| --- | --- |
| Which goal does it serve, and what exactly does it block? | If the answer needs judgment, add it to the review checklist instead |
| Does an existing gate already do this, or could it? | If so, extend that gate |
| What does it check at each stage? | On a pull request, a quick check looks at everything and a slow check looks at the diff. At a release, it looks at everything |
| Does it run the change's code, or only read files? | This decides its lane. The [CI/CD guidance](ci-cd.md#lanes) explains the two lanes |
| How long does it take? | Compare it with the speed goal for a pull request. If it cannot be fast on a diff, it can run on `main` and at the release instead |
| Who fixes a failure, and how is a false alarm dismissed? | The author fixes it. A dismissal needs a reason |

Then the repository adds the gate in this order:

1. Run the check on the last 20 merged pull requests, and report how many it would have blocked and how long it took. A repository with fewer than 20 runs it on all that it has, and reports how many that was.
2. Prove that it works, with one bad change that it blocks and one good change that it passes.
3. Add it to the list on `main` that the final gate reads. From then on, a missing result is a failure. This is a protected change, so a person approves it.

If a second repository needs the same gate, it moves into the shared standard, so that it is maintained once.

### Example: a container build, added by a repository

A service that ships as a container extends two base gates, so it needs no new one.

| Stage | Clean build (4) | Container scan (23) |
| --- | --- | --- |
| Pull request | Builds the container, starts it, and makes sure that it answers a health check. Saved layers keep this fast | Blocks new high or critical problems that have a fix |
| Merge to `main` | The same | Scans the whole container |
| Release | Builds it from scratch, with no saved layers, and runs the end-to-end tests against it | Scans the whole container |

Three rules apply to containers:

- Build once at the release, and ship that exact container. A container built again for production is one that nobody tested.
- A pull request never publishes a container, and its build gets no secrets.
- The base image is locked to an exact version, like any other package (gate 11).

### Example: an IP check, added by an AI layer

AI-written code can contain material that belongs to someone else, or that has a license that the repository cannot use. Gate 11 looks at the licenses of the packages that the repository installs. The IP check looks at the repository's own files.

| Stage | What the IP check does |
| --- | --- |
| Pull request | Diff: scans new and changed files for license text and copyright notices, and checks the saved prompts for that change |
| Merge to `main` | No. The pull request already covered the change |
| Release | Full: scans every file that ships |

The IP check only reads files, so it runs in the data lane. A possible match that needs judgment goes to the reviewer. Measure how long the check takes on a normal pull request before it becomes a gate.

## How the pipeline protects itself

- Checks run in two lanes. The data lane only reads files, such as the format and secret checks. The code lane runs the change's code, such as the tests, and each of its jobs gets a new virtual machine that is destroyed afterwards.
- Each lane ends in a final gate (18). GitHub counts a skipped check as passed, so the final gate looks at every job and treats an unexpected skip as a failure.
- The thresholds, the list of required jobs, the list of protected paths and the gate script come from `main`, not from the pull request.
- A pull request from a fork, an outsider's copy of the repository, runs on GitHub's own machines, never on the repository's own.
- The job that decides the mutation result expects exactly one result for each planned mutant.
- For a release, a separate identity that no pull request can imitate posts the final result.
- An administrator can always bypass a gate in an emergency. No App or bot has a bypass.

## When something fails

```mermaid
flowchart TB
    F[A check fails] --> W{Where?}
    W -- pull request --> A[The pull request is blocked.<br/>Its author fixes it]
    W -- "main: build or tests" --> C[A critical issue opens.<br/>Pull requests wait for the fix,<br/>because each must include main]
    W -- "main or weekly: security scan" --> S[An issue opens. It is critical<br/>for a leaked secret or a serious hole.<br/>Other merges continue]
    W -- "weekly: mutation score" --> H[A high priority issue opens.<br/>Other merges continue]
    W -- release --> R[The release is blocked until<br/>a fix reaches main and every<br/>check passes again]
    W -- the job itself broke --> J[Run it again once.<br/>A second failure counts]
```

There is one open issue for each type of failure. A second failure updates it, and it closes when the check passes again on `main`. A job that runs no code from the repository opens the issue, because it needs permission to write issues. The issue gives the commit, the last run that passed and the pull requests merged since then. It never contains details of a leaked secret. The monitor sends an alert if no weekly run succeeded for two weeks.

An urgent fix uses the same path, and in a real emergency an administrator can bypass a gate. The reason is recorded, and a full run follows straight after.

## The dashboard

These numbers go on a dashboard, so that people can see whether the pipeline meets its goals. They block nothing:

- The waiting time and the running time of each job, at each stage.
- How much each gate looked at, compared with its goal.
- Coverage, the mutation score, and the number of tests and skipped tests.
- How often each gate blocks a change, and how often the author rightly dismisses the finding. Above about 10%, the check is tuned or replaced.
- How often a run fails for a reason that is not the change.
- How long `main` stays broken.
- How often each repository releases, how many pull requests each release contains, and how often an administrator uses the bypass.

A number that drifts is a reason to look, for example a mutation score that falls from release to release while it stays above the threshold. To keep a higher bar, raise the threshold on `main`.

## Order of work

Every step is approved, and the steps give only the order in which a repository builds the gates. If a repository already has its own version of a gate, it compares it with this page and closes the differences.

| Step | What it adds | Gates |
| --- | --- | --- |
| 1 | Fast pull requests, a safe release, and control over the gates | 1, 5, 6, 7, 14, 15, 17 and 18, a release step where a repository has none, the automatic issues and the time measurements |
| 2 | Security | 8 to 12 |
| 3 | The rest of the list for every repository | 2, 3, 4, 13 and 16 |
| 4 | The gates that apply only to some repositories | 19 to 27 |

Each gate reporting what it looked at is its own piece of work, after step 1. From step 1, coverage already compares the files that it measured with the list of shipped files at every stage, and mutation testing does so at the release and in the weekly run.

Before a repository builds, it compares itself with the 27 gates and marks each one "have it", "partly", "missing" or "does not apply", with the reason for the last one. A person approves the gates that do not apply. A repository with no release step adds one first.

## Where the numbers come from

The 400 production lines come from a study of code reviews. The 90% and 85% are what engsys uses today. The 20-line rule for coverage is a common default in code quality tools. The other numbers are starting points: 1,000 lines, 10 files, 14 days, 10 test runs, 10% slower, one surviving mutant, and the speed goals. Change them when the data shows a better value. A change that lowers one is a protected change.
