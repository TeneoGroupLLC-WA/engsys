# Install the pilot runner

The pilot provisions one isolated Ubuntu 24.04 guest and registers one repository-scoped Actions runner inside it. Run the installers from a normal operator login with sudo access. Use an Ubuntu 24.04 or 26.04 x86-64 host with nested KVM, libvirt, and the IPv4 and IPv6 legacy netfilter backends. The pilot guard operates alongside host nftables and leaves the host firewall configuration in place. The host installer probes `/dev/kvm` before creating the guest. Give the guest a dedicated private IPv4 subnet and a planned maintenance window. Choose a dedicated service username and group on both machines. [Ubuntu virtualization guide](https://ubuntu.com/server/docs/how-to/virtualisation/virtual-machine-manager/)

## Configure the site

Copy [.env.example](../.env.example) to a Git-ignored `.env` at the clone root, or point that file at an owner-only site configuration. Add the installer keys listed below. Pass the resulting file explicitly so the host and guest use the same approved values. Use plain `KEY=value` entries and keep credentials out of the file. Both installers require a regular owner-only config file, such as mode `0600`, and accept an owner-owned link to an owner-only target.

| Setting | Example |
| --- | --- |
| `ENGSYS_DATA_MOUNT` | `/srv/example-ci` |
| `ENGSYS_GUEST_NAME` | `example-ci` |
| `ENGSYS_GUEST_ADMIN` | `example-admin` |
| `ENGSYS_GUEST_SUBNET` | `10.99.0.0/24` |
| `ENGSYS_GUEST_DISK_GIB` | `56` |
| `ENGSYS_GUEST_MEMORY_MIB` | `3072` |
| `ENGSYS_GUEST_VCPUS` | `4` |
| `ENGSYS_GUEST_RUNNER_HOME` | `/var/lib/example-ci` |
| `ENGSYS_RUNNER_NAME` | `example-pilot-runner` |
| `ENGSYS_LOG_RETENTION_DAYS` | `7` |
| `ENGSYS_LOG_MAX_BYTES` | `10485760` |
| `ENGSYS_LOG_BACKUP_COUNT` | `5` |

Use a separate writable ext4 block device at the configured mount under `/srv`. Mount it by filesystem UUID and record that UUID independently. The filesystem root must be owned by root, without group or other write access. An expanding 128 GiB virtual disk gives a 56 GiB guest room for image preparation and future growth. The installer checks the selected filesystem and free space. Provisioning and partitioning the disk are operator tasks.

## Prepare the pilot host

From the clone root, run the read-only preview first. Then use the operator-approved disk UUID and an OpenSSH public key for the guest login.

```text
PYTHONPATH=src python3 -m install.prepare_host --env-file .env
PYTHONPATH=src python3 -m install.prepare_host --env-file .env --apply --disk-uuid <uuid> --ssh-public-key <public-key>
```

The installer verifies the signed Ubuntu image, provisions libvirt NAT, and installs a root-owned QEMU hook and per-guest policy under `/etc/engsys`. Before bringing up the network, it invokes the hook as root to validate its ownership and executable bit and pass the complete IPv4 and IPv6 restore payloads, including the jump rules, to both legacy backends with `--test`. Either failure stops provisioning. Libvirt applies both policies on guest start or reconnect. Each restore transaction places one engsys jump before the existing rules without replacing them. The installer refreshes the active libvirt QEMU manager so it discovers the hook. The guard uses legacy netfilter to remain in force across nftables reloads. If the reload also removes libvirt's NAT rules, restore connectivity through libvirt and verify it before enrolling.

The guard allows outbound HTTP(S) over the selected uplink to public IPv4 destinations outside the deny policy. It denies private ranges and other host routes captured at provisioning. The guest guard returns eligible DHCP, DNS, host-initiated SSH responses, and public web traffic to the host chains for a final decision. Revalidate the deny policy before adding routes to private services that use public IPv4 space. Existing host rules can still block eligible traffic. Stop the guest before a legacy ruleset flush or replacement, then use guarded resume. Continuous legacy-rule integrity monitoring is follow-on work. [Libvirt hooks](https://libvirt.org/hooks.html)

Keep VM and network autostart disabled during the pilot. Verify the mount, then use the guarded resume mode to check the saved network policy against current routes before bringing the guest online.

```text
PYTHONPATH=src python3 -m install.prepare_host --env-file .env --resume --disk-uuid <uuid>
```

On a first install the service account and group names must be available. On retry, the installer can reuse the exact identity from its root-owned record under `/etc/engsys/identities` if the account still has the same IDs, home, non-login shell, and private primary group. A partial, unrecorded, or changed identity requires operator inspection.

If provisioning stops after creating resources, inspect the guest directory, `virsh list --all`, and `virsh net-list --all` before retrying. Use `--resume` after complete provisioning. For a partial install, inventory the guest disk, owned libvirt objects, installed hook, policy file, and legacy chains before cleanup. Leave any unrelated firewall or VM state in place. If runner registration succeeded before service setup failed, inspect the local runner home and remove its stale GitHub registration before a fresh install.

## Verify isolation before registration

1. On the host, review the legacy rules and check that the guest received its planned lease. Use the configured guest name as the libvirt network name.

   ```text
   sudo iptables-legacy -S INPUT
   sudo iptables-legacy -S FORWARD
   sudo virsh -c qemu:///system net-dhcp-leases <guest-name>
   ```

   SSH into the guest and verify its assigned IPv4 address, DNS resolution, and outbound HTTPS. Check that a host management service and a private network fixture are unreachable. If a host policy drops eligible traffic, have the host operator review the specific DHCP, DNS, or forwarding rule before proceeding.

   ```text
   ip -4 -brief address
   getent ahostsv4 github.com
   curl --fail --silent --show-error --head https://github.com/
   ```

2. In the isolated pilot test window, repeat the checks across a host nftables reload and a host reboot. Verify the guest stays isolated even if the reload temporarily interrupts NAT. Use the guarded resume command after reboot.
3. In a disposable guest test, simulate an unreadable policy and verify that libvirt refuses a cold start and shuts down the guest on a failed daemon reconnect. Restore the policy and repeat the connectivity checks before registration.

## Register one runner in the guest

Copy the `install` and `src` directories and the Git-ignored site configuration to the guest through the SSH target reported by the host installer. Use the unprivileged guest operator's interactive login. Keep the copied config owner-readable.

```text
cloud-init status --wait
PYTHONPATH=src python3 -m install.install_runner --env-file .env
PYTHONPATH=src python3 -m install.install_runner --env-file .env --apply
```

Create a short-lived token through the intended repository's runner settings when prompted. The installer verifies runner and Gitleaks release checksums, registers only the configured custom label, disables runner self-updates, and makes the installed package and registration files root-owned and read-only to the runner. Jobs can write the work and diagnostics directories. The listener and jobs share an identity, so trusted job code can read runner-local registration state. Keep higher-privilege credentials out of the guest. The pinned listener can log a failed in-place credential or settings migration with this read-only layout. If GitHub requires a registration refresh, drain and re-register the guest through the operator flow. The installer configures service journal and diagnostic retention. Read the service log with `journalctl --namespace=engsys -u engsys-runner.service`. Check that the expected runner label appears online. Verify that the repository Actions variable `ENGSYS_RUNNER_LABEL` exactly matches that dedicated `engsys-` label. Set `ENGSYS_MUTATION_SHARDS_PER_RUNNER` to the configured pilot limit.

Merge the reviewed pilot PR so GitHub has the workflow on the default branch. Then dispatch the workflow from that branch and verify separate checks, one active job, and the expected shard cap. Verify the hosted `Deployed configuration` and `CI gate` results. Require only `CI gate` once the default-branch smoke and the separate PR routing path described in the [technical design](technical-design.md#repository-and-workflow-contracts) both work. Keep the persistent registration within the trusted repository. Where available, apply runner group restrictions to the approved workflow ref before enrolling other writers. [GitHub runner registration](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/add-runners)

Check for runner releases weekly. Drain the runner and rebuild the guest with an updated checksum-verified pin within 30 days of a new available release, or sooner when GitHub requires a security update. Check the repository's runner release schedule before an upgrade and recheck isolation and registration after rebuild. [GitHub runner updates](https://docs.github.com/en/actions/reference/runners/self-hosted-runners)

See [runner architecture](architecture.md) for enrollment and isolation boundaries and [operations](operations.md) for what to observe during the pilot.
