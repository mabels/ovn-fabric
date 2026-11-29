"""The firewall writers (ADR 0015): the security-group rules a netns gets,
in the syntax of the host's firewall style — iptables or nft. Both take
the same vocabulary (the IR's: family, direction, action, …), so an
emitter does not know which one it writes with."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from fabric.lifecycle import CommandPrimitive
from fabric.primitives.host import NetnsPrimitive
from fabric.primitives.net import (
    LegacyDefaultRule,
    LegacyFilterRule,
    LegacyMasqRule,
    LegacyStatefulAccept,
    NftDefaultRule,
    NftFilterRule,
    NftMasqRule,
    NftStatefulAccept,
)
from protocol import generated as pt


class FirewallWriter(Protocol):
    """The rules of one style, built for a named netns."""

    def filter(
        self,
        netns: NetnsPrimitive,
        family: str,
        direction: str,
        action: str,
        *,
        sources: Sequence[str] = (),
        exclude_sources: Sequence[str] = (),
        destinations: Sequence[str] = (),
        protocol: str | None = None,
        ports: Sequence[tuple[int, int]] = (),
    ) -> CommandPrimitive: ...

    def masq(self, netns: NetnsPrimitive, family: str, out_dev: str) -> CommandPrimitive: ...

    def default(self, netns: NetnsPrimitive, direction: str, action: str) -> CommandPrimitive: ...

    def stateful_accept(
        self, netns: NetnsPrimitive, family: str, direction: str
    ) -> CommandPrimitive: ...


def _named(netns: NetnsPrimitive) -> str:
    if netns.name is None:
        raise ValueError("a firewall rule needs a named netns")
    return netns.name


class Iptables:
    """The iptables syntax: the netns' own builders (FilterRule, …)."""

    def filter(
        self,
        netns: NetnsPrimitive,
        family: str,
        direction: str,
        action: str,
        *,
        sources: Sequence[str] = (),
        exclude_sources: Sequence[str] = (),
        destinations: Sequence[str] = (),
        protocol: str | None = None,
        ports: Sequence[tuple[int, int]] = (),
    ) -> CommandPrimitive:
        return netns.add_filter(
            family,
            direction,
            action,
            sources=sources,
            exclude_sources=exclude_sources,
            destinations=destinations,
            protocol=protocol,
            ports=ports,
        )

    def masq(self, netns: NetnsPrimitive, family: str, out_dev: str) -> CommandPrimitive:
        return netns.add_masq(family, out_dev)

    def default(self, netns: NetnsPrimitive, direction: str, action: str) -> CommandPrimitive:
        return netns.add_default(direction, action)

    def stateful_accept(
        self, netns: NetnsPrimitive, family: str, direction: str
    ) -> CommandPrimitive:
        return netns.add_stateful_accept(family, direction)


class IptablesLegacy:
    """The iptables syntax, written with iptables-legacy (Legacy*)."""

    def filter(
        self,
        netns: NetnsPrimitive,
        family: str,
        direction: str,
        action: str,
        *,
        sources: Sequence[str] = (),
        exclude_sources: Sequence[str] = (),
        destinations: Sequence[str] = (),
        protocol: str | None = None,
        ports: Sequence[tuple[int, int]] = (),
    ) -> CommandPrimitive:
        return LegacyFilterRule(
            netns.host,
            _named(netns),
            family,
            direction,
            action,
            sources=tuple(sources),
            exclude_sources=tuple(exclude_sources),
            destinations=tuple(destinations),
            protocol=protocol,
            ports=tuple(ports),
        )

    def masq(self, netns: NetnsPrimitive, family: str, out_dev: str) -> CommandPrimitive:
        return LegacyMasqRule(netns.host, _named(netns), family, out_dev)

    def default(self, netns: NetnsPrimitive, direction: str, action: str) -> CommandPrimitive:
        return LegacyDefaultRule(netns.host, _named(netns), direction, action)

    def stateful_accept(
        self, netns: NetnsPrimitive, family: str, direction: str
    ) -> CommandPrimitive:
        return LegacyStatefulAccept(netns.host, _named(netns), family, direction)


class Nft:
    """The nft syntax: our own table per family (fabric/primitives/net.py)."""

    def filter(
        self,
        netns: NetnsPrimitive,
        family: str,
        direction: str,
        action: str,
        *,
        sources: Sequence[str] = (),
        exclude_sources: Sequence[str] = (),
        destinations: Sequence[str] = (),
        protocol: str | None = None,
        ports: Sequence[tuple[int, int]] = (),
    ) -> CommandPrimitive:
        return NftFilterRule(
            netns.host,
            _named(netns),
            family,
            direction,
            action,
            sources=tuple(sources),
            exclude_sources=tuple(exclude_sources),
            destinations=tuple(destinations),
            protocol=protocol,
            ports=tuple(ports),
        )

    def masq(self, netns: NetnsPrimitive, family: str, out_dev: str) -> CommandPrimitive:
        return NftMasqRule(netns.host, _named(netns), family, out_dev)

    def default(self, netns: NetnsPrimitive, direction: str, action: str) -> CommandPrimitive:
        return NftDefaultRule(netns.host, _named(netns), direction, action)

    def stateful_accept(
        self, netns: NetnsPrimitive, family: str, direction: str
    ) -> CommandPrimitive:
        return NftStatefulAccept(netns.host, _named(netns), family, direction)


# The writer of each style the runtime implements (fabric/hostos.py
# BUILT_FIREWALL_STYLES says which; the others are refused before this).
WRITERS: dict[pt.FirewallStyle, FirewallWriter] = {
    pt.FirewallStyle.iptables_legacy: IptablesLegacy(),
    pt.FirewallStyle.iptables_nft: Iptables(),
    pt.FirewallStyle.nft: Nft(),
}

DEFAULT = WRITERS[pt.FirewallStyle.iptables_nft]
