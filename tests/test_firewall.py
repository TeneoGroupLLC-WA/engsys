import pytest

from install.firewall import policy


def test_policy_scopes_the_default_deny_to_one_uid_and_resolver():
    rules = policy(
        "engsys_example", 261, "127.0.0.53", ("10.42.0.0/16", "2001:db8:abcd::/48")
    ).splitlines()
    assert rules[:8] == [
        "destroy table inet engsys_example",
        "table inet engsys_example {",
        "    chain output {",
        "        type filter hook output priority 10; policy accept;",
        "        meta skuid 261 jump runner",
        "    }",
        "    chain runner {",
        "        ip daddr 127.0.0.53 tcp dport 53 accept",
    ]
    assert rules[8:11] == [
        "        ip daddr 127.0.0.53 udp dport 53 accept",
        "        fib daddr type local drop",
        '        oifname "lo" drop',
    ]
    assert "        ip daddr 10.42.0.0/16 drop" in rules
    assert "        ip6 daddr 2001:db8:abcd::/48 drop" in rules
    for prefix in ("2001::/32", "2002::/16"):
        assert rules.index(f"        ip6 daddr {prefix} drop") < rules.index(
            "        tcp dport { 80, 443 } accept"
        )
    assert rules[-5:] == [
        "        ip6 daddr != 2000::/3 drop",
        "        tcp dport { 80, 443 } accept",
        "        drop",
        "    }",
        "}",
    ]


def test_ipv6_dns_exception_is_scoped_to_its_ip_and_port():
    rules = policy("engsys_example", 262, "fd00::53", ())
    assert "ip6 daddr fd00::53 tcp dport 53 accept" in rules
    assert "ip6 daddr fd00::53 udp dport 53 accept" in rules
    assert "ip6 daddr != 2000::/3 drop" in rules


@pytest.mark.parametrize(
    ("table", "uid"), [("unreserved", 261), ("engsys_test", 0), ("engsys_test", 2**32 - 1)]
)
def test_policy_refuses_invalid_identity_or_table(table, uid):
    with pytest.raises(ValueError, match="numeric UID"):
        policy(table, uid, "127.0.0.53", ())
