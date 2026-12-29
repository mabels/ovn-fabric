"""RouterOS (.rsc) from what an IR's networks can DO, not from how OVN builds it.

A MikroTik is one router, so logical routers and transit segments are not
translated. For every real network (an L2 segment with a physical or VLAN
port) the OVN route graph is walked to find which uplink its default traffic
leaves by and which other networks it reaches. That is written as:

- one VRF per tenant (the IR's routing domain), holding its networks;
- one VRF per uplink (the IR's kernel router), with its own default route, so
  the router's `main` table and its management stay as they are (with
  --keep-wan the uplink is the router's own, in `main`);
- each tenant VRF's default route through its uplink's VRF, leaked routes back
  (replies) and between tenants that may talk;
- forward-firewall and masquerade rules by address only (which interface a
  rule sees for VRF traffic is RouterOS-specific).

A new VRF's routing table is not there at once: a route into it in the next
line of a script fails ("input does not match any value of routing-table"),
so `create` pauses before the routes (seen on RouterOS 7.25.3).
`delete` removes what `create` added, by comment, in reverse order. The
`input` chain is never touched.

Container workloads and their sidecars are on their network's L2
(containers.py); `create` waits for each image and starts it.

Tailscale, NetBird and ZeroTier gateways are containers too (vpn.py). Not
mapped yet (each is a warning): WireGuard, image builds, services, DHCP servers, OVN ACLs.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from ip_address import IPAddress

from protocol import generated as pt

from ..addresses import Addresses
from . import containers, vpn
from .common import ident as _ident
from .common import quote as _q
from .common import tok as _tok

_FAMILIES = ("ipv4", "ipv6")
_DEFAULT = {"ipv4": "0.0.0.0/0", "ipv6": "::/0"}
_MENU = {"ipv4": "/ip", "ipv6": "/ipv6"}
_LAN_LIST = "fabric-lan"  # address list of every network
# Between the VRFs and the routes into them: their tables need a moment.
_VRF_WAIT = ":delay 2s"
# Bridges come first: VLANs of a bridged port go on the bridge.
_SECTIONS = (
    "Bridges",
    "Ports",
    "VRFs",
    "Networks",
    "Uplinks",
    "Routes",
    "Firewall",
    "NAT",
    "Containers",
)


def _parse(text: str) -> IPAddress:
    parsed = IPAddress.parse(text)
    if parsed is None:
        raise ValueError(f"invalid address {text!r}")
    return parsed


def _family(addr: IPAddress) -> str:
    return "ipv4" if addr.is_ipv4() else "ipv6"


def _owner(owner: str, kind: str) -> str | None:
    """`ovnrouter:x|lrp:y` -> `x` for kind `ovnrouter`, else None."""
    head, _, rest = owner.partition(":")
    return rest.split("|", 1)[0] if head == kind else None


def _overlap(a: str, b: str) -> bool:
    first, second = _parse(a).network(), _parse(b).network()
    return bool(first.includes(second) or second.includes(first))


@dataclass
class _Network:
    """A segment the router itself serves."""

    id: str
    name: str
    ifaces: list[pt.OvnLsIfacePhysical | pt.OvnLsIfaceVlan]
    lrps: list[pt.OvnLrpNode]
    iface: str = ""  # the RouterOS interface its addresses sit on
    addresses: list[IPAddress] = field(default_factory=list)  # gateway/prefix
    exits: dict[str, str | None] = field(default_factory=dict)  # family -> uplink
    reaches: list[str] = field(default_factory=list)  # names of other networks
    vrf: str = ""

    def prefixes(self, family: str) -> list[str]:
        return sorted({a.network().to_string() for a in self.addresses if _family(a) == family})


@dataclass
class _Uplink:
    """A kernel router whose right side is a real port."""

    name: str
    iface: pt.KernelIface
    addresses: list[IPAddress]
    gateways: dict[str, str]
    dhcp: bool
    masq: set[str]  # families
    port: str = ""
    table: str = "main"  # its VRF, or `main` for the router's own WAN


@dataclass
class _Flat:
    nodes: list[pt.Model]
    iface_map: Mapping[str, str]
    keep_wan: bool
    wan_gateways: Sequence[str] = ()  # the primary uplink's, where the IR's is wrong
    wan_distance: int | None = None  # of the uplink's default route
    disk: str = "disk1"  # where containers live
    containers: list[containers.Container] = field(default_factory=list)
    vpns: list[vpn.Vpn] = field(default_factory=list)
    vpn_exits: list[dict[str, str | None]] = field(default_factory=list)  # as `vpns`
    addrs: Addresses = field(init=False)
    bridged: dict[str, str] = field(default_factory=dict)  # port -> its bridge
    warnings: set[str] = field(default_factory=set)
    sections: dict[str, list[str]] = field(default_factory=dict)
    added: list[tuple[str, str, str]] = field(default_factory=list)  # (section, menu, comment)

    def __post_init__(self) -> None:
        self.addrs = Addresses.resolve(self.nodes)

    def warn(self, message: str) -> None:
        self.warnings.add(message)

    def add(self, section: str, menu: str, args: str, what: str) -> None:
        """One `add` line and, for `delete`, how to find it again."""
        comment = f"comment={_q('ovn-fabric: ' + what)}"
        self.line(section, f"{menu} add {args} {comment}")
        self.added.append((section, menu, comment))

    def line(self, section: str, text: str) -> None:
        self.sections.setdefault(section, []).append(text)

    def map_iface(self, name: str) -> str:
        return self.iface_map.get(name, name)

    # -- the IR's graph ----------------------------------------------------

    def networks(self) -> list[_Network]:
        lrps: dict[str, list[pt.OvnLrpNode]] = {}
        for node in self.nodes:
            if isinstance(node, pt.OvnLrpNode):
                lrps.setdefault(node.data.l2Segment, []).append(node)
        out: list[_Network] = []
        for node in sorted(self.nodes, key=lambda n: n.id):
            if not isinstance(node, pt.OvnLsNode):
                continue
            ifaces = [
                entry.iface
                for entry in node.data.interfaces
                if isinstance(entry.iface, (pt.OvnLsIfacePhysical, pt.OvnLsIfaceVlan))
            ]
            if not ifaces:
                continue
            if node.id not in lrps:
                self.warn(f"{node.id}: has ports but no router address; not mapped")
                continue
            own = sorted(lrps[node.id], key=lambda lrp: lrp.id)
            if not any(self.addrs.list(lrp.data.addresses) for lrp in own):
                self.warn(f"{node.id}: has no address (an inactive WAN?); not mapped")
                continue
            out.append(_Network(id=node.id, name=_ident(node.key.name), ifaces=ifaces, lrps=own))
        return out

    def gateways_of(self, net: _Network) -> list[str]:
        """The router(s) the segment's hosts send through: the one the
        attached services default to, else the one advertising itself (RA),
        else every router on it."""
        on_it = sorted({lrp.key.ovnrouter for lrp in net.lrps})
        used: set[str] = set()
        for lrp in net.lrps:
            for ref in lrp.data.serviceRefs or []:
                for route in ref.routes or []:
                    if route.dst in _DEFAULT.values() and route.via is not None:
                        owner = route.via if isinstance(route.via, str) else route.via.owner
                        router = _owner(owner, "ovnrouter")
                        if router is not None:
                            used.add(router)
        if used:
            return sorted(used)
        advertising = {lrp.key.ovnrouter for lrp in net.lrps if lrp.data.ipv6RaConfigs is not None}
        return sorted(advertising) or on_it

    def without_overlaps(self, networks: list[_Network]) -> list[_Network]:
        """Routes cannot be leaked between VRFs with overlapping networks
        (RouterOS), and replies in `main` could not tell them apart: the
        later one is left out."""
        kept: list[_Network] = []
        for net in networks:
            clash = next(
                (
                    other
                    for other in kept
                    if other.vrf != net.vrf
                    and any(
                        _family(a) == _family(b)
                        and (a.network().includes(b.network()) or b.network().includes(a.network()))
                        for a in net.addresses
                        for b in other.addresses
                    )
                ),
                None,
            )
            if clash is None:
                kept.append(net)
            else:
                self.warn(
                    f"{net.name} ({net.vrf}) overlaps {clash.name} ({clash.vrf}); "
                    f"{net.name} is left out"
                )
        names = {net.name for net in kept}
        for net in kept:
            net.reaches = [name for name in net.reaches if name in names]
        return kept

    def routes(self) -> dict[tuple[str, str], list[tuple[IPAddress, float, str]]]:
        """(router, family) -> (prefix, metric, next hop's owner)."""
        out: dict[tuple[str, str], list[tuple[IPAddress, float, str]]] = {}
        for node in self.nodes:
            if isinstance(node, (pt.Ipv4RouteNode, pt.Ipv6RouteNode)):
                prefix = _parse(node.key.prefix).network()
                key = (node.key.ovnrouter, _family(prefix))
                out.setdefault(key, []).append((prefix, node.data.metric, node.data.nexthop.owner))
        return out

    def uplinks(self) -> dict[str, _Uplink]:
        out: dict[str, _Uplink] = {}
        groups = {
            node.key.name: node for node in self.nodes if isinstance(node, pt.SecurityGroupNode)
        }
        for node in sorted(self.nodes, key=lambda n: n.id):
            if not isinstance(node, pt.KernelRouterNode) or node.key.side is not pt.Side.right:
                continue
            name = node.key.name
            apps = node.data.apps or []
            tunnels = sorted({app.kind for app in apps if not isinstance(app, pt.DhcpClientApp)})
            ports = [
                entry.iface
                for entry in node.data.ifaces or []
                if isinstance(entry.iface, (pt.KernelIfacePhysical, pt.KernelIfaceVlan))
            ]
            if any(v.container.id == f"kernelrouter:{name}" for v in self.vpns):
                continue
            if tunnels:
                self.warn(f"uplink {name}: {', '.join(tunnels)} tunnel not mapped yet")
                continue
            if not ports:
                continue
            gateways: dict[str, str] = {}
            for route in node.data.routes or []:
                for family, default in _DEFAULT.items():
                    if route.dst == default and route.via is not None:
                        gateways[family] = self.addrs.ref(route.via)
                    elif route.dst == default:
                        self.warn(
                            f"uplink {name}: the {family} default route comes from the upstream "
                            "(RA/DHCP); set it up on the router"
                        )
            masq: set[str] = set()
            for ref in node.data.securityGroups or []:
                group = groups.get(ref.name)
                for rule in group.data.rules if group is not None else []:
                    if isinstance(rule, pt.SecurityGroupRule2):
                        masq.add(rule.family.value)
                    else:
                        self.warn(f"uplink {name}: {rule.kind} rule of {ref.name} not mapped")
            out[name] = _Uplink(
                name=name,
                iface=ports[0],
                addresses=[_parse(a) for a in self.addrs.list(node.data.ipaddrs)],
                gateways=gateways,
                dhcp=any(isinstance(app, pt.DhcpClientApp) for app in apps),
                masq=masq,
            )
        return out

    def domains(self) -> dict[str, str]:
        """Logical router -> the tenant its routes belong to."""
        domains: dict[str, str] = {}
        for node in self.nodes:
            if isinstance(node, (pt.Ipv4RouteNode, pt.Ipv6RouteNode)):
                first = domains.setdefault(node.key.ovnrouter, node.data.domain)
                if first != node.data.domain:
                    self.warn(
                        f"logical router {node.key.ovnrouter}: routes of several tenants "
                        f"({first}, {node.data.domain}); it counts as {first}"
                    )
        return domains

    def trace(self) -> tuple[list[_Network], dict[str, _Uplink]]:
        """Each network's uplink per family, and the networks it reaches."""
        networks = self.networks()
        uplinks = self.uplinks()
        routes = self.routes()

        def exit_of(router: str, family: str, seen: set[str]) -> str | None:
            default = _parse(_DEFAULT[family]).network().to_string()
            found = sorted(
                (r for r in routes.get((router, family), []) if r[0].to_string() == default),
                key=lambda r: (r[1], r[2]),
            )
            for _prefix, _metric, hop in found:
                kernel = _owner(hop, "kernelrouter")
                if kernel is not None:
                    return kernel
                nxt = _owner(hop, "ovnrouter")
                if nxt is not None and nxt not in seen:
                    result = exit_of(nxt, family, seen | {nxt})
                    if result is not None:
                        return result
            return None

        members: dict[str, set[str]] = {}  # router -> segments it is on
        for node in self.nodes:
            if isinstance(node, pt.OvnLrpNode):
                members.setdefault(node.key.ovnrouter, set()).add(node.data.l2Segment)

        def reaches(router: str, target: _Network, addr: IPAddress, seen: set[str]) -> bool:
            if target.id in members.get(router, set()):
                return True
            matching = [
                r for r in routes.get((router, _family(addr)), []) if r[0].includes(addr.network())
            ]
            if not matching:
                return False
            # longest prefix, then lowest metric
            best = min(matching, key=lambda r: (-int(r[0].to_string().split("/")[1]), r[1], r[2]))
            nxt = _owner(best[2], "ovnrouter")
            if nxt is None or nxt in seen:
                return False
            return reaches(nxt, target, addr, seen | {nxt})

        for net in networks:
            for lrp in net.lrps:
                net.addresses += [_parse(a) for a in self.addrs.list(lrp.data.addresses)]
        domains = self.domains()
        self.vpn_exits = [
            {f: exit_of(v.nat_router, f, {v.nat_router}) for f in _FAMILIES} for v in self.vpns
        ]
        for net in networks:
            routers = self.gateways_of(net)
            net.vrf = f"vrf-{_ident(domains.get(routers[0], routers[0]))}"
            if len(routers) > 1:
                self.warn(
                    f"{net.id}: several routers could be its gateway ({', '.join(routers)}); "
                    "only what all of them allow is allowed"
                )
            for family in sorted({_family(a) for a in net.addresses}):
                found = {exit_of(router, family, {router}) for router in routers}
                net.exits[family] = found.pop() if len(found) == 1 else None
            for other in networks:
                if other is not net and all(
                    any(reaches(router, other, addr, {router}) for addr in other.addresses)
                    for router in routers
                ):
                    net.reaches.append(other.name)
        return self.without_overlaps(networks), uplinks

    # -- what cannot be said -------------------------------------------------

    def warn_unmapped(self) -> None:
        for node in self.nodes:
            if isinstance(node, pt.KernelAppServiceNode):
                self.warn(f"{node.id}: not mapped yet")
            elif isinstance(node, pt.BridgeNode):
                self.warn(f"{node.id}: host-only bridge not mapped")
            elif isinstance(node, pt.OvnLrNode) and node.data.securityGroups:
                names = ", ".join(ref.name for ref in node.data.securityGroups)
                self.warn(
                    f"logical router {node.key.name}: its rules ({names}) are not applied; "
                    "only the uplinks masquerade"
                )

    # -- RouterOS ------------------------------------------------------------

    def port(self, iface: pt.OvnLsIface | pt.KernelIface, what: str, create: bool) -> str | None:
        """The RouterOS interface for `iface`, adding the VLAN it needs."""
        if isinstance(iface, (pt.OvnLsIfacePhysical, pt.KernelIfacePhysical)):
            return self.map_iface(iface.name)
        if isinstance(iface, (pt.OvnLsIfaceVlan, pt.KernelIfaceVlan)):
            parent = self.map_iface(iface.vlanParent.name)
            name = self.map_iface(
                iface.ifaceName
                if iface.ifaceName is not None
                else f"vlan{iface.vlanId}-{_ident(parent)}"
            )
            if create:
                # A bridge's member port cannot carry VLANs; its bridge can.
                under = self.bridged.get(parent, parent)
                args = f"name={_tok(name)} interface={_tok(under)} vlan-id={iface.vlanId}"
                self.add("Ports", "/interface vlan", args, what)
            return name
        self.warn(f"{what}: interface kind {iface.kind!r} not mapped")
        return None

    def plan_bridges(self, networks: list[_Network]) -> None:
        """Which physical ports end up in a bridge, known before any VLAN."""
        for net in networks:
            veths = sum(nic.segment == net.id for c in self.containers for nic in c.nics)
            if len(net.ifaces) + veths > 1:
                for iface in net.ifaces:
                    if isinstance(iface, pt.OvnLsIfacePhysical):
                        self.bridged[self.map_iface(iface.name)] = f"br-{net.name}"

    def emit_network_ports(self, net: _Network) -> None:
        ports = [p for i in net.ifaces if (p := self.port(i, net.name, True)) is not None]
        for container in self.containers:
            for nic in container.nics:
                if nic.segment == net.id:
                    what = f"{container.name} on {net.name}"
                    self.add("Ports", "/interface veth", nic.args, what)
                    ports.append(nic.veth)
        if len(ports) == 1:
            net.iface = ports[0]
        else:
            net.iface = f"br-{net.name}"
            self.add("Bridges", "/interface bridge", f"name={_tok(net.iface)}", net.name)
            for p in ports:
                args = f"bridge={_tok(net.iface)} interface={_tok(p)}"
                self.add("Ports", "/interface bridge port", args, f"{net.name} {p}")

    def emit_network_addresses(self, net: _Network) -> None:
        ra = any(lrp.data.ipv6RaConfigs is not None for lrp in net.lrps)
        for addr in net.addresses:
            family = _family(addr)
            args = f"address={addr.to_string()} interface={_tok(net.iface)}"
            if family == "ipv6":
                # RouterOS advertises (SLAAC) on a /64 only and fails the add otherwise.
                advertise = ra and addr.to_string().endswith("/64")
                if ra and not advertise:
                    self.warn(
                        f"{net.name}: {addr.to_string()} is not a /64, so no router "
                        "advertisements; its hosts need a static address or DHCPv6"
                    )
                args += f" advertise={'yes' if advertise else 'no'}"
            self.add(
                "Networks",
                f"{_MENU[family]} address",
                args,
                f"{net.name} {addr.to_string()}",
            )

    def emit_uplink(self, up: _Uplink, primary: bool, veths: Sequence[str] = ()) -> None:
        """A kernel router is a VRF of its own: port, address, default route.
        With --keep-wan the uplink is the router's, in `main`, and left as is."""
        port = self.port(up.iface, f"uplink {up.name}", not self.keep_wan)
        if port is None:
            return
        up.port = port
        given = {_family(_parse(g)): g for g in self.wan_gateways} if primary else {}
        if self.keep_wan:
            up.gateways = given  # the IR's gateway is not this router's
            return
        up.gateways.update(given)
        up.table = f"vrf-{_ident(up.name)}"
        members = ",".join(_tok(iface) for iface in (port, *veths))
        self.add("VRFs", "/ip vrf", f"name={_tok(up.table)} interfaces={members}", up.table)
        for addr in up.addresses:
            family = _family(addr)
            args = f"address={addr.to_string()} interface={_tok(port)}"
            self.add("Uplinks", f"{_MENU[family]} address", args, f"uplink {up.name} {family}")
        distance = self.wan_distance
        if up.dhcp:
            args = f"interface={_tok(port)} default-route-tables={_tok(up.table)}"
            if distance is not None:
                args += f" default-route-distance={distance}"
            self.add("Uplinks", "/ip dhcp-client", args, f"uplink {up.name} dhcp")
        for family, gateway in sorted(up.gateways.items()):
            args = (
                # without @ a gateway is looked up in `main`
                f"dst-address={_DEFAULT[family]} gateway={_tok(f'{gateway}@{up.table}')} "
                f"routing-table={_tok(up.table)}"
            )
            if distance is not None:
                args += f" distance={distance}"
            self.add("Routes", f"{_MENU[family]} route", args, f"uplink {up.name} {family}")

    def run(self) -> None:
        self.warn_unmapped()
        self.vpns, vpn_dirs = vpn.plan(self.nodes, self.addrs, self.domains(), self.disk, self.warn)
        networks, uplinks = self.trace()
        if not networks:
            return

        used: dict[str, int] = {}
        for net in networks:
            for name in {e for e in net.exits.values() if e is not None}:
                if name in uplinks:
                    used[name] = used.get(name, 0) + 1
        placed: list[tuple[vpn.Vpn, str]] = []  # with its uplink
        for tunnel, exits in zip(self.vpns, self.vpn_exits, strict=True):
            names = [exits[f] for f in _FAMILIES if exits[f] in uplinks]
            if not names or tunnel.vrf not in {net.vrf for net in networks}:
                self.warn(f"container {tunnel.name}: no mapped uplink or tenant; VPN skipped")
                continue
            placed.append((tunnel, str(names[0])))
            used.setdefault(str(names[0]), 0)
        # The primary uplink serves the most networks.
        order = sorted(used, key=lambda name: (-used[name], name))

        self.containers, dirs = containers.plan(
            self.nodes, self.addrs, {net.id for net in networks}, self.disk, self.warn
        )
        self.plan_bridges(networks)
        for net in networks:
            self.emit_network_ports(net)
        for tunnel, _up in placed:
            for leg in (tunnel.core, tunnel.up):
                what = f"{tunnel.name} {leg.veth}"
                self.add("Ports", "/interface veth", leg.args, what)
        for vrf in sorted({net.vrf for net in networks}):
            ifaces = [net.iface for net in networks if net.vrf == vrf]
            ifaces += [tunnel.core.veth for tunnel, _up in placed if tunnel.vrf == vrf]
            members = ",".join(_tok(iface) for iface in ifaces)
            self.add("VRFs", "/ip vrf", f"name={_tok(vrf)} interfaces={members}", vrf)
        for net in networks:
            self.emit_network_addresses(net)
        for name in order:
            veths = [tunnel.up.veth for tunnel, up in placed if up == name]
            self.emit_uplink(uplinks[name], name == order[0], veths)
        for tunnel, _up in placed:
            for leg in (tunnel.core, tunnel.up):
                for addr in leg.router:
                    family = _family(_parse(addr))
                    args = f"address={addr} interface={_tok(leg.veth)}"
                    if family == "ipv6":
                        args += " advertise=no"
                    what = f"{leg.veth} {addr}"
                    self.add("Networks", f"{_MENU[family]} address", args, what)

        self.emit_routes(networks, uplinks)
        for tunnel, _up in placed:
            for prefix in tunnel.prefixes:
                family = _family(_parse(prefix))
                if family not in tunnel.gateways:
                    continue
                gateway = f"{tunnel.gateways[family]}@{tunnel.vrf}"
                args = (
                    f"dst-address={prefix} gateway={_tok(gateway)} "
                    f"routing-table={_tok(tunnel.vrf)}"
                )
                what = f"{prefix} through {tunnel.name}"
                self.add("Routes", f"{_MENU[family]} route", args, what)
        self.emit_firewall(networks, uplinks, order, placed)
        self.containers += [tunnel.container for tunnel, _up in placed]
        self.emit_containers(sorted({*dirs, *(vpn_dirs if placed else [])}))

    def emit_containers(self, dirs: list[str]) -> None:
        if not self.containers:
            return
        section = "Containers"
        for path in dirs:
            # An existing directory is fine; anything else shows at the file or mount.
            self.line(
                section, f":do {{ /file add name={_tok(path)} type=directory }} on-error={{}}"
            )

        def add(menu: str, args: str, selector: str) -> None:
            self.line(section, f"{menu} add {args}")
            self.added.append((section, menu, selector))

        for c in self.containers:
            listed = f"list={_tok(c.name)}"
            found = f"list={_q(c.name)}"
            for path, contents in c.keep:  # the node keeps it up to date
                self.line(
                    section,
                    f":if ([:len [/file/find name={_q(path)}]] = 0) do={{ "
                    f"/file add name={_tok(path)} contents={contents} }}",
                )
            for path, contents in c.files:
                add("/file", f"name={_tok(path)} contents={contents}", f"name={_q(path)}")
            for key, value in c.envs:
                add("/container envs", f"{listed} key={_tok(key)} value={value}", found)
            for src, dst, read_only in c.mounts:
                mode = " mode=ro" if read_only else ""
                add("/container mounts", f"{listed} src={_tok(src)} dst={_tok(dst)}{mode}", found)
            add(
                "/container",
                f"{c.add_args} comment={_q('ovn-fabric: ' + c.id)}",
                f"name={_q(c.name)}",
            )
            # One at a time: images unpacked side by side fail ("extract layer
            # failed"). `stopped` turns true once its image is there.
            found = f"[find name={_q(c.name)}]"
            self.line(
                section,
                "{ :local n 0; "
                f":while (([/container get {found} stopped] != true) && ($n < 120)) "
                "do={ :delay 5s; :set n ($n + 1) } }",
            )
            failed = _q(f"{c.name} did not start; see /log print")
            self.line(section, f":do {{ /container start {found} }} on-error={{ :put {failed} }}")

    def emit_routes(self, networks: list[_Network], uplinks: dict[str, _Uplink]) -> None:
        by_name = {net.name: net for net in networks}
        done: set[tuple[str, str, str]] = set()  # (family, table, destination)

        def route(family: str, table: str, dst: str, gateway: str, what: str) -> None:
            if (family, table, dst) in done:
                return
            done.add((family, table, dst))
            args = f"dst-address={dst} gateway={_tok(gateway)} routing-table={_tok(table)}"
            self.add("Routes", f"{_MENU[family]} route", args, f"{what} in {table}")

        def into(net: _Network, table: str, family: str) -> None:
            """A way from `table` to `net`, which lives in another VRF."""
            for prefix in net.prefixes(family):
                route(family, table, prefix, f"{net.iface}@{net.vrf}", f"to {net.name}")

        for net in networks:
            for family, name in sorted(net.exits.items()):
                up = uplinks.get(name) if name is not None else None
                if up is None or not up.port:
                    continue
                gateway = up.gateways.get(family)
                if gateway is None:
                    self.warn(
                        f"{net.vrf}: no {family} gateway known for uplink {up.name}, so no "
                        "default route (give --wan-gateway)"
                    )
                    continue
                via = f"{gateway}@{up.table}"
                route(family, net.vrf, _DEFAULT[family], via, f"out by {up.name}")
                into(net, up.table, family)  # the replies arrive there
            for other in (by_name[name] for name in net.reaches):
                if other.vrf == net.vrf:
                    continue
                for family in _FAMILIES:
                    if net.prefixes(family) and other.prefixes(family):
                        into(other, net.vrf, family)
                        into(net, other.vrf, family)

    def emit_firewall(
        self,
        networks: list[_Network],
        uplinks: dict[str, _Uplink],
        order: list[str],
        placed: Sequence[tuple[vpn.Vpn, str]] = (),
    ) -> None:
        by_name = {net.name: net for net in networks}
        for family in _FAMILIES:
            here = [n for n in networks if n.prefixes(family)]
            if not here:
                continue
            menu = f"{_MENU[family]} firewall filter"

            def rule(args: str, what: str) -> None:
                self.add("Firewall", menu, f"chain=forward {args}", f"{family} {what}")

            for net in here:
                for prefix in net.prefixes(family):
                    self.add(
                        "Firewall",
                        f"{_MENU[family]} firewall address-list",
                        f"list={_LAN_LIST} address={prefix}",
                        f"{family} {net.name} {prefix}",
                    )
            ours = [p for n in here for p in n.prefixes(family)]
            listed: set[str] = set()
            inbound: list[tuple[str, str, str]] = []  # (source, target, what)
            for tunnel, up_name in placed:
                links = [
                    _parse(a).network().to_string()
                    for leg in (tunnel.core, tunnel.up)
                    for a in leg.router
                    if _family(_parse(a)) == family
                ]
                beyond: list[str] = []
                for prefix in tunnel.prefixes:
                    if _family(_parse(prefix)) != family:
                        continue
                    if any(_overlap(prefix, other) for other in ours):
                        self.warn(
                            f"{tunnel.name}: {prefix} overlaps a network here; "
                            "not opened in the firewall"
                        )
                    else:
                        beyond.append(prefix)
                for prefix in (*links, *beyond):
                    if prefix not in listed:
                        listed.add(prefix)
                        self.add(
                            "Firewall",
                            f"{_MENU[family]} firewall address-list",
                            f"list={_LAN_LIST} address={prefix}",
                            f"{family} {tunnel.name} {prefix}",
                        )
                mine = {p for n in here if n.vrf == tunnel.vrf for p in n.prefixes(family)}
                for inner in (p for p in tunnel.inner if p in mine):
                    for prefix in beyond:
                        inbound.append((inner, prefix, f"{inner} to {prefix}"))
                        inbound.append((prefix, inner, f"{prefix} to {inner}"))
                if family in uplinks[up_name].masq and uplinks[up_name].port:
                    for source in links[1:]:  # the leg out by the uplink
                        args = (
                            f"chain=srcnat action=masquerade src-address={source} "
                            f"dst-address-list=!{_LAN_LIST}"
                        )
                        what = f"{family} {tunnel.name} {source} via {up_name}"
                        self.add("NAT", f"{_MENU[family]} firewall nat", args, what)
            established = "action=accept connection-state=established,related"
            rule(f"{established} src-address-list={_LAN_LIST}", "replies from networks")
            rule(f"{established} dst-address-list={_LAN_LIST}", "replies to networks")
            for net in here:
                for other in (by_name[name] for name in net.reaches):
                    for source in net.prefixes(family):
                        for target in other.prefixes(family):
                            rule(
                                f"action=accept src-address={source} dst-address={target}",
                                f"{net.name} to {other.name} {source} {target}",
                            )
            for source, target, what in dict.fromkeys(inbound):
                rule(f"action=accept src-address={source} dst-address={target}", what)
            rule(
                f"action=drop src-address-list={_LAN_LIST} dst-address-list={_LAN_LIST}",
                "networks stay apart",
            )
            # Without an uplink of its own a network stays inside (a VPN-only
            # network must not fall back to another way out).
            for net in here:
                name = net.exits.get(family)
                up = uplinks[name] if name in order else None
                for source in net.prefixes(family):
                    if up is None or not up.port:
                        rule(
                            f"action=drop src-address={source} dst-address-list=!{_LAN_LIST}",
                            f"{net.name} {source} has no way out",
                        )
                    elif family in up.masq:
                        args = (
                            f"chain=srcnat action=masquerade src-address={source} "
                            f"dst-address-list=!{_LAN_LIST}"
                        )
                        what = f"{family} {net.name} {source} via {up.name}"
                        self.add("NAT", f"{_MENU[family]} firewall nat", args, what)
            rule(
                f"action=drop connection-state=new src-address-list=!{_LAN_LIST} "
                f"dst-address-list={_LAN_LIST}",
                "nothing new from outside",
            )

        for net in networks:
            for family in _FAMILIES:
                if family in net.exits and net.exits[family] not in order:
                    self.warn(f"{net.name}: no mapped {family} uplink; it gets no internet")

    # -- render --------------------------------------------------------------

    def summary(self) -> list[str]:
        networks, _uplinks = self.trace()
        lines: list[str] = []
        for net in networks:
            exits = ", ".join(f"{f}: {e or 'none'}" for f, e in sorted(net.exits.items()))
            lines.append(f"#   {net.name} ({net.vrf}): out by {exits or 'none'}")
            lines.append(f"#     may reach: {', '.join(net.reaches) or 'no other network'}")
        return lines

    def create(self) -> str:
        self.run()
        lines = [
            "# ovn-fabric RouterOS export — what each network can do",
            "# Adds only. Existing firewall rules are evaluated before these.",
            "#",
            "# Networks:",
            *self.summary(),
        ]
        if self.warnings:
            lines += ["#", "# Warnings:", *(f"#   - {w}" for w in sorted(self.warnings))]
        for title in _SECTIONS:
            if title in self.sections:
                if title == "Routes":
                    lines += [
                        "",
                        "# the VRFs' routing tables appear a moment after them",
                        _VRF_WAIT,
                    ]
                lines += ["", f"# {title}", *self.sections[title]]
        return "\n".join(lines)

    def delete(self) -> str:
        self.run()
        lines = [
            "# ovn-fabric RouterOS removal: what create adds for the same IR.",
            "# Removing an address you reach the router through cuts you off.",
            "",
        ]
        # The reverse of how they were added: users go before what they use.
        # as the create script orders them, not as they were collected
        in_script = sorted(self.added, key=lambda entry: _SECTIONS.index(entry[0]))
        if self.containers:
            lines.append("# a running container cannot be removed")
            lines += [
                f":do {{ /container stop [find name={_q(c.name)}] }} on-error={{}}"
                for c in self.containers
            ]
            lines.append(":delay 20s")
        removals = [f"{menu} remove [find {found}]" for _, menu, found in reversed(in_script)]
        lines += dict.fromkeys(removals)  # one per env and mount list
        return "\n".join(lines)


def project(
    nodes: Sequence[pt.Model],
    ifaces: Mapping[str, str] | None = None,
    action: str = "create",
    keep_wan: bool = False,
    wan_gateways: Sequence[str] = (),
    wan_distance: int | None = None,
    disk: str = "disk1",
) -> tuple[str, list[str]]:
    """The `create` or `delete` script for `nodes`, and the warnings."""
    if wan_distance is not None and not 1 <= wan_distance <= 255:
        raise ValueError(f"--wan-distance {wan_distance}: 1 to 255")
    flat = _Flat(
        list(nodes), ifaces or {}, keep_wan, wan_gateways, wan_distance=wan_distance, disk=disk
    )
    script = flat.delete() if action == "delete" else flat.create()
    return script, sorted(flat.warnings)
