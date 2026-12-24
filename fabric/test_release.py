from __future__ import annotations

import unittest
from typing import Any
from unittest import mock

from . import release

G = "*global*"


def _live() -> dict[str, dict[str, Any]]:
    """The 131 case: the VLAN still a port of the old bridge (a leftover)."""
    nodes: list[dict[str, Any]] = [
        {
            "id": f"link:{G}|ovnkern",
            "kind": "link",
            "linkKind": "physical",
            "mac": "bc:24:11:e8:68:a8",
        },
        {
            "id": f"link:{G}|ovnkern.1131",
            "kind": "link",
            "linkKind": "vlan",
            "vlanId": 1131,
            "linkRef": f"link:{G}|ovnkern",
        },
        {"id": "ovs.iface:ovnkern.1131", "kind": "ovs.iface", "name": "ovnkern.1131"},
        {
            "id": "ovs.port:ovnkern.1131",
            "kind": "ovs.port",
            "ifaceRefs": ["ovs.iface:ovnkern.1131"],
        },
        {"id": "ovs.bridge:br-old", "kind": "ovs.bridge", "portRefs": ["ovs.port:ovnkern.1131"]},
        {"id": "ovs.bridge:br-keep", "kind": "ovs.bridge", "portRefs": []},
    ]
    return {n["id"]: n for n in nodes}


class PlannedTest(unittest.TestCase):
    def test_a_moved_tunnel_releases_the_old_one(self) -> None:
        from ladops.linux_net import key_hash

        from .primitives.host import HostPrimitive

        host = HostPrimitive("h")
        conf = "[Interface]\nPrivateKey = c2VjcmV0\nAddress = 10.64.0.2/32\n"
        wg = host.netns("ns-new").wireguard("wg0", "/etc/wg0.conf", conf)
        zt = host.docker("home-vpn-zerotier", "img", natural_key="zt:17167e57d7")
        live = {
            "link:ns-old|wg0": {
                "id": "link:ns-old|wg0",
                "kind": "link",
                "linkKind": "wireguard",
                "wgKeyHash": key_hash("c2VjcmV0"),
            },
            "docker.container:router-zerotier-v2": {
                "id": "docker.container:router-zerotier-v2",
                "kind": "docker.container",
                "naturalKeyLabel": "zt:17167e57d7",
            },
        }
        found = release.find([wg, zt], live, list(live))
        self.assertEqual(
            sorted(r.node_id for r in found),
            ["docker.container:router-zerotier-v2", "link:ns-old|wg0"],
        )
        # The secret is never part of a key.
        self.assertTrue(all("c2VjcmV0" not in r.key for r in found))


class ClaimantTest(unittest.TestCase):
    def test_the_planned_node_itself_is_never_released(self) -> None:
        from .primitives.host import HostPrimitive

        zt = HostPrimitive("h").docker("home-vpn-zerotier", "img", natural_key="zt:17167e57d7")
        live = {
            "docker.container:home-vpn-zerotier": {
                "id": "docker.container:home-vpn-zerotier",
                "kind": "docker.container",
                "naturalKeyLabel": "zt:17167e57d7",
            }
        }
        self.assertEqual(release.find([zt], live, list(live)), [])


class FindTest(unittest.TestCase):
    def test_the_old_bridge_holding_a_claimed_vlan_is_released(self) -> None:
        claimed = {"vlan:nic:bc:24:11:e8:68:a8|1131": f"link:{G}|ovnkern.1131"}
        left = ["ovs.bridge:br-old", "ovs.bridge:br-keep", "ovs.port:ovnkern.1131"]
        with mock.patch.object(release, "claims", return_value=claimed):
            found = release.find([], _live(), left)
        # The port is released; the old bridge stays a leftover for the end.
        self.assertEqual([r.node_id for r in found], ["ovs.port:ovnkern.1131"])
        self.assertTrue(all(r.key == "vlan:nic:bc:24:11:e8:68:a8|1131" for r in found))

    def test_a_port_the_plan_wants_too_is_released_off_the_old_bridge(self) -> None:
        # The new plan claims the same port id; only the old bridge is left.
        claimed = {"vlan:nic:bc:24:11:e8:68:a8|1131": f"link:{G}|ovnkern.1131"}
        with mock.patch.object(release, "claims", return_value=claimed):
            found = release.find([], _live(), ["ovs.bridge:br-old"])
        self.assertEqual([r.node_id for r in found], ["ovs.port:ovnkern.1131"])

    def test_a_netns_is_no_holder_of_its_links(self) -> None:
        live = _live()
        live["netns:ns-x"] = {
            "id": "netns:ns-x",
            "kind": "netns",
            "linkRefs": [f"link:{G}|ovnkern.1131"],
        }
        claimed = {"vlan:nic:bc:24:11:e8:68:a8|1131": f"link:{G}|ovnkern.1131"}
        with mock.patch.object(release, "claims", return_value=claimed):
            found = release.find([], live, ["netns:ns-x"])
        self.assertEqual(found, [])

    def test_nothing_is_released_when_its_holder_is_still_wanted(self) -> None:
        claimed = {"vlan:nic:bc:24:11:e8:68:a8|1131": f"link:{G}|ovnkern.1131"}
        with mock.patch.object(release, "claims", return_value=claimed):
            self.assertEqual(release.find([], _live(), ["ovs.bridge:br-keep"]), [])

    def test_nothing_claimed_nothing_released(self) -> None:
        with mock.patch.object(release, "claims", return_value={}):
            self.assertEqual(release.find([], _live(), ["ovs.bridge:br-old"]), [])


if __name__ == "__main__":
    unittest.main()


class AddressTest(unittest.TestCase):
    """ADR 0011 §3a: a leftover router port holding an address the plan pins
    on the same switch is released before the new port claims it."""

    def test_a_leftover_port_on_a_claimed_address_is_released(self) -> None:
        from .primitives.ovn import OVNNbCtlLrp, OVNNbCtlLsp

        live: dict[str, dict[str, Any]] = {
            "ovn.lr:r1": {"id": "ovn.lr:r1", "kind": "ovn.lr", "portRefs": ["ovn.lrp:r1|lrp-old"]},
            "ovn.lsp:core|lsp-old": {
                "id": "ovn.lsp:core|lsp-old",
                "kind": "ovn.lsp",
                "switchRef": "ovn.ls:core",
                "options": {"router-port": "lrp-old"},
            },
            "ovn.lrp:r1|lrp-old": {
                "id": "ovn.lrp:r1|lrp-old",
                "kind": "ovn.lrp",
                "name": "lrp-old",
                "routerRef": "ovn.lr:r1",
                "networks": ["172.21.0.5/24"],
            },
        }
        steps = [
            OVNNbCtlLrp("r1", "lrp-new", "00:00:ac:15:00:05", ("172.21.0.5/24",)),
            OVNNbCtlLsp(
                "core",
                "lsp-new",
                type="router",
                addresses=("router",),
                options=(("router-port", "lrp-new"),),
            ),
        ]
        found = release.find(steps, live, ["ovn.lrp:r1|lrp-old", "ovn.lsp:core|lsp-old"])
        self.assertEqual(
            [(r.node_id, r.key, r.claimed_by) for r in found],
            [("ovn.lrp:r1|lrp-old", "addr:ovn.ls:core|172.21.0.5", "ovn.lrp:r1|lrp-new")],
        )

    def test_another_switch_with_the_same_address_is_no_clash(self) -> None:
        from .primitives.ovn import OVNNbCtlLrp, OVNNbCtlLsp

        live: dict[str, dict[str, Any]] = {
            "ovn.lsp:other|lsp-old": {
                "id": "ovn.lsp:other|lsp-old",
                "kind": "ovn.lsp",
                "switchRef": "ovn.ls:other",
                "options": {"router-port": "lrp-old"},
            },
            "ovn.lrp:r1|lrp-old": {
                "id": "ovn.lrp:r1|lrp-old",
                "kind": "ovn.lrp",
                "name": "lrp-old",
                "networks": ["172.21.0.5/24"],
            },
        }
        steps = [
            OVNNbCtlLrp("r1", "lrp-new", "00:00:ac:15:00:05", ("172.21.0.5/24",)),
            OVNNbCtlLsp(
                "core",
                "lsp-new",
                type="router",
                addresses=("router",),
                options=(("router-port", "lrp-new"),),
            ),
        ]
        self.assertEqual(release.find(steps, live, ["ovn.lrp:r1|lrp-old"]), [])


class PhysicalLinkReleaseTest(unittest.TestCase):
    """Physical/LXC links moved into a netns or attached to a new OVS bridge
    release an old OVS port or old netns holding them, never delete the link,
    and never touch foreign bridges/namespaces."""

    def _ovs_live(
        self,
        *,
        link_kind: str = "physical",
        bridge: str = "br-old",
        bridge_owner: str = "ovn-fabric",
        port_owner: str = "host",
    ) -> dict[str, dict[str, Any]]:
        nodes: list[dict[str, Any]] = [
            {
                "id": f"link:{G}|o200",
                "kind": "link",
                "ifname": "o200",
                "linkKind": link_kind,
                "mac": "bc:24:11:aa:bb:cc",
                "netnsRef": f"netns:{G}",
                "owner": "host" if link_kind == "physical" else "ovn-fabric",
            },
            {
                "id": "ovs.iface:o200",
                "kind": "ovs.iface",
                "name": "o200",
                "portRef": "ovs.port:o200",
                "owner": port_owner,
            },
            {
                "id": "ovs.port:o200",
                "kind": "ovs.port",
                "name": "o200",
                "bridgeRef": f"ovs.bridge:{bridge}",
                "ifaceRefs": ["ovs.iface:o200"],
                "owner": port_owner,
            },
            {
                "id": f"ovs.bridge:{bridge}",
                "kind": "ovs.bridge",
                "name": bridge,
                "portRefs": ["ovs.port:o200"],
                "owner": bridge_owner,
            },
        ]
        return {n["id"]: n for n in nodes}

    def test_physical_link_moved_to_netns_releases_old_ovs_port(self) -> None:
        from .primitives.host import HostPrimitive

        step = HostPrimitive("h").netns("ofab-wan").add_link("o200", "physical")
        live = self._ovs_live(link_kind="physical", bridge="br-old", port_owner="host")
        found = release.find([step], live, ["ovs.bridge:br-old"])
        self.assertEqual(
            found,
            [
                release.Release(
                    "ovs.port:o200", "nic:bc:24:11:aa:bb:cc", "link:ofab-wan|o200", move_back=False
                )
            ],
        )
        self.assertEqual(release.blocked([step], live, ["ovs.bridge:br-old"]), [])

    def test_lxc_veth_link_releases_ovs_port_without_deleting_link(self) -> None:
        from .primitives.host import HostPrimitive

        step = HostPrimitive("h").netns("ofab-wan").add_link("o200", "physical")
        live = self._ovs_live(link_kind="veth", bridge="br-old", port_owner="ovn-fabric")
        # Even if the root link itself appeared in leftovers, it must never be deleted.
        found = release.find([step], live, [f"link:{G}|o200", "ovs.bridge:br-old", "ovs.port:o200"])
        self.assertEqual([r.node_id for r in found], ["ovs.port:o200"])
        self.assertFalse(any(r.node_id == f"link:{G}|o200" for r in found))

    def test_physical_link_releases_stale_port_on_kept_our_bridge(self) -> None:
        from .primitives.host import HostPrimitive

        step = HostPrimitive("h").netns("ofab-wan").add_link("o200", "physical")
        live = self._ovs_live(
            link_kind="physical", bridge="br-keep", bridge_owner="ovn-fabric", port_owner="host"
        )
        # br-keep is still wanted (not in leftovers), but o200 is no longer a port on it.
        found = release.find([step], live, [])
        self.assertEqual([r.node_id for r in found], ["ovs.port:o200"])

    def test_physical_link_in_old_netns_is_moved_back_not_deleted(self) -> None:
        from .primitives.host import HostPrimitive

        for link_kind in ("physical", "veth"):
            step = HostPrimitive("h").netns("ofab-wan").add_link("o200", "physical")
            live: dict[str, dict[str, Any]] = {
                "netns:ovn-wan": {"id": "netns:ovn-wan", "kind": "netns", "owner": "ovn-fabric"},
                "link:ovn-wan|o200": {
                    "id": "link:ovn-wan|o200",
                    "kind": "link",
                    "ifname": "o200",
                    "linkKind": link_kind,
                    "mac": "bc:24:11:aa:bb:cc",
                    "netnsRef": "netns:ovn-wan",
                    "owner": "host" if link_kind == "physical" else "ovn-fabric",
                },
            }
            found = release.find([step], live, ["netns:ovn-wan"])
            self.assertEqual(len(found), 1, link_kind)
            self.assertEqual(found[0].node_id, "link:ovn-wan|o200")
            self.assertTrue(found[0].move_back, link_kind)

    def test_foreign_bridge_or_netns_is_not_released_and_reported_as_blocked(self) -> None:
        from .primitives.host import HostPrimitive

        step = HostPrimitive("h").netns("ofab-wan").add_link("o200", "physical")
        live = self._ovs_live(
            link_kind="physical",
            bridge="br-int",
            bridge_owner="ovn-controller",
            port_owner="ovn-controller",
        )
        self.assertEqual(release.find([step], live, []), [])
        blockers = release.blocked([step], live, [])
        self.assertEqual(
            [(b.node_id, b.holder_id, b.owner) for b in blockers],
            [("ovs.port:o200", "ovs.bridge:br-int", "ovn-controller")],
        )

        ns_live: dict[str, dict[str, Any]] = {
            "netns:cni-1": {"id": "netns:cni-1", "kind": "netns", "owner": "host"},
            "link:cni-1|o200": {
                "id": "link:cni-1|o200",
                "kind": "link",
                "ifname": "o200",
                "linkKind": "veth",
                "mac": "bc:24:11:aa:bb:cc",
                "netnsRef": "netns:cni-1",
                "owner": "host",
            },
        }
        self.assertEqual(release.find([step], ns_live, []), [])
        ns_blockers = release.blocked([step], ns_live, [])
        self.assertEqual(
            [(b.node_id, b.holder_id, b.owner) for b in ns_blockers],
            [("link:cni-1|o200", "netns:cni-1", "host")],
        )

    def test_ovs_port_claims_physical_link_off_old_bridge_or_old_netns(self) -> None:
        from .primitives.host import HostPrimitive

        step = HostPrimitive("h").ovs_port("br-new", "o200")
        live = self._ovs_live(link_kind="physical", bridge="br-old", port_owner="host")
        found = release.find([step], live, ["ovs.bridge:br-old"])
        self.assertEqual([r.node_id for r in found], ["ovs.port:o200"])

        # Already on br-new: nothing released, nothing blocked.
        kept = self._ovs_live(link_kind="physical", bridge="br-new", port_owner="host")
        self.assertEqual(release.find([step], kept, []), [])
        self.assertEqual(release.blocked([step], kept, []), [])

        # Trapped in an old leftover netns: moved back to root netns.
        ns_live: dict[str, dict[str, Any]] = {
            "netns:ovn-wan": {"id": "netns:ovn-wan", "kind": "netns", "owner": "ovn-fabric"},
            "link:ovn-wan|o200": {
                "id": "link:ovn-wan|o200",
                "kind": "link",
                "ifname": "o200",
                "linkKind": "physical",
                "mac": "bc:24:11:aa:bb:cc",
                "netnsRef": "netns:ovn-wan",
                "owner": "host",
            },
        }
        ns_found = release.find([step], ns_live, ["netns:ovn-wan"])
        self.assertEqual(
            [(r.node_id, r.move_back) for r in ns_found], [("link:ovn-wan|o200", True)]
        )

    def test_vlan_parent_trapped_in_leftover_netns_is_moved_back(self) -> None:
        from .primitives.host import HostPrimitive

        host = HostPrimitive("h")
        for step in (
            host.rootNs().add_vlan("ovnkern", "ovnkern.2143", 2143),
            host.netns("ofab-wan").add_link("ovnkern.2143", "vlan", parent="ovnkern", vlan_id=2143),
        ):
            live: dict[str, dict[str, Any]] = {
                "netns:meno": {"id": "netns:meno", "kind": "netns", "owner": "ovn-fabric"},
                "link:meno|ovnkern": {
                    "id": "link:meno|ovnkern",
                    "kind": "link",
                    "ifname": "ovnkern",
                    "linkKind": "veth",
                    "mac": "bc:24:11:e0:dd:ba",
                    "netnsRef": "netns:meno",
                    "owner": "ovn-fabric",
                },
            }
            found = release.find([step], live, ["netns:meno", "link:meno|ovnkern"])
            self.assertEqual(
                [(r.node_id, r.claimed_by, r.move_back) for r in found],
                [("link:meno|ovnkern", f"link:{G}|ovnkern", True)],
            )

    def test_vlan_parent_in_root_netns_does_not_release_unrelated_child_vlans(self) -> None:
        from .primitives.host import HostPrimitive

        step = HostPrimitive("h").rootNs().add_vlan("ovnkern", "ovnkern.2143", 2143)
        live: dict[str, dict[str, Any]] = {
            f"link:{G}|ovnkern": {
                "id": f"link:{G}|ovnkern",
                "kind": "link",
                "ifname": "ovnkern",
                "linkKind": "physical",
                "mac": "bc:24:11:e0:dd:ba",
                "netnsRef": f"netns:{G}",
                "owner": "host",
            },
            f"link:{G}|ovnkern.9999": {
                "id": f"link:{G}|ovnkern.9999",
                "kind": "link",
                "ifname": "ovnkern.9999",
                "linkKind": "vlan",
                "vlanId": 9999,
                "linkRef": f"link:{G}|ovnkern",
                "netnsRef": f"netns:{G}",
                "owner": "ovn-fabric",
            },
        }
        self.assertEqual(release.find([step], live, [f"link:{G}|ovnkern.9999"]), [])
