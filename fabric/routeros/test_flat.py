from __future__ import annotations

import unittest

from protocol import generated as pt

from .flat import project
from .test_vrf import ipnet, lrp, masq_group


def segment(name: str, port: str) -> pt.OvnLsNode:
    iface = pt.OvnLsIfacePhysical(kind="physical", name=port, bridge=f"br-{name}")
    return pt.OvnLsNode(
        id=f"ls:{name}",
        kind="ovn.ls",
        key=pt.OvnLsKey(name=name),
        data=pt.OvnLsData(interfaces=[pt.OvnLsInterface(host="h", iface=iface)]),
    )


def route(router: str, prefix: str, owner: str) -> pt.Ipv4RouteNode:
    return pt.Ipv4RouteNode(
        id=f"ipv4.route:{router}|{prefix}",
        kind="ipv4.route",
        key=pt.RouteKey(ovnrouter=router, prefix=prefix),
        data=pt.RouteData(
            domain="d",
            metric=1,
            securityGroups=[],
            nexthop=pt.AddrRef(family=pt.Family.ipv4, net="ipnet:x", owner=owner),
        ),
    )


def uplink(name: str, port: str) -> pt.KernelRouterNode:
    via = pt.AddrRef(family=pt.Family.ipv4, net="ipnet:wan", owner="gw", host=1)
    return pt.KernelRouterNode(
        id=f"kernelrouter:{name}|side:right",
        kind="kernel.router",
        key=pt.KernelRouterKey(name=name, side=pt.Side.right),
        data=pt.KernelRouterData(
            host="host:h",
            ifaces=[
                pt.KernelRouterInterface(
                    host="h", iface=pt.KernelIfacePhysical(kind="physical", name=port)
                )
            ],
            routes=[pt.KernelRouterRoute(dst="0.0.0.0/0", via=via)],
        ),
    )


def with_vpn(nodes: list[pt.Model], build: pt.DockerBuild | None = None) -> list[pt.Model]:
    """two_networks() plus a tunnel gateway of lan's tenant: a leg into router
    `a` and one out through router `n`."""
    links: list[tuple[str, str, str, str]] = [
        ("core", "v", "10.9.1.0/28", "left"),
        ("up", "n", "10.9.2.0/28", "right"),
    ]
    masq = pt.SecurityGroupRef(name="m", render=pt.Render.kernel)
    app = pt.DockerApp(
        image="vpn/image",
        kind="docker",
        name="vpn",
        build=build,
        cmd=["/bin/sh", "-c", "daemon up"],
        run=["--entrypoint", "", "-e", "A=1", "--dns", "1.1.1.1"],
        securityGroups=[masq],
        stateFiles=[pt.StateFile(path="/var/lib/vpn/state", content="seed", keep=True)],
        tunnel=pt.Tunnel(iface="tun0", routes=[]),
        volumes=[pt.Volume(host="/var/lib/vpn", container="/state")],
    )
    for link, router, prefix, side in links:
        net = f"ipnet:ls:{link}"
        nodes += [ipnet(net, prefix), lrp(router, link, f"ls:{link}", net, 1)]
        nodes.append(
            pt.KernelRouterNode(
                id=f"kernelrouter:vpn|side:{side}",
                kind="kernel.router",
                key=pt.KernelRouterKey(name="vpn", side=pt.Side(side)),
                data=pt.KernelRouterData(
                    host="host:h",
                    ipaddrs=[pt.LogicalIP(net=net, owner=f"vpn|{side}", host=2)],
                    routes=(
                        [
                            pt.KernelRouterRoute(
                                dst="10.0.1.0/24",
                                via=pt.AddrRef(family=pt.Family.ipv4, net=net, owner="gw", host=1),
                            )
                        ]
                        if side == "left"
                        else []
                    ),
                    apps=[app] if side == "right" else [],
                ),
            )
        )
    nodes.append(masq_group("m"))
    nodes.append(route("v", "100.64.0.0/16", "kernelrouter:vpn|side:left"))
    nodes.append(route("n", "0.0.0.0/0", "kernelrouter:wan|side:left"))
    return nodes


def two_networks() -> list[pt.Model]:
    """lan reaches iso through a transit router; iso has no way out."""
    return [
        ipnet("ipnet:lan", "10.0.1.0/24"),
        ipnet("ipnet:iso", "10.0.2.0/24"),
        ipnet("ipnet:wan", "192.0.2.0/24"),
        segment("lan", "ether2"),
        segment("iso", "ether3"),
        lrp("a", "lan", "ls:lan", "ipnet:lan", 1),
        lrp("b", "iso", "ls:iso", "ipnet:iso", 1),
        route("a", "0.0.0.0/0", "kernelrouter:wan|side:left"),
        route("a", "10.0.2.0/24", "ovnrouter:b|lrp:x"),
        uplink("wan", "ether1"),
    ]


class FlatTest(unittest.TestCase):
    def test_a_vrf_per_tenant_and_per_kernel_router(self) -> None:
        script, _warnings = project(two_networks())
        # the pause sits between the VRFs and the first route
        first, second = script.split("\n:delay 2s\n")
        for wanted in (
            "/ip vrf add name=vrf-d interfaces=ether2 ",
            "/ip vrf add name=vrf-b interfaces=ether3 ",
            "/ip vrf add name=vrf-wan interfaces=ether1 ",
        ):
            self.assertIn(wanted, first)
        self.assertNotIn("route add", first)
        for wanted in (
            "dst-address=0.0.0.0/0 gateway=192.0.2.1@vrf-wan routing-table=vrf-wan",
            "dst-address=0.0.0.0/0 gateway=192.0.2.1@vrf-wan routing-table=vrf-d",
            "dst-address=10.0.1.0/24 gateway=ether2@vrf-d routing-table=vrf-wan",  # replies
            "dst-address=10.0.2.0/24 gateway=ether3@vrf-b routing-table=vrf-d",
            "dst-address=10.0.1.0/24 gateway=ether2@vrf-d routing-table=vrf-b",
        ):
            self.assertIn(wanted, second)
        # `main`, and so the router's management, is not touched
        self.assertNotIn("routing-table=main", script)
        for line in second.splitlines():
            if "route add" in line:
                self.assertIn("routing-table=", line)
        # no rule depends on which interface a VRF packet shows
        self.assertNotIn("-interface=", script)
        self.assertIn("action=drop src-address=10.0.2.0/24 dst-address-list=!fabric-lan", script)
        self.assertIn("action=accept src-address=10.0.1.0/24 dst-address=10.0.2.0/24", second)
        self.assertNotIn("accept src-address=10.0.2.0/24 dst-address=10.0.1.0/24", second)

    def test_masquerade_is_by_source_network(self) -> None:
        nodes = two_networks()
        nodes.append(masq_group("m"))
        for node in nodes:
            if isinstance(node, pt.KernelRouterNode):
                node.data.securityGroups = [pt.SecurityGroupRef(name="m", render=pt.Render.kernel)]
        script, _warnings = project(nodes)
        self.assertIn(
            "action=masquerade src-address=10.0.1.0/24 dst-address-list=!fabric-lan", script
        )
        self.assertNotIn("action=masquerade src-address=10.0.2.0/24", script)

    def test_the_wan_distance_is_set_on_the_default_route_in_its_vrf(self) -> None:
        script, _warnings = project(two_networks(), wan_distance=10)
        self.assertIn("gateway=192.0.2.1@vrf-wan routing-table=vrf-wan distance=10", script)
        self.assertNotIn("routing-table=vrf-d distance", script)
        with self.assertRaises(ValueError):
            project(two_networks(), wan_distance=0)

    def test_a_network_overlapping_another_tenant_is_left_out(self) -> None:
        nodes = two_networks()
        for node in nodes:
            if isinstance(node, pt.IpNetNode) and node.id == "ipnet:lan":
                node.data.ipv4 = "10.0.2.0/25"  # inside iso's /24
        script, warnings = project(nodes)
        self.assertTrue(any("overlaps" in w and "left out" in w for w in warnings))
        # ls:iso sorts first and stays
        self.assertIn("interface=ether3", script)
        self.assertNotIn("ether2", script)
        self.assertNotIn("10.0.2.0/25", script)

    def test_a_shared_segment_is_traced_from_the_router_its_services_use(self) -> None:
        nodes = two_networks()
        # router c is on lan too, sorts after a, and has only a way out
        port = lrp("c", "lan2", "ls:lan", "ipnet:lan", 2)
        via = pt.AddrRef(family=pt.Family.ipv4, net="ipnet:lan", owner="ovnrouter:c|lrp:lan2")
        port.data.serviceRefs = [
            pt.ServiceRef(
                name="lan",
                service="kernel.app.container:x",
                routes=[pt.KernelRouterRoute(dst="0.0.0.0/0", via=via)],
            )
        ]
        nodes += [port, route("c", "0.0.0.0/0", "kernelrouter:wan|side:left")]
        script, _warnings = project(nodes)
        self.assertNotIn("accept src-address=10.0.1.0/24 dst-address=10.0.2.0/24", script)

    def test_a_segment_without_addresses_is_not_a_network(self) -> None:
        nodes = two_networks()
        port = lrp("d", "off", "ls:off", "ipnet:lan", 3)
        port.data.addresses = []
        nodes += [segment("off", "ether4"), port]
        script, warnings = project(nodes)
        self.assertNotIn("ether4", script)
        self.assertTrue(any(w.startswith("ls:off: has no address") for w in warnings))

    def test_iface_renames_a_generated_vlan(self) -> None:
        nodes = two_networks()
        vlan = pt.KernelIfaceVlan(
            kind="vlan", vlanId=100, vlanParent=pt.VlanParent2(kind="physical", name="ether1")
        )
        for node in nodes:
            if isinstance(node, pt.KernelRouterNode):
                node.data.ifaces = [pt.KernelRouterInterface(host="h", iface=vlan)]
        script, _ = project(nodes, ifaces={"vlan100-ether1": "wan"}, keep_wan=True)
        full, _ = project(nodes, ifaces={"vlan100-ether1": "wan"})
        self.assertIn("name=vrf-wan interfaces=wan ", full)
        self.assertNotIn("vlan100", script)

    def test_only_a_slash_64_is_advertised(self) -> None:
        nodes = two_networks()
        for node in nodes:
            if isinstance(node, pt.IpNetNode) and node.id == "ipnet:lan":
                node.data.ipv6 = "fd00:1::/112"
            if isinstance(node, pt.IpNetNode) and node.id == "ipnet:iso":
                node.data.ipv6 = "fd00:2::/64"
            if isinstance(node, pt.OvnLrpNode):
                node.data.ipv6RaConfigs = pt.Ipv6RaConfigs(
                    address_mode="slaac", send_periodic="true"
                )
        script, warnings = project(nodes)
        self.assertIn("/112 interface=ether2 advertise=no", script)
        self.assertIn("/64 interface=ether3 advertise=yes", script)
        self.assertTrue(any("is not a /64" in w for w in warnings))

    def test_a_container_joins_its_network_and_delete_removes_it(self) -> None:
        nodes = two_networks()
        for node in nodes:
            if isinstance(node, pt.OvnLrpNode) and node.data.l2Segment == "ls:lan":
                node.data.serviceRefs = [
                    pt.ServiceRef(
                        name="lan",
                        service="kernel.app.container:dns",
                        ipaddrs=[pt.LogicalIP(net="ipnet:lan", owner="dns|nic:lan", host=5)],
                    )
                ]
        nodes.append(
            pt.KernelAppContainerNode(
                id="kernel.app.container:dns",
                kind="kernel.app.container",
                key=pt.KernelServiceKey(name="dns"),
                data=pt.KernelAppContainerData(
                    host="host:h", image="coredns/coredns", env={"A": "1", "B": "2"}
                ),
            )
        )
        script, _warnings = project(nodes)
        for wanted in (
            "/interface veth add name=veth-dns-lan address=10.0.1.5/24",
            "/interface bridge port add bridge=br-lan interface=veth-dns-lan",
            "/interface bridge port add bridge=br-lan interface=ether2",
            "/ip vrf add name=vrf-d interfaces=br-lan ",
            "/container add name=dns remote-image=coredns/coredns interface=veth-dns-lan",
        ):
            self.assertIn(wanted, script)
        delete, _ = project(nodes, action="delete")
        self.assertEqual(delete.count('/container envs remove [find list="dns"]'), 1)
        order = [
            delete.index(text)
            for text in (
                "/container stop",
                "/container remove",
                "/interface bridge port remove",
                "/interface veth remove",
            )
        ]
        self.assertEqual(order, sorted(order))

    def test_a_sidecar_shares_the_veth_and_is_started_after_its_container(self) -> None:
        nodes = two_networks()
        for node in nodes:
            if isinstance(node, pt.OvnLrpNode) and node.data.l2Segment == "ls:lan":
                node.data.serviceRefs = [
                    pt.ServiceRef(
                        name="lan",
                        service="kernel.app.container:dns",
                        ipaddrs=[pt.LogicalIP(net="ipnet:lan", owner="dns|nic:lan", host=5)],
                    )
                ]
        configure = pt.Sidecar(
            name="conf",
            image="denoland/deno:alpine",
            cmd=["run", "--allow-read=/config,/certs", "/s.ts"],
        )
        nodes.append(
            pt.KernelAppContainerNode(
                id="kernel.app.container:dns",
                kind="kernel.app.container",
                key=pt.KernelServiceKey(name="dns"),
                data=pt.KernelAppContainerData(host="host:h", image="dns", sidecars=[configure]),
            )
        )
        script, warnings = project(nodes)
        self.assertEqual(script.count("/interface veth add"), 1)
        self.assertIn(
            "name=dns-conf remote-image=denoland/deno:alpine interface=veth-dns-lan", script
        )
        # commas cannot be passed as cmd: a mounted start script holds them
        self.assertIn("entrypoint=/bin/sh cmd=/ovn-fabric-cmd.sh", script)
        self.assertIn("--allow-read=/config,/certs", script)
        self.assertLess(
            script.index('/container start [find name="dns"]'),
            script.index("/container add name=dns-conf"),
        )
        self.assertFalse([w for w in warnings if "cmd" in w or "sidecar" in w])
        delete, _ = project(nodes, action="delete")
        self.assertIn('/container remove [find name="dns-conf"]', delete)

    def test_a_vpn_gateway_is_a_container_with_a_leg_in_each_vrf(self) -> None:
        script, _warnings = project(with_vpn(two_networks()))
        for wanted in (
            "/interface veth add name=veth-vpn-core address=10.9.1.2/28 ",
            "/interface veth add name=veth-vpn-up address=10.9.2.2/28 gateway=10.9.2.1 ",
            "/ip vrf add name=vrf-d interfaces=ether2,veth-vpn-core ",
            "/ip vrf add name=vrf-wan interfaces=ether1,veth-vpn-up ",
            "dst-address=100.64.0.0/16 gateway=10.9.1.2@vrf-d routing-table=vrf-d",
            "action=accept src-address=10.0.1.0/24 dst-address=100.64.0.0/16",
            "action=accept src-address=100.64.0.0/16 dst-address=10.0.1.0/24",
            "address-list add list=fabric-lan address=100.64.0.0/16",
            "name=vpn remote-image=vpn/image interface=veth-vpn-core,veth-vpn-up",
            "dns=1.1.1.1 envlists=vpn",
            ':if ([:len [/file/find name="disk1/var/lib/vpn/state"]] = 0)',
            "ip route replace 10.0.1.0/24 via 10.9.1.1",
            "ip -4 rule add pref 0 from all lookup local",
            "iptables -t nat -A POSTROUTING -o tun0 -j MASQUERADE",
            "daemon up",
        ):
            self.assertIn(wanted, script)
        # the node's own state is never removed
        delete, _ = project(with_vpn(two_networks()), action="delete")
        self.assertNotIn("disk1/var/lib/vpn/state", delete)
        self.assertIn('/container remove [find name="vpn"]', delete)

    def test_a_vpn_identity_is_written_and_its_own_files_are_kept(self) -> None:
        nodes = with_vpn(two_networks())
        for node in nodes:
            if isinstance(node, pt.KernelRouterNode):
                for app in node.data.apps or []:
                    if isinstance(app, pt.DockerApp):
                        app.identity = pt.Identity(public="the-public", secret="the-secret")
                        app.stateFiles = [pt.StateFile(path="/var/lib/vpn/net.conf")]
                        app.volumes = [
                            pt.Volume(host="/var/lib/vpn", container="/var/lib/zerotier-one")
                        ]
        script, _warnings = project(nodes)
        for wanted in (
            'name=disk1/var/lib/vpn/identity.public contents="the-public"',
            'name=disk1/var/lib/vpn/identity.secret contents="the-secret"',
            ':if ([:len [/file/find name="disk1/var/lib/vpn/net.conf"]] = 0)',
        ):
            self.assertIn(wanted, script)
        delete, _ = project(nodes, action="delete")
        self.assertNotIn("net.conf", delete)

    def test_a_vpn_that_has_to_be_built_is_left_out(self) -> None:
        build = pt.DockerBuild(from_="x", dockerfile="FROM x")
        script, warnings = project(with_vpn(two_networks(), build))
        self.assertNotIn("veth-vpn", script)
        self.assertIn("container vpn: RouterOS cannot build its image; VPN skipped", warnings)

    def test_vlans_of_a_bridged_port_go_on_its_bridge(self) -> None:
        nodes = two_networks()
        vlan = pt.OvnLsIfaceVlan(
            kind="vlan",
            vlanId=7,
            vlanParent=pt.VlanParent(kind="physical", name="ether2"),
            bridge="br-d",
        )
        for node in nodes:
            if isinstance(node, pt.OvnLsNode) and node.id == "ls:iso":
                node.data.interfaces = [pt.OvnLsInterface(host="h", iface=vlan)]
            if isinstance(node, pt.OvnLsNode) and node.id == "ls:lan":
                node.data.interfaces = [
                    pt.OvnLsInterface(
                        host="h",
                        iface=pt.OvnLsIfacePhysical(kind="physical", name=port, bridge="br-l"),
                    )
                    for port in ("ether2", "ether4")
                ]
        script, _warnings = project(nodes)
        self.assertIn("name=vlan7-ether2 interface=br-lan vlan-id=7", script)
        self.assertLess(
            script.index("/interface bridge add name=br-lan"), script.index("/interface vlan add")
        )

    def test_delete_removes_every_add_in_reverse_order(self) -> None:
        create, _ = project(two_networks())
        delete, _ = project(two_networks(), action="delete")
        added = [
            (line.split(" add ")[0], line[line.index(" comment=") + 1 :])
            for line in create.splitlines()
            if line.startswith("/")
        ]
        removed = [line for line in delete.splitlines() if line.startswith("/")]
        self.assertEqual(removed, [f"{menu} remove [find {c}]" for menu, c in reversed(added)])

    def test_keep_wan_leaves_the_uplink_alone_but_still_guards_it(self) -> None:
        script, _warnings = project(two_networks(), keep_wan=True)
        self.assertNotIn("192.0.2.", script)
        self.assertNotIn("/ip vrf add name=vrf-wan", script)
        given, _ = project(two_networks(), keep_wan=True, wan_gateways=["198.51.100.9"])
        self.assertIn("gateway=198.51.100.9@main routing-table=vrf-d", given)
        self.assertNotIn("gateway=198.51.100.9 comment", given)


if __name__ == "__main__":
    unittest.main()
