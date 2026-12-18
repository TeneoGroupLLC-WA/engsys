# Install the pilot runner

The pilot provisions one isolated Ubuntu 24.04 guest and registers one repository-scoped Actions runner inside it. Run the installers from a normal operator login with sudo access. The host needs Linux x86-64, nested KVM with an accessible `/dev/kvm`, libvirt-compatible networking, and nftables. Give the guest a dedicated private IPv4 subnet and a planned maintenance window.

## Configure the site

Copy [.env.example](../.env.example) to a Git-ignored `.env` at the clone root, or point that file at an owner-only site configuration. Add the installer keys listed below. Pass the resulting file explicitly so the host and guest use the same approved values. Use plain `KEY=value` entries and keep credentials out of the file.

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

Use a separate writable ext4 block device at the configured mount under `/srv`. Mount it by filesystem UUID and record that UUID independently. An expanding 128 GiB virtual disk gives a 56 GiB guest room for image preparation and future growth. The installer checks the selected filesystem and free space. Provisioning and partitioning the disk are operator tasks.

## Prepare the pilot host

From the clone root, run the read-only preview first. Then use the operator-approved disk UUID and an OpenSSH public key for the guest login.

```text
python3 -m install.prepare_host --env-file .env
python3 -m install.prepare_host --env-file .env --apply --disk-uuid <uuid> --ssh-public-key <public-key>
```

The host installer checks KVM, verifies the signed Ubuntu image, and configures a libvirt NAT network. The network limits outbound guest traffic to public IPv4 HTTP and HTTPS and provides guest DHCP and DNS. The operator can initiate SSH to the guest from the host. Verify the owner and access permissions on the mounted filesystem and confirm the guest can reach GitHub and required package indexes before registration.

The guest remains stopped after a host reboot. Verify the mount, then use the guarded resume mode to check the saved network policy against current routes before bringing the guest online.

```text
python3 -m install.prepare_host --env-file .env --resume --disk-uuid <uuid>
```

If provisioning stops after creating resources, inspect the reported paths and libvirt state before retrying. Record any cleanup in the site's installation runbook.

## Register one runner in the guest

Copy the `install` directory and the Git-ignored site configuration to the guest through the SSH target reported by the host installer. Use the unprivileged guest operator's interactive login. Keep the copied config owner-readable.

```text
cloud-init status --wait
python3 -m install.install_runner --env-file .env
python3 -m install.install_runner --env-file .env --apply
```

Create a short-lived token through the intended repository's runner settings when prompted. The installer verifies runner and Gitleaks release checksums and configures service journal and runner diagnostics retention. Check that the expected runner label appears online. Set the repository Actions variable `ENGSYS_RUNNER_LABEL` to that label and `ENGSYS_MUTATION_SHARDS_PER_RUNNER` to the configured pilot limit. Dispatch the pilot workflow from the reviewed default branch and verify separate checks, one active job, and the expected shard cap.

See [runner architecture](architecture.md) for enrollment and isolation boundaries and [operations](operations.md) for what to observe during the pilot.
