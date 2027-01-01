# Overview

engsys runs a repository's CI on machines that you control, and GitHub still shows every result. This page explains what engsys does and why. Some parts are still being built, and [How engsys follows the guidance](ci-cd-engsys.md#changes-from-today) gives the order of work. The other documents give the exact rules, and [the last section](#where-to-read-more) says which document covers what.

## The goal

GitHub's own runners are slow for heavy work, such as mutation tests, and a private repository pays for its minutes after it uses its included allowance. Your own machines are faster and already paid for. So engsys moves as many jobs as it can to your own runners. GitHub still starts each run, holds the results, and shows each check on the pull request, so nothing changes for the people who read the results.

Your own runners bring a risk that GitHub's runners do not: a job that runs malicious code can attack your machine. Most of engsys's design decides which job may run on which machine.

## Who runs where

engsys uses three kinds of runner:

| Runner | What it is | Why |
| --- | --- | --- |
| Host pool | Runners that stay up between jobs. | They start at once, so they are the fastest. But a job can leave something behind for the next job, and it can read the runner's own credentials. |
| VM pool | Runners that start a fresh virtual machine for each job and delete it after the job. | A job cannot reach the next job or the host. Each job waits for a virtual machine to start. |
| GitHub-hosted | GitHub's own runners. | They are separate from your machines, but slower, and a private repository pays for them after its included minutes. |

The rule follows from the risk. In a public repository, anyone can open a pull request, so its code can be malicious. A public repository's code therefore runs only on the VM pool. The host pool runs only jobs that read files, such as a linter, with tools from the default branch. In a private repository, only its writers can open a pull request, so most of its jobs can use the host pool.

An outsider's pull request, from a fork, always runs on GitHub's runners. Anyone can open many pull requests, and on your pools they could take all of the capacity. So your own work and your releases get your fast runners, and outsiders get GitHub's slower runners ([decision 7](architecture.md#decision-7--run-outsiders-pull-requests-on-github-hosted-runners)). The routing holds for a workflow that the pull request leaves alone. A fork can edit its copy of the tests workflow, so GitHub holds every run of an outsider's pull request until a maintainer approves it, and the maintainer reads the fork's changes to the workflows first.

## The path of a change

1. You open a pull request into `main`.
2. Two workflows check it. One reads the pull request's files with the default branch's tools and never runs them. GitHub runs the default branch's copy of that workflow, so a pull request cannot change these checks. The other runs the pull request's code: the type check, the unit tests, and the mutation tests. Then it measures coverage and the mutation score against the thresholds.
3. Each workflow ends with a gate, and `main` requires both gates. A gate passes only if every job that it covers ran and passed. A skipped job counts as a failure, because GitHub counts a skipped job as a passed required check.
4. A maintainer approves the pull request, and a code owner approves too if it changes a restricted path, such as a workflow. The pull request merges.
5. The push to `main` runs the checks again, except mutation, on the merged commit, so that a broken merge shows at once.
6. A release is a pull request from `main` into `prod`. It runs every check again, mutation over all of the code included, and trusts no earlier run. The tests and mutation run on the release's merge commit, which is what `prod` would get. The file checks read the pull request's head, the tip of `main`. A release check makes sure that both runs passed for that head, and posts a check on it as its own App. A maintainer approves the release. This is the only human approval in a release.
7. Each host fetches `prod` with a read-only credential and installs it. No CI runner holds a deployment credential.

## What keeps it safe

- The checks that a pull request cannot change come from `main`. A pull request can edit its own copy of a workflow, so the checks that matter most read their tools, configuration, thresholds, and list of required jobs from `main`.
- Code from a pull request never runs where a token or a key is. Jobs that hold a token, and jobs that read test reports, run on GitHub's runners, apart from the pull request's code.
- An App's check cannot be faked. GitHub records which App posted each check, and a ruleset can require a check from one App only. Only the program that holds the App's private key can post it.
- A maintainer approves every pull request to `main`, and a code owner approves each change to a restricted path. A layer on top, such as an automated reviewer, can take over ordinary pull requests, so that people approve only what is high-risk: restricted paths, escalations, and releases.
- An administrator can always bypass a ruleset in an emergency. No App or bot has a bypass.

## What keeps it running

A monitor, on a machine apart from the runners, reads the pools' metrics and the GitHub API. If a pool is down, it sets a variable in each repository it covers, public or private, and new runs go to GitHub's runners. This is the fallback. The job names stay the same, so the required checks do not change. When the pool works again, the monitor runs a trivial job on it, the runner pool test, and then ends the fallback. In a private repository, those runs use the account's GitHub-hosted minutes.

## Layers on top

engsys is the core pipeline: the runners, the checks, the gates, the release check, and the deployment. The [pipeline standard](pipeline.md) works the same way for people only, for people with AI agents, and for AI agents only. Other tools can add a layer on top of it, and engsys does not include them. A repository adds gates for its own product, such as a container build, and an AI layer adds gates for AI-written code, such as a check for copied material. For example, an automated reviewer can post its own required check, as its own App, after every other check passes. The gates already make sure that every check ran and passed, so a layer adds only its own judgment and does not repeat the checks. A layer depends on the pipeline, and the pipeline does not depend on any layer.

## What is planned

- Host runners will become single-use, so a job on the host pool cannot read the runner's credentials ([#115](https://github.com/TeneoGroupLLC-WA/engsys/issues/115)). Outsiders' pull requests will still use GitHub's runners.

## Where to read more

| Document | What it covers |
| --- | --- |
| [Pipeline standard](pipeline.md) | The source of truth for the path to production: goals, stages, the 27 gates, ways of working, and how to add a gate. |
| [Requirements](requirements.md) | What engsys must do, and how each requirement is accepted. |
| [Architecture](architecture.md) | The main decisions and the reasons for them. |
| [CI/CD guidance](ci-cd.md) | The rules that every repository that engsys serves follows. |
| [How engsys follows the guidance](ci-cd-engsys.md) | engsys's own jobs, rulesets, and the order of work. |
| [CI setup guide](ci-setup-guide.md) | How to set up the pipeline in another repository, with starter workflows. |
| [Technical design](technical-design.md) | The contracts for workflows, runners, and reports. |
| [VM runners](vm-runners.md) | The single-use VM pool. |
| [Installation](installation.md) | How to install the host runner. |
| [Configuration](configuration.md) | The deployment configuration, kept out of this repository. |
| [Deployment](deployment.md) | Promotion to `prod`, and pull deployment. |
| [Mutation testing](mutation.md) | How mutation tests are planned, split, and scored. |
| [Operations](operations.md) | Metrics and log retention. |
| [Code review](code-review.md) | The planned standalone code review service. |
| [Tooling](tooling.md) | The tools that engsys uses, and the candidates. |
