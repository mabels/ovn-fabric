"""Release before claim (ADR 0010): the leftovers that hold a single
resource the plan claims.

A rename leaves the old owner of a single resource (a VLAN, a NIC, a veth)
as a leftover that still holds it, and the new owner's step fails: a VLAN
can be the port of one bridge only. Both sides are matched by the natural
key (raw_reconciler/natural_key.py), never by name:

- **claimed**: a natural key of a node some step's footprint adds;
- **held**: the live node with that key, and what attaches it directly —
  the nodes pointing at it (`linkRef`, `devRef`, …; an OVS interface holds
  the link of its name), and an OVS interface's port. Never further up: a
  bridge holds more than one resource.

A held node that is ours and no step fulfils is released: removed before the
plan applies (step 3). This module only finds them.
"""

from __future__ import annotations

import collections
import dataclasses
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from ladops.linux_net import key_hash
from raw_reconciler.natural_key import all_keys, natural_key
from raw_reconciler.owners import OVN_FABRIC

from .desired import rawir
from .rawir_learned import NotLearned

Graph = Mapping[str, Mapping[str, Any]]

_GLOBAL = "*global*"


@dataclasses.dataclass(frozen=True)
class Release:
    """A leftover to remove before the plan applies, and why."""

    node_id: str
    key: str  # the natural key it holds
    claimed_by: str  # the planned node that claims it
    # A host/physical link held by an old netns of ours: move back to root
    # netns rather than deleting the device.
    move_back: bool = False


@dataclasses.dataclass(frozen=True)
class Blocker:
    """A non-leftover (foreign) holder blocking a single resource the plan claims."""

    node_id: str
    holder_id: str
    owner: str
    key: str
    claimed_by: str


def _fields(node: Mapping[str, Any]) -> Mapping[str, Any]:
    collection = node.get("collection")
    return collection if isinstance(collection, Mapping) else node


def _live_link(name: str, live: Graph) -> Mapping[str, Any] | None:
    """The live link named `name`: root netns first, else any other netns."""
    root = live.get(f"link:{_GLOBAL}|{name}")
    if root is not None:
        return root
    for node in live.values():
        if node.get("kind") == "link" and _fields(node).get("ifname") == name:
            return node
    return None


def _wireguard(step: Any, _live: Graph) -> tuple[str, str] | None:
    """A WireGuard step's identity: the hash of the private key in its
    config — as the collector hashes the live one."""
    for line in str(step.conf).splitlines():
        name, _, value = line.partition("=")
        if name.strip() == "PrivateKey" and value.strip():
            return f"wg:{key_hash(value)}", f"link:{step.netns}|{step.iface}"
    return None


def _container(step: Any, _live: Graph) -> tuple[str, str] | None:
    """A container's declared natural key (a ZeroTier instance)."""
    return (step.natural_key, f"docker.container:{step.name}") if step.natural_key else None


def _netns_link(step: Any, live: Graph) -> tuple[str, str] | None:
    """A netns link that depends on an existing host link:
    - `kind="physical"`: claims the link moved into the netns (`step.name`);
    - `kind="vlan"`: claims its parent link in the root netns (`step.parent`)."""
    kind = getattr(step, "kind", None)
    if kind == "physical":
        name, target = str(step.name), str(step.ref)
    elif kind == "vlan" and getattr(step, "parent", None):
        name, target = str(step.parent), f"link:{_GLOBAL}|{step.parent}"
    else:
        return None
    node = _live_link(name, live)
    if node is None:
        return None
    key = natural_key(node, live)
    return (key, target) if key is not None else None


def _vlan_parent(step: Any, live: Graph) -> tuple[str, str] | None:
    """A root-netns VLAN needs its parent NIC in the root netns."""
    parent = getattr(step, "parent", None)
    if not parent:
        return None
    node = _live_link(str(parent), live)
    if node is None:
        return None
    key = natural_key(node, live)
    return (key, f"link:{_GLOBAL}|{parent}") if key is not None else None


def _ovs_port_link(step: Any, live: Graph) -> tuple[str, str] | None:
    """An OVS port on an existing link (e.g. a physical NIC or LXC veth):
    OVSPort only changes the link's masterRef, never adds the link, so claim
    its live natural key to release an old bridge or netns holding it."""
    node = _live_link(str(step.port), live)
    if node is None:
        return None
    key = natural_key(node, live)
    return (key, f"link:{_GLOBAL}|{step.port}") if key is not None else None


# Keys a footprint cannot carry (a secret's hash, a label, an existing host
# link moved or referenced without a link-creating footprint): from the step.
PLANNED: dict[str, Callable[[Any, Graph], tuple[str, str] | None]] = {
    "WireguardPrimitive": _wireguard,
    "DockerPrimitive": _container,
    "NetnsLinkPrimitive": _netns_link,
    "VlanPrimitive": _vlan_parent,
    "OVSPort": _ovs_port_link,
    "OVSAfxdpPort": _ovs_port_link,
}


def _wanted_ovs_ports(steps: Iterable[Any]) -> set[tuple[str, str]]:
    """(bridge_id, port_id) pairs the plan's steps attach."""
    wanted: set[tuple[str, str]] = set()
    for step in steps:
        name = type(step).__name__
        if name in ("OVSPort", "OVSAfxdpPort"):
            wanted.add((f"ovs.bridge:{step.bridge}", f"ovs.port:{step.port}"))
        elif (
            name == "NetnsLinkPrimitive"
            and getattr(step, "kind", None) == "veth"
            and getattr(step, "bridge", None)
            and getattr(step, "root_leg", None)
        ):
            wanted.add((f"ovs.bridge:{step.bridge}", f"ovs.port:{step.root_leg}"))
    return wanted


def _planned_nodes(steps: Iterable[Any]) -> dict[str, Mapping[str, Any]]:
    planned_nodes: dict[str, Mapping[str, Any]] = {}
    for step in steps:
        if getattr(step, "step_kind", None) != "Primitive":
            continue
        try:
            added = rawir(step)["added"]
        except (NotLearned, TypeError):
            continue
        planned_nodes.update(added)
    return planned_nodes


def claims(steps: Iterable[Any], live: Graph) -> dict[str, str]:
    """The natural keys the plan's steps claim: key → the planned node id.
    A planned node's key may need another planned node (a router port's
    switch is its planned peer port's): keys are taken over live and
    planned."""
    out: dict[str, str] = {}
    planned_nodes = _planned_nodes(steps)
    for step in steps:
        planned = PLANNED.get(type(step).__name__)
        if planned is not None and (claim := planned(step, live)) is not None:
            out.setdefault(claim[0], claim[1])
    graph = {**live, **planned_nodes}
    for node_id, node in planned_nodes.items():
        if node.get("kind") == "ovn.lsp":
            continue  # only says where a router port is
        for key in all_keys(node, graph):
            out.setdefault(key, node_id)
    return out


def _holders_index(live: Graph) -> dict[str, set[str]]:
    """Who points at whom: node id → the ids of the nodes referring to it."""
    index: dict[str, set[str]] = collections.defaultdict(set)
    for node_id, node in live.items():
        collection = node.get("collection")
        fields: Mapping[str, Any] = collection if isinstance(collection, Mapping) else node
        for field, value in fields.items():
            if field == "id" or not (field.endswith("Ref") or field.endswith("Refs")):
                continue
            for target in value if isinstance(value, list) else [value]:
                if isinstance(target, str) and target in live:
                    index[target].add(node_id)
        # An OVS interface holds the root netns link of its name.
        if node.get("kind") == "ovs.iface" and fields.get("name"):
            link = f"link:{_GLOBAL}|{fields['name']}"
            if link in live:
                index[link].add(node_id)
    return index


# What contains many things — never released early for one of them.
_CONTAINERS = ("netns", "ovs.bridge", "ovn.lr", "ovn.ls")


def _held(node_id: str, live: Graph, index: Mapping[str, set[str]]) -> list[str]:
    """The node and what attaches it directly: the nodes pointing at it —
    and for an OVS interface, the port carrying it. Not further up: a
    bridge, or what holds the bridge, holds more than this one resource;
    it stays an ordinary leftover for the end."""
    out = [node_id]
    for holder in sorted(index.get(node_id, ())):
        if live.get(holder, {}).get("kind") in _CONTAINERS:
            continue
        out.append(holder)
        if live.get(holder, {}).get("kind") == "ovs.iface":
            out.extend(sorted(index.get(holder, ())))
    return list(dict.fromkeys(out))


def _is_host_link(
    node_id: str,
    planned: str,
    live: Graph,
    planned_nodes: Mapping[str, Any],
    physical_refs: set[str],
) -> bool:
    """True when `node_id` is an existing host link (never created or deleted
    by ovn-fabric): a physical NIC, or a link claimed as `physical` / by an
    OVS port without a link-creating step (e.g. a Proxmox LXC veth)."""
    node = live.get(node_id)
    if node is None or node.get("kind") != "link":
        return False
    if _fields(node).get("linkKind") == "physical":
        return True
    if planned in physical_refs:
        return True
    return planned.startswith(f"link:{_GLOBAL}|") and planned not in planned_nodes


def _netns_ref(node: Mapping[str, Any]) -> str:
    ref = _fields(node).get("netnsRef")
    if isinstance(ref, str) and ref:
        return ref
    node_id = str(node.get("id", ""))
    if node_id.startswith("link:") and "|" in node_id:
        return "netns:" + node_id.removeprefix("link:").split("|", 1)[0]
    return f"netns:{_GLOBAL}"


def _port_bridges(port_id: str, live: Graph, index: Mapping[str, set[str]]) -> list[str]:
    bridges = [
        holder
        for holder in sorted(index.get(port_id, ()))
        if live.get(holder, {}).get("kind") == "ovs.bridge"
    ]
    ref = _fields(live.get(port_id, {})).get("bridgeRef")
    if isinstance(ref, str) and ref in live and ref not in bridges:
        bridges.append(ref)
    return bridges


def find(steps: Iterable[Any], live: Graph, leftovers: Iterable[str]) -> list[Release]:
    """The leftovers holding a single resource the plan claims."""
    step_list = list(steps)
    # A container is released by its natural key even though the cleanup
    # never takes it (cleanup.NEVER_CLEANED): it is a leftover here.
    left = set(leftovers) | {
        node_id for node_id, node in live.items() if node.get("kind") == "docker.container"
    }
    claimed = claims(step_list, live)
    if not claimed:
        return []
    planned_nodes = _planned_nodes(step_list)
    wanted_ports = _wanted_ovs_ports(step_list)
    physical_refs = {
        str(step.ref)
        for step in step_list
        if type(step).__name__ == "NetnsLinkPrimitive" and getattr(step, "kind", None) == "physical"
    }
    index = _holders_index(live)
    out: list[Release] = []
    seen: set[str] = set()
    for node_id, key in (
        (node_id, key) for node_id, node in live.items() for key in all_keys(node, live)
    ):
        planned = claimed.get(key)
        if planned is None:
            continue
        for held in _held(node_id, live, index):
            # The planned node itself is where it belongs: never released.
            if held in seen or held == planned:
                continue
            if held == node_id and _is_host_link(held, planned, live, planned_nodes, physical_refs):
                # Never delete a host/physical link (including LXC veths). If
                # it is sitting in a leftover netns of ours, move it back to
                # the root netns so the claiming step can pick it up.
                ns_ref = _netns_ref(live[held])
                if ns_ref != f"netns:{_GLOBAL}" and (ns_ref in left or held in left):
                    seen.add(held)
                    out.append(Release(held, key, planned, move_back=True))
                continue
            if (
                held != node_id
                and live.get(held, {}).get("kind") == "link"
                and planned.startswith(f"link:{_GLOBAL}|")
            ):
                # A leftover child link (e.g. an unrelated VLAN) stacked on a
                # root-netns parent does not block creating other VLANs/ports
                # on that parent — leave it for end-of-run cleanup.
                continue
            # A port the plan wants too (same id) is still held when the
            # bridge carrying it is a leftover; a port on one of our kept
            # bridges that is no longer wanted there (e.g. a physical NIC
            # whose port was marked host by owners._physical) is released too.
            is_ovs_port = live.get(held, {}).get("kind") == "ovs.port"
            bridges = _port_bridges(held, live, index) if is_ovs_port else []
            on_old_bridge = any(bridge in left for bridge in bridges)
            stale_on_our_bridge = any(
                live.get(bridge, {}).get("owner") == OVN_FABRIC
                and (bridge, held) not in wanted_ports
                for bridge in bridges
            )
            if held in left or on_old_bridge or stale_on_our_bridge:
                seen.add(held)
                out.append(Release(held, key, planned))
    return out


def blocked(steps: Iterable[Any], live: Graph, leftovers: Iterable[str]) -> list[Blocker]:
    """Claimed host/physical links still held by a foreign (non-ovn-fabric)
    bridge or netns that release before claim will not touch."""
    step_list = list(steps)
    claimed = claims(step_list, live)
    if not claimed:
        return []
    planned_nodes = _planned_nodes(step_list)
    wanted_ports = _wanted_ovs_ports(step_list)
    physical_refs = {
        str(step.ref)
        for step in step_list
        if type(step).__name__ == "NetnsLinkPrimitive" and getattr(step, "kind", None) == "physical"
    }
    released_ids = {item.node_id for item in find(step_list, live, leftovers)}
    index = _holders_index(live)
    out: list[Blocker] = []
    seen: set[tuple[str, str]] = set()
    for node_id, key in (
        (node_id, key) for node_id, node in live.items() for key in all_keys(node, live)
    ):
        planned = claimed.get(key)
        if planned is None or not _is_host_link(
            node_id, planned, live, planned_nodes, physical_refs
        ):
            continue
        if node_id != planned and node_id not in released_ids:
            ns_ref = _netns_ref(live[node_id])
            if ns_ref != f"netns:{_GLOBAL}":
                owner = str(live.get(ns_ref, {}).get("owner") or "unknown")
                if (node_id, ns_ref) not in seen:
                    seen.add((node_id, ns_ref))
                    out.append(Blocker(node_id, ns_ref, owner, key, planned))
        for held in _held(node_id, live, index):
            if held in released_ids or live.get(held, {}).get("kind") != "ovs.port":
                continue
            for bridge in _port_bridges(held, live, index):
                if (bridge, held) in wanted_ports:
                    continue
                owner = str(live.get(bridge, {}).get("owner") or "unknown")
                if (held, bridge) not in seen:
                    seen.add((held, bridge))
                    out.append(Blocker(held, bridge, owner, key, planned))
    return out
