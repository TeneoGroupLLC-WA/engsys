import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from install import vm_image_scan as scan

NOW = datetime(2027, 1, 8, 7, 8, 14, tzinfo=UTC)
UPDATED = "2027-01-01T07:08:14.143578721Z"
OS = {"Class": "os-pkgs", "Target": "/ (ubuntu 24.04)", "Packages": [{"Name": "openssl"}]}
FINDING = {
    "Severity": "HIGH",
    "VulnerabilityID": "CVE-0000-0001",
    "PkgName": "tar",
    "InstalledVersion": "7.5.22",
    "FixedVersion": "8.0.0",
}


def scanner(folder: Path, report: object, updated: str = UPDATED, status: int = 0) -> None:
    """A fake scanner that writes a report and data, and records its arguments."""
    (folder / "data.json").write_text(json.dumps({"UpdatedAt": updated}))
    (folder / "made.json").write_text(json.dumps(report))
    (folder / "trivy").write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {folder}/arguments\n"
        f"mkdir -p {folder}/cache/db\n"
        f"{shutil.which('cp')} {folder}/data.json {folder}/cache/db/metadata.json\n"
        f"{shutil.which('cp')} {folder}/made.json {folder}/report.json\n"
        f"exit {status}\n"
    )
    (folder / "trivy").chmod(0o755)


def test_a_clean_image_with_current_data_passes(tmp_path, capsys):
    scanner(tmp_path, {"Results": [OS, {"Class": "lang-pkgs", "Target": "a.json"}]})
    assert scan.main([str(tmp_path)], now=NOW, root="/guest") == 0
    assert capsys.readouterr().out == (
        "Image scan found no high or critical problem that has a fix.\n"
    )
    assert (tmp_path / "arguments").read_text().split("\n")[:-1] == [
        "rootfs",
        "--config",
        "",
        "--ignorefile",
        "",
        "--cache-dir",
        f"{tmp_path}/cache",
        "--scanners",
        "vuln",
        "--severity",
        "HIGH,CRITICAL",
        "--ignore-unfixed",
        "--list-all-pkgs",
        "--disable-telemetry",
        "--skip-version-check",
        "--no-progress",
        "--timeout",
        "30m",
        "--skip-dirs",
        str(tmp_path),
        "--format",
        "json",
        "--output",
        f"{tmp_path}/report.json",
        "/guest",
    ]


def test_a_problem_with_a_fix_blocks_and_is_named(tmp_path, capsys):
    node = {
        "Class": "lang-pkgs",
        "Target": "Node.js",
        "Vulnerabilities": [FINDING | {"PkgPath": "opt/tar/package.json"}],
    }
    scanner(tmp_path, {"Results": [OS | {"Vulnerabilities": [FINDING]}, node]})
    assert scan.main([str(tmp_path)], now=NOW) == 1
    line = "HIGH CVE-0000-0001 tar 7.5.22, fixed in 8.0.0: "
    assert capsys.readouterr().err == (
        f"{line}/ (ubuntu 24.04)\n{line}opt/tar/package.json\n"
        "Image scan found problems that have a fix: 2.\n"
    )
    assert (tmp_path / "arguments").read_text().endswith("\n/\n")


@pytest.mark.parametrize(
    ("report", "updated", "status", "message"),
    [
        ({"Results": [OS]}, UPDATED, 1, "CalledProcessError"),
        ({"Results": [OS]}, "2027-01-01T07:08:13Z", 0, "from 2027-01-01, which is too old"),
        ({"Results": [OS]}, "unknown", 0, "ValueError"),
        ({}, UPDATED, 0, "KeyError('Results')"),
        ({"Results": [OS | {"Packages": []}]}, UPDATED, 0, "no operating system packages"),
        ({"Results": [OS | {"Class": "lang-pkgs"}]}, UPDATED, 0, "no operating system packages"),
    ],
)
def test_a_scan_that_cannot_be_trusted_blocks(tmp_path, capsys, report, updated, status, message):
    scanner(tmp_path, report, updated, status)
    assert scan.main([str(tmp_path)], now=NOW) == 1
    printed = capsys.readouterr()
    assert printed.err.startswith("Image scan failed: ") and message in printed.err
    assert printed.out == ""


def test_a_missing_scanner_blocks(tmp_path, capsys):
    assert scan.main([str(tmp_path)]) == 1
    assert "FileNotFoundError" in capsys.readouterr().err
