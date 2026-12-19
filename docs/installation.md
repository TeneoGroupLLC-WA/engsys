# Host runner installation design

The pilot will register one private repository on the existing Ubuntu host. An operator runs the Python installer and supplies sudo only for host provisioning. The runner then listens as a direct `systemd` service under its dedicated Linux UID and primary GID.

The current `install.prepare_host` and `install.install_runner` entry points implement the superseded nested-guest design. Use this page as the acceptance contract for the replacement host installer. As part of that change, retire the guest provisioning path and replace the legacy `ENGSYS_GUEST_*` entries in `.env.example`. Verify `Config template` against the new host settings before live provisioning begins.

## Prepare the dedicated storage

Mount the ext4 data disk by filesystem UUID under `/srv`. The operator records the UUID independently for installation and restart validation. The disk root and the owner and runner parent directories are operator-controlled. Keep operator checkouts and private configuration outside the runner tree.

The expected layout uses the lowercase GitHub owner and a configured runner name. This example shows the files inside the first runner and the placement of later owners.

```text
/srv/example-ci/runners/
├── example-org/
│   └── pilot/
│       ├── _work/
│       │   └── example-project/
│       │       └── example-project/
│       └── _diag/
├── example-person/
│   └── personal-project/
└── other-example-org/
    └── org-ci/
```

Create only the pilot directory initially. The installer stages program files and registration state under the runner directory, and GitHub Actions manages checkouts inside `_work`. Restrict each runner directory to its service identity and operators. Give the runner write access to work and diagnostic paths only. Keep separately owned directories for later runners. [GitHub workspace variable](https://docs.github.com/en/actions/reference/workflows-and-actions/variables#default-environment-variables)

## Provision and register the pilot

1. **Preview.** Read the owner-only settings file and show the runner name, repository, paths, identity, and resource limits. Verify the mount, UUID, available storage, and the proposed UID and GID. Refuse symlinks, unexpected ownership, and storage paths outside the validated mount. An existing identity can be reused when the installer has a root-owned record and the configured UID, GID, home, and group membership still match. Inspect GitHub for a registration already using the intended label. If replacing a registration, drain it, retain bounded diagnostics, and confirm its removal before creating the replacement.
2. **Install.** Verify pinned runner and scan-tool releases and install under the validated runner directory. Create a non-login account with a private primary group. Install a root-owned unit with `RequiresMountsFor=` and a startup UUID check. A missing or different mount leaves the listener offline. Apply CPU, memory, task, and log limits, and configure the free-space reserve. Verify the service's read and write boundaries and network access before enrollment. [systemd unit dependencies](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html)
3. **Register.** Prompt the operator for a short-lived registration token from the selected private repository. Deliver it through the configurator's protected input, keeping it out of arguments, history, and logs. Register the dedicated label and disable automatic binary updates for the checksum-pinned package. Keep GitHub App keys, operator SSH keys, and deployment credentials outside the service's accessible paths. Reconcile any interrupted registration before retrying. [GitHub runner registration](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/add-runners)
4. **Start and smoke-test.** Confirm the runner is online and its label exactly matches `ENGSYS_RUNNER_LABEL` in GitHub. Set `ENGSYS_MUTATION_SHARDS_PER_RUNNER=4` for the pilot. Dispatch the reviewed default-branch workflow. Verify the exact checkout SHA, distinct check results, the hosted aggregate gate, and at most four active mutation shard workers within the single active job. Require `CI gate` only after [PR routing](technical-design.md#repository-and-workflow-contracts) and the smoke tests are verified.

## Verify before expanding

- Confirm the effective UID:GID and that the service can write its own work, temp, and diagnostics. From inside the actual unit, try to read synthetic world-readable files planted in an operator home and host `/tmp`, and verify both reads fail. Verify that a harmless process owned by another UID has an unreadable command line. Check that the runner cannot read fixture credentials or other owners' workspace fixtures, write to a host fixture outside its runtime paths, or access container-daemon and administrative interfaces.
- From the service context, verify GitHub and dependency HTTPS, DNS through the configured resolver, and denial of other loopback services, private destinations, unapproved public ports, and unauthorized operations on host abstract sockets. Verify another OS account retains its prior network access. After a service restart and a planned host reboot, confirm that mount and network-policy validation precede listener startup. In a controlled maintenance check, verify the runner policy survives routine firewall and container-service reloads. Exercise policy-loss detection and listener shutdown in a disposable fixture.
- Verify child process cleanup after a successful job and after cancellation. Drain and restart the listener and confirm a fresh checkout and report on rerun. Exercise queueing while the listener is busy or offline. Rehearse the missing-mount startup failure during planned maintenance or in an equivalent fixture.
- Exercise reinstallation and diagnostic expiry with symlink fixtures in runner-writable directories. Confirm the registration token is absent from installer and service logs.
- Verify log limits, Prometheus observations, and CPU, RAM, disk, and swap headroom before adding another owner. Follow the [operations contract](operations.md) for service and diagnostic retention.
- Verify credential refresh with the pinned runner's filesystem policy. Check runner releases weekly, drain the listener, and install a checksum-verified update within 30 days of a new release or sooner when GitHub requires it. Exercise the upgrade-required failure and verify the service and runner registration after an update. [GitHub runner updates](https://docs.github.com/en/actions/reference/runners/self-hosted-runners)

Add each owner one at a time after the pilot passes. Select repository versus organization registration using the [architecture](architecture.md#decision-4--design-for-one-host-going-offline), and confirm all repositories assigned to an organization runner share the approved trust boundary.
