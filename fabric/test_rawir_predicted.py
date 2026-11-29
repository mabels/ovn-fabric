from __future__ import annotations

import importlib
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from protocol import generated as pt
from protocol import raw_generated as raw
from protocol.hydrate import hydrate_as

from . import observed
from .desired import StepState, rawir, step_state
from .emit.firewall import WRITERS, FirewallWriter
from .primitives.host import HostPrimitive

collect = importlib.import_module("raw_reconciler.collect")

TESTDATA = Path(__file__).parent.parent / "ladops" / "testdata"
NS = "ofcap"


def _live(fixture: str) -> dict[str, dict[str, Any]]:
    """A captured ruleset (ladops/testdata) as the runtime's live RawIR."""
    text = (TESTDATA / f"nft-ruleset-{fixture}.json").read_text()
    done = types.SimpleNamespace(stdout=text)
    with (
        mock.patch("ladops.iptables.run_in_netns", return_value=done),
        mock.patch("ladops.iptables.shutil.which", return_value=None),
    ):
        nodes = collect._iptables_nodes([(NS, NS, None)])
    return _live_of(nodes)


def _live_of(nodes: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    live: dict[str, dict[str, Any]] = {}
    for n in nodes:
        collected = {"id": n["id"], "kind": n["kind"], **n["collection"]}
        node = hydrate_as(
            raw.IptablesRuleCollection,
            {**collected, "owner": "ovn-fabric", "host": "h", "time": "t"},
        )
        plain = observed._plain(node)  # as the runtime sees it (fabric/observed.py)
        for key in ("host", "time"):
            plain.pop(key)
        live[plain["id"]] = plain
    return live


def _captured_rules(writer: FirewallWriter, excluded: bool = True) -> list[Any]:
    """The rules the captures were made with (ladops/test_iptables.py)."""
    netns = HostPrimitive("h").netns(NS)
    rules = [
        writer.stateful_accept(netns, "ipv4", "input"),
        writer.filter(
            netns,
            "ipv4",
            "input",
            "allow",
            sources=["10.0.0.0/8"],
            destinations=["10.1.2.3/32"],
            protocol="tcp",
            ports=[(22, 22), (8000, 8100)],
        ),
        writer.filter(netns, "ipv4", "input", "reject", protocol="icmp"),
        writer.filter(
            netns, "ipv6", "forward", "deny", sources=["fd00::/8"], protocol="udp", ports=[(53, 53)]
        ),
        writer.default(netns, "input", "deny"),
    ]
    if excluded:
        rules.append(writer.filter(netns, "ipv4", "input", "deny", exclude_sources=["10.9.0.0/16"]))
    return rules


class PredictedTest(unittest.TestCase):
    def test_nft_rules_are_there_as_predicted(self) -> None:
        for fixture in ("ubuntu-26.04-nft", "rocky-10-nft"):
            live = _live(fixture)
            for rule in _captured_rules(WRITERS[pt.FirewallStyle.nft]):
                with self.subTest(fixture=fixture, rule=rule.key):
                    self.assertEqual(step_state(rule, live), (StepState.present, {}))

    def test_iptables_rules_are_there_as_predicted(self) -> None:
        # Captured before excluded sources had a chain of their own.
        live = _live("ubuntu-26.04-iptables-nft")
        for rule in _captured_rules(WRITERS[pt.FirewallStyle.iptables_nft], excluded=False):
            with self.subTest(rule=rule.key):
                self.assertEqual(step_state(rule, live), (StepState.present, {}))

    def test_iptables_legacy_rules_are_there_as_predicted(self) -> None:
        texts = {
            name: (TESTDATA / f"iptables-legacy-save-ubuntu-26.04-{name}.txt").read_text()
            for name in ("ipv4", "ipv6")
        }

        def run(argv: list[str], netns: str | None) -> Any:
            if argv[0] == "nft":  # nft sees none of them
                return types.SimpleNamespace(stdout='{"nftables": []}')
            name = "ipv6" if "ip6tables" in argv[-1] else "ipv4"
            return types.SimpleNamespace(stdout=texts[name])

        with (
            mock.patch("ladops.iptables.run_in_netns", side_effect=run),
            mock.patch("ladops.iptables.shutil.which", return_value="/usr/sbin/x"),
        ):
            live = _live_of(collect._iptables_nodes([(NS, NS, None)]))
        netns = HostPrimitive("h").netns(NS)
        writer = WRITERS[pt.FirewallStyle.iptables_legacy]
        # As captured (ladops/test_iptables.py LegacySaveTest).
        rules: list[Any] = [
            writer.stateful_accept(netns, "ipv4", "input"),
            writer.filter(
                netns,
                "ipv4",
                "input",
                "allow",
                sources=["10.0.0.0/8"],
                destinations=["10.1.2.3/32"],
                protocol="tcp",
                ports=[(22, 22), (8000, 8100)],
            ),
            writer.filter(
                netns,
                "ipv4",
                "input",
                "deny",
                sources=["10.0.0.0/8"],
                exclude_sources=["10.9.0.0/16", "10.8.0.0/16"],
            ),
            writer.filter(netns, "ipv4", "input", "reject", protocol="icmp"),
            writer.filter(
                netns,
                "ipv6",
                "forward",
                "deny",
                sources=["fd00::/8"],
                destinations=["fd5f::1"],
                protocol="udp",
                ports=[(53, 53)],
            ),
            writer.masq(netns, "ipv4", "wan0"),
            writer.masq(netns, "ipv6", "wan0"),
            writer.default(netns, "input", "deny"),
        ]
        for rule in rules:
            with self.subTest(rule=rule.key):
                self.assertEqual(step_state(rule, live), (StepState.present, {}))

    def test_a_rule_not_there_is_missing(self) -> None:
        for style in (pt.FirewallStyle.nft, pt.FirewallStyle.iptables_nft):
            for rule in _captured_rules(WRITERS[style]):
                with self.subTest(style=style.value, rule=rule.key):
                    self.assertIs(step_state(rule, {})[0], StepState.missing)

    def test_excluded_sources_in_iptables_are_a_jump_and_a_chain(self) -> None:
        netns = HostPrimitive("h").netns(NS)
        rule = WRITERS[pt.FirewallStyle.iptables_nft].filter(
            netns,
            "ipv4",
            "forward",
            "deny",
            sources=["10.0.0.0/8"],
            exclude_sources=["10.9.0.0/16"],
        )
        chain = rule.exclude_chain  # type: ignore[attr-defined]
        self.assertEqual(
            sorted(rawir(rule)["added"]),
            [
                f"iptables:{NS}|ipv4|filter|FORWARD|src=10.0.0.0/8|JUMP",
                f"iptables:{NS}|ipv4|filter|{chain}|src=10.9.0.0/16|RETURN",
                f"iptables:{NS}|ipv4|filter|{chain}||DROP",
            ],
        )

    def test_excluded_sources_in_nft_are_one_field(self) -> None:
        netns = HostPrimitive("h").netns(NS)
        rule = WRITERS[pt.FirewallStyle.nft].filter(
            netns, "ipv4", "input", "deny", exclude_sources=["10.9.0.0/16", "10.8.0.0/16"]
        )
        (node_id,) = rawir(rule)["added"]
        self.assertEqual(
            node_id, f"iptables:{NS}|ipv4|ovn_fabric|input|srcNot=10.9.0.0/16,10.8.0.0/16|DROP"
        )


if __name__ == "__main__":
    unittest.main()
