# Install the host runner

The pilot runs on an existing Ubuntu host. Use a repository-scoped registration for an approved private repository. Public repositories use the [VM runner pool](vm-runners.md), which costs more for each job but gives each one its own kernel. A public repository can also run default-branch jobs on a host listener in a dedicated organization runner group. An operator runs the Python installer and supplies sudo for host provisioning. The runner listens as a direct `systemd` service under its dedicated Linux UID and primary GID. Use a supported Ubuntu 24.04 or 26.04 x86-64 host with `nft`, Git, CA certificates, and the pinned runner's Linux libraries installed. Install `libarchive-tools` on Ubuntu 26.04.

On Ubuntu 26.04, the installer puts `bsdtar` first on the executable search path used by the listener and its jobs. Systemd's `RestrictSUIDSGID` blocks `openat2`, which Ubuntu 26.04's GNU tar uses to extract nested files. Use options supported by `bsdtar` when a job uses `tar` on that release. The sandbox probe extracts a nested archive with the runner's search path and checks that the pinned runner and scanner start. [systemd documentation](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#RestrictSUIDSGID=)

Use the [example configuration](../.env.example) and keep actual settings in a gitignored `.env` file with mode `0600` at the root of the installer checkout. Run the read-only preview as the operator, then prepare and verify the service before obtaining a registration token.

```text
PYTHONPATH=src python3 -B -m install.install_runner --env-file .env
PYTHONPATH=src python3 -B -m install.install_runner --env-file .env --apply
PYTHONPATH=src python3 -B -m install.install_runner --env-file .env --register
```

`--apply` installs the pinned files and starts the UID-scoped egress policy so a transient unit can verify the sandbox. `--register` checks the prepared settings and repeats that probe before asking for the short-lived token and starting the listener. Confirm that the repository writers are trusted. For a repository-scoped pilot, confirm the repository is private and fork workflows are disabled. For a public pilot, follow the organization-group setup below before obtaining a token.

If you are upgrading an installed runner to Ubuntu 26.04 or prepared a 26.04 runner before the installer selected `bsdtar`, install `libarchive-tools` and add the link in the existing runner's control directory. Substitute the lowercase GitHub owner for `example-org`. Skip creating the link if it already points to `/usr/bin/bsdtar`. A running service will find the link on its next job.

```bash
sudo apt-get install libarchive-tools
sudo ln -sT /usr/bin/bsdtar /etc/engsys/runners/example-org/tar
```

## Enroll a public repository through an organization group

Prefer the [VM runner pool](vm-runners.md) for public repositories. Use a host listener only for default-branch jobs, when the VM overhead matters more than a separate kernel.

Create a dedicated organization runner group. Select just the enrolled repository and allow public access on that group. Restrict workflows to the reviewed workflows that use the group, each as `OWNER/REPO/.github/workflows/NAME.yml@refs/heads/DEFAULT-BRANCH`, and verify the default branch is protected. Keep pull request workflows on GitHub-hosted runners or, when enabled, on the separate [VM runner pool](vm-runners.md#routing-for-a-public-repository). [GitHub runner group access](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/manage-access)

Set `ENGSYS_GITHUB_RUNNER_GROUP` in the host's settings and the repository's Actions variables. Set the `ENGSYS_RUNNER_LABEL` Actions variable. Use the organization's runner registration token for the configured group. Confirm the runner appears in that group before dispatching the workflow.

## Protect the CI definition when pull requests use the runner

For a `pull_request` run, GitHub uses the workflow from the PR's merge commit. A PR from a branch in the same repository can edit the workflow and every guard inside it, such as event, author, or label checks, and the edited copy runs. In-file checks only stop mistakes by people who cannot change the file. A runner group restricted to a workflow on the default branch does not match a PR ref, so it does not allow PR runs. [GitHub pull request events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request)

Route same-repository PRs to the runner only in a private repository that meets the [trust boundary](architecture.md#decision-2--protect-the-host-and-control-what-can-queue). Protect the CI definition with three layers:

1. **Push ruleset.** Restrict the workflow directory and CI tooling paths with a push ruleset. GitHub enforces it before any workflow runs, so a PR cannot weaken it. Give bypass only to the repository role trusted to maintain CI, such as **Maintain** or **Admin**, and the App that publishes CI changes. Push rulesets apply to private and internal repositories and their fork networks. If the repository is public or its plan lacks push rulesets, keep PR workflows off the persistent runner: use GitHub-hosted runners or the [VM runner pool](vm-runners.md). [Push rulesets](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets#restrict-file-paths)
2. **Hosted routing for CI changes.** The consumer workflow's routing job sends a PR that changes a CI path to the hosted fallback. A reviewed CI change runs on the self-hosted runner only after it reaches the default branch. The consumer repository owns this job. [Consumer workflow](technical-design.md)
3. **Required CI-change gate.** A required hosted check fails when a PR changes a CI path. The change can merge only through a deliberate maintainer bypass. Auto-merge waits only for required checks, so make this check required. Give the maintainer role a pull request bypass on the default-branch ruleset.

Only the push ruleset is outside a PR's reach. The routing job and the gate live in files a PR could edit if the ruleset were missing. The gate acts at merge time, after the PR's own CI has run, so it does not protect the runner by itself.

The writers of the repository are the real trust boundary. Anyone who can push a branch can run code on the runner through tests and build scripts, even when CI paths are locked. Keep **Run workflows from fork pull requests** disabled, as the [trust boundary](architecture.md#decision-2--protect-the-host-and-control-what-can-queue) requires. If fork runs are ever allowed, run them on GitHub-hosted runners or the [VM runner pool](vm-runners.md) and require approval for fork pull request workflows. [Fork pull request settings](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/enabling-features-for-your-repository/managing-github-actions-settings-for-a-repository)

A modified PR workflow can read every secret available to PR runs. Store a routing credential, such as a read-only App key that checks whether a runner is online, in an environment limited to the default branch. PR runs then cannot use it, so PR routing must work without it, for example by routing to the hosted fallback. The remaining risk is a compromised bypass account, App credential, or repository administrator, since administrators can edit or delete the ruleset. [Deployment environments](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)

Create the ruleset under the repository's **Settings > Rules > Rulesets**, or send this body to `POST /repos/OWNER/REPO/rulesets`. A push ruleset needs no branch conditions. Replace the paths with the repository's CI paths, and take the role and App IDs from the repository's existing rulesets or the GitHub UI. [Repository rules API](https://docs.github.com/en/rest/repos/rules)

```json
{
  "name": "Protect CI definition",
  "target": "push",
  "enforcement": "active",
  "bypass_actors": [
    {"actor_type": "RepositoryRole", "actor_id": 0, "bypass_mode": "always"},
    {"actor_type": "Integration", "actor_id": 0, "bypass_mode": "always"}
  ],
  "rules": [
    {
      "type": "file_path_restriction",
      "parameters": {"restricted_file_paths": [".github/workflows/**", "tools/ci/**"]}
    }
  ]
}
```

Replace the zero placeholder IDs before sending the body.

## Prepare the host firewall

Before the first `--apply`, use `sudoedit /etc/nftables.conf` to add this final top-level line:

```nftables
include "/etc/engsys/runners/*/egress.nft"
```

On a host that runs [single-use VM runners](vm-runners.md), also add this top-level line after any `flush ruleset` and before the runner include, so that a firewall reload restores the VM tables. The installer checks `/etc/nftables.conf` itself, not the files it includes, so keep any `flush ruleset` out of included files:

```nftables
include "/etc/engsys/vm/*.nft"
```

Keep this include after all host rules and any `flush ruleset`. The runner include stays the last line, and the runner installer refuses a file where it is not. With both, the end of the file is:

```nftables
include "/etc/engsys/vm/*.nft"
include "/etc/engsys/runners/*/egress.nft"
```

The Ubuntu service already uses one atomic transaction for start and reload. The installer checks the effective load commands and adds a drop-in for the stop transaction so it also preserves the runner tables. The installer checks syntax and reloads systemd's unit definitions. It leaves the host firewall service's enabled and active states under operator control. Do not start an inactive host firewall service just to test parsing. The host ruleset may be shared with other services. [Ubuntu nftables service](https://documentation.ubuntu.com/security/security-features/network/firewall/nftables/)

If the watch stops the runner, inspect its systemd watch journal, then restore the expected mount, identity or firewall configuration before starting the listener. Starting the listener reloads its policy. Drain all runners before any manual full-ruleset operation outside the configured host service.

When retiring a runner, remove its GitHub registration and stop its units before removing its `egress.nft` fragment. Remove that runner's table before releasing its reserved UID. The host firewall transactions keep loading fragments that remain on disk, even while a runner is offline.

The installer validates the complete host load and stop transactions with the candidate runner fragment before moving it into the include pattern. If validation fails, inspect the pending fragment in the runner's control directory. The active include path retains its prior contents.

## Prepare the dedicated storage

Mount the ext4 data disk by filesystem UUID under `/srv`. The operator records the UUID independently for installation and restart validation. The disk root and the owner and runner parent directories are operator-controlled. Keep operator checkouts and private configuration outside the runner tree.

The expected layout groups workspaces by lowercase GitHub owner. Named repository registrations use their configured instance as the workspace directory.

```text
/srv/example-ci/runners/
├── example-org/
│   └── pilot/
│       ├── _work/
│       │   └── example-project/
│       │       └── example-project/
│       └── _diag/
├── example-person/
│   ├── personal-project/
│   └── second-project/
└── other-example-org/
    └── org-ci/
```

Create only the pilot directory initially. The installer stages program files and registration state under the runner directory, and GitHub Actions manages checkouts inside `_work`. Restrict each runner directory to its service identity and operators. Give the runner write access to work and diagnostic paths only. Keep separately owned directories for later runners. [GitHub workspace variable](https://docs.github.com/en/actions/reference/workflows-and-actions/variables#default-environment-variables)

## Provision and register the pilot

1. **Preview.** Read the owner-only settings file and show the runner name, repository, paths, identity, and resource limits. Verify the mount, UUID, available storage, and the proposed UID and GID. Refuse symlinks, unexpected ownership, and storage paths outside the validated mount. An existing identity can be reused when the installer has a root-owned record and the configured UID, GID, home, and group membership still match. Inspect GitHub for a registration already using the intended label. If replacing a registration, drain it, retain bounded diagnostics, and confirm its removal before creating the replacement.
2. **Install.** Verify pinned runner and scan-tool releases and install under the validated runner directory. Create a non-login account with a private primary group. Populate the tree behind a root-only directory and hand off the writable subtrees when the copy is complete. Bind the root-owned unit to the mount. Check its UUID and writable state at startup and periodically while the listener runs. Apply CPU, memory, task, and log limits, and configure the free-space reserve. Verify the service's read and write boundaries and network access before enrollment. [systemd unit dependencies](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html)
3. **Register.** Prompt the operator for a short-lived registration token from the approved repository or organization. Deliver it through the configurator's protected input, keeping it out of arguments, history, and logs. Register the dedicated label and disable automatic binary updates for the checksum-pinned package. The root-owned control directory records the attempt before the configurator starts. The listener requires a ready marker written after the credentials have been sealed. Keep GitHub App keys, operator SSH keys, and deployment credentials outside the service's accessible paths. If a registration is interrupted, reconcile its GitHub entry and locally staged credential state before clearing the attempt marker. If credentials are sealed and the service fails to start, inspect the named service and policy journal before restarting. [GitHub runner registration](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/add-runners)
4. **Start and smoke-test.** Confirm the runner is online and its label exactly matches `ENGSYS_RUNNER_LABEL` in GitHub. Set the mutation variables in the [configuration contract](configuration.md) from the runner's measured capacity. Verify the automatic run on protected `main` or dispatch the reviewed workflow manually. Check the exact checkout SHA, distinct check results, the hosted gate, and no more shard workers in one mutation job than `ENGSYS_MUTATION_SHARDS_PER_JOB`. Require the gates on `main` after verifying their names and source. [Promotion](deployment.md#protect-the-deployment-branch) to `prod` requires only the verifier's check.

## Verify before expanding

- Confirm the effective UID:GID and that the service can write its own work, temp, and diagnostics. From inside the actual unit, verify that synthetic world-readable fixtures in an operator home, host `/tmp`, and host `/dev/shm` are unreadable. Verify that a harmless process owned by another UID has an unreadable command line. Check that the runner cannot read fixture credentials or other owners' workspace fixtures, write to a host fixture outside its runtime paths, or access container-daemon and administrative interfaces.
- From the service context, verify GitHub and dependency HTTPS, DNS through the configured resolver, and denial of other loopback services, private destinations, unapproved public ports, and unauthorized operations on host abstract sockets. Verify another OS account retains its prior network access. After a service restart and a planned host reboot, confirm that mount and network-policy validation precede listener startup. In a controlled maintenance check, verify the runner policy survives routine firewall and container-service reloads. Exercise policy-loss detection and listener shutdown in a disposable fixture.
- Verify child process cleanup after a successful job and after cancellation. Drain and restart the listener and confirm a fresh checkout and report on rerun. Exercise queueing while the listener is busy or offline. Rehearse the missing-mount startup failure during planned maintenance or in an equivalent fixture.
- Exercise reinstallation and diagnostic expiry with symlink fixtures in runner-writable directories. Confirm the registration token is absent from installer and service logs.
- Verify log limits, Prometheus observations, and CPU, RAM, disk, and swap headroom before adding another registration. Follow the [operations contract](operations.md) for service and diagnostic retention.
- Verify credential refresh with the pinned runner's filesystem policy. Check runner releases weekly and promote a checksum-pinned update within 30 days of a new release or sooner when GitHub requires it. The deploy service, or `--upgrade`, installs it after the listener's job finishes, as [Upgrade a registered listener](#upgrade-a-registered-listener) describes. Exercise the upgrade-required failure and verify the service and runner registration after an update. [GitHub runner updates](https://docs.github.com/en/actions/reference/runners/self-hosted-runners)

## Enroll another repository under the same personal account

Keep a separate owner-only environment file for each repository. Copy the verified mount and resolver settings, then set a new instance, runner name, label, and Linux identity. For example, the second private repository under `example-person` could set these values.

```dotenv
ENGSYS_GITHUB_REPOSITORY=example-person/second-project
ENGSYS_RUNNER_INSTANCE=second-project
ENGSYS_RUNNER_NAME=second-project-ci
ENGSYS_RUNNER_LABEL=engsys-second-project-ci
ENGSYS_RUNNER_USER=second-project-ci
ENGSYS_RUNNER_GROUP=second-project-ci
```

Preview with that file. Confirm the output names `engsys-example-person--second-project-runner.service`, its own workspace and control directory, and its own Linux user and group. If the preview lists existing paths, choose an unused instance before applying. Apply and register using the second repository's token. Keep the existing listener online and reuse the running host admission socket. If host admission is new to this host, follow the initial installation steps below before enrolling the second runner. Once both runners are available in their respective repositories, run a smoke job for the new repository and check the existing service is still active.

Use the journal namespace from the preview when inspecting logs. The installer shortens the namespace for long service names to fit the systemd journal socket paths.

If using Prometheus, install its metrics collector after preparing the runner. The installer checks the repository, registration scope, mount, UUID, and disk reserve against the prepared plan. Each registration publishes its own unit and textfile. [Configuration contract](configuration.md#host-runner-settings) · [Repository access requirements](architecture.md#decision-2--protect-the-host-and-control-what-can-queue)

## Give a repository more than one listener

Register several listeners to the same private repository when it needs to run multiple jobs at once. Size the pool for the smaller of the repository's desired parallel jobs and `ENGSYS_RUNNER_SLOTS`. Use a separate owner-only environment file for each registration. Keep the repository, label, mount, and site network settings shared across the pool. Give each registration a unique instance, GitHub runner name, Linux user, and primary group. This example configures a second listener for the `example-person/second-project` pool.

```dotenv
ENGSYS_GITHUB_REPOSITORY=example-person/second-project
ENGSYS_RUNNER_LABEL=engsys-second-project-ci
ENGSYS_RUNNER_INSTANCE=second-project-02
ENGSYS_RUNNER_NAME=second-project-02
ENGSYS_RUNNER_USER=second-project-02-ci
ENGSYS_RUNNER_GROUP=second-project-02-ci
```

Preview, prepare, and register that instance with a token for the same repository. Target the shared label with `runs-on: engsys-second-project-ci`. The installer registers the custom label alone. For CI bursts where every job should run, keep the jobs eligible for parallel dispatch in GitHub. Scope serial deployment and supersedable workflow concurrency groups separately. [Runner routing](https://docs.github.com/en/actions/reference/runners/self-hosted-runners#routing-precedence-for-self-hosted-runners) · [Workflow concurrency](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)

To expand an organization pool, use the same `ENGSYS_GITHUB_RUNNER_GROUP` and `ENGSYS_RUNNER_LABEL` for each new instance. For example, each listener in the example organization pool sets `ENGSYS_GITHUB_RUNNER_GROUP=example-ci-pool` and `ENGSYS_RUNNER_LABEL=engsys-example-ci`. Register with a token for that organization and keep the group's existing repository and workflow access policy.

With four host slots and at least four idle listeners matching one repository, four of its six independent jobs can run and two wait. If a second repository also submits three jobs, four jobs can execute across the two pools when enough matching listeners are available. The other five wait in GitHub or at the host admission hook. The host limit controls how many jobs start, and each completed job releases a slot for the next eligible job. Check the running count and queued jobs with a burst of smoke jobs before moving required workflows to the pool.

## Retire a listener

Retire a listener when a repository needs fewer of them, for example to go from two listeners to one. Run each command on its own, and use the listener's own names in place of the examples. In the examples, the listener's units start with `engsys-example-person--second-project-02-runner`, and its control directory is `/etc/engsys/runners/example-person--second-project-02-runner`.

1. If the [deploy service](deployment.md#deploy-the-engsys-host-services) holds the listener's settings, remove its `runner-NAME.env` from `/etc/engsys/deploy` first. Otherwise the next deploy sees the retired listener's missing files as drift and installs them again.
2. Pause the listener, so that it cannot take a new job. Wait one minute, which is longer than GitHub's job poll. Then make sure that GitHub's list of runners shows it as idle. If it shows a job, thaw it with `sudo systemctl thaw` on the same unit, and try again later.

   ```bash
   sudo systemctl freeze engsys-example-person--second-project-02-runner.service
   ```

3. Resume the listener and kill it at once, then stop its units. Don't kill it while it is paused: on systemd 259 the unit then stays frozen, and neither stop nor thaw works until the host reboots. A job that GitHub hands over between the resume and the kill is lost, so run the two as one line. Name each unit, because a pattern can also match another listener whose name starts the same way.

   ```bash
   sudo systemctl thaw engsys-example-person--second-project-02-runner.service && sudo systemctl kill --signal=SIGKILL engsys-example-person--second-project-02-runner.service
   sudo systemctl stop engsys-example-person--second-project-02-runner{,-watch,-egress}.service
   sudo systemctl stop engsys-example-person--second-project-02-runner-watch.timer
   ```

4. Turn off the listener at boot.

   ```bash
   sudo systemctl disable engsys-example-person--second-project-02-runner.service
   ```

5. If the listener has the Prometheus collector, stop and turn off its timer, then remove its last metrics file, `<unit>.prom`, from the directory that `ENGSYS_METRICS_TEXTFILE_DIR` names. The example uses `/var/lib/prometheus/node-exporter`. Otherwise the exporter keeps publishing the retired listener as active.

   ```bash
   sudo systemctl disable --now engsys-example-person--second-project-02-runner-metrics.timer
   sudo rm /var/lib/prometheus/node-exporter/engsys-example-person--second-project-02-runner.prom
   ```

6. In the repository's or organization's runner settings, open the runner, which now shows as offline, and remove it. GitHub removes an offline runner without a token.
7. Read the name of the listener's own firewall table from the first line of its fragment, which is `destroy table inet engsys_<hash>`. The name is `engsys_` and the first 24 hex digits of the SHA-256 of the listener's control directory name, so the listeners' tables look alike.

   ```bash
   sudo head -n 1 /etc/engsys/runners/example-person--second-project-02-runner/egress.nft
   ```

8. Remove the fragment, so that the host firewall no longer loads it.

   ```bash
   sudo rm /etc/engsys/runners/example-person--second-project-02-runner/egress.nft
   ```

9. Delete only that table, then make sure that `sudo nft list tables` no longer lists it.

   ```bash
   sudo nft delete table inet engsys_0123456789abcdef01234567
   ```

10. Reduce `ENGSYS_RUNNER_SLOTS` if it was sized for more listeners, as in [Limit concurrent jobs across the host](#limit-concurrent-jobs-across-the-host).

Keep the listener's Linux account until no process and no file on the runner mount belong to it, so that its UID is not reused while anything still uses it. The order follows the rule in [Prepare the host firewall](#prepare-the-host-firewall): remove the registration and stop the units before removing the fragment, and remove the table before releasing the UID.

## Enable private loopback for tests

Set `ENGSYS_PRIVATE_LOOPBACK=true` in the listener's private `.env`. For a new listener, follow the standard prepare and registration steps. For a registered listener, wait for its job to finish, stop the exact service printed by the installer preview, and apply the option from the updated engsys checkout.

```bash
sudo systemctl stop engsys-example-org.service
PYTHONPATH=src python3 -B -m install.install_runner --env-file .env --configure-loopback
sudo systemctl start engsys-example-org.service
```

The configure command preserves the GitHub registration and validates both address families and the test address under the runner UID before publishing the service drop-in. It replaces a drop-in written by an earlier engsys release. If the host policy blocks unprivileged user namespaces, leave the option off and use a host with an approved namespace policy. To disable the option, set `ENGSYS_PRIVATE_LOOPBACK=false` and repeat the stopped-listener procedure.

Wrap each command that needs an isolated test server. For a shard pool, add `engsys-loopback --` to the beginning of each worker's command. Run checkout, dependency installation, and artifact uploads in separate steps with the regular runner network.

```bash
uv sync --locked
engsys-loopback -- uv run --frozen --no-sync pytest tests/integration
```

Every invocation lets its own processes use `127.0.0.1`, `::1`, and the non-loopback test address `198.18.0.1`, which appears on interface label `lo:1` of the loopback device. Only the namespace's own addresses are routed. The address is IPv4 only. Use this on commands that can run with loopback-only networking. Commands can connect to these addresses but cannot enumerate interfaces through netlink, as `getifaddrs` and `if_nameindex` do, because the runner unit blocks netlink sockets. Route jobs that list interfaces that way to the [VM pool](vm-runners.md). The command sees its own UID and primary GID, and ownership outside those mappings appears as overflow IDs.

## Limit concurrent jobs across the host

Put `ENGSYS_RUNNER_SLOTS` in the host operator's private `.env`. For a limit of two jobs, use `ENGSYS_RUNNER_SLOTS=2`. Preview the installer from the engsys checkout.

```bash
PYTHONPATH=src python3 -B -m install.install_job_slots --env-file .env
```

For first installation on an existing host, let active jobs finish and stop the engsys listener services. Apply host admission and start the listeners again. Every enrolled listener can remain online.

```bash
PYTHONPATH=src python3 -B -m install.install_job_slots --env-file .env --apply
```

GitHub may assign a job while the host is full. The listener holds that assignment and waits in **Set up runner** before workflow steps begin. Assigned jobs join the host queue in arrival order. Jobs with no available matching listener stay in GitHub's queue until assigned. Cancelled jobs leave the queue, and workflow steps start when a slot becomes available and the job reaches the front of the host queue. The socket uses systemd's default limit of 64 simultaneous connections. Each listener needs at most one connection while requesting a slot. [GitHub runner job hooks](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/run-scripts) · [systemd socket limits](https://www.freedesktop.org/software/systemd/man/latest/systemd.socket.html#MaxConnections=)

Edit `ENGSYS_RUNNER_SLOTS` and rerun the apply command to tune the limit. It takes effect for later admissions while active jobs run to completion.

To upgrade installed admission code and units after updating the checkout, drain and stop the listeners, rerun the apply command with `--refresh`, and start the listeners again.

## Upgrade a registered listener

The [deploy service](deployment.md#deploy-the-engsys-host-services) upgrades each registered listener whose settings it holds. Copy the listener's private `.env` to `/etc/engsys/deploy/runner-NAME.env`, owned by root with mode `0600`, with a NAME unique on the host. When a release changes host job admission code, every listener on the host needs these settings or must be stopped, or the apply fails. [When an upgrade fails](deployment.md#when-an-upgrade-fails) lists what to do. To upgrade by hand instead, from an updated checkout:

```bash
PYTHONPATH=src python3 -B -m install.install_runner --env-file .env --upgrade
```

Either way, the upgrade leaves a listener whose files match the release alone. Otherwise it waits up to `ENGSYS_RUNNER_DRAIN_SEC` for the listener's running job to finish, stops it, installs the new files, repeats the sandbox probe and starts the listener again if it was running.

A listener accepts a job some seconds before any job process starts, so only GitHub knows about the job in that window. To stop a running listener, the deploy service pauses it with `systemctl freeze`, waits `ENGSYS_RUNNER_QUIET_SEC`, and then checks both the host and the [runner status App](configuration.md). It stops the listener only when neither shows a job. It then resumes the listener, kills it and stops it. It does not kill a paused listener, because on systemd 259 the unit then stays frozen until the host reboots. If either shows a job, it resumes the listener and tries again later. A job that GitHub had not yet handed over waits in its queue until the listener is back. Repositories do not fall back to GitHub-hosted runners during an upgrade. A manual `--upgrade` runs as an operator, who cannot read the App's key, so it refuses to stop a running listener: stop the listener first, or let the deploy service upgrade it. It refuses before it writes anything. If an upgrade stops during the pause, the next attempt resumes the listener first.

The upgrade records that it is unfinished before it stops anything and clears the record only after every listener is checked and started. A later run that finds the record finishes the upgrade and starts the listeners that were running, even after a failed sandbox probe or an interrupted admission refresh. It keeps the GitHub registration and never asks for a token. A change to the repository, runner name, label, runner group, instance, account, group, mount or disk needs a new listener: prepare and register it by hand. When host admission code changes too, every listener on the host drains and upgrades together. For a listener that stopped on an error, inspect its journal and start or stop it before the next upgrade.

## Install the VM runner pool

Run untrusted jobs in [single-use VMs](vm-runners.md) on a host with `/dev/kvm`. Install `qemu-system-x86`, `qemu-utils`, and `acl`, add the VM include to the host firewall as described in [Prepare the host firewall](#prepare-the-host-firewall), and put the [VM settings](configuration.md#vm-runners-and-pressure) in the host operator's private `.env`. Install the [pressure governor](operations.md) first: the controller starts no VM without its limit. Preview the installer from the engsys checkout.

```bash
PYTHONPATH=src python3 -B -m install.install_vm --env-file .env
```

The apply step checks the host, the accounts, and the settings before it changes anything. It then creates `ENGSYS_VM_GROUP` and the 16 accounts `engsys-vm-slot0` to `engsys-vm-slot15` from `ENGSYS_VM_UID_BASE`, with no other group memberships. It adds a udev rule that gives the group sole access to `/dev/kvm`. On a desktop host the rule also stops the console user from getting access, and the installer clears any access list already on the device. It refuses to finish if another rule still gives the device the `uaccess` tag, and the controller starts no VM while the device has an access list. The installer also checks that the image directory, and the directory the image path leads to, are root's, support direct I/O, which QEMU uses for VM disks, and are not on tmpfs, which would charge VM disk writes to the VMs' memory. It writes `/etc/engsys/vm/settings.env`, installs the controller, launcher, and network modules as `/usr/local/lib/engsys/vm/engsys-vm.pyz`, and starts `engsys-vm-network.service` and `engsys-vm.service`. It creates the image directory, owned by the group, only if the directory is missing.

The image builder needs the VM group, which the installer creates, so on a new host install the pool before building the first image. Set `ENGSYS_VM_IMAGE` to the path the image will have and `ENGSYS_VM_IMAGE_SHA256` to 64 zeros. The controller boots no VM until the image matches, so no job runs on it. Then [build the base image](#build-the-base-image) and switch to it.

```bash
PYTHONPATH=src python3 -B -m install.install_vm --env-file .env --apply
```

Rerun the apply command after changing settings. It reloads the network and the controller, and running VMs keep going. A new image file in the same folder applies on a reload: VMs that are running keep their old image, and new VMs boot the new one. Some changes need a restart: the host ID, the image's folder, the subnet, the DNS resolvers, `ENGSYS_PRIVATE_NETWORKS`, the vCPUs, the memory overhead, the metrics directory, and new code that changes the VM network rules. While the controller runs, the installer refuses those changes until you rerun with `--restart`. The restart first drains the pool. The installer writes a fresh token to `/run/engsys-vm-drain`. After a whole pass that starts no VM, the controller writes the token back to `/run/engsys-vm-drain.ack`, so no start is in flight. The installer then waits for running and waiting VMs to end, for up to the longest lifetime cap a running VM started with. It then stops the controller and checks that every VM has stopped before it changes anything. If you interrupt the wait, or it runs out, the installer removes the file, the pool takes jobs again, and nothing changes. If the installer is killed while it waits, the controller ignores the request once it is older than the longest lifetime cap and ten minutes, or you can remove the file. If it is killed after it stopped the controller, rerun it: systemd does not restart a controller that was stopped on purpose. A controller that predates draining cannot confirm, so upgrade from one with `--restart --now`. `--restart --now` skips the drain and ends running VM jobs. GitHub then counts those jobs as running for about ten minutes before it fails them. Use `--restart` also to run other new code after an upgrade. `ENGSYS_VM_GROUP` must name a new group, which the installer creates. `ENGSYS_VM_UID_BASE` and `ENGSYS_VM_GROUP` are fixed once the slot accounts exist. Keep the image in a directory that only root can change, on a path whose every directory only root can change.

To turn the pool off, set `ENGSYS_VM_ENABLED=false` and rerun the apply command. It stops the controller, which stops every VM, then removes the VM network and its firewall rules. If a VM does not stop, the installer reports it. Rerun after the VM stops.

### Build the base image

Install `libguestfs-tools` and `qemu-utils`, and set `ENGSYS_VM_BUILD_CLOUD_IMAGE_URL` and `ENGSYS_VM_BUILD_CLOUD_IMAGE_SHA256` from the Ubuntu cloud image release you choose. Preview, then build:

```bash
PYTHONPATH=src python3 -B -m install.build_vm_image --env-file .env
PYTHONPATH=src python3 -B -m install.build_vm_image --env-file .env --apply
```

The builder checks its downloads against their digests and [scans the finished image](vm-runners.md), which needs network access to download the vulnerability data. A high or critical problem that has a fix stops the build. The image's runner has no bundled npm, so a job that needs npm must install Node itself, for example with `actions/setup-node`. Before the pool uses the first image built this way, run one job on it with a checkout, a JavaScript action, `hashFiles()`, and a step in an Alpine container. It writes `base-<UTC time>.qcow2` next to `ENGSYS_VM_IMAGE`, readable by `ENGSYS_VM_GROUP`. It never replaces a file: if another build took that name first, it stops, and you run it again. A build that is killed can leave a `.qcow2.*.part` file there, which you can delete. It prints the unit files that the image enables, and each boot entry in `grub.cfg` with its kernel line. It stops if it cannot read them. Read them before you use the image: a unit that a job does not need takes memory from every job. It then prints the new `ENGSYS_VM_IMAGE` and `ENGSYS_VM_IMAGE_SHA256`. Put them in `.env` and rerun the VM installer with `--apply`. The new image is in the same folder, so the pool reloads and no job ends. Keep the previous image until no running VM uses it and the new one has run jobs, so you can roll back by restoring its two settings. Never replace or edit an image file in place: running VMs read it as their backing file, and the controller verifies a file only before it boots it.

Check the VM network at any time with `sudo python3 -I /usr/local/lib/engsys/vm/engsys-vm.pyz network check`.

## Install the deploy service

The [deploy service](deployment.md#deploy-the-engsys-host-services) keeps the pressure governor, the VM pool and registered host runner listeners at the deployment branch's tip. Set it up once, after installing those components by hand.

1. Create a GitHub App owned by the organization, with webhooks off and one repository permission, **Contents: Read-only**. Install it on the engsys repository only. Generate a private key and put it at `/etc/engsys/deploy/github-app.pem`, owned by root with mode `0600`. Note the App ID. Use a separate App from any other host service, so its key can only read this repository.
2. Create `/etc/engsys/deploy` with mode `0700`. In it, write `deploy.env` with `ENGSYS_DEPLOY_REPOSITORY`, `ENGSYS_DEPLOY_APP_ID`, `ENGSYS_DEPLOY_APP_KEY_FILE`, and optionally `ENGSYS_DEPLOY_INTERVAL_MIN`, `ENGSYS_METRICS_TEXTFILE_DIR`, and the log settings. Copy the settings each component uses into `pressure.env` and `vm.env`, and each registered listener's settings into its own `runner-NAME.env`. Each file must be owned by root with mode `0600`. A missing component file leaves that component alone.
3. If you wrote `vm.env`, then from a checkout of the deployment branch's tip, upgrade the VM pool by hand with `--apply --restart --now`, at a quiet time: it ends running VM jobs. This step is required for a pool the deploy service will manage. An older controller cannot drain for the deploy service's restart, and an older installer could leave the controller running code older than its files, which the deploy service cannot detect.
4. Preview, then install the service from a checkout of the deployment branch. This installer runs as root, because the settings are root-only:

```bash
sudo PYTHONPATH=src python3 -B -m install.install_deploy
sudo PYTHONPATH=src python3 -B -m install.install_deploy --apply
```

It installs `/usr/local/lib/engsys/deploy/engsys-deploy.pyz`, `engsys-deploy.service`, and `engsys-deploy.timer`, and starts the timer. Follow the first run with `journalctl --namespace=engsys-deploy -f`. After that, each deployed release reinstalls the service, so change its settings by editing `deploy.env`.

## Propose a repository's gate installation

From the engsys checkout, pass an operator-reviewed Actions workflow for the target repository. Review the proposed runner admission and the job order `Unit tests`, `Coverage`, and `Mutation tests` before publishing. Use the repository's commands and approved runner group in that workflow. The installer uses an isolated worktree to propose the workflow on the target repository's default branch.

```bash
PYTHONPATH=src python3 -B -m install.propose_gates \
  --repo /path/to/project \
  --workflow /path/to/quality.yml
```

The publisher uses the configured Git and GitHub CLI authentication. For App-backed publication, pass `--github-app-run /path/to/gh_app_run.py` and configure the App helper, including `GH_APP_BOT_LOGIN`, in the operator environment. Verify the checks after the PR merges, then configure the promotion ruleset with the verified check names and sources.
