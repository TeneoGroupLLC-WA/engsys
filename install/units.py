"""Render native runner units and an equivalent transient service sandbox."""

from pathlib import Path

from engsys.host_config import HostSettings

from .firewall import NON_PUBLIC_V4, NON_PUBLIC_V6
from .loopback import TEST_ADDRESS

LOOPBACK_ADDRESSES = f"127.0.0.1 ::1 {TEST_ADDRESS}"
LOOPBACK_NAMESPACES = "user net"
LOOPBACK_DROP_IN = (
    "[Service]\nRestrictNamespaces=\n"
    f"RestrictNamespaces={LOOPBACK_NAMESPACES}\n"
    f"IPAddressAllow={LOOPBACK_ADDRESSES}\n"
)
# Earlier engsys releases wrote these drop-ins; publishing replaces them.
PREVIOUS_LOOPBACK_DROP_INS = (
    "[Service]\nRestrictNamespaces=\nRestrictNamespaces=user net\nIPAddressAllow=127.0.0.1 ::1\n",
)


def mount_unit(mount: Path) -> str:
    return str(mount).strip("/").replace("-", r"\x2d").replace("/", "-") + ".mount"


def sandbox(
    spec: HostSettings, data: Path, writable: str, *, private_loopback: bool = False
) -> tuple[str, ...]:
    namespaces = LOOPBACK_NAMESPACES if private_loopback else "yes"
    allowed = f"{spec.dns} {LOOPBACK_ADDRESSES}" if private_loopback else spec.dns
    return (
        f"User={spec.user}",
        f"Group={spec.group}",
        f"WorkingDirectory={spec.home}",
        f"Environment=PATH={data}:/usr/local/bin:/usr/bin:/bin",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        "PrivateIPC=yes",
        "TemporaryFileSystem=/dev/shm:rw,nosuid,nodev,noexec,mode=1777",
        "ProtectProc=invisible",
        "ProcSubset=pid",
        "ProtectSystem=strict",
        f"ReadWritePaths={writable}",
        "InaccessiblePaths=-/run/docker.sock -/run/containerd -/run/podman",
        "NoNewPrivileges=yes",
        "RestrictSUIDSGID=yes",
        "CapabilityBoundingSet=",
        "PrivateDevices=yes",
        "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes",
        "ProtectKernelLogs=yes",
        "ProtectControlGroups=yes",
        "ProtectClock=yes",
        "ProtectHostname=yes",
        "LockPersonality=yes",
        "RestrictRealtime=yes",
        f"RestrictNamespaces={namespaces}",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        "SystemCallArchitectures=native",
        f"IPAddressAllow={allowed}",
        "IPAddressDeny=" + " ".join((*NON_PUBLIC_V4, *NON_PUBLIC_V6, *spec.denied_networks)),
        "UMask=0077",
        f"MemoryHigh={spec.memory_high}",
        f"MemoryMax={spec.memory_max}",
        "TasksMax=256",
    )


def program(data: Path, action: str) -> str:
    return f"/usr/bin/python3 -I {data}/runtime.py {action} {data}/runtime.json"


def files(spec: HostSettings, data: Path) -> dict[str, str]:
    home = spec.home
    unit = spec.unit
    mib = (spec.log_bytes + (1 << 20) - 1) >> 20
    size = spec.log_bytes * (spec.log_backups + 1)
    writable = " ".join(str(home / name) for name in ("_work", "_diag", "_temp"))
    runtime = "\n".join(sandbox(spec, data, writable))
    mount = mount_unit(spec.mount)
    return {
        f"{unit}.service": f"""[Unit]
Description=engsys GitHub Actions runner
RequiresMountsFor={spec.mount}
BindsTo={mount}
ConditionPathExists={data}/registered
Requires={unit}-egress.service {unit}-watch.timer
After=network-online.target {mount} {unit}-egress.service {unit}-watch.timer
Wants=network-online.target

[Service]
Type=exec
{runtime}
ExecStartPre=+{program(data, "verify")}
ExecStart={home}/bin/runsvc.sh
Environment=HOME={home}/_work/_home
Environment=TMPDIR={home}/_temp
Environment=ACTIONS_RUNNER_HOOK_JOB_STARTED={data}/reserve.sh
Environment=RUNNER_LOGSIZE={mib}
Environment=WORKER_LOGSIZE={mib}
Environment=RUNNER_LOGRETENTION={spec.days}
Environment=WORKER_LOGRETENTION={spec.days}
LogNamespace={spec.journal_namespace}
Restart=on-failure
RestartSec=10s
KillMode=mixed
TimeoutStopSec=90s

[Install]
WantedBy=multi-user.target
""",
        f"{unit}-egress.service": f"""[Unit]
Description=engsys runner network policy
RequiresMountsFor={spec.mount}
After=nftables.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart={program(data, "policy")}
""",
        f"{unit}-watch.service": f"""[Unit]
Description=Verify engsys runner mount, identity and network policy
After={unit}-egress.service

[Service]
Type=oneshot
ExecStart={program(data, "watch")}
""",
        f"{unit}-watch.timer": """[Unit]
Description=Check engsys runner network policy

[Timer]
OnActiveSec=15s
OnUnitInactiveSec=15s
AccuracySec=1s
""",
        "reserve.sh": f"#!/bin/sh\nexec {program(data, 'reserve')}\n",
        "retention.conf": (
            f"[Journal]\nSystemMaxUse={size}\nRuntimeMaxUse={size}\n"
            f"MaxRetentionSec={spec.days}day\n"
        ),
    }
