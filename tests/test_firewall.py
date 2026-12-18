import json
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from install import firewall


def test_policy_filters_only_the_pilot_bridge_and_drops_before_public_allow():
    rules = firewall.policies(
        "example",
        "br-example",
        "10.50.0.10",
        "10.50.0.1",
        "ens0",
        ("10.0.0.0/8", "203.0.113.0/24"),
    )
    header = [
        "*filter",
        ":eg-example-input - [0:0]",
        ":eg-example-forward - [0:0]",
        "-F eg-example-input",
        "-F eg-example-forward",
    ]
    incoming = "-A eg-example-input -i br-example"
    out = "-A eg-example-forward -i br-example"
    back = "-A eg-example-forward -o br-example"
    assert rules == (
        "\n".join(
            [
                *header,
                f"{incoming} -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN",
                f"{incoming} -p udp --sport 68 --dport 67 -j RETURN",
                f"{incoming} -d 10.50.0.1 -p udp --dport 53 -j RETURN",
                f"{incoming} -d 10.50.0.1 -p tcp --dport 53 -j RETURN",
                f"{incoming} -j DROP",
                f"{out} ! -s 10.50.0.10 -j DROP",
                f"{out} -d 10.0.0.0/8 -j DROP",
                f"{out} -d 203.0.113.0/24 -j DROP",
                f"{out} -o ens0 -p tcp -m multiport --dports 80,443 -j RETURN",
                f"{out} -j DROP",
                f"{back} -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN",
                f"{back} -j DROP",
                "COMMIT",
                "",
            ]
        ),
        "\n".join(
            [*header, f"{incoming} -j DROP", f"{out} -j DROP", f"{back} -j DROP", "COMMIT", ""]
        ),
    )


@pytest.mark.parametrize("count", [0, 1, 2])
@pytest.mark.parametrize("binary,test", [("iptables", False), ("ip6tables", True)])
def test_restore_preserves_host_rules_and_places_one_guard_first(monkeypatch, count, binary, test):
    calls = []
    path = f"/usr/sbin/{binary}-legacy"

    def current(argv, **kw):
        builtin = argv[-1]
        assert argv == (path, "--wait", "5", "-S", builtin)
        assert kw == {"text": True}
        guard = f"-A {builtin} -j eg-example-{builtin.lower()}\n" * count
        return f"-P {builtin} ACCEPT\n-A {builtin} -j LIBVIRT_INP\n{guard}"

    monkeypatch.setattr(subprocess, "check_output", current)
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: calls.append((argv, kw)))
    firewall.apply_rules(binary, "example", "*filter\nCOMMIT\n", test=test)
    expected = ["*filter"]
    for chain in ("INPUT", "FORWARD"):
        target = f"eg-example-{chain.lower()}"
        expected.extend([f"-D {chain} -j {target}"] * count)
        expected.append(f"-I {chain} 1 -j {target}")
    assert calls == [
        (
            (path + "-restore", "--wait", "5", "--noflush", *(("--test",) if test else ())),
            {"input": "\n".join([*expected, "COMMIT", ""]), "text": True, "check": True},
        )
    ]


def test_rejects_trailing_firewall_commands(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: pytest.fail("modified table"))
    with pytest.raises(ValueError, match="must end at COMMIT"):
        firewall.apply_rules("iptables", "example", "*filter\nCOMMIT\n-A INPUT", test=False)


@pytest.fixture
def installed_policy(tmp_path, monkeypatch):
    monkeypatch.setattr(firewall, "POLICY_DIRECTORY", tmp_path)
    path = tmp_path / "example.firewall.json"
    path.write_text(json.dumps(["v4", "v6"]))
    actual = Path.lstat
    properties = {"st_uid": 0, "st_mode": stat.S_IFREG | 0o644}
    hook = firewall.hook_path("example")
    hook_info = SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o755)

    def metadata(item):
        if item == path:
            return SimpleNamespace(**properties)
        if item == hook:
            return hook_info
        return actual(item)

    monkeypatch.setattr(Path, "lstat", metadata)
    return path, properties, hook_info


@pytest.mark.parametrize("event", ["prepare", "reconnect", "validate"])
def test_libvirt_hook_applies_only_the_matching_guest_policy(installed_policy, monkeypatch, event):
    calls = []
    monkeypatch.setattr(firewall, "apply_rules", lambda *args, test: calls.append((*args, test)))
    hook = Path("/etc/libvirt/hooks/qemu.d/50-engsys-example")
    assert firewall.dispatch(hook, ["other", event, "begin", "-"]) == 0
    assert firewall.dispatch(hook, ["example", "stopped", "end", "-"]) == 0
    assert not calls
    assert firewall.hook_path("example") == hook
    assert firewall.dispatch(hook, ["example", event, "begin", "-"]) == 0
    assert calls == [
        ("iptables", "example", "v4", event == "validate"),
        ("ip6tables", "example", "v6", event == "validate"),
    ]


@pytest.mark.parametrize(
    "attributes",
    [
        {"st_uid": 1000},
        {"st_mode": stat.S_IFREG | 0o664},
        {"st_mode": stat.S_IFREG | 0o646},
        {"st_mode": stat.S_IFLNK | 0o644},
    ],
)
def test_untrusted_policy_aborts_guest_start(installed_policy, monkeypatch, attributes, capsys):
    _, info, _ = installed_policy
    info.update(attributes)
    monkeypatch.setattr(firewall, "apply_rules", lambda *args: pytest.fail("unsafe policy applied"))
    assert firewall.dispatch(firewall.hook_path("example"), ["example", "prepare", "begin"]) == 1
    assert "root-owned regular file" in capsys.readouterr().err


def test_missing_or_failed_ipv6_filter_aborts_guest_start(installed_policy, monkeypatch, capsys):
    path, _, _ = installed_policy
    hook = firewall.hook_path("example")
    event = ["example", "prepare", "begin"]

    def apply(binary, name, rules, *, test):
        if binary == "ip6tables":
            raise subprocess.CalledProcessError(4, binary)

    monkeypatch.setattr(firewall, "apply_rules", apply)
    assert firewall.dispatch(hook, event) == 1
    assert "ip6tables" in capsys.readouterr().err
    path.unlink()
    assert firewall.dispatch(hook, event) == 1
    assert "No such file" in capsys.readouterr().err


@pytest.mark.parametrize(
    "attrs",
    [
        {"st_uid": 1000},
        {"st_mode": stat.S_IFREG | 0o644},
        {"st_mode": stat.S_IFREG | 0o775},
        {"st_mode": stat.S_IFLNK | 0o755},
    ],
)
def test_untrusted_hook_aborts_before_loading_a_policy(
    installed_policy, monkeypatch, attrs, capsys
):
    _, _, hook_info = installed_policy
    vars(hook_info).update(attrs)
    monkeypatch.setattr(firewall, "apply_rules", lambda *args, **kw: pytest.fail("unsafe hook"))
    hook = firewall.hook_path("example")
    assert firewall.dispatch(hook, ["example", "validate", "begin"]) == 1
    assert "root-owned executable regular file" in capsys.readouterr().err
