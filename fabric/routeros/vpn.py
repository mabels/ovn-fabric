"""Tunnel gateways (Tailscale, NetBird, ZeroTier) as RouterOS containers.

In the IR the container IS the router: it owns both legs, the one into the
tenant's core (side left) and the one out by its own NAT gateway (side right).
So it gets two veths, one in the tenant's VRF and one in the uplink's, and does
in its start script what Linux does from the host: forward, route back into the
tenant, masquerade into the tunnel.

This module only plans; flat.py writes the commands.
"""

from __future__ import annotations

import shlex
from collections.abc import Callable
from dataclasses import dataclass, field

from ip_address import IPAddress

from protocol import generated as pt

from ..addresses import Addresses
from .common import FILE_LIMIT, ident, quote_text, tok
from .containers import LAUNCHER, Container, with_parents


@dataclass
class Leg:
    veth: str
    args: str  # of `/interface veth add`
    router: list[str]  # the router's addresses on it, with prefix


@dataclass
class Vpn:
    name: str
    container: Container
    core: Leg  # in the tenant's VRF
    up: Leg  # in the uplink's VRF
    nat_router: str  # the OVN router its own traffic leaves by
    vrf: str
    gateways: dict[str, str]  # family -> the container, seen from the tenant
    prefixes: list[str] = field(default_factory=list)  # reached through the tunnel
    inner: list[str] = field(default_factory=list)  # tenant networks it routes back to


def _owner(ref: object) -> str:
    return ref if isinstance(ref, str) else str(getattr(ref, "owner", ""))


def _family(text: str) -> str:
    return "ipv6" if ":" in text else "ipv4"


def _host(address: str) -> str:
    return address.split("/", 1)[0]


def _network(text: str) -> str:
    parsed = IPAddress.parse(text)
    return parsed.network().to_string() if parsed is not None else text


def _run_args(name: str, run: list[str], warn: Callable[[str], None]) -> tuple[dict[str, str], str]:
    """`docker run` arguments that say something here: env and DNS."""
    env: dict[str, str] = {}
    dns: list[str] = []
    items = iter(run)
    for item in items:
        value = next(items, "")
        if item == "-e" and "=" in value:
            key, _, text = value.partition("=")
            env[key] = text
        elif item == "--dns":
            dns.append(value)
        elif item not in ("--cap-add", "--entrypoint"):
            # capabilities: a RouterOS container has them; entrypoint: replaced
            warn(f"container {name}: docker run {item} {value} not mapped")
    return env, ",".join(dns)


def _script(
    cmd: list[str],
    tunnel: str,
    masq: list[str],
    back: list[tuple[str, str]],
    routes: list[str],
) -> str:
    lines = ["sysctl -qw net.ipv4.ip_forward=1 net.ipv6.conf.all.forwarding=1"]
    # A RouterOS container has `local` at priority 200, not 0. NetBird adds rules
    # below that (105, 110), expecting it first: the connected route then wins
    # over the container's own address and nothing reaches it.
    lines += [f"ip {family} rule add pref 0 from all lookup local" for family in ("-4", "-6")]
    for dst, via in back:
        lines.append(f"ip {'-6 ' if ':' in dst else ''}route replace {dst} via {via}")
    for family in masq:
        binary = "ip6tables" if family == "ipv6" else "iptables"
        lines.append(f"{binary} -t nat -A POSTROUTING -o {shlex.quote(tunnel)} -j MASQUERADE")
    if routes:
        adds = "; ".join(
            f"ip {'-6 ' if ':' in dst else ''}route replace {dst} dev {shlex.quote(tunnel)}"
            for dst in routes
        )
        # the program makes the device; its routes wait for it
        wait = f"until ip link show {shlex.quote(tunnel)} >/dev/null 2>&1; do sleep 1; done"
        lines.append(f"( {wait}; sleep 2; {adds} ) &")
    if cmd[:2] == ["/bin/sh", "-c"] and len(cmd) == 3:
        lines.append(cmd[2])
    else:
        lines.append("exec " + " ".join(shlex.quote(item) for item in cmd))
    return "\n".join(lines) + "\n"


def plan(
    nodes: list[pt.Model],
    addrs: Addresses,
    domains: dict[str, str],
    disk: str,
    warn: Callable[[str], None],
) -> tuple[list[Vpn], list[str]]:
    """The tunnel containers, and the directories under `disk` they need."""
    sides: dict[str, dict[str, pt.KernelRouterNode]] = {}
    for node in nodes:
        if isinstance(node, pt.KernelRouterNode) and node.key.side is not None:
            sides.setdefault(node.key.name, {})[node.key.side.value] = node
    lrps = [node for node in nodes if isinstance(node, pt.OvnLrpNode)]
    groups = {node.key.name: node for node in nodes if isinstance(node, pt.SecurityGroupNode)}
    routes = [n for n in nodes if isinstance(n, (pt.Ipv4RouteNode, pt.Ipv6RouteNode))]
    out: list[Vpn] = []
    dirs: set[str] = set()
    for name, both in sorted(sides.items()):
        left, right = both.get("left"), both.get("right")
        if left is None or right is None:
            continue
        apps = [a for a in right.data.apps or [] if isinstance(a, pt.DockerApp)]
        app = next((a for a in apps if a.tunnel is not None and a.ip is None), None)
        if app is None or app.tunnel is None:
            continue
        label = ident(name)
        if app.build is not None:
            warn(f"container {label}: RouterOS cannot build its image; VPN skipped")
            continue

        legs: list[Leg] = []
        peers: list[dict[str, str]] = []  # per leg: family -> router address
        routers: list[str] = []
        for suffix, side in (("core", left), ("up", right)):
            own = addrs.list(side.data.ipaddrs)
            logical = side.data.ipaddrs or []
            net = str(getattr(logical[0], "net", "")) if logical else ""
            segment = net.partition(":")[2]  # ipnet:ls:x -> ls:x
            peer = next((lrp for lrp in lrps if lrp.data.l2Segment == segment), None)
            if not own or peer is None:
                break
            router = addrs.list(peer.data.addresses)
            veth = f"veth-{label}-{suffix}"
            args = f"name={tok(veth)} address={','.join(own)}"
            peers.append({_family(a): _host(a) for a in router})
            if suffix == "up":
                for family, key in (("ipv4", "gateway"), ("ipv6", "gateway6")):
                    if family in peers[-1]:
                        args += f" {key}={tok(peers[-1][family])}"
            legs.append(Leg(veth, args, router))
            routers.append(peer.key.ovnrouter)
        if len(legs) != 2:
            warn(f"container {label}: its two links are not as expected; VPN skipped")
            continue

        inside = {_family(a): _host(a) for a in addrs.list(left.data.ipaddrs)}
        me = f"kernelrouter:{name}|side:left"
        prefixes = sorted(
            {_network(r.key.prefix) for r in routes if _owner(r.data.nexthop.owner) == me}
        )
        if any(p.endswith("/0") for p in prefixes):
            warn(f"container {label}: the VPN as a tenant's default route is not mapped")
            prefixes = [p for p in prefixes if not p.endswith("/0")]
        back = [
            (route.dst, peers[0][_family(route.dst)])
            for route in left.data.routes or []
            if _family(route.dst) in peers[0]
        ]
        masq: list[str] = []
        for ref in app.securityGroups or []:
            group = groups.get(ref.name)
            for rule in group.data.rules if group is not None else []:
                if isinstance(rule, pt.SecurityGroupRule2):
                    masq.append(rule.family.value)
                else:
                    warn(f"container {label}: {rule.kind} rule of {ref.name} not mapped")

        env, dns = _run_args(label, app.run or [], warn)
        container = Container(id=f"kernelrouter:{name}", name=label, nics=[], add_args="")
        options = [
            f"name={tok(label)}",
            f"remote-image={tok(app.image)}",
            f"interface={','.join(tok(leg.veth) for leg in legs)}",
            f"root-dir={tok(f'{disk}/images/{label}')}",
            "entrypoint=/bin/sh",
            f"cmd={tok(LAUNCHER)}",
        ]
        if dns:
            options.append(f"dns={dns}")
        for key, value in sorted(env.items()):
            container.envs.append((key, quote_text(value)))
        if container.envs:
            options.append(f"envlists={tok(label)}")

        script = _script(list(app.cmd or []), app.tunnel.iface, masq, back, app.tunnel.routes)
        launcher = f"{disk}/var/lib/ovn-fabric/{label}{LAUNCHER}"
        dirs.add(launcher.rsplit("/", 1)[0])
        container.files.append((launcher, quote_text(script)))
        container.mounts.append((launcher, LAUNCHER, True))
        for volume in app.volumes or []:
            dirs.add(f"{disk}{volume.host}")
            container.mounts.append((f"{disk}{volume.host}", volume.container, False))
        if app.identity is not None:
            # ZeroTier's node, where Linux writes it: into its state volume.
            state_dir = next(
                (v.host for v in app.volumes or [] if v.container == "/var/lib/zerotier-one"),
                None,
            )
            if state_dir is None:
                warn(f"container {label}: no state volume for its identity")
            else:
                for part, text in (
                    ("identity.public", app.identity.public),
                    ("identity.secret", app.identity.secret),
                ):
                    container.files.append((f"{disk}{state_dir}/{part}", quote_text(text)))
                    if "<<" in text:
                        warn(f"container {label}: {part} holds a placeholder; fill it in")
        for state in app.stateFiles or []:
            path = f"{disk}{state.path}"
            body = state.content or ""
            if len(body.encode()) > FILE_LIMIT:
                warn(f"container {label}: {state.path} is over {FILE_LIMIT} bytes; left out")
                continue
            dirs.add(path.rsplit("/", 1)[0])
            # Without content the program writes into it: never written over.
            keep = state.keep or state.content is None
            (container.keep if keep else container.files).append((path, quote_text(body)))
            if "<<" in body:
                warn(f"container {label}: {state.path} holds a placeholder; fill it in")
        options.append(f"mountlists={tok(label)}")
        container.add_args = f"{' '.join(options)} start-on-boot=yes logging=yes"

        inner = sorted({_network(dst) for dst, _via in back})
        vrf = f"vrf-{ident(domains.get(routers[0], routers[0]))}"
        out.append(
            Vpn(label, container, legs[0], legs[1], routers[1], vrf, inside, prefixes, inner)
        )
    return out, with_parents(dirs, disk)
