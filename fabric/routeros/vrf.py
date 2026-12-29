"""The first RouterOS mapping (one VRF per kernel router), superseded by
flat.py and kept until that covers tunnels and containers.

Input: the desired-state IR (the `generate-ir` JSON envelope, a bare node
list, or hydrated protocol nodes). Output: a RouterOS v7 script that ADDS
configuration; it never removes, updates or reconciles anything, has no
ownership markers and is not idempotent. Review it before importing it on a
backed-up or clean device.

The projection assumes ONE RouterOS device represents the whole topology:

- OVN L2 segments (`ovn.ls` with physical/VLAN ports, plus host-only
  `bridge` nodes) become bridges; physical ports and VLAN subinterfaces are
  bridge ports; OVN logical-router ports become addresses on those bridges.
- Each kernel router becomes a VRF (`vrf-<router>`). Its tunnel/WAN
  interface, addresses and routes live in that VRF.
- WireGuard and ZeroTier tunnel apps become native RouterOS interfaces
  (ZeroTier's docker-app shortcut in the current IR is recognized by its
  state volume; the resulting RouterOS interface is `zerotierN`).
- Kernel `masq` security groups become srcnat masquerade rules.
- Default-egress choices from the OVN route graph become routing rules:
  local segment networks bypass to `main`, and each router's default-traffic
  sources are sent to the VRF of the kernel router they ultimately reach.

Container workloads (`kernel.app.container`) become part 3: a veth per
serviceRefs entry on the segment's bridge, envs, mounts, files, `/container add`.

Deliberately not projected yet: `kernel.app.service`, sidecars, image builds,
OVN ACL/NAT/filter rules, non-default OVN routes, tunnel backdoor routes,
IPv6 RA timers/ND (segment IPv6 addresses with RA configs get advertise=yes),
and docker-based VPNs other than ZeroTier (Tailscale/NetBird).

What has no RouterOS projection is skipped, never an error: each skip is a
warning, in the script's header and on the CLI's stderr.

Addresses are placed with `fabric.addresses.Addresses.resolve` — the same
deterministic answer `create` gives against an empty live view.

RouterOS creates a VRF's routing table only when the VRF is created and
rejects routes that reference it in the same script, so the output is split
into part 1 (interfaces, bridges, addresses, VRFs), part 2 (routes,
routing rules, NAT, DHCP) and part 3 (containers). Apply them in that order.

Usage:
    deno run -A src/cli.ts generate-ir topology.ts | python3 -m fabric.routeros.vrf
    python3 -m fabric.routeros.vrf ir.json --iface eth0=ether1 --iface eth1=ether2
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from ip_address import IPAddress

from protocol import generated as pt

from ..addresses import Addresses
from ..emit.service import _resolve_file_addrs
from .common import FILE_LIMIT as _FILE_LIMIT
from .common import cmt as _cmt
from .common import container_cmd as _container_cmd
from .common import ident as _ident
from .common import iface_map as _iface_map
from .common import nodes_from_json as _nodes_from_json
from .common import quote as _q
from .common import quote_text as _q_text
from .common import tok as _tok

# ── RouterOS token/string helpers ────────────────────────────────────────


def _split_list(value: str) -> list[str]:
    return [item for item in re.split(r"[,\s]+", value.strip()) if item]


def _normalize_prefix(value: str) -> str:
    parsed = IPAddress.parse(value)
    return parsed.to_string() if parsed is not None else value


def _normalize_prefixes(value: str) -> list[str]:
    out: list[str] = []
    for raw in _split_list(value):
        parsed = IPAddress.parse(raw)
        text = parsed.to_string() if parsed is not None else raw
        if text not in out:
            out.append(text)
    return out


def _is_v6(prefix: str) -> bool:
    return ":" in prefix


def _split_endpoint(endpoint: str) -> tuple[str, int] | None:
    at = endpoint.rfind(":")
    if at <= 0:
        return None
    host = endpoint[:at]
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        port = int(endpoint[at + 1 :])
    except ValueError:
        return None
    if port < 1 or port > 65535:
        return None
    return host, port


def _number(value: float) -> str:
    return f"{value:g}"


# ── removal ──────────────────────────────────────────────────────────────

# The menus the create script adds to, in the order they are emptied: what
# refers to something goes before it.
_REMOVE_ORDER = (
    "/container",
    "/container mounts",
    "/container envs",
    "/interface bridge port",
    "/interface veth",
    "/file",
    "/ip dhcp-client",
    "/ip firewall nat",
    "/ipv6 firewall nat",
    "/routing rule",
    "/ip route",
    "/ipv6 route",
    "/ip vrf",
    "/interface wireguard peers",
    "/ip address",
    "/ipv6 address",
    "/zerotier interface",
    "/interface wireguard",
    "/interface bridge",
    "/interface vlan",
)


# ── containers ───────────────────────────────────────────────────────────

# ── ZeroTier detection ───────────────────────────────────────────────────


@dataclass
class _ZeroTierSrc:
    network_id: str
    routes: list[str]
    groups: list[str]


def _group_names(refs: Sequence[pt.SecurityGroupRef] | None) -> list[str]:
    return [ref.name for ref in refs or []]


def _zerotier_docker(app: pt.DockerApp) -> _ZeroTierSrc | None:
    """Recognize the current tunnelRouterEndpoint ZeroTier docker app: its
    state volume names the ZeroTier network id (`networks.d/<id>.conf`)."""
    network_id: str | None = None
    for sf in app.stateFiles or []:
        match = re.search(r"/networks\.d/([0-9a-f]+)\.conf$", sf.path)
        if match is not None:
            network_id = match.group(1)
            break
    image = app.image
    dockerfile = app.build.dockerfile if app.build and app.build.dockerfile else ""
    if network_id is None or ("zerotier" not in image and "zerotier" not in dockerfile):
        return None
    routes = list(app.tunnel.routes) if app.tunnel is not None else []
    return _ZeroTierSrc(
        network_id=network_id,
        routes=routes,
        groups=_group_names(app.securityGroups),
    )


# ── the emitter ──────────────────────────────────────────────────────────


@dataclass
class _Segment:
    id: str
    bridge: str
    ifaces: list[pt.OvnLsIface]
    real: bool


@dataclass
class _Emitter:
    nodes: list[pt.Model]
    iface_map: Mapping[str, str]
    disk: str = "disk1"
    container_lines: list[str] = field(default_factory=list)
    removals: dict[str, dict[str, None]] = field(default_factory=dict)  # menu -> selectors
    kept_dirs: list[str] = field(default_factory=list)
    addrs: Addresses = field(init=False)
    warnings: set[str] = field(default_factory=set)
    vlan_lines: list[str] = field(default_factory=list)
    bridge_lines: list[str] = field(default_factory=list)
    segment_address_lines: list[str] = field(default_factory=list)
    uplink_lines: list[str] = field(default_factory=list)
    vrf_lines: list[str] = field(default_factory=list)
    route_lines: list[str] = field(default_factory=list)
    rule_lines: list[str] = field(default_factory=list)
    nat_lines: list[str] = field(default_factory=list)
    dhcp_lines: list[str] = field(default_factory=list)
    vlans: dict[str, tuple[str, int]] = field(default_factory=dict)
    port_owner: dict[str, str] = field(default_factory=dict)
    route_seen: set[tuple[str, str, str]] = field(default_factory=set)
    seg_by_ls: dict[str, _Segment] = field(default_factory=dict)
    internal_ls: list[str] = field(default_factory=list)
    local_nets: dict[str, bool] = field(default_factory=dict)  # network -> is_v4
    kernel_vrf_members: dict[str, str] = field(default_factory=dict)
    masq_targets: list[tuple[str, str]] = field(default_factory=list)
    zero_tier_index: int = 0
    lrp_nodes: list[pt.OvnLrpNode] = field(init=False)

    def __post_init__(self) -> None:
        self.addrs = Addresses.resolve(self.nodes)
        self.lrp_nodes = [node for node in self.nodes if isinstance(node, pt.OvnLrpNode)]

    def map_iface(self, name: str) -> str:
        return self.iface_map.get(name, name)

    def undo(self, menu: str, selector: str) -> None:
        """What the remove script deletes for an `add`: `menu`'s entries
        matching `selector`."""
        self.removals.setdefault(menu, {})[selector] = None

    def warn(self, message: str) -> None:
        self.warnings.add(message)

    # -- VLANs -----------------------------------------------------------

    def add_vlan(self, name: str, parent: str, vlan_id: int, where: str) -> str:
        existing = self.vlans.get(name)
        if existing is not None:
            if existing != (parent, vlan_id):
                self.warn(
                    f"VLAN interface {name} requested with different parents/ids "
                    f"({where}); keeping the first"
                )
            return name
        self.vlans[name] = (parent, vlan_id)
        self.vlan_lines.append(
            f"/interface vlan add name={_tok(name)} interface={_tok(parent)} "
            f"vlan-id={vlan_id} {_cmt('ovn-fabric: ' + where)}"
        )
        self.undo("/interface vlan", _cmt("ovn-fabric: " + where))
        return name

    def resolve_port(self, iface: pt.OvnLsIface | pt.KernelIface, where: str) -> str | None:
        if isinstance(iface, (pt.OvnLsIfacePhysical, pt.KernelIfacePhysical)):
            return self.map_iface(iface.name)
        if isinstance(iface, (pt.OvnLsIfaceVlan, pt.KernelIfaceVlan)):
            parent = iface.vlanParent
            if parent.kind != "physical":
                self.warn(f"{where}: a VLAN on a non-physical parent is not projected")
                return None
            parent_name = self.map_iface(parent.name)
            explicit = self.map_iface(iface.ifaceName) if iface.ifaceName is not None else None
            vlan_name = (
                explicit if explicit is not None else f"vlan{iface.vlanId}-{_ident(parent_name)}"
            )
            self.add_vlan(vlan_name, parent_name, iface.vlanId, where)
            return vlan_name
        self.warn(f"{where}: interface kind {iface.kind!r} is not projected")
        return None

    # -- L2 segments -----------------------------------------------------

    def emit_segments(self) -> None:
        segments: list[_Segment] = []
        # A segment a container sits on needs its bridge, ports or not.
        attached = {lrp.data.l2Segment for lrp in self.lrp_nodes if lrp.data.serviceRefs}
        for node in self.nodes:
            if isinstance(node, pt.OvnLsNode):
                ifaces = [entry.iface for entry in node.data.interfaces]
                bridge = _ident(ifaces[0].bridge) if ifaces else _ident(f"br-{node.key.name}")
                real = node.id in attached or any(
                    isinstance(iface, (pt.OvnLsIfacePhysical, pt.OvnLsIfaceVlan))
                    for iface in ifaces
                )
                seg = _Segment(id=node.id, bridge=bridge, ifaces=ifaces, real=real)
                if real:
                    segments.append(seg)
                    self.seg_by_ls[node.id] = seg
                else:
                    self.internal_ls.append(node.id)
            elif isinstance(node, pt.BridgeNode):
                segments.append(
                    _Segment(
                        id=node.id,
                        bridge=_ident(node.key.name),
                        ifaces=[entry.iface for entry in node.data.ports],
                        real=True,
                    )
                )
        segments.sort(key=lambda seg: seg.id)
        for seg in segments:
            self.undo("/interface bridge", _cmt("ovn-fabric: " + seg.id))
            self.bridge_lines.append(
                f"/interface bridge add name={_tok(seg.bridge)} " f"{_cmt('ovn-fabric: ' + seg.id)}"
            )
            for iface in seg.ifaces:
                port = self.resolve_port(iface, seg.id)
                if port is None:
                    continue
                previous = self.port_owner.get(port)
                if previous is not None:
                    if previous != seg.bridge:
                        self.warn(
                            f"interface {port} would join both {previous} and {seg.bridge}; "
                            f"skipped on {seg.bridge}"
                        )
                    continue
                self.port_owner[port] = seg.bridge
                self.undo("/interface bridge port", _cmt("ovn-fabric: " + seg.id))
                self.bridge_lines.append(
                    f"/interface bridge port add bridge={_tok(seg.bridge)} "
                    f"interface={_tok(port)} {_cmt('ovn-fabric: ' + seg.id)}"
                )

    def emit_segment_addresses(self) -> None:
        for node in sorted(self.lrp_nodes, key=lambda lrp: lrp.id):
            seg = self.seg_by_ls.get(node.data.l2Segment)
            if seg is None:
                continue
            ra = node.data.ipv6RaConfigs is not None
            for ip in node.data.addresses:
                for text in self.addrs.list([ip]):
                    parsed = IPAddress.parse(text)
                    if parsed is None:
                        self.warn(f"{ip.owner}: invalid address {text!r}")
                        continue
                    comment = _cmt("ovn-fabric: " + ip.owner)
                    self.undo("/ip address" if parsed.is_ipv4() else "/ipv6 address", comment)
                    if parsed.is_ipv4():
                        self.segment_address_lines.append(
                            f"/ip address add address={_tok(text)} interface={_tok(seg.bridge)} "
                            f"{comment}"
                        )
                    else:
                        advertise = "yes" if ra else "no"
                        self.segment_address_lines.append(
                            f"/ipv6 address add address={_tok(text)} "
                            f"interface={_tok(seg.bridge)} advertise={advertise} {comment}"
                        )
                    self.local_nets[parsed.network().to_string()] = parsed.is_ipv4()

    # -- kernel routers --------------------------------------------------

    def add_route(self, dst: str, gateway: str, vrf: str, comment: str) -> None:
        key = (vrf, dst, gateway)
        if key in self.route_seen:
            return
        self.route_seen.add(key)
        command = "/ipv6 route add" if _is_v6(dst) else "/ip route add"
        self.undo(command.removesuffix(" add"), _cmt("ovn-fabric: " + comment))
        self.route_lines.append(
            f"{command} dst-address={_tok(dst)} gateway={_tok(gateway)} "
            f"routing-table={_tok(vrf)} {_cmt('ovn-fabric: ' + comment)}"
        )

    def emit_wireguard(
        self, kernel_name: str, app: pt.WireguardApp, vrf: str, vrf_ifaces: set[str]
    ) -> None:
        wg = self.map_iface(app.ifaceName)
        vrf_ifaces.add(wg)
        config = app.config
        listen = (
            f" listen-port={_number(config.listenPort)}" if config.listenPort is not None else ""
        )
        self.uplink_lines.append(
            f"/interface wireguard add name={_tok(wg)} private-key={_q(config.privateKey)}"
            f"{listen} {_cmt('ovn-fabric: ' + kernel_name + ' wireguard')}"
        )
        self.undo("/interface wireguard", _cmt("ovn-fabric: " + kernel_name + " wireguard"))
        peer = config.peer
        endpoint = _split_endpoint(peer.endpoint)
        allowed = _normalize_prefixes(peer.allowedIps)
        args = [
            f"interface={_tok(wg)}",
            f"public-key={_q(peer.publicKey)}",
            f"allowed-address={_tok(','.join(allowed))}",
        ]
        if endpoint is not None:
            args.append(f"endpoint-address={_tok(endpoint[0])}")
            args.append(f"endpoint-port={endpoint[1]}")
        else:
            self.warn(f"kernel router {kernel_name}: invalid WireGuard endpoint {peer.endpoint!r}")
        if peer.persistentKeepalive is not None:
            args.append(f"persistent-keepalive={_number(peer.persistentKeepalive)}s")
        peer_comment = _cmt("ovn-fabric: " + kernel_name + " wireguard peer")
        self.uplink_lines.append(f"/interface wireguard peers add {' '.join(args)} {peer_comment}")
        self.undo("/interface wireguard peers", peer_comment)
        for raw in _split_list(config.address):
            parsed = IPAddress.parse(raw)
            if parsed is None:
                self.warn(f"kernel router {kernel_name}: invalid WireGuard address {raw!r}")
                continue
            text = parsed.to_string()
            address_comment = _cmt("ovn-fabric: " + kernel_name + " wireguard address")
            self.undo("/ip address" if parsed.is_ipv4() else "/ipv6 address", address_comment)
            if parsed.is_ipv4():
                self.uplink_lines.append(
                    f"/ip address add address={_tok(text)} interface={_tok(wg)} "
                    f"{address_comment}"
                )
            else:
                self.uplink_lines.append(
                    f"/ipv6 address add address={_tok(text)} interface={_tok(wg)} "
                    f"advertise=no {address_comment}"
                )
        for dst in allowed:
            self.add_route(dst, f"{wg}@{vrf}", vrf, f"{kernel_name} wireguard route")
        for group in _group_names(app.securityGroups):
            self.masq_targets.append((group, wg))

    def emit_kernel_routers(self) -> None:
        groups: dict[str, dict[pt.Side, pt.KernelRouterNode]] = {}
        for node in self.nodes:
            if not isinstance(node, pt.KernelRouterNode) or node.key.side is None:
                continue
            groups.setdefault(node.key.name, {})[node.key.side] = node

        for kernel_name in sorted(groups):
            sides = groups[kernel_name]
            left = sides.get(pt.Side.left)
            right = sides.get(pt.Side.right)
            apps: list[pt.KernelApp] = []
            if left is not None and left.data.apps:
                apps.extend(left.data.apps)
            if right is not None and right.data.apps:
                apps.extend(right.data.apps)
            vrf = f"vrf-{_ident(kernel_name)}"
            vrf_ifaces: set[str] = set()
            right_iface_names: list[str] = []
            right_ifaces = (right.data.ifaces if right is not None else None) or []
            for entry in right_ifaces:
                port = self.resolve_port(entry.iface, f"kernelrouter:{kernel_name}|side:right")
                if port is not None and port not in right_iface_names:
                    right_iface_names.append(port)

            is_tunnel = any(
                isinstance(app, (pt.WireguardApp, pt.ZerotierApp))
                or (isinstance(app, pt.DockerApp) and _zerotier_docker(app) is not None)
                for app in apps
            )

            right_ips = (right.data.ipaddrs if right is not None else None) or []
            if is_tunnel and right_ips:
                self.warn(
                    f"kernel router {kernel_name}: underlay addresses of a tunnel router "
                    "are not projected"
                )
            if left is not None and left.data.securityGroups:
                names = ", ".join(_group_names(left.data.securityGroups))
                self.warn(
                    f"kernel router {kernel_name}: left-side security groups not projected: "
                    f"{names}"
                )
            if not is_tunnel:
                for port in right_iface_names:
                    vrf_ifaces.add(port)
                if right_iface_names:
                    target = right_iface_names[0]
                    for ip in right_ips:
                        for text in self.addrs.list([ip]):
                            parsed = IPAddress.parse(text)
                            if parsed is None:
                                self.warn(f"{kernel_name}: invalid address {text!r}")
                                continue
                            comment = _cmt("ovn-fabric: " + kernel_name)
                            menu = "/ip address" if parsed.is_ipv4() else "/ipv6 address"
                            self.undo(menu, comment)
                            if parsed.is_ipv4():
                                self.uplink_lines.append(
                                    f"/ip address add address={_tok(text)} "
                                    f"interface={_tok(target)} {comment}"
                                )
                            else:
                                self.uplink_lines.append(
                                    f"/ipv6 address add address={_tok(text)} "
                                    f"interface={_tok(target)} advertise=no {comment}"
                                )
                elif right_ips:
                    self.warn(
                        f"kernel router {kernel_name}: no right-side physical/VLAN interface; "
                        "its WAN addresses are not projected"
                    )

            for app in apps:
                if isinstance(app, pt.WireguardApp):
                    self.emit_wireguard(kernel_name, app, vrf, vrf_ifaces)
                elif isinstance(app, (pt.ZerotierApp, pt.DockerApp)):
                    if isinstance(app, pt.ZerotierApp):
                        zt: _ZeroTierSrc | None = _ZeroTierSrc(
                            network_id=app.networkId,
                            routes=[_normalize_prefix(route.dst) for route in app.routes or []],
                            groups=_group_names(app.securityGroups),
                        )
                    else:
                        zt = _zerotier_docker(app)
                    if zt is None:
                        label = app.name if isinstance(app, pt.DockerApp) else "zerotier"
                        self.warn(
                            f"kernel router {kernel_name}: app {label!r} ({app.kind}) is not "
                            "projected (only WireGuard, ZeroTier and dhcp-client are)"
                        )
                        continue
                    self.zero_tier_index += 1
                    zt_name = f"zerotier{self.zero_tier_index}"
                    vrf_ifaces.add(zt_name)
                    self.undo("/zerotier interface", f"network={_tok(zt.network_id)}")
                    self.uplink_lines.append(
                        f"# ovn-fabric: {kernel_name} zerotier network {zt.network_id}"
                    )
                    self.uplink_lines.append("/zerotier/enable zt1")
                    self.uplink_lines.append(
                        f"/zerotier/interface/add network={_tok(zt.network_id)} instance=zt1"
                    )
                    for dst in zt.routes:
                        self.add_route(
                            dst, f"{zt_name}@{vrf}", vrf, f"{kernel_name} zerotier route"
                        )
                    for group in zt.groups:
                        self.masq_targets.append((group, zt_name))
                elif not isinstance(app, pt.DhcpClientApp):
                    self.warn(f"kernel router {kernel_name}: app {app!r} is not projected")
                else:
                    if not right_iface_names:
                        self.warn(
                            f"kernel router {kernel_name}: dhcp-client has no projected "
                            "right-side interface"
                        )
                        continue
                    self.undo(
                        "/ip dhcp-client", _cmt("ovn-fabric: " + kernel_name + " dhcp-client")
                    )
                    self.dhcp_lines.append(
                        f"/ip dhcp-client add interface={_tok(right_iface_names[0])} "
                        "use-peer-dns=no add-default-route=yes "
                        f"default-route-tables={_tok(vrf)} "
                        f"{_cmt('ovn-fabric: ' + kernel_name + ' dhcp-client')}"
                    )

            side_groups = (right.data.securityGroups if right is not None else None) or []
            for ref in side_groups:
                if not right_iface_names:
                    self.warn(
                        f"kernel router {kernel_name}: security group {ref.name!r} has no "
                        "projected right-side interface"
                    )
                else:
                    self.masq_targets.append((ref.name, right_iface_names[0]))

            members = sorted(vrf_ifaces)
            interfaces = (
                f" interfaces={','.join(_tok(member) for member in members)}" if members else ""
            )
            self.undo("/ip vrf", _cmt("ovn-fabric: kernel router " + kernel_name))
            self.vrf_lines.append(
                f"/ip vrf add name={_tok(vrf)}{interfaces} "
                f"{_cmt('ovn-fabric: kernel router ' + kernel_name)}"
            )
            if vrf_ifaces:
                self.kernel_vrf_members[kernel_name] = vrf

            right_routes = (right.data.routes if right is not None else None) or []
            if is_tunnel:
                if right_routes:
                    self.warn(
                        f"kernel router {kernel_name}: backdoor routes not projected — keep "
                        "the tunnel endpoint reachable through main"
                    )
            else:
                for route in right_routes:
                    if route.via is None:
                        self.warn(
                            f"kernel router {kernel_name}: route {route.dst} without a next hop "
                            "is not projected"
                        )
                        continue
                    via = self.addrs.ref(route.via)
                    self.add_route(
                        route.dst, f"{via}@{vrf}", vrf, f"{kernel_name} route {route.dst}"
                    )

    # -- masquerade ------------------------------------------------------

    def emit_masq(self) -> None:
        groups: dict[str, pt.SecurityGroupNode] = {}
        for node in self.nodes:
            if isinstance(node, pt.SecurityGroupNode):
                groups[node.key.name] = node
        referenced: set[str] = set()
        seen: set[tuple[str, str, str]] = set()
        for group_name, out_iface in sorted(self.masq_targets):
            referenced.add(group_name)
            group = groups.get(group_name)
            if group is None:
                self.warn(f'security group "{group_name}" not found in the IR')
                continue
            for rule in group.data.rules:
                if not isinstance(rule, pt.SecurityGroupRule2):
                    self.warn(f'security group "{group_name}": "{rule.kind}" rule not projected')
                    continue
                family = rule.family.value
                key = (family, out_iface, group_name)
                if key in seen:
                    continue
                seen.add(key)
                command = "/ipv6 firewall nat add" if family == "ipv6" else "/ip firewall nat add"
                comment = _cmt(f"ovn-fabric: {group_name} ({family})")
                self.undo(command.removesuffix(" add"), comment)
                self.nat_lines.append(
                    f"{command} chain=srcnat action=masquerade "
                    f"out-interface={_tok(out_iface)} {comment}"
                )
        for group_name in sorted(groups):
            if group_name in referenced:
                continue
            kinds = ", ".join(sorted({rule.kind for rule in groups[group_name].data.rules}))
            suffix = f" ({kinds})" if kinds else ""
            self.warn(
                f'security group "{group_name}" is not attached to a projected kernel '
                f"router{suffix}; skipped"
            )

    # -- default egress routing rules ------------------------------------

    def emit_egress_rules(self) -> None:
        routes: dict[tuple[str, str], str] = {}
        default_routes: list[tuple[str, str]] = []
        for node in self.nodes:
            if isinstance(node, (pt.Ipv4RouteNode, pt.Ipv6RouteNode)):
                key = (node.key.ovnrouter, node.key.prefix)
                if key in routes and routes[key] != node.data.nexthop.owner:
                    self.warn(
                        f"OVN router {key[0]}: several routes for {key[1]}; only one is projected"
                    )
                routes[key] = node.data.nexthop.owner
                if node.key.prefix in ("0.0.0.0/0", "::/0"):
                    default_routes.append((node.key.ovnrouter, node.key.prefix))
        default_routes.sort()

        def egress_of(router: str, prefix: str, seen: set[str]) -> tuple[str, str] | None:
            owner = routes.get((router, prefix))
            if owner is None:
                return None
            if owner.startswith("kernelrouter:"):
                kernel = owner.split(":", 1)[1].split("|", 1)[0]
                vrf = self.kernel_vrf_members.get(kernel)
                return None if vrf is None else (kernel, vrf)
            if owner.startswith("ovnrouter:"):
                nxt = owner.split(":", 1)[1].split("|", 1)[0]
                if nxt in seen:
                    return None
                seen.add(nxt)
                return egress_of(nxt, prefix, seen)
            return None

        source_vrf: dict[str, str] = {}
        egress_rules: list[str] = []
        for router, prefix in default_routes:
            want_v4 = prefix == "0.0.0.0/0"
            egress = egress_of(router, prefix, {router})
            if egress is None:
                self.warn(
                    f"OVN router {router}: default route {prefix} reaches no projected "
                    "kernel router; skipped"
                )
                continue
            kernel, vrf = egress
            sources: set[str] = set()
            for node in self.lrp_nodes:
                if node.key.ovnrouter != router or node.data.l2Segment not in self.seg_by_ls:
                    continue
                for ip in node.data.addresses:
                    for text in self.addrs.list([ip]):
                        parsed = IPAddress.parse(text)
                        if parsed is None or parsed.is_ipv4() != want_v4:
                            continue
                        sources.add(parsed.network().to_string())
            for source in sorted(sources):
                existing = source_vrf.get(source)
                if existing is not None:
                    if existing != vrf:
                        self.warn(
                            f"source network {source} maps to both {existing} and {vrf}; "
                            f"keeping {existing}"
                        )
                    continue
                source_vrf[source] = vrf
                comment = _cmt(f"ovn-fabric: {router} {prefix} via {kernel}")
                self.undo("/routing rule", comment)
                egress_rules.append(
                    f"/routing rule add src-address={_tok(source)} action=lookup "
                    f"table={_tok(vrf)} {comment}"
                )
        if not egress_rules:
            return
        self.undo("/routing rule", _cmt("ovn-fabric: local network stays in main"))
        for net in sorted(self.local_nets):
            self.rule_lines.append(
                f"/routing rule add dst-address={_tok(net)} "
                "action=lookup-only-in-table table=main "
                f"{_cmt('ovn-fabric: local network stays in main')}"
            )
        self.rule_lines.extend(egress_rules)

    # -- containers ------------------------------------------------------

    def emit_containers(self) -> None:
        """Each kernel.app.container: a veth per serviceRefs entry (the
        router port that references it), its env, mounts and files."""
        dirs: set[str] = set()
        files: list[str] = []
        bodies: list[str] = []
        starts: list[str] = []
        readers: list[tuple[str, str, str]] = []  # (container, host path, disk path)
        writers: list[str] = []  # host paths a projected container writes
        for node in sorted(self.nodes, key=lambda n: n.id):
            if not isinstance(node, pt.KernelAppContainerNode):
                continue
            name = _ident(node.key.name)
            data = node.data
            if data.build is not None:
                self.warn(f"container {name}: RouterOS cannot build its image; skipped")
                continue
            cmd = _container_cmd(data.cmd or [])
            if cmd is None:
                self.warn(f"container {name}: cmd cannot be written for RouterOS; skipped")
                continue
            try:
                contents = [
                    (
                        f,
                        _resolve_file_addrs(
                            "\n".join(f.content) if isinstance(f.content, list) else f.content,
                            self.addrs,
                        ),
                    )
                    for f in data.files or []
                ]
            except ValueError as exc:
                self.warn(f"container {name}: {exc}; skipped")
                continue
            if any(len(body.encode()) > _FILE_LIMIT for _f, body in contents):
                self.warn(f"container {name}: a file is over {_FILE_LIMIT} bytes; skipped")
                continue
            nics = sorted(
                (
                    (ref, self.seg_by_ls[lrp.data.l2Segment])
                    for lrp in self.lrp_nodes
                    if lrp.data.l2Segment in self.seg_by_ls
                    for ref in lrp.data.serviceRefs or []
                    if ref.service == node.id
                ),
                key=lambda nic: nic[0].name,
            )
            if not nics:
                self.warn(f"{node.id} is not projected: no network attachment")
                continue

            comment = _cmt("ovn-fabric: " + node.id)
            # A container has one default gateway per family: the lowest metric.
            gateways: dict[bool, tuple[float, str, str]] = {}
            for ref, _seg in nics:
                for route in ref.routes or []:
                    if route.dst not in ("0.0.0.0/0", "::/0"):
                        self.warn(f"container {name}: route {route.dst} is not projected")
                        continue
                    if route.via is None:
                        self.warn(
                            f"container {name}: route {route.dst} on {ref.name} has no next hop"
                        )
                        continue
                    v6 = _is_v6(route.dst)
                    metric = route.metric if route.metric is not None else 0
                    if v6 not in gateways or metric < gateways[v6][0]:
                        gateways[v6] = (metric, ref.name, self.addrs.ref(route.via))

            for ref, _seg in nics:
                for route in ref.routes or []:
                    v6 = _is_v6(route.dst)
                    default = route.dst in ("0.0.0.0/0", "::/0") and route.via is not None
                    if default and gateways[v6][1] != ref.name:
                        self.warn(
                            f"container {name}: default route {route.dst} on {ref.name} dropped "
                            f"(gateway is on {gateways[v6][1]}); no per-interface policy routing, "
                            "so replies may leave through the other interface"
                        )

            veths: list[str] = []
            for ref, seg in nics:
                veth = f"veth-{name}-{_ident(ref.name)}"
                veths.append(veth)
                self.undo("/interface veth", comment)
                self.undo("/interface bridge port", comment)
                args = [f"name={_tok(veth)}"]
                addresses = self.addrs.list(ref.ipaddrs)
                if addresses:
                    args.append(f"address={','.join(addresses)}")
                for v6, key in ((False, "gateway"), (True, "gateway6")):
                    if v6 in gateways and gateways[v6][1] == ref.name:
                        args.append(f"{key}={_tok(gateways[v6][2])}")
                if ref.mac is not None:
                    args.append(f"container-mac-address={_tok(ref.mac)}")
                bodies.append(f"/interface veth add {' '.join(args)} {comment}")
                bodies.append(
                    f"/interface bridge port add bridge={_tok(seg.bridge)} "
                    f"interface={_tok(veth)} {comment}"
                )
            args = [
                f"name={_tok(name)}",
                f"remote-image={_tok(data.image)}",
                f"interface={','.join(_tok(veth) for veth in veths)}",
                f"root-dir={_tok(f'{self.disk}/images/{name}')}",
            ]
            if cmd:
                args.append(f"cmd={_q_text(cmd)}")
            for ref, _seg in nics:
                if ref.resolver is not None and ref.resolver.nameservers:
                    servers = [self.addrs.ref(s) for s in ref.resolver.nameservers]
                    args.append(f"dns={','.join(servers)}")
                    break

            for key, value in sorted((data.env or {}).items()):
                bodies.append(
                    f"/container envs add list={_tok(name)} key={_tok(key)} value={_q_text(value)}"
                )
                if "<<" in value:
                    self.warn(f"container {name}: env {key} holds a placeholder; fill it in")
            if data.env:
                args.append(f"envlists={_tok(name)}")

            mounts: list[tuple[str, str, bool]] = []
            for f, body in contents:
                src = f"{self.disk}/var/lib/ovn-fabric/{name}{f.path}"
                dirs.add(src.rsplit("/", 1)[0])
                files.append(f"/file add name={_tok(src)} contents={_q_text(body)}")
                mounts.append((src, f.path, True))
                if "<<" in body:
                    self.warn(f"container {name}: {f.path} holds a placeholder; fill it in")
                if (f.user, f.group, f.mode) != (None, None, None):
                    self.warn(f"container {name}: owner/mode of {f.path} are not applied")
            for volume in data.volumes or []:
                # The host path as it is (under the disk): containers share it.
                host = volume.hostPath or f"/var/lib/ovn-fabric/volumes/{name}/{volume.name}"
                src = f"{self.disk}{host}"
                dirs.add(src)
                mounts.append((src, volume.mountPath, bool(volume.readOnly)))
                if (volume.user, volume.group, volume.mode) != (None, None, None):
                    self.warn(f"container {name}: owner/mode of {volume.name} are not applied")
                if volume.hostPath is not None:
                    if volume.readOnly:
                        readers.append((name, volume.hostPath, src))
                    else:
                        writers.append(volume.hostPath)
            for src, dst, read_only in mounts:
                mode = " mode=ro" if read_only else ""
                bodies.append(
                    f"/container mounts add list={_tok(name)} src={_tok(src)} "
                    f"dst={_tok(dst)}{mode}"
                )
            if mounts:
                args.append(f"mountlists={_tok(name)}")
            bodies.append(
                f"/container add {' '.join(args)} start-on-boot=yes logging=yes {comment}"
            )
            starts.append(f"# /container start {_tok(name)}")
            self.undo("/container", f"name={_tok(name)}")
            if mounts:
                self.undo("/container mounts", f"list={_tok(name)}")
            if data.env:
                self.undo("/container envs", f"list={_tok(name)}")
            for f, _body in contents:
                self.undo("/file", f"name={_tok(f'{self.disk}/var/lib/ovn-fabric/{name}{f.path}')}")

            if data.sidecars:
                sidecars = ", ".join(sidecar.name for sidecar in data.sidecars)
                self.warn(
                    f"container {name}: sidecars not projected ({sidecars}); it runs "
                    "without what they set up"
                )
            if data.securityEnable:
                self.warn(f"container {name}: securityEnable is not projected")
            if data.deps:
                self.warn(f"container {name}: start order (deps) is not projected")

        for name, host, src in readers:
            if not any(host == w or host.startswith(w.rstrip("/") + "/") for w in writers):
                self.warn(
                    f"container {name}: nothing here writes {host}; copy its content to {src}"
                )
        if not starts:
            return
        self.kept_dirs = sorted(dirs)
        # Every directory with its parents, the disk itself excluded.
        for path in list(dirs):
            parts = path[len(self.disk) + 1 :].split("/")
            dirs.update(f"{self.disk}/{'/'.join(parts[:i])}" for i in range(1, len(parts) + 1))
        self.container_lines = [
            # An existing directory is fine; anything else shows at the file or mount.
            *(
                f":do {{ /file add name={_tok(d)} type=directory }} on-error={{}}"
                for d in sorted(dirs)
            ),
            *files,
            *bodies,
            "# Each image downloads in the background. Start a container once",
            "# /container print shows it stopped:",
            *starts,
        ]

    # -- warnings for kinds outside the spike ----------------------------

    def emit_node_warnings(self) -> None:
        for node in self.nodes:
            if isinstance(node, pt.KernelAppServiceNode):
                self.warn(f"node {node.id} ({node.kind}) is not projected")
            elif (
                isinstance(node, pt.KernelRouterNode)
                and node.key.side is None
                # the bare {host} node of a router says nothing to project
                and any((node.data.apps, node.data.ifaces, node.data.ipaddrs, node.data.routes))
            ):
                self.warn(f"node {node.id}: a kernel router without a side is not projected")

        hosts = sorted(node.id for node in self.nodes if isinstance(node, pt.InfraHostNode))
        if len(hosts) > 1:
            self.warn(f"{len(hosts)} hosts collapsed into one device: {', '.join(hosts)}")
        for node in self.nodes:
            if isinstance(node, pt.InfraHostNode) and node.data.ipfix is not None:
                self.warn(f"{node.id}: IPFIX export is not projected")

        for lrp in self.lrp_nodes:
            if lrp.data.ipv6RaConfigs is not None:
                self.warn(f"{lrp.id}: IPv6 RA settings are not projected (advertise=yes only)")
            if lrp.data.mac is not None:
                self.warn(f"{lrp.id}: the fixed MAC address is not projected")

        # One warning per router: a warning per route would bury the rest.
        skipped: dict[str, list[str]] = {}
        for node in self.nodes:
            if isinstance(node, (pt.Ipv4RouteNode, pt.Ipv6RouteNode)):
                if node.key.prefix not in ("0.0.0.0/0", "::/0"):
                    skipped.setdefault(node.key.ovnrouter, []).append(node.key.prefix)
        for router, prefixes in skipped.items():
            self.warn(
                f"OVN router {router}: non-default routes not projected: "
                f"{', '.join(sorted(prefixes))}"
            )

    # -- render ----------------------------------------------------------

    def render(self) -> str:
        lines: list[str] = [
            "# ovn-fabric RouterOS export (spike — add-only projection)",
            "#",
            "# One RouterOS v7 device represents the topology. Nothing is removed,",
            "# updated or reconciled; review every line before importing on a backed-up",
            "# or clean device.",
            "#",
            "# RouterOS creates a VRF's routing table only when the VRF is created, and",
            '# routes referencing it fail in the same script. Apply "part 1" first, then',
            '# "part 2", then "part 3" (containers), if there is one.',
            "#",
            "# Not projected yet: services, container sidecars and builds, OVN",
            "# ACL/NAT/filter rules, non-default OVN routes, tunnel backdoor routes,",
            "# IPv6 RA timers/ND, docker-based VPNs other than ZeroTier.",
        ]
        if self.warnings:
            lines.extend(["#", "# Warnings:"])
            lines.extend(f"#   - {warning}" for warning in sorted(self.warnings))
        lines.extend(["", "# --- part 1: interfaces, L2 segments, addresses, VRFs ---"])
        if self.internal_ls:
            lines.append(
                "# internal OVN domains collapsed (no physical/VLAN port): "
                + ", ".join(sorted(self.internal_ls))
            )

        def section(title: str, body: Sequence[str]) -> None:
            if not body:
                return
            lines.extend(["", f"# {title}", *body])

        section("VLAN interfaces", self.vlan_lines)
        section("L2 segments (bridges and ports)", self.bridge_lines)
        section("Addresses on segments", self.segment_address_lines)
        section("Uplink interfaces (WireGuard / ZeroTier)", self.uplink_lines)
        section("VRFs", self.vrf_lines)
        lines.extend(
            [
                "",
                "# --- part 2: routes, routing rules, NAT, DHCP ---",
                "# Apply after part 1 created the VRF routing tables.",
            ]
        )
        section("Routes", self.route_lines)
        section("Routing rules", self.rule_lines)
        section("Masquerade", self.nat_lines)
        section("DHCP clients", self.dhcp_lines)
        if self.container_lines:
            lines.extend(
                [
                    "",
                    "# --- part 3: containers ---",
                    "# Needs the container package, device-mode container=yes and the disk",
                    f"# {self.disk!r}. Env values and files are in plain text here.",
                    *self.container_lines,
                ]
            )
        return "\n".join(lines)

    def render_remove(self) -> str:
        lines = [
            "# ovn-fabric RouterOS removal: what the create script of the same IR adds.",
            "# Review it first: removing an interface or address you reach the router",
            "# through cuts you off.",
        ]
        unknown = set(self.removals) - set(_REMOVE_ORDER)
        assert not unknown, f"no removal order for {sorted(unknown)}"
        containers = self.removals.get("/container", {})
        if containers:
            lines.extend(["", "# a running container cannot be removed"])
            lines.extend(f":do {{ /container stop [find {c}] }} on-error={{}}" for c in containers)
            lines.append(":delay 20s")
        for menu in _REMOVE_ORDER:
            selectors = self.removals.get(menu)
            if selectors:
                lines.append("")
                lines.extend(f"{menu} remove [find {selector}]" for selector in selectors)
        if self.kept_dirs:
            lines.extend(
                [
                    "",
                    "# Kept, they may hold data: /zerotier stays enabled, and the directories",
                    *(f"#   {path}" for path in self.kept_dirs),
                ]
            )
        return "\n".join(lines)

    def run(self) -> str:
        self.emit_segments()
        self.emit_segment_addresses()
        self.emit_kernel_routers()
        self.emit_containers()
        self.emit_masq()
        self.emit_egress_rules()
        self.emit_node_warnings()
        return self.render()


def project(
    nodes: Sequence[pt.Model], ifaces: Mapping[str, str] | None = None, disk: str = "disk1"
) -> tuple[str, list[str]]:
    """The RouterOS .rsc script for `nodes`, and what it had to leave out
    (also listed in the script's header)."""
    emitter = _Emitter(list(nodes), ifaces or {}, disk)
    script = emitter.run()
    return script, sorted(emitter.warnings)


def removal(
    nodes: Sequence[pt.Model], ifaces: Mapping[str, str] | None = None, disk: str = "disk1"
) -> str:
    """The .rsc script that removes what `project`'s script adds."""
    emitter = _Emitter(list(nodes), ifaces or {}, disk)
    emitter.run()
    return emitter.render_remove()


def emit(
    nodes: Sequence[pt.Model], ifaces: Mapping[str, str] | None = None, disk: str = "disk1"
) -> str:
    """The script of `project` alone."""
    return project(nodes, ifaces, disk)[0]


# ── CLI: generate-ir JSON -> .rsc ────────────────────────────────────────


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m fabric.routeros.vrf",
        description="Emit a RouterOS (.rsc) add-only projection of an ovn-fabric IR.",
    )
    parser.add_argument(
        "ir",
        nargs="?",
        default="-",
        help="IR JSON file from generate-ir (default: stdin)",
    )
    parser.add_argument(
        "--iface",
        action="append",
        default=[],
        metavar="FROM=TO",
        help="map a topology interface name to a RouterOS interface name (repeatable)",
    )
    parser.add_argument(
        "--disk", default="disk1", help="the RouterOS disk containers live on (default disk1)"
    )
    parser.add_argument(
        "--action",
        choices=["create", "delete"],
        default="create",
        help="the script that adds (default), or the one that removes it again",
    )
    parser.add_argument("-o", "--output", metavar="FILE", help="write the script here")
    args = parser.parse_args(argv)
    try:
        ifaces = _iface_map(cast(Sequence[str], args.iface))
        ir_path = cast(str, args.ir)
        text = sys.stdin.read() if ir_path == "-" else Path(ir_path).read_text()
        nodes = _nodes_from_json(text)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
        raise
    disk = cast(str, args.disk)
    script, warnings = project(nodes, ifaces=ifaces, disk=disk)
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if args.action == "delete":
        script = removal(nodes, ifaces=ifaces, disk=disk)
    output = cast("str | None", args.output)
    if output is None or output == "-":
        sys.stdout.write(script + "\n")
    else:
        Path(output).write_text(script + "\n")
        print(output, file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
