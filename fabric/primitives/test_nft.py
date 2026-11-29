from __future__ import annotations

import importlib
import unittest
from typing import Any

from fabric.emit.firewall import WRITERS
from fabric.primitives.host import HostPrimitive
from fabric.primitives.net import (
    NftDefaultRule,
    NftFilterRule,
    NftMasqRule,
    NftStatefulAccept,
    nft_comment,
)
from protocol import generated as pt

collect = importlib.import_module("raw_reconciler.collect")

NS = "ns-router"
EXEC = ("ip", "netns", "exec", NS)


def _argv(rule: Any) -> list[tuple[str, ...]]:
    return [command.argv for command in rule.as_primitive().create_cmds]


class NftRuleTest(unittest.TestCase):
    def test_a_masq_makes_our_table_and_chain_then_the_rule(self) -> None:
        rule = NftMasqRule("h", NS, "ipv4", "wg0")
        comment = nft_comment(rule.key, 0)
        self.assertEqual(
            _argv(rule),
            [
                (*EXEC, "nft", "add", "table", "ip", "ovn_fabric"),
                (*EXEC, "nft", "add", "chain", "ip", "ovn_fabric", "postrouting", "{", "type")
                + ("nat", "hook", "postrouting", "priority", "srcnat", ";", "policy", "accept")
                + (";", "}"),
                (*EXEC, "nft", "add", "rule", "ip", "ovn_fabric", "postrouting")
                + ("oifname", '"wg0"', "masquerade", "comment", f'"{comment}"'),
            ],
        )
        (template,) = rule.as_primitive().nodes
        self.assertEqual(template.kind, "iptables.rule")
        self.assertEqual(template.fields["comment"], comment)

    def test_a_delete_finds_the_rule_by_its_comment(self) -> None:
        rule = NftMasqRule("h", NS, "ipv6", "wg0")
        (delete,) = rule.as_primitive().delete_cmds
        self.assertEqual(delete.argv[:6], (*EXEC, "sh", "-c"))
        script = delete.argv[6]
        self.assertIn("nft -a list chain ip6 ovn_fabric postrouting", script)
        self.assertIn(f'comment "{nft_comment(rule.key, 0)}" # handle', script)
        self.assertIn('nft delete rule ip6 ovn_fabric postrouting handle "$h"', script)

    def test_a_filter_rule_is_one_rule_per_source_destination_and_port(self) -> None:
        rule = NftFilterRule(
            "h",
            NS,
            "ipv4",
            "forward",
            "reject",
            sources=("10.1.0.0/16", "10.2.0.0/16"),
            exclude_sources=("10.1.2.0/24",),
            destinations=("10.9.9.9",),
            protocol="tcp",
            ports=((80, 80), (1000, 2000)),
        )
        statements = [line[2] for line in rule.lines()]
        self.assertEqual(len(statements), 4)
        self.assertEqual(
            statements[1],
            ("ip", "saddr", "10.1.0.0/16", "ip", "saddr", "!=", "10.1.2.0/24")
            + ("ip", "daddr", "10.9.9.9", "tcp", "dport", "1000-2000", "reject"),
        )
        comments = {nft_comment(rule.key, i) for i in range(4)}
        self.assertEqual(len(comments), 4)  # each rule named apart
        # The chain is made once, before its first rule.
        chains = [argv for argv in _argv(rule) if "chain" in argv]
        self.assertEqual(len(chains), 1)

    def test_a_protocol_without_ports_and_the_ipv6_family(self) -> None:
        rule = NftFilterRule("h", NS, "ipv6", "input", "allow", protocol="icmpv6")
        self.assertEqual(rule.lines(), [("ipv6", "input", ("meta", "l4proto", "icmpv6", "accept"))])

    def test_ports_need_tcp_or_udp(self) -> None:
        with self.assertRaisesRegex(ValueError, "ports require tcp/udp"):
            NftFilterRule("h", NS, "ipv4", "input", "allow", ports=((22, 22),))

    def test_a_default_is_the_last_word_for_both_families(self) -> None:
        rule = NftDefaultRule("h", NS, "forward", "deny")
        self.assertEqual(
            rule.lines(), [("ipv4", "forward", ("drop",)), ("ipv6", "forward", ("drop",))]
        )
        tables = [argv for argv in _argv(rule) if "table" in argv]
        self.assertEqual([argv[-2] for argv in tables], ["ip", "ip6"])

    def test_the_replies_of_accepted_connections(self) -> None:
        rule = NftStatefulAccept("h", NS, "ipv4", "forward")
        self.assertEqual(
            rule.lines(),
            [("ipv4", "forward", ("ct", "state", "established,related", "accept"))],
        )


class WritersTest(unittest.TestCase):
    def test_each_built_style_writes_the_same_vocabulary(self) -> None:
        netns = HostPrimitive("h").netns(NS)
        iptables = WRITERS[pt.FirewallStyle.iptables_nft].masq(netns, "ipv4", "wg0")
        nft = WRITERS[pt.FirewallStyle.nft].masq(netns, "ipv4", "wg0")
        self.assertEqual(type(iptables).__name__, "MasqRule")
        self.assertEqual(nft, NftMasqRule("h", NS, "ipv4", "wg0"))

    def test_a_rule_needs_a_named_netns(self) -> None:
        with self.assertRaisesRegex(ValueError, "named netns"):
            WRITERS[pt.FirewallStyle.nft].default(HostPrimitive("h").kernel, "input", "deny")


if __name__ == "__main__":
    unittest.main()
