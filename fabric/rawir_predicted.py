"""What the security-group rules do to RawIR, predicted from their fields
(ADR 0015 §3) — and verified on a real system by primate (ADR 0008), like
a learned footprint: a prediction that does not match what the collector
reads makes `primate learn` fail.

Why predicted and not learned: a filter rule is the cross product of its
sources, destinations and ports, and its family, direction, action and
protocol are each a choice — a shape per combination, where primate learns
one footprint per shape. The rule's fields are the reader's vocabulary
already (ladops/iptables.py), so the prediction is a direct mapping.

The spellings are the ones nft's JSON shows, for both styles (captured
2026-11-26, ladops/testdata): an address with its whole length is printed
without it, a network as `net/len`, a port range as `from-to`; iptables-nft
keeps `-m conntrack` an xt match (`xt: conntrack`), nft's own is
`ctstate: established,related`. iptables-legacy's rules are read from
iptables-legacy-save in the same spellings (`ctstate` readable there); the
arguments it saves them with (`legacyArgs`, how they are deleted) are
volatile.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import Any

from ip_address import IPAddress

from protocol import raw_generated as raw

from .primitives.net import (
    NFT_TABLE,
    DefaultRule,
    FilterRule,
    LegacyStatefulAccept,
    MasqRule,
    NftDefaultRule,
    NftFilterRule,
    NftStatefulAccept,
    StatefulAccept,
    nft_comment,
)

Footprint = dict[str, Any]

_FIELDS = [field.name for field in dataclasses.fields(raw.IptablesRuleFields)]
_ACTION = {"allow": "ACCEPT", "deny": "DROP", "reject": "REJECT"}
_IPTABLES_CHAIN = {"input": "INPUT", "output": "OUTPUT", "forward": "FORWARD"}


def _addr(value: str) -> str:
    """An address or network as nft prints it."""
    parsed = IPAddress.parse(value)
    if parsed is None:
        raise ValueError(f"not an address: {value!r}")
    full = 32 if parsed.is_ipv4() else 128
    if parsed.prefix.num == full:
        return str(parsed.to_s())
    return str(parsed.network().to_string())


def _port(first: int, last: int) -> str:
    return str(first) if first == last else f"{first}-{last}"


@dataclasses.dataclass(frozen=True)
class _Rule:
    family: str
    table: str
    chain: str
    fields: dict[str, str]
    action: str
    target: str | None = None
    comment: str | None = None


def _footprint(netns: str, rules: list[_Rule]) -> Footprint:
    """The nodes the collector makes of `rules` (raw_reconciler/collect.py
    names a rule by what it matches and does)."""
    added: dict[str, Any] = {}
    for rule in rules:
        matches = ",".join(f"{key}={value}" for key, value in sorted(rule.fields.items()))
        node_id = (
            f"iptables:{netns}|{rule.family}|{rule.table}|{rule.chain}|{matches}|{rule.action}"
        )
        added[node_id] = {
            "chain": rule.chain,
            "comment": rule.comment,
            "family": rule.family,
            "handle": "000",
            "id": node_id,
            "kind": "iptables.rule",
            "legacyArgs": None,
            "netnsRef": f"netns:{netns}",
            "nftHandle": None,
            "owner": "ovn-fabric",
            "rule": {
                "action": rule.action,
                "fields": {key: rule.fields.get(key) for key in _FIELDS},
                "target": rule.target,
            },
            "table": rule.table,
        }
    refs = {"ruleRefs": {"added": list(added), "removed": []}}
    return {"added": added, "changed": {f"netns:{netns}": refs}, "removed": []}


def _matches(
    family: str,
    source: str | None,
    destination: str | None,
    protocol: str | None,
    port: tuple[int, int] | None,
) -> dict[str, str]:
    fields: dict[str, str] = {}
    if source is not None:
        fields["src"] = _addr(source)
    if destination is not None:
        fields["dst"] = _addr(destination)
    if protocol is not None:
        fields["proto"] = protocol  # from the port's header, or matched on its own
    if port is not None:
        fields["dport"] = _port(*port)
    return fields


def _cross(
    rule: FilterRule | NftFilterRule,
) -> list[tuple[str | None, str | None, tuple[int, int] | None]]:
    return [
        (source, destination, port)
        for source in rule.sources or (None,)
        for destination in rule.destinations or (None,)
        for port in rule.ports or (None,)
    ]


def filter_rule(rule: FilterRule) -> Footprint:
    chain = _IPTABLES_CHAIN[rule.direction]
    own = rule.exclude_chain
    rules = []
    if own is not None:
        rules += [
            _Rule(rule.family, "filter", own, {"src": _addr(source)}, "RETURN")
            for source in rule.exclude_sources
        ]
        rules.append(_Rule(rule.family, "filter", own, {}, _ACTION[rule.action]))
    for source, destination, port in _cross(rule):
        fields = _matches(rule.family, source, destination, rule.protocol, port)
        if own is not None:
            rules.append(_Rule(rule.family, "filter", chain, fields, "JUMP", target=own))
        else:
            rules.append(_Rule(rule.family, "filter", chain, fields, _ACTION[rule.action]))
    return _footprint(rule.netns, rules)


def default_rule(rule: DefaultRule) -> Footprint:
    chain = _IPTABLES_CHAIN[rule.direction]
    return _footprint(
        rule.netns,
        [_Rule(family, "filter", chain, {}, _ACTION[rule.action]) for family in ("ipv4", "ipv6")],
    )


def stateful_accept(rule: StatefulAccept) -> Footprint:
    """iptables-nft: an xt match whose states nft's JSON does not show."""
    chain = _IPTABLES_CHAIN[rule.direction]
    fields = {"xt": "conntrack"}
    return _footprint(rule.netns, [_Rule(rule.family, "filter", chain, fields, "ACCEPT")])


def legacy_stateful_accept(rule: LegacyStatefulAccept) -> Footprint:
    """iptables-legacy-save shows the states."""
    chain = _IPTABLES_CHAIN[rule.direction]
    fields = {"ctstate": "established,related"}
    return _footprint(rule.netns, [_Rule(rule.family, "filter", chain, fields, "ACCEPT")])


def legacy_masq_rule(rule: MasqRule) -> Footprint:
    """MasqRule is learned; with iptables-legacy it is predicted."""
    fields = {"oif": rule.out_dev}
    return _footprint(rule.netns, [_Rule(rule.family, "nat", "POSTROUTING", fields, "MASQUERADE")])


def nft_filter_rule(rule: NftFilterRule) -> Footprint:
    rules = []
    for index, (source, destination, port) in enumerate(_cross(rule)):
        fields = _matches(rule.family, source, destination, rule.protocol, port)
        if rule.exclude_sources:
            fields["srcNot"] = ",".join(_addr(source) for source in rule.exclude_sources)
        rules.append(
            _Rule(
                rule.family,
                NFT_TABLE,
                rule.direction,
                fields,
                _ACTION[rule.action],
                comment=nft_comment(rule.key, index),
            )
        )
    return _footprint(rule.netns, rules)


def nft_default_rule(rule: NftDefaultRule) -> Footprint:
    return _footprint(
        rule.netns,
        [
            _Rule(
                family,
                NFT_TABLE,
                rule.direction,
                {},
                _ACTION[rule.action],
                comment=nft_comment(rule.key, index),
            )
            for index, family in enumerate(("ipv4", "ipv6"))
        ],
    )


def nft_stateful_accept(rule: NftStatefulAccept) -> Footprint:
    fields = {"ctstate": "established,related"}
    comment = nft_comment(rule.key, 0)
    return _footprint(
        rule.netns,
        [_Rule(rule.family, NFT_TABLE, rule.direction, fields, "ACCEPT", comment=comment)],
    )


# The primitive's class name -> its prediction.
PREDICTED: dict[str, Callable[[Any], Footprint]] = {
    "FilterRule": filter_rule,
    "DefaultRule": default_rule,
    "StatefulAccept": stateful_accept,
    "LegacyFilterRule": filter_rule,
    "LegacyDefaultRule": default_rule,
    "LegacyStatefulAccept": legacy_stateful_accept,
    "LegacyMasqRule": legacy_masq_rule,
    "NftFilterRule": nft_filter_rule,
    "NftDefaultRule": nft_default_rule,
    "NftStatefulAccept": nft_stateful_accept,
}
