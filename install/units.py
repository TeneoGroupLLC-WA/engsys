"""Render native runner units and an equivalent transient service sandbox."""

from pathlib import Path

from engsys.host_config import HostSettings


def sandbox(spec: HostSettings, writable: str) -> tuple[str, ...]:
    return (
        f"User={spec.user}",
        f"Group={spec.group}",
        f"WorkingDirectory={spec.home}",
        "ProtectHome=yes",
        "PrivateTmp=yes",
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
        "RestrictNamespaces=yes",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        "SystemCallArchitectures=native",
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
    runtime = "\n".join(sandbox(spec, writable))
    return {
        f"{unit}.service": f"""[Unit]
Description=engsys GitHub Actions runner
RequiresMountsFor={spec.mount}
ConditionPathExists={data}/registered
Requires={unit}-egress.service {unit}-watch.timer
After=network-online.target {unit}-egress.service {unit}-watch.timer
Wants=network-online.target

[Service]
{runtime}
ExecStartPre=+{program(data, "verify")}
ExecStart={home}/bin/runsvc.sh
Environment=HOME={home}/_work/_home
Environment=TMPDIR={home}/_temp
Environment=PATH={data}:/usr/local/bin:/usr/bin:/bin
Environment=ACTIONS_RUNNER_HOOK_JOB_STARTED={data}/reserve.sh
Environment=RUNNER_LOGSIZE={mib}
Environment=WORKER_LOGSIZE={mib}
Environment=RUNNER_LOGRETENTION={spec.days}
Environment=WORKER_LOGRETENTION={spec.days}
LogNamespace={unit}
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
Description=Verify engsys runner network policy
After={unit}-egress.service

[Service]
Type=oneshot
ExecStart={program(data, "watch")}
""",
        f"{unit}-watch.timer": """[Unit]
Description=Check engsys runner network policy

[Timer]
OnActiveSec=15s
OnUnitActiveSec=15s
AccuracySec=1s
""",
        "reserve.sh": f"#!/bin/sh\nexec {program(data, 'reserve')}\n",
        "retention.conf": (
            f"[Journal]\nSystemMaxUse={size}\nRuntimeMaxUse={size}\n"
            f"MaxRetentionSec={spec.days}day\n"
        ),
    }
