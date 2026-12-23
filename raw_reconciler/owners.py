"""Whose a RawIR node is (its `owner`).

Every node starts as `ovn-fabric`'s — ours: what a run fulfils, or else
cleans up. Discovery then asks the others what is theirs and marks it;
those nodes are never touched:

- kernel: what it makes by itself (routes that follow from an address or
  a link, or from a router advertisement; SLAAC and link-local addresses;
  the fallback tunnel devices of a netns; the root netns);
- docker: its networks' bridge interfaces, its iptables chains, jumps into
  them, rules on its bridges, the masquerade of its subnets (`docker
  network inspect`); with its nftables backend, every rule of its own
  tables (`docker-bridges`);
  containers we did not start (no spec label), and whatever is inside
  the namespace of a running container (the app's own tunnel, its routes);
- openvswitch: its datapath device and tunnel ports (`ovs-dpctl show`),
  the ids it sets itself;
- ovn-controller: the integration bridge with its ports, the patch ports.

Physical NICs are the host's too, and so is every rule in an nft table
ovn-fabric does not write (firewalld's, kube-proxy's, …): ours are only in
the iptables tables, our own `ovn_fabric` (ADR 0015) and wg-quick's. Its
other own interfaces are known from its config only — `mark_host`,
called by the runtime (the topology's hostInterfaces, the IR's physical
parents) and by primate (the loopback).

An owner of a link owns what is on it — addresses (`linkRef`), routes
(`devRef`), its OVS interface and port; a bridge owns its ports and its
own interface. Not what is stacked on it: a VLAN over a host's NIC is a
link of its own.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Iterable
from typing import Any

from ip_address import IPAddress

from ladops.docker import list_containers, list_networks
from ladops.netns import NETNS_PREFIX
from ladops.ovs import list_datapath, list_external_ids

OVN_FABRIC = "ovn-fabric"
GLOBAL = "*global*"

Nodes = dict[str, dict[str, Any]]

# The label of a container we started (SPEC_LABEL, fabric/primitives/docker.py).
_SPEC_LABEL = "ovn-fabric.spec"

# Iptables/nft rules of these other supervisors are never ours. The host's
# `reconcile.iptables` (HostReconcile) replaces this default list.
DEFAULT_IPTABLES_IGNORE = ("^KUBE", "^DOCKER", "^FLANNEL", "^CNI")

# Routes the kernel adds by itself, by their protocol.
DYNAMIC_ROUTE_PROTOCOLS = ("kernel", "ra", "redirect", "boot", "dhcp")
_KERNEL_ROUTES = DYNAMIC_ROUTE_PROTOCOLS

# Devices the kernel makes in every netns once a tunnel module is loaded.
_FALLBACK_DEVICES = (
    "sit0",
    "tunl0",
    "ip6tnl0",
    "ip_vti0",
    "ip6_vti0",
    "gre0",
    "gretap0",
    "erspan0",
    "ip6gre0",
)

# The nft tables a rule of ovn-fabric's can be in: iptables-nft's (the
# iptables style), our own (the nft style, ADR 0015). wg-quick's tables
# (`wg-quick-wg0`) are a wireguard step's (fabric/desired.py).
OUR_NFT_TABLE = "ovn_fabric"
_IPTABLES_TABLES = ("filter", "nat", "mangle", "raw", "security")
_WG_QUICK_TABLE = "wg-quick-"


def _in_our_table(node: dict[str, Any]) -> bool:
    table = str(node.get("table", ""))
    return table in _IPTABLES_TABLES or table == OUR_NFT_TABLE or table.startswith(_WG_QUICK_TABLE)


# OVS's own Open_vSwitch external ids (what the chassis registration sets
# is ours: ovn-remote, ovn-encap-*, hostname).
_OVS_IDS = ("system-id", "rundir")


def ours(nodes: Nodes) -> Nodes:
    """The nodes that are ovn-fabric's."""
    return {node_id: node for node_id, node in nodes.items() if node["owner"] == OVN_FABRIC}


def _set(nodes: Nodes, ids: Iterable[str], owner: str) -> None:
    for node_id in ids:
        node = nodes.get(node_id)
        if node is not None and node["owner"] == OVN_FABRIC:
            node["owner"] = owner


def on_links(nodes: Nodes, links: set[str]) -> set[str]:
    """The links and what is on them: addresses, routes, their OVS
    interface and that interface's port — and links slaved to a bridge
    link (a CNI pod veth on cni0, a container veth on docker0)."""
    out = set(links)
    while True:
        slaves = {
            node_id
            for node_id, node in nodes.items()
            if node["kind"] == "link" and node.get("masterRef") in out and node_id not in out
        }
        if not slaves:
            break
        out |= slaves
    names = {nodes[i]["ifname"] for i in out if i.startswith(f"link:{GLOBAL}|") and i in nodes}
    for node_id, node in nodes.items():
        kind = node["kind"]
        if kind == "addr" and node.get("linkRef") in out:
            out.add(node_id)
        elif kind == "route" and node.get("devRef") in out:
            out.add(node_id)
        elif kind == "ovs.iface" and node.get("name") in names:
            out.update((node_id, node.get("portRef", "")))
    return out


def _bridges(nodes: Nodes, names: Iterable[str]) -> set[str]:
    """OVS bridges with their ports, interfaces, and own link."""
    out: set[str] = set()
    for name in names:
        bridge = nodes.get(f"ovs.bridge:{name}")
        if bridge is None:
            continue
        out.add(bridge["id"])
        for port_id in bridge.get("portRefs", []):
            out.add(port_id)
            out.update(nodes.get(port_id, {}).get("ifaceRefs", []))
        out.update(on_links(nodes, {f"link:{GLOBAL}|{name}"}))
    return out


def mark(nodes: Nodes, owner: str, links: Iterable[str] = (), others: Iterable[str] = ()) -> None:
    """`owner` gets the links with what is on them, and `others` as they
    are — of what is still ovn-fabric's."""
    _set(nodes, on_links(nodes, {i for i in links if i in nodes}), owner)
    _set(nodes, others, owner)


def mark_host(
    nodes: Nodes,
    interfaces: Iterable[str],
    parents: Iterable[str] = (),
    netns: Iterable[str] = (),
    iptables: Iterable[str] | None = None,
) -> None:
    """The host's own: `interfaces` in every netns (the loopback, the
    management NIC), `parents` in the root netns (a VLAN's NIC), whole
    namespaces whose name matches one of the `netns` regexes, with
    everything inside them, and iptables/nft rules whose table, chain or
    target matches one of the `iptables` regexes (default:
    DEFAULT_IPTABLES_IGNORE)."""
    names = set(interfaces)
    links = {
        node_id
        for node_id, node in nodes.items()
        if node["kind"] == "link" and node.get("ifname") in names
    }
    links |= {f"link:{GLOBAL}|{name}" for name in parents}
    patterns = [re.compile(pattern) for pattern in netns]

    def ignored(name: str) -> bool:
        return any(pattern.search(name) for pattern in patterns)

    ignored_netns = {
        node_id
        for node_id, node in nodes.items()
        if node["kind"] == "netns"
        and ignored(str(node.get("name") or node_id.removeprefix("netns:")))
    }
    for node in nodes.values():
        ref = node.get("netnsRef")
        if isinstance(ref, str) and ref.startswith("netns:"):
            if ignored(ref.removeprefix("netns:")):
                ignored_netns.add(ref)
    links |= {
        node_id
        for node_id, node in nodes.items()
        if node["kind"] == "link" and node.get("netnsRef") in ignored_netns
    }
    others = {
        node_id
        for node_id, node in nodes.items()
        if node_id in ignored_netns or node.get("netnsRef") in ignored_netns
    }
    rule_patterns = [
        re.compile(pattern)
        for pattern in (DEFAULT_IPTABLES_IGNORE if iptables is None else iptables)
    ]
    for node_id, node in nodes.items():
        if node["kind"] != "iptables.rule":
            continue
        rule = node.get("rule") or {}
        labels = (
            node.get("table"),
            node.get("chain"),
            rule.get("target"),
            node.get("comment"),
        )
        opaque_comment = (rule.get("fields") or {}).get("xt") == "comment"
        if opaque_comment or any(
            isinstance(name, str) and pattern.search(name)
            for pattern in rule_patterns
            for name in labels
        ):
            others.add(node_id)
    mark(nodes, "host", links, others)


# -- discovery: one function per owner ----------------------------------------


def _network(value: str) -> IPAddress:
    """A network as written (`172.17.0.0/16`); host bits are an error."""
    addr = IPAddress.parse(value)
    if addr is None or not addr.is_network():
        raise ValueError(f"not a network: {value!r}")
    return addr


def _kernel(nodes: Nodes) -> None:
    link_local = _network("fe80::/10")

    def is_link_local(value: Any) -> bool:
        addr = IPAddress.parse(str(value))
        return addr is not None and bool(link_local.includes(addr))

    mark(
        nodes,
        "kernel",
        others=[
            node_id
            for node_id, node in nodes.items()
            if (node["kind"] == "addr" and is_link_local(node.get("address")))
            or (node["kind"] == "route" and is_link_local(node.get("prefix")))
            or (node["kind"] == "addr" and node.get("dynamic"))
            or (node["kind"] == "route" and node.get("protocol") in _KERNEL_ROUTES)
            or node_id == f"netns:{GLOBAL}"
        ],
        links=[
            node_id
            for node_id, node in nodes.items()
            if node["kind"] == "link" and node.get("ifname") in _FALLBACK_DEVICES
        ],
    )


def _docker(nodes: Nodes) -> None:
    networks = list_networks()
    subnets = [_network(s).to_string() for n in networks for s in n["subnets"]]
    bridges = {n["bridge"] for n in networks}
    containers = _containers()
    # A running container's namespace, by every name it is collected under.
    inside = {
        f"netns:{prefix}{c['name']}" for c in containers for prefix in ("", "docker:", NETNS_PREFIX)
    }

    def docker_rule(node: dict[str, Any]) -> bool:
        rule = node.get("rule") or {}
        if str(node.get("table", "")).startswith("docker"):  # its nftables backend
            return True
        if str(node.get("chain", "")).startswith("DOCKER"):
            return True
        if str(rule.get("target") or "").startswith("DOCKER"):
            return True
        fields = rule.get("fields") or {}
        # A rule on one of its bridges: docker before 28 puts its ACCEPTs
        # straight into FORWARD (`-i docker0 ! -o docker0`, `-o docker0
        # … RELATED,ESTABLISHED`), 28+ into DOCKER-FORWARD. Debian 13
        # ships 26 — removed as ours, its containers had no network.
        if any(fields.get(key) in bridges for key in ("iif", "oif", "iifNot", "oifNot")):
            return True
        source = fields.get("src")
        if rule.get("action") == "MASQUERADE" and source:
            addr = IPAddress.parse(str(source))
            return addr is not None and addr.to_string() in subnets
        return False

    mark(
        nodes,
        "docker",
        links=[f"link:{GLOBAL}|{n['bridge']}" for n in networks],
        others=[
            node_id
            for node_id, node in nodes.items()
            if (
                node["kind"] == "iptables.rule"
                and node.get("netnsRef") == f"netns:{GLOBAL}"
                and docker_rule(node)
            )
            or node_id in inside
            # What is inside its netns — not the container itself, whose own
            # netnsRef is that netns (it is ours when we started it).
            or (node["kind"] != "docker.container" and node.get("netnsRef") in inside)
        ]
        + [
            f"docker.container:{c['name']}"
            for c in containers
            if _SPEC_LABEL not in c.get("labels", {})
        ],
    )


def _containers() -> list[dict[str, Any]]:
    try:
        return list_containers()
    except (OSError, subprocess.CalledProcessError):
        return []  # no docker


def _openvswitch(nodes: Nodes) -> None:
    datapath = list_datapath()
    devices = [*datapath["datapaths"], *datapath["tunnels"]]
    mark(
        nodes,
        "openvswitch",
        links=[f"link:{GLOBAL}|{name}" for name in devices],
        others=[f"ovs.external-id:{key}" for key in _OVS_IDS],
    )


def _ovn_controller(nodes: Nodes) -> None:
    bridge = list_external_ids().get("ovn-bridge", "br-int")
    patches = [
        node_id
        for node_id, node in nodes.items()
        if node["kind"] == "ovs.iface" and node.get("type") == "patch"
    ]
    owned = _bridges(nodes, [bridge])
    owned |= {*patches, *(nodes[i].get("portRef", "") for i in patches)}
    mark(nodes, "ovn-controller", others=owned)


def _foreign_tables(nodes: Nodes) -> None:
    """A rule in an nft table we never write is another tool's."""
    mark(
        nodes,
        "host",
        others=[
            node_id
            for node_id, node in nodes.items()
            if node["kind"] == "iptables.rule" and not _in_our_table(node)
        ],
    )


def _physical(nodes: Nodes) -> None:
    """A physical NIC: nothing we could have made, used by the IR or not."""
    mark(
        nodes,
        "host",
        links=[
            node_id
            for node_id, node in nodes.items()
            if node["kind"] == "link" and node.get("linkKind") == "physical"
        ],
    )


# Asked in this order: the first owner found keeps a node.
DISCOVER: dict[str, Callable[[Nodes], None]] = {
    "kernel": _kernel,
    "host": _physical,
    "ovn-controller": _ovn_controller,
    "openvswitch": _openvswitch,
    "docker": _docker,
    "host tables": _foreign_tables,
}


def discover(nodes: Nodes) -> None:
    """Every node ovn-fabric's, then each owner's own marked."""
    for node in nodes.values():
        node["owner"] = OVN_FABRIC
    for find in DISCOVER.values():
        find(nodes)
