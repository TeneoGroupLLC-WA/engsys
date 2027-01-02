# Single-use VM runners

Run jobs that fall outside the trusted host boundary in a separate virtual machine for each job. In every repository, public or private, Linux jobs that execute the repository's code run here, on every event. Data checks, which only read files with trusted tools from the default branch, stay on a host listener whose group allows only the reviewed workflows. Jobs that need kernel interfaces the host sandbox blocks, such as listing network interfaces over netlink, also run here. VM runners register only to an organization, so a repository outside an organization runs those jobs on GitHub-hosted runners. The job's code, its workflow, and any root or container access stay inside a guest kernel. The guest is destroyed when the job ends. Treat the VM pool as untrusted: jobs that hold deployment or release credentials do not run in it. [Architecture decision 6](architecture.md#decision-6--run-untrusted-jobs-in-single-use-vms)

The host must expose hardware virtualization, `/dev/kvm`, to the host operating system. When the host is itself a guest, its hypervisor must allow nested virtualization. Some hypervisors require static memory for that. Size the host's memory for its normal workload plus the configured VM pool.

VM runners register at organization level, because only an organization can have the dedicated runner group that keeps the VM pool apart from the host pool. One pool serves any number of organizations. List each repository in `ENGSYS_VM_REPOSITORIES` as `organization/name`, or as a bare name in `ENGSYS_VM_ORGANIZATION`. Install the registrar App on every listed organization, and create the runner group `ENGSYS_VM_RUNNER_GROUP` in each. Each organization's runners register in that organization, so a VM serves only jobs of the organization that registered it. All organizations share the pool's slots, memory budget, and pressure limit. When jobs of several organizations wait, VMs start for the oldest jobs first. A failed poll or registration in one organization does not stop the others, and an organization whose registration fails waits a minute before it registers again. The controller polls one organization after another, so a slow organization still lengthens each pass. To upgrade a pool that served one organization, keep `ENGSYS_VM_ORGANIZATION` set to it: VM records written before this change take that organization, and the controller refuses to start without it. A repository under a personal account cannot use the VM pool.

## Job lifecycle

1. **Demand.** A root-owned controller, `engsys-vm.service`, polls the GitHub API every `ENGSYS_VM_POLL_SEC` seconds for queued jobs in enrolled repositories that request the VM label. Unserved demand is the number of those queued jobs minus the VMs that are booting or waiting for a job. A job stays queued while its VM boots, so this prevents a second VM for the same job. The controller counts each job once by its ID. GitHub chooses which queued job a new runner takes.
2. **Admission.** The controller starts a VM only when the [pressure governor](#pressure-governor) allows one more VM in the `vm` pool and the [memory and disk checks](#admission-checks) pass. It checks admission again just before it registers each runner, after the image check, so a limit that went stale during a slow poll cannot start a VM. Otherwise the job stays queued in GitHub. Time spent queued does not count against the job's `timeout-minutes`. GitHub fails a job that stays queued for 24 hours.
3. **Registration.** The controller asks GitHub for an organization just-in-time runner configuration in `ENGSYS_VM_RUNNER_GROUP` with the VM label. It uses the registrar App described in [Decision 2](architecture.md#decision-2--protect-the-host-and-control-what-can-queue), with the organization `Self-hosted runners: write` permission. A just-in-time runner accepts one job and then GitHub removes it. Each installation token the controller requests is limited to `actions: read` on the enrolled repositories and `organization_self_hosted_runners: write`. The App key stays with the controller and never enters the guest. Runner names start with `engsys-vm-`, the host's `ENGSYS_VM_HOST_ID`, and `_`. A host ID cannot contain `_`, so controllers on different hosts never treat each other's runners as strays. The controller saves the runner name before it asks GitHub to register it. If the controller stops, or GitHub's reply is lost, before the controller learns the runner's ID, the next reconciliation finds the registration by name. Registration can be slow, so after it the controller checks again for a stop request and a fresh limit, and removes the registration instead of booting if either fails. [Just-in-time runners](https://docs.github.com/en/rest/actions/self-hosted-runners#create-configuration-for-a-just-in-time-runner-for-an-organization)
4. **Boot.** The controller creates a copy-on-write overlay of the verified base image and a per-VM seed disk. The seed disk is a tar archive on the guest's second disk with three files: `engsys/name`, `engsys/jitconfig`, and `engsys/network.json` with the guest's static address, gateway, resolvers, and MAC address. The controller then starts QEMU with KVM in a transient systemd unit, `engsys-vm-slot<N>.service`, under the VM slot's own unprivileged UID, `ENGSYS_VM_UID_BASE` plus the slot number. Each UID in that range belongs to the account `engsys-vm-slot<N>`, because systemd needs an account to run a unit. QEMU reads the base image directly, so the image must be readable by `ENGSYS_VM_GROUP`, every directory above it must be searchable by that group, and it must not be under `/home`, `/root`, or `/run/user`, which the unit hides. The launcher checks the image's permissions, and that `/dev/kvm` is root's, open to the VM group only, and has no access list, before each start and boots the image the controller has just verified, including after a reload that changes it. The controller makes the overlay and seed disk readable only by that UID. A guest that escaped into its QEMU process therefore cannot reach another VM's process, disk, or runner configuration. Only the slot UIDs belong to `ENGSYS_VM_GROUP`, the group that can open `/dev/kvm`. Runner accounts and job processes on the host cannot. Before reusing a slot, the controller checks that its UID owns no process, and no file in `/tmp`, `/var/tmp`, `/dev/shm`, or the image directory outside the slot's own directory. QEMU runs with its seccomp sandbox enabled. The unit sets `PrivateTmp=yes` and `RemoveIPC=yes`, allows only `/dev/kvm` and `/dev/net/tun`, has no capabilities and no IP sockets, and caps memory at the VM's size plus `ENGSYS_VM_MEMORY_OVERHEAD_MIB` with no swap. The overhead covers QEMU itself and the kernel memory the VM uses on the host. A busy guest fills all of its memory with its own file cache, so the cap must hold the whole guest plus that overhead. QEMU opens the overlay with `cache=none`, so the VM's disk writes bypass the host page cache. Otherwise a write-heavy job could fill the slot's memory cap with writes still waiting for the disk, and the kernel would kill QEMU. The cost is that guests also read the base image without the host's cache, so concurrent VMs do not share cached base-image reads. The slot directory must be on a file system that supports direct I/O, such as ext4 or XFS, not tmpfs. It uses the [host service hardening](technical-design.md#host-service-hardening) settings that QEMU tolerates. The launcher settings (`ENGSYS_VM_UID_BASE`, `ENGSYS_VM_GROUP`, `ENGSYS_VM_VCPUS`, and the network) take effect when the controller starts, not on reload.
5. **Run.** The guest starts the runner with its single-use configuration. GitHub assigns a matching queued job. That might be a different job from the one that triggered the start, which is harmless because each job runs on a fresh guest. Inside the guest, the job has root and a container engine, as on a GitHub-hosted runner.
6. **Teardown.** When the runner exits, the guest powers off. The controller stops the unit, deletes the overlay and seed disk, and frees the slot. It also tears down a VM when any of these is true:
   - the guest has received no job within `ENGSYS_VM_IDLE_MIN` minutes, for example because the job was cancelled first;
   - the VM reaches `ENGSYS_VM_MAX_LIFETIME_MIN`;
   - the operator stops the pool;
   - the VM fails to start or boot.

   If the runner registration remains, the controller deletes it through the API. GitHub refuses to delete a runner while it still counts a job on it, which lasts until GitHub notices the runner is lost, about ten minutes after a VM dies during a job. The slot is free as soon as its VM is gone, so a dead VM never blocks the pool. The controller keeps the runner's ID and organization in its state file, and reconciliation retries the removal until GitHub allows it. A runner of another organization waits until the pool serves that organization again. When a VM ends abnormally, the controller logs systemd's result, for example `oom-kill` when the VM exceeded its memory cap, and counts it in `engsys_vm_deaths_total`. When the guest's job ends, the guest also logs its lowest available memory, the time it stalled on memory, and its OOM kills, so the console shows how much of its memory a job needed. The lifetime cap counts from boot and stops a running job, so a VM workflow sets `timeout-minutes` below `ENGSYS_VM_MAX_LIFETIME_MIN` minus `ENGSYS_VM_IDLE_MIN`. Then GitHub ends a stuck job before the cap does.
7. **Reconcile.** On start and on a timer, the controller:
   - stops the VM and deletes the overlay and seed disk in every slot that has no record, and starts no VM until this succeeds for every slot;
   - adopts a registration whose name matches a slot that was saved before its runner ID was known, and tears down such a slot when GitHub has no matching registration;
   - removes this host's other VM registrations in GitHub, but only after every slot without a record is stopped.

   The controller reads at most 1,000 entries from each GitHub list, such as the organization's runners or a repository's queued runs.

   Teardown stops the VM before it removes the registration, and records each step, so a failure retries only the step that failed. When the operator stops the controller, it stops every VM first and then removes the registrations. A VM that the stop timeout interrupts is cleaned up at the next start.

The controller never reads job output from a guest disk. Job logs and results go to GitHub through the runner's own connection. A VM job's results carry the same trust as a job on a GitHub-hosted runner: the repository's code produced them, which for a pull request is unreviewed.

## Base image

Build the base image from a checksum-verified cloud image, the pinned and checksum-verified Actions runner, and the toolchains that adopting workflows need, including a container engine. Record the image's SHA-256 in `ENGSYS_VM_IMAGE_SHA256`. `build_vm_image.py` builds it with `virt-customize`: it grows the root file system, installs the packages and the runner, adds the `runner` account with password-free sudo inside the guest, disables cloud-init and the root password, and masks SSH, the guest's own network and resolver services, snap, and automatic updates. It also turns off crash dumps, because nothing reads a dump in a guest that is thrown away, and a dump can hold the job's tokens. It purges `kdump-tools` and `linux-crashdump` if the cloud image has them, with `dpkg`, so the build stops instead of removing a package that needs them. Those packages reserve memory for a crash kernel through their own GRUB file, which the purge removes. If `crashkernel=` is still on a line of `grub.cfg` that is not a comment, the builder regenerates the GRUB configuration once. It does not read `custom.cfg` or files that `grub.cfg` sources, which a cloud image does not have. If it remains after that, the build stops, and you must remove it from the GRUB settings of the cloud image. It sets `kernel.core_pattern` so that no process writes a core file, and masks the crash-report services. Apport stays installed, because the `ubuntu-server` package depends on it. It also masks the services and timers that a single job never needs, such as `cron`, `rsyslog`, `multipathd`, iSCSI, `motd-news`, and the `man-db` and `fstrim` timers, so that they take no memory or CPU from the job. A mask stays in place if a job installs one of those packages, so its service does not start. The runner release bundles npm, which the runner doesn't use and engsys can't patch, so the builder deletes npm and corepack from `externals/node24` and keeps `node`. A job that needs npm must install Node itself, for example with `actions/setup-node`. Before the builder places the image, it scans the finished guest file system with a scanner that is pinned by version and checksum, and then removes the scanner. A high or critical problem that has a fix stops the build, and so does a scan that can't run, that lists no operating system packages, or whose vulnerability data is more than seven days old. The build prints each problem, no image is placed, and the current image stays in use. An image that passed is trusted until the next build. At the end, the builder prints the unit files that the image enables, and each boot entry in `grub.cfg` with its kernel line. Units that other units pull in at boot, such as `systemd-journald`, are not on the list. At boot, `engsys-vm-guest.service` runs `vm_guest.py` as root. It waits up to a minute each for the seed disk and the network interface, reads the seed disk, grows the root file system to the overlay's size, sets the static address, default route, and resolvers on the interface with the seed's MAC address, starts the container engine, which the image leaves disabled so that it never chooses an address range before the guest has one, within five minutes, and runs the runner once with its just-in-time configuration as `runner`. The unit powers the guest off when the program ends for any reason, including being killed. The controller resolves `ENGSYS_VM_IMAGE` once per start, verifies that file, and boots the same file, so retargeting a link to the image never boots an unverified image. The controller verifies it before each start and refuses to start a VM from an image that does not match. Rebuild on a schedule and after security advisories. Keep the previous image so that you can roll back. The image contains no credentials. The guest accepts no inbound connections.

Each VM gets `ENGSYS_VM_MEMORY_MIB` of fixed memory, `ENGSYS_VM_VCPUS` virtual CPUs, and an overlay that can grow to `ENGSYS_VM_DISK_GIB`. Enable virtio-balloon free page reporting so the guest returns freed pages to the host while the job runs. Set `CPUWeight=` on the VM units so that host services and host runner jobs keep their share under contention. [virtio-balloon free page reporting](https://docs.kernel.org/mm/free_page_reporting.html)

## Test boot of a new image

Before you switch to a new image, boot one VM from it with no job. This changes no setting and switches nothing. Put the image in the current image's folder, then run, with the controller active:

```bash
PYTHONPATH=src python3 -B -m install.install_vm --env-file .env --test-image /path/to/new-image.qcow2
```

The installer writes the path, the image's SHA-256 and a random token to `/run/engsys-vm-test`, which only root can read, and waits. The controller boots the image in one of its own slots, with the same admission limits, account checks and network drift check as a job VM. The test VM takes the next free slot before queued jobs, and no running VM is stopped for it. It registers no runner. Its seed disk holds the token in `engsys/test`. The guest reads the seed, grows the disk, configures the network and starts the container engine as usual. Then it runs the runner program only to print its version, as `runner`, opens a verified TLS connection to `api.github.com`, prints `engsys-vm-test-passed` and the token on its console, and powers off.

The controller writes the result, with the token and the digest, to `/run/engsys-vm-test.result`. The command exits with status 0 only on a pass:

- **pass:** the VM ended by itself, systemd reports success, and the slot's console in the VM journal holds the line with this token.
- **fail:** anything else, such as the VM reaching its 10-minute limit, a missing line, an unreadable journal, a controller restart, a digest that doesn't match, or an image outside the current image's folder. An image built before test boots never prints the line.
- **not run:** the pool is draining, or no slot was free for 10 minutes.

When the installer stops waiting, it removes the request, and the controller stops a test VM that still runs. A failed test adds nothing to `engsys_vm_deaths_total`. A test VM counts in `engsys_vm_running`.

The test shows that the image boots, reaches GitHub and can start the runner program. It doesn't show that a job passes. The token guards against reading an old result. It is no defense against a hostile image, which can read the token from its seed.

## Network

Each VM connects through its own tap device, `engsys-vmt<N>`, to the bridge `engsys-vmbr`, with port isolation and no MAC learning between VMs. Each tap has a static forwarding entry for its guest's MAC address and receives no flooded unknown-unicast or multicast frames, so a guest cannot see traffic meant for another slot. The bridge has an operator-chosen private IPv4 subnet, `ENGSYS_VM_SUBNET`, from /16 to /27. The host takes the subnet's first address, and slot N takes the address N + 2. It must not overlap any route on the host or any `ENGSYS_PRIVATE_NETWORKS` range. The seed disk assigns each guest a static address, so the host runs no DHCP service for the bridge. The host masquerades guest traffic. A bridge table pins each tap to its slot's MAC and IPv4 address and drops other protocols, so a guest cannot pose as another guest. A dedicated inet table applies these rules:

- **Input:** drop every packet from the bridge to the host.
- **Forward:** allow TCP 80 and 443 to public destinations, and DNS over UDP and TCP port 53 only to `ENGSYS_VM_DNS_RESOLVERS`. Drop everything else. This includes the host's addresses, loopback, link-local, private, and `ENGSYS_PRIVATE_NETWORKS` ranges, other guests, and IPv6. Use the same non-public address set that the host runner policy uses.
- **Order:** a packet must pass every forward base chain on the host. The host needs IPv4 forwarding enabled. When a container engine installs a default-drop forward chain, the installer adds the bridge's accept to the chain the engine reserves for operator rules, such as Docker's `DOCKER-USER`, because the engine rewrites its own chains when it restarts. `vm_network.py load` creates the bridge, loads both tables, records their digest, enables IPv4 forwarding, and adds the bridge accepts to `DOCKER-USER` when that chain exists. The check also compares the loaded rules with the rules the current settings produce. The launcher runs this check before every VM start and refuses to boot on drift. The controller also runs it on every pass, and again at once when it fails, so one transient error does not cancel jobs. On drift it stops every running VM before it removes any registration, and starts none until the network is restored. `load` and `unload` hold a lock. `load` stages its files first and publishes the rules text, the digest, and the persistent copy together only after every step succeeds. If a step fails after the new tables are live, the published pair no longer matches them, so the check reports drift and the controller stops VMs until a load succeeds. The launcher gives QEMU the image's resolved path. `load` also writes the rules to `/etc/engsys/vm/network.nft`, which the host firewall includes after its `flush ruleset`, so a host firewall reload restores the VM tables. A host firewall reload does not take the VM network's lock, so one that runs while `load` changes the rules can restore the previous rules. Each table carries a comment with a tag of its rules text. Before `load` records the digest, it makes sure that the live tables carry the tag of the rules it loaded. If they do not, the load fails and publishes nothing, so the published rules no longer match the current settings or code. The check then reports drift, and the controller stops the running VMs at its next check. No fixed time bounds that: after drift that starts just after a check, the VMs run through the rest of that pass, the wait of `ENGSYS_VM_POLL_SEC`, and the start of the next pass up to its check. A pass waits on GitHub, so a slow API makes this longer. Rerun `vm_network.py load` to restore them. `unload` refuses while any VM tap remains on the host, attached to the bridge or not, then removes that file before the tables. A later installer step verifies allowed and denied destinations from a test guest.

Guests reach GitHub, package registries, and container registries through this path. They cannot reach host services, the management network, or the persistent runners.

### Uplink

By default, guest traffic leaves by the host's main routes, so the host's inet table is the only thing that keeps guests off the host's networks. An operator can add a second wall: an uplink, which is a host interface on a separate isolated network with its own internet gateway, such as a VLAN for untrusted devices. Set `ENGSYS_VM_UPLINK` to the interface name and `ENGSYS_VM_UPLINK_GATEWAY` to that network's IPv4 gateway. Guests keep their addresses, the bridge, and every rule above. Only the way out changes, so the image and the seed disk stay the same.

`vm_network.py load` adds a routing rule at priority 4774 that sends every packet that arrives from `engsys-vmbr` to routing table 4774, whose only route is the default route through the gateway on the uplink. engsys tags its rule and route with routing protocol number 77. It treats as its own only a rule that carries that tag and matches `engsys-vmbr`, and only a default route in table 4774 that carries the tag, so another service's rules and routes stay as they are. `load` refuses an uplink while another service's rule looks up table 4774, because the uplink's default route would capture that rule's traffic. The host masquerades guest traffic to its own address on the uplink. The inet table adds these rules:

- Guest traffic that would leave by any interface other than the uplink is dropped. If the routing rule goes missing, guests lose the internet, because the main table's default route uses another interface. Only traffic to destinations that the main table itself routes through the uplink, such as a resolver on the uplink's subnet, still leaves, and it leaves by the uplink. The check reports the missing rule, and the controller stops VMs.
- Nothing else crosses the uplink. The table drops traffic from the uplink to the host, to containers, and through the host, and drops anything the host itself would send out the uplink, except ICMP errors about connections that a guest started, such as Fragmentation Needed. The host sends such an error by its own routing, so it leaves by the uplink only when the host routes the peer that way, for example a peer on the uplink's own subnet. Replies to guest connections still reach the guests.

The operator sets up the uplink interface itself, outside engsys. It can be a separate network interface or a VLAN subinterface, so tagging happens in the hypervisor or in the host's network configuration. The isolated network must provide:

- an IPv4 gateway with internet access, and isolation from other networks at its router;
- a DNS resolver that guests may use, listed in `ENGSYS_VM_DNS_RESOLVERS`.

The host must:

- give the uplink a static IPv4 address on that network, and no default route;
- keep its own traffic off the uplink: no router advertisements and no DNS servers from that interface. The inet table drops the host's own traffic on the uplink, so `load` refuses an uplink that carries a default route of the host, IPv4 or IPv6. This stops an operator from naming the host's main interface by mistake and cutting the host off;
- when it runs systemd-networkd, keep routing that networkd did not make. By default networkd removes such rules and routes when it restarts, for example during `netplan apply` or a package update. Then guests lose the internet and the controller stops VMs until `load` runs again. Add a file in `/etc/systemd/networkd.conf.d/` with these lines. `load` and the installer refuse the uplink until both are set, and while any line in the networkd settings sets either one otherwise, even in a file that a later one overrides. They also refuse a setting that is continued onto another line with a backslash:

  ```ini
  [Network]
  ManageForeignRoutingPolicyRules=no
  ManageForeignRoutes=no
  ```

Strict reverse path filtering on the uplink works. For a reply to a guest, the kernel checks the source against the routing rule for traffic from the bridge, which selects the uplink's table.

The check compares the uplink with the settings: the interface exists, is up, has carrier and an IPv4 address, and is not a port of a bridge, which would carry guest frames past the inet table; the gateway is on one of the uplink's subnets, and the kernel reaches it directly on the uplink; the uplink carries no default route of the host, in any routing table or on any path of a multipath route; systemd-networkd, if it runs or is starting, keeps routing it did not make, and an unreadable networkd state counts as a problem; no other service's rule looks up table 4774; the routing rule and the table's default route match, and the table holds no other route; the kernel's own route lookup for a guest's packet to the internet picks the uplink and its gateway, so an earlier rule from another service cannot take guest traffic elsewhere without notice. The lookup uses one guest address and one public destination, so a rule that selects only other slots or other destinations can still go unnoticed. `load` runs these interface, gateway, default route, networkd and table checks before it changes anything, and the installer runs them before it drains the pool, so a broken uplink stops the install while the old pool still runs. Without an uplink, the check reports routing that an earlier uplink left behind, and `load` removes it. On drift, the controller stops VMs as it does for the tables. A host whose own firewall blocks the uplink, such as a rule in `DOCKER-USER` that drops traffic from it, must let replies to the bridge through, because that firewall runs alongside the inet table.

## Pressure governor

The governor decides how many units of work each named pool may run. Only the `vm` pool is enabled now, through `ENGSYS_PRESSURE_POOLS=vm`. Host runner jobs keep their own memory limits and the static `ENGSYS_RUNNER_SLOTS` queue. Because the signals cover the whole host, VMs yield to pressure from any source, including host jobs.

### Signals

Every `ENGSYS_PRESSURE_SAMPLE_SEC` seconds, the governor reads:

- **Memory pressure:** `some` from `/proc/pressure/memory`. This is the share of time in which at least one task waited for memory, averaged over the kernel's 10-, 60-, and 300-second windows.
- **Swap-in rate:** the change in `pswpin` from `/proc/vmstat`, averaged over the pool's high window.
- **Available memory:** `MemAvailable` from `/proc/meminfo`.

[Pressure stall information](https://docs.kernel.org/accounting/psi.html)

### Ladder

Each pool has a current limit. It ranges from the pool's floor, `ENGSYS_PRESSURE_<POOL>_FLOOR`, to the pool's maximum. The maximum for `vm` is `ENGSYS_VM_MAX`.

| Condition | Test | Effect |
| --- | --- | --- |
| High | The swap-in rate over `HIGH_WINDOW` is at least `SWAPIN_PAGES_PER_SEC`, or `some` over `HIGH_WINDOW` is at least `HIGH_PCT` while `MemAvailable` is below `LOW_AVAILABLE_MIB` | After High holds for `DOWN_HOLD_SEC`, lower the limit by one. Step down again only after the running count has fallen to the limit and `DRAIN_HOLD_SEC` has passed since then. |
| Resume | `some` over `CALM_WINDOW` is at most `RESUME_PCT`, and the swap-in rate over `CALM_WINDOW` is below its threshold | After Resume holds for `RESUME_HOLD_SEC`, raise the limit by one, up to one below the maximum. |
| All clear | `some` over `CALM_WINDOW` is at most `CLEAR_PCT`, and the swap-in rate over `CALM_WINDOW` is below its threshold | After All clear holds for `CLEAR_HOLD_SEC`, raise the limit to the maximum. This takes one step at a time and restarts the hold after each step. |

Every name in the table is the pool's setting `ENGSYS_PRESSURE_<POOL>_<NAME>`. When none of the three conditions holds, the pool is Holding: the limit stays where it is and any hold timer restarts.

The system-wide pressure figure also counts stalls inside a unit that reaches its own memory limit, such as one host job at its `MemoryHigh`. The `MemAvailable` test keeps such a stall from shrinking the VM pool while the host still has memory to spare. Running VMs' resident memory already lowers `MemAvailable`, so set `LOW_AVAILABLE_MIB` no higher than total memory minus the full VM pool. The controller enforces that. Swap-in always counts, because it shows that the host as a whole is short of memory. A lower limit never stops running work. When the running count is above the limit, the pool starts nothing new until enough jobs finish. With a maximum of two VMs:

- pressure stops one VM slot after its job finishes;
- continued pressure stops the second;
- a Resume period allows one VM again;
- an All clear period allows two.

If the ladder steps down within `REPEAT_WINDOW_SEC` after a step up, the governor doubles the Resume and All clear hold times for that pool. Each hold stays at or below `HOLD_MAX_SEC`. The hold times return to their configured values after a full repeat window passes without a step down.

When the governor cannot read a signal, it lowers every pool's limit to that pool's floor, keeps running work, and reports the error. The governor keeps each pool's limit and hold multiplier in a root-owned state file. On restart it resumes from that state, clamped to the pool's current floor and maximum, so a restart neither skips a backoff nor resets an escalated hold. With no state file, as on first install, a pool starts at its maximum.

### Admission checks

A VM start needs all of the following:

1. the `vm` pool's running count is below its current limit;
2. `MemAvailable` covers the new VM's memory and overhead, plus the not-yet-used memory and overhead of running VMs, plus `ENGSYS_VM_HOST_RESERVE_MIB`;
3. free space on the filesystem of the overlays (the `slots` folder next to the image, or the image's folder before the first start) covers the new VM's maximum disk, plus the growth still possible in running VMs' overlays, plus `ENGSYS_FREE_BYTES`.

A VM's not-yet-used memory is its configured size minus the resident memory of its QEMU process.

### Publishing limits

The governor runs as `engsys-pressure.service`. After each sample it writes every pool's limit and the Unix time to `/run/engsys-pressure/limits.json`, for example `{"generated": 1767000000, "limits": {"vm": 1}}`. The admission code for each pool reads that file and applies its own running count. Admission fails closed: it starts nothing when the file is missing, unreadable, or older than three sample intervals. The governor counts running work itself, so it can tell when a pool has drained. For `vm`, it counts the active `engsys-vm-slot<N>.service` units. If it cannot count a pool's work, it treats that like a signal error and lowers the pool to its floor.

The hold timers use a monotonic clock, so a change to the system time does not move the ladder. A root-only state file under `/var/lib/engsys-pressure` keeps each pool's limit, hold multiplier, and step counters. The governor writes it with `fsync` when it changes. An escalated multiplier stays in force for a full repeat window after a restart. The times of the last steps are not saved. After a restart, the first step down waits only for `DOWN_HOLD_SEC`, which backs off sooner rather than later, and a step down does not count as following a step up from before the restart. If the state file is unusable, the governor logs the problem and starts every pool at its floor. It rejects unknown `ENGSYS_PRESSURE_*` keys, so a misspelled setting cannot fall back to its default unnoticed. [Install the governor](operations.md#install-the-pressure-governor)

### Adding host jobs later

The governor offers one check to its callers, "may pool P start one more unit?", plus start and finish notices. Each pool has its own ladder settings and state. The signal sampling is shared. To add host jobs later:

1. add `host` to `ENGSYS_PRESSURE_POOLS`;
2. set the `ENGSYS_PRESSURE_HOST_*` settings, with a floor of at least one so host work cannot stop entirely;
3. have the host admission broker ask the governor before it grants a slot, with `ENGSYS_RUNNER_SLOTS` as the pool's maximum.

A host job waits inside its job-start hook, so a long backoff counts against that job's `timeout-minutes`. Choose the host pool's hold times with that in mind.

## Configuration and reload

All limits, thresholds, windows, and hold times come from [deployment configuration](configuration.md#vm-runners-and-pressure). None are built in. The controller validates them on start and on `systemctl reload`. Validation requires:

- `CLEAR_PCT < RESUME_PCT < HIGH_PCT`;
- `0 ≤ FLOOR ≤` the pool's maximum;
- every hold time is positive and no greater than `HOLD_MAX_SEC`;
- `HIGH_WINDOW` and `CALM_WINDOW` are each 10, 60, or 300;
- `LOW_AVAILABLE_MIB` is at most total memory minus `ENGSYS_VM_MAX` × `ENGSYS_VM_MEMORY_MIB`;
- `ENGSYS_VM_MAX` × `ENGSYS_VM_MEMORY_MIB` + `ENGSYS_VM_HOST_RESERVE_MIB` fits within the host's total memory;
- `ENGSYS_VM_SUBNET` does not overlap a host route or a private range;
- `ENGSYS_VM_UPLINK` and `ENGSYS_VM_UPLINK_GATEWAY` are set together, the uplink is an interface name outside the VM bridge, and the gateway is a unicast IPv4 address outside `ENGSYS_VM_SUBNET`;
- the 16 slot UIDs from `ENGSYS_VM_UID_BASE` belong to the accounts `engsys-vm-slot<N>`, and no other account belongs to `ENGSYS_VM_GROUP`, as a primary or supplementary group;
- `/dev/kvm` gives `ENGSYS_VM_GROUP` read and write access and others none;
- `ENGSYS_VM_IMAGE` is an absolute path outside home directories.

The controller warns, without rejecting the settings, when the VM total plus `ENGSYS_RUNNER_SLOTS` × `ENGSYS_MEMORY_MAX_BYTES` exceeds total memory. The installer refuses to enable VMs when `/dev/kvm` is missing.

The controller refuses settings whose VMs at full memory, plus the host reserve, do not fit in the host's total memory, and settings whose VMs at their largest overlay, plus `ENGSYS_FREE_BYTES`, do not fit in the filesystem that holds the overlays, the `slots` folder next to the image. Admission counts every VM at those sizes, so such a pool could never start its last VMs. A reload with invalid settings keeps the last valid settings and reports the error. A valid reload applies to the next start decision and leaves running VMs alone: each VM keeps the memory, disk, idle time, and lifetime it started with. A reload that changes `ENGSYS_VM_HOST_ID` is refused while the controller has any VM record, including one still being registered or torn down, because the controller could no longer find those registrations. A reload that drops an organization is refused while a VM record or a registration that GitHub refused to remove still belongs to it. Adding an organization takes effect on reload. If a reload lowers a pool's maximum below its current limit, the limit drops to the new maximum. Raising the maximum lets the ladder climb with its normal holds.

## Routing

| Job | Runner |
| --- | --- |
| Linux jobs that execute the repository's code, on any event | VM pool label |
| Data checks that only read files with trusted tools from the default branch | Host pool label, in a group that allows only the reviewed workflows |
| Every job of a pull request from a fork | GitHub-hosted runners |
| Windows and macOS jobs | GitHub-hosted runners |

Give the VM pool its own organization runner group. Allow public repositories on it, select only the enrolled repositories, and allow all of their workflows. The VM is the boundary, and pull request runs use `refs/pull/N/merge` refs that a default-branch workflow restriction would not match. The host pool's group stays restricted to the reviewed workflow on the protected default branch. A pull request that changes its `runs-on` to the host label therefore cannot get a host runner. Set the fork-approval policy on public repositories to **Require approval for all external contributors**, so that the VM pool does not run fork code before a maintainer approves it. An approved run starts on the VM pool with no further check, so approve only after reading the pull request's workflow and build changes. [Fork workflow approval](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/approve-runs-from-forks)

## Metrics

Add these series to the metrics collector. Names ending in `_total` are counters. The rest are gauges. The `pool` label takes configured pool names only.

| Metric | Meaning |
| --- | --- |
| `engsys_pressure_limit{pool}`, `engsys_pressure_max{pool}`, `engsys_pressure_running{pool}` | The ladder's current limit, its configured maximum, and the running count |
| `engsys_pressure_state{pool,state}` | `1` for the current condition: `high`, `holding`, `resume`, `clear`, or `error` |
| `engsys_pressure_steps_total{pool,direction}` | Ladder steps down and up |
| `engsys_pressure_signal_error` | `1` while a signal cannot be read |
| `engsys_pressure_memory_some_ratio{window}`, `engsys_pressure_swapin_pages_per_second{window}`, `engsys_pressure_memory_available_bytes` | The signals at the last sample, for calibration |
| `engsys_vm_demand`, `engsys_vm_oldest_demand_timestamp_seconds` | Queued VM jobs and the oldest queue time |
| `engsys_vm_starts_total{outcome}`, `engsys_vm_deferrals_total{reason}` | VM starts by outcome (`started`, `image`, `register`, `boot`), and starts deferred by `limit`, `memory`, `disk`, `signal`, `reconcile`, `network`, `stopping`, or `draining` |
| `engsys_vm_image_age_seconds` | Age of the base image in use |
| `engsys_vm_running`, `engsys_vm_busy`, `engsys_vm_draining` | VMs booting or running, VMs that have taken a job, and `1` while the controller drains for a restart. While it drains, it starts no VM. It lets idle VMs wait for a job until their idle limit, because GitHub could assign one a job just as the controller stopped it. Use `engsys_vm_busy` with the queue metrics to size the pool. |
| `engsys_vm_teardowns_total{reason}`, `engsys_vm_deaths_total{result}`, `engsys_vm_poll_errors_total` | Teardowns by reason (`exited`, `idle`, `lifetime`, `finished`, `boot`, `cancelled`, `unregistered`, `network`, `stopped`, `retry`); VMs that ended abnormally, by systemd result such as `oom-kill`; and failed controller passes |

Alert on:

- VM demand older than the operator's recovery window;
- a pool limit held at its floor for longer than `HOLD_MAX_SEC`;
- signal errors;
- a stale image.

The controller, the network unit, and every VM's console write to the `engsys-vm` journal namespace, which the installer bounds by size and age. Read it with `journalctl --namespace=engsys-vm`. A guest's own logs, including container logs, live on its overlay, which `ENGSYS_VM_DISK_GIB` caps, and are deleted with the VM. [Rotate all logs](operations.md#rotate-all-logs)

## Open question · hosted fallback during long backoff

During a long backoff, VM jobs stay queued and the pull request's checks stay pending. They fail only at GitHub's 24-hour queue limit. For the first release, the operator can route the VM label to GitHub-hosted runners by changing the repository's routing variable. Decide later whether the hosted routing job should fall back on its own, for example when the oldest VM demand passes a configured age. That would need a status signal that the routing job can read without access to the host.

## Implementation sequence

1. Build the governor and its metrics. Run it on the host in observe-only mode, before any VM controller is installed, and use the results to calibrate the default thresholds against real workloads.
2. Check that `/dev/kvm` works on the host, including nested virtualization when the host is itself a guest. Build and verify the base image. Start one VM by hand under the VM unit. Check boot, free page reporting, teardown, and the network policy from inside and outside the guest.
3. Add the controller with just-in-time registration against a private test repository. Exercise cancellation, idle timeout, lifetime cap, controller restart, reconciliation, and a forced backoff.
4. Shadow a public repository's Linux jobs, pull request and default-branch, on the VM pool next to their current runs. Compare outcomes and wall-clock time before you change any required check.
