# ladops/test_iptables.py — stdlib unittest, no pytest.
#
# The two-rule fixture is real shape, not invented — modeled line for
# line on `ip netns exec ns-uplink-voda-avm nft -j list ruleset`
# captured from the router: two MASQUERADE rules in the same table+
# chain, same action, differing only in `src`, both matching `-o
# ens18.1280`. The TCP dport rule has no real counterpart captured
# (every real rule is a bare MASQUERADE on src+oif) — it's synthetic,
# built to nft's documented JSON shape, to exercise the proto-from-
# sport/dport-match inference path at all.

from __future__ import annotations

import importlib
import json
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

mod = importlib.import_module("ladops.iptables")

FAKE_RULESET = {
    "nftables": [
        {"metainfo": {"version": "1.1.6", "json_schema_version": 1}},
        {"table": {"family": "ip", "name": "nat", "handle": 2}},
        {
            "chain": {
                "family": "ip",
                "table": "nat",
                "name": "POSTROUTING",
                "handle": 1,
                "type": "nat",
                "hook": "postrouting",
                "prio": 100,
                "policy": "accept",
            }
        },
        {
            "rule": {
                "family": "ip",
                "table": "nat",
                "chain": "POSTROUTING",
                "handle": 4,
                "expr": [
                    {
                        "match": {
                            "op": "==",
                            "left": {"payload": {"protocol": "ip", "field": "saddr"}},
                            "right": {"prefix": {"addr": "10.99.0.64", "len": 28}},
                        }
                    },
                    {
                        "match": {
                            "op": "==",
                            "left": {"meta": {"key": "oifname"}},
                            "right": "ens18.1280",
                        }
                    },
                    {"counter": {"packets": 1555, "bytes": 275684}},
                    {"xt": {"type": "target", "name": "MASQUERADE"}},
                ],
            }
        },
        {
            "rule": {
                "family": "ip",
                "table": "nat",
                "chain": "POSTROUTING",
                "handle": 5,
                "expr": [
                    {
                        "match": {
                            "op": "==",
                            "left": {"payload": {"protocol": "ip", "field": "saddr"}},
                            "right": {"prefix": {"addr": "10.99.0.96", "len": 28}},
                        }
                    },
                    {
                        "match": {
                            "op": "==",
                            "left": {"meta": {"key": "oifname"}},
                            "right": "ens18.1280",
                        }
                    },
                    {"counter": {"packets": 1081, "bytes": 189248}},
                    {"xt": {"type": "target", "name": "MASQUERADE"}},
                ],
            }
        },
        {"table": {"family": "ip6", "name": "nat", "handle": 3}},
        {
            "chain": {
                "family": "ip6",
                "table": "nat",
                "name": "POSTROUTING",
                "handle": 1,
                "type": "nat",
                "hook": "postrouting",
                "prio": 100,
                "policy": "accept",
            }
        },
        {
            "rule": {
                "family": "ip6",
                "table": "nat",
                "chain": "POSTROUTING",
                "handle": 2,
                "expr": [
                    {
                        "match": {
                            "op": "==",
                            "left": {"payload": {"protocol": "ip6", "field": "saddr"}},
                            "right": {"prefix": {"addr": "fd00:192:168:128::", "len": 64}},
                        }
                    },
                    {
                        "match": {
                            "op": "==",
                            "left": {"meta": {"key": "oifname"}},
                            "right": "ens18.1280",
                        }
                    },
                    {"counter": {"packets": 831726, "bytes": 0}},
                    {"xt": {"type": "target", "name": "MASQUERADE"}},
                ],
            }
        },
        # synthetic — no real rule like this was captured, exercises
        # dport-implies-proto inference (nft's own documented shape)
        {
            "rule": {
                "family": "ip",
                "table": "filter",
                "chain": "INPUT",
                "handle": 99,
                "expr": [
                    {
                        "match": {
                            "op": "==",
                            "left": {"payload": {"protocol": "tcp", "field": "dport"}},
                            "right": 22,
                        }
                    },
                    {"accept": None},
                ],
            }
        },
        # a non-ip/ip6 family table, confirms it's skipped rather than
        # crashing or producing a bogus fwrule kind
        {"table": {"family": "bridge", "name": "filter", "handle": 9}},
        {
            "rule": {
                "family": "bridge",
                "table": "filter",
                "chain": "FORWARD",
                "handle": 50,
                "expr": [{"accept": None}],
            }
        },
    ]
}


def _fake_run(argv: list[str], netns: str | None) -> mock.Mock:
    assert argv == ["nft", "-j", "list", "ruleset"]
    return mock.Mock(stdout=json.dumps(FAKE_RULESET))


class ListRulesTest(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(mod, "run_in_netns", side_effect=_fake_run)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.rules = mod.list_rules(None)

    def test_only_ip_and_ip6_families_are_returned(self) -> None:
        self.assertEqual(len(self.rules), 4)
        self.assertTrue(all(r["family"] in ("ip", "ip6") for r in self.rules))

    def test_oif_and_src_are_captured_as_separate_fields(self) -> None:
        matches = [r for r in self.rules if r["action"] == "MASQUERADE" and r["family"] == "ip"]
        self.assertEqual(len(matches), 2)
        srcs = {r["fields"]["src"] for r in matches}
        self.assertEqual(srcs, {"10.99.0.64/28", "10.99.0.96/28"})
        self.assertTrue(all(r["fields"]["oif"] == "ens18.1280" for r in matches))

    def test_unmatched_dimensions_are_omitted_from_fields(self) -> None:
        rule = next(r for r in self.rules if r["fields"].get("src") == "10.99.0.64/28")
        for dimension in ("proto", "dst", "sport", "dport", "iif"):
            self.assertNotIn(dimension, rule["fields"])

    def test_order_is_zero_padded_and_per_table_chain(self) -> None:
        orders = sorted(
            r["order"] for r in self.rules if r["action"] == "MASQUERADE" and r["family"] == "ip"
        )
        self.assertEqual(orders, ["000", "001"])

    def test_dport_match_infers_proto_and_native_verdict_is_captured(self) -> None:
        rule = next(r for r in self.rules if r["action"] == "ACCEPT")
        self.assertEqual(rule["fields"]["dport"], "22")
        self.assertEqual(rule["fields"]["proto"], "tcp")

    def test_netns_is_passed_through_to_run(self) -> None:
        with mock.patch.object(mod, "run_in_netns", side_effect=_fake_run) as run:
            mod.list_rules("ns-uplink-voda-avm")
        run.assert_called_once_with(["nft", "-j", "list", "ruleset"], "ns-uplink-voda-avm")


if __name__ == "__main__":
    unittest.main()


# Captured 2026-11-26 in a throwaway netns: the same security-group rules
# (a stateful accept, tcp 22 and 8000-8100 from 10.0.0.0/8 to 10.1.2.3, a
# drop of all but 10.9.0.0/16, an icmp reject, a udp 53 drop in ip6
# forward, masq out of wan0 in both families, a default drop) written by
# each style — iptables-nft on Ubuntu 26.04, nft on Ubuntu 26.04 and Rocky 10.
_TESTDATA = Path(__file__).parent / "testdata"


def _captured(name: str) -> list[dict[str, Any]]:
    text = (_TESTDATA / f"nft-ruleset-{name}.json").read_text()
    done = types.SimpleNamespace(stdout=text)
    with mock.patch.object(mod, "run_in_netns", return_value=done):
        rules: list[dict[str, Any]] = mod.list_rules("ofcap")
    return rules


def _by_chain(rules: list[dict[str, Any]]) -> list[tuple[str, str, dict[str, str], str]]:
    return [(r["family"], r["chain"], r["fields"], r["action"]) for r in rules]


class CapturedRulesetTest(unittest.TestCase):
    def test_iptables_nft(self) -> None:
        self.assertEqual(
            _by_chain(_captured("ubuntu-26.04-iptables-nft")),
            [
                # -m conntrack stays an xt match in nft's JSON: its name only
                ("ip", "INPUT", {"xt": "conntrack"}, "ACCEPT"),
                (
                    "ip",
                    "INPUT",
                    {"src": "10.0.0.0/8", "dst": "10.1.2.3", "dport": "22", "proto": "tcp"},
                    "ACCEPT",
                ),
                (
                    "ip",
                    "INPUT",
                    {"src": "10.0.0.0/8", "dst": "10.1.2.3", "dport": "8000-8100", "proto": "tcp"},
                    "ACCEPT",
                ),
                ("ip", "INPUT", {"srcNot": "10.9.0.0/16"}, "DROP"),
                ("ip", "INPUT", {"proto": "icmp"}, "REJECT"),
                ("ip", "INPUT", {}, "DROP"),
                ("ip6", "FORWARD", {"src": "fd00::/8", "dport": "53", "proto": "udp"}, "DROP"),
                ("ip6", "INPUT", {}, "DROP"),
                ("ip", "POSTROUTING", {"oif": "wan0"}, "MASQUERADE"),
                ("ip6", "POSTROUTING", {"oif": "wan0"}, "MASQUERADE"),
            ],
        )

    def test_nft_reads_alike_on_both_distros(self) -> None:
        for name in ("ubuntu-26.04-nft", "rocky-10-nft"):
            rules = _captured(name)
            self.assertEqual(
                _by_chain(rules),
                [
                    ("ip", "input", {"ctstate": "established,related"}, "ACCEPT"),
                    (
                        "ip",
                        "input",
                        {"src": "10.0.0.0/8", "dst": "10.1.2.3", "dport": "22", "proto": "tcp"},
                        "ACCEPT",
                    ),
                    (
                        "ip",
                        "input",
                        {
                            "src": "10.0.0.0/8",
                            "dst": "10.1.2.3",
                            "dport": "8000-8100",
                            "proto": "tcp",
                        },
                        "ACCEPT",
                    ),
                    ("ip", "input", {"srcNot": "10.9.0.0/16"}, "DROP"),
                    ("ip", "input", {"proto": "icmp"}, "REJECT"),
                    ("ip", "input", {}, "DROP"),
                    ("ip", "postrouting", {"oif": "wan0"}, "MASQUERADE"),
                    ("ip6", "forward", {"src": "fd00::/8", "dport": "53", "proto": "udp"}, "DROP"),
                    ("ip6", "postrouting", {"oif": "wan0"}, "MASQUERADE"),
                    ("ip6", "input", {}, "DROP"),
                ],
                name,
            )
            self.assertTrue(all(str(r["comment"]).startswith("ovn-fabric:") for r in rules))


class LegacySaveTest(unittest.TestCase):
    """iptables-legacy-save, captured 2026-11-26 on Ubuntu 26.04 (the same
    rules, written with iptables-legacy; nft saw none of them)."""

    def _parsed(self, family: str, name: str) -> list[dict[str, Any]]:
        text = (_TESTDATA / f"iptables-legacy-save-ubuntu-26.04-{name}.txt").read_text()
        rules: list[dict[str, Any]] = mod.parse_legacy_save(text, family)
        return rules

    def test_the_same_vocabulary_as_nft(self) -> None:
        self.assertEqual(
            [
                (r["table"], r["chain"], r["fields"], r["action"], r["target"])
                for r in self._parsed("ip", "ipv4")
            ],
            [
                ("nat", "POSTROUTING", {"oif": "wan0"}, "MASQUERADE", None),
                ("filter", "INPUT", {"ctstate": "established,related"}, "ACCEPT", None),
                (
                    "filter",
                    "INPUT",
                    {"src": "10.0.0.0/8", "dst": "10.1.2.3", "proto": "tcp", "dport": "22"},
                    "ACCEPT",
                    None,
                ),
                (
                    "filter",
                    "INPUT",
                    {"src": "10.0.0.0/8", "dst": "10.1.2.3", "proto": "tcp", "dport": "8000-8100"},
                    "ACCEPT",
                    None,
                ),
                ("filter", "INPUT", {"src": "10.0.0.0/8"}, "JUMP", "ovnf-47d9f3083964"),
                ("filter", "INPUT", {"proto": "icmp"}, "REJECT", None),
                ("filter", "INPUT", {}, "DROP", None),
                ("filter", "ovnf-47d9f3083964", {"src": "10.9.0.0/16"}, "RETURN", None),
                ("filter", "ovnf-47d9f3083964", {"src": "10.8.0.0/16"}, "RETURN", None),
                ("filter", "ovnf-47d9f3083964", {}, "DROP", None),
            ],
        )

    def test_ipv6_and_the_arguments_it_is_deleted_by(self) -> None:
        rules = self._parsed("ip6", "ipv6")
        forward = next(r for r in rules if r["chain"] == "FORWARD")
        self.assertEqual(
            forward["fields"], {"src": "fd00::/8", "dst": "fd5f::1", "proto": "udp", "dport": "53"}
        )
        self.assertEqual(
            forward["legacyArgs"],
            [
                "-s",
                "fd00::/8",
                "-d",
                "fd5f::1/128",
                "-p",
                "udp",
                "-m",
                "udp",
                "--dport",
                "53",
                "-j",
                "DROP",
            ],
        )
        self.assertIsNone(forward["nftHandle"])

    def test_negations_and_an_unknown_match(self) -> None:
        rule_line = (
            "-A FORWARD ! -s 10.9.0.0/16 ! -s 10.8.0.0/16 ! -o docker0"
            " -m addrtype --dst-type LOCAL -j DOCKER"
        )
        text = f"*filter\n{rule_line}\nCOMMIT\n"
        (rule,) = mod.parse_legacy_save(text, "ip")
        self.assertEqual(
            rule["fields"],
            {"srcNot": "10.9.0.0/16,10.8.0.0/16", "oifNot": "docker0", "xt": "addrtype"},
        )
        self.assertEqual((rule["action"], rule["target"]), ("JUMP", "DOCKER"))

    def test_no_legacy_tables_means_no_legacy_save(self) -> None:
        done = types.SimpleNamespace(stdout="")
        with (
            mock.patch.object(mod.shutil, "which", return_value="/usr/sbin/iptables-legacy-save"),
            mock.patch.object(mod, "run_in_netns", return_value=done) as run,
        ):
            self.assertEqual(mod.list_legacy_rules("ns"), [])
        script = run.call_args_list[0].args[0][-1]
        self.assertEqual(
            script,
            '[ -n "$(cat /proc/net/ip_tables_names 2>/dev/null)" ]'
            " && exec iptables-legacy-save || true",
        )
