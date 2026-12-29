from __future__ import annotations

import unittest

from protocol import generated as pt

from .common import container_cmd as _container_cmd
from .common import quote_text as _q_text
from .vrf import _zerotier_docker, emit, project, removal


def ipnet(net_id: str, ipv4: str) -> pt.IpNetNode:
    return pt.IpNetNode(
        id=net_id,
        kind="ip.net",
        key=pt.IpNetKey(domain=net_id.removeprefix("ipnet:")),
        data=pt.IpNetData(
            ipv4=ipv4,
            allocator=pt.Allocator(
                ipv4=pt.AllocatorStrategy.low_high,
                ipv6=pt.AllocatorStrategy.low_high,
            ),
        ),
    )


def lrp(
    router: str,
    name: str,
    segment: str,
    net: str,
    host: int | None,
) -> pt.OvnLrpNode:
    owner = f"ovnrouter:{router}|lrp:{name}"
    return pt.OvnLrpNode(
        id=owner,
        kind="ovn.lrp",
        key=pt.OvnLrpKey(name=name, ovnrouter=router),
        data=pt.OvnLrpData(
            l2Segment=segment,
            addresses=[pt.LogicalIP(net=net, owner=owner, host=host)],
        ),
    )


def masq_group(name: str) -> pt.SecurityGroupNode:
    return pt.SecurityGroupNode(
        id=f"securitygroup:{name}",
        kind="security.group",
        key=pt.SecurityGroupKey(name=name),
        data=pt.SecurityGroupData(
            rules=[pt.SecurityGroupRule2(kind="masq", family=pt.Family.ipv4)]
        ),
    )


class RouterOSContainerTest(unittest.TestCase):
    def test_two_nics_the_lower_metric_is_the_gateway(self) -> None:
        def ref(nic: str, net: str, metric: int) -> pt.ServiceRef:
            via = pt.AddrRef(family=pt.Family.ipv4, net=net, owner="gw-" + nic, host=1)
            return pt.ServiceRef(
                name=nic,
                service="kernel.app.container:dns",
                ipaddrs=[pt.LogicalIP(net=net, owner="dns|nic:" + nic, host=5)],
                routes=[pt.KernelRouterRoute(dst="0.0.0.0/0", via=via, metric=metric)],
            )

        nodes: list[pt.Model] = []
        for nic, third, metric in (("lan", 1, 100), ("cp", 2, 200)):
            net = f"ipnet:ls:{nic}"
            port = lrp("r", nic, f"ls:{nic}", net, 1)
            port.data.serviceRefs = [ref(nic, net, metric)]
            nodes += [
                ipnet(net, f"10.0.{third}.0/24"),
                pt.OvnLsNode(
                    id=f"ls:{nic}",
                    kind="ovn.ls",
                    key=pt.OvnLsKey(name=nic),
                    data=pt.OvnLsData(interfaces=[]),
                ),
                port,
            ]
        nodes.append(
            pt.KernelAppContainerNode(
                id="kernel.app.container:dns",
                kind="kernel.app.container",
                key=pt.KernelServiceKey(name="dns"),
                data=pt.KernelAppContainerData(
                    host="host:h",
                    image="coredns/coredns",
                    cmd=["-conf", "/etc/Corefile"],
                    env={"PASS": 'a"$b'},
                    files=[pt.KernelAppServiceFile(path="/etc/Corefile", content=["a {", "}"])],
                    volumes=[
                        pt.Volume1(
                            name="certs",
                            mountPath="/certs",
                            hostPath="/var/lib/ovn-fabric/certs/x",
                            readOnly=True,
                        )
                    ],
                ),
            )
        )
        script, warnings = project(nodes, disk="usb1")
        self.assertTrue(any("default route 0.0.0.0/0 on cp dropped" in w for w in warnings))
        self.assertTrue(any("nothing here writes" in w for w in warnings))
        self.assertIn("veth add name=veth-dns-lan address=10.0.1.5/24 gateway=10.0.1.1", script)
        self.assertIn("veth add name=veth-dns-cp address=10.0.2.5/24 comment", script)
        self.assertIn("interface=veth-dns-cp,veth-dns-lan", script)
        self.assertIn('cmd="-conf,/etc/Corefile"', script)
        self.assertIn('key=PASS value="a\\"\\$b"', script)
        self.assertIn('contents="a {\\n}"', script)
        self.assertIn("src=usb1/var/lib/ovn-fabric/certs/x dst=/certs mode=ro", script)
        self.assertIn("/file add name=usb1/var/lib/ovn-fabric/certs type=directory", script)

        remove = removal(nodes, disk="usb1")
        # every menu the create script adds to is emptied again
        added = {line.split(" add ")[0] for line in script.splitlines() if line.startswith("/")}
        for menu in added - {"/file"}:
            self.assertIn(f"\n{menu} remove [find ", remove)
        self.assertIn("/file remove [find name=usb1/var/lib/ovn-fabric/dns/etc/Corefile]", remove)
        self.assertNotIn("/file remove [find name=usb1/var/lib/ovn-fabric/certs", remove)
        order = [remove.index(f"\n{menu} remove") for menu in ("/container", "/interface veth")]
        self.assertEqual(order, sorted(order))

    def test_a_written_cert_path_needs_no_copy_and_a_bad_placeholder_skips_one(self) -> None:
        def container(name: str, path: str, read_only: bool, text: str) -> pt.Model:
            return pt.KernelAppContainerNode(
                id=f"kernel.app.container:{name}",
                kind="kernel.app.container",
                key=pt.KernelServiceKey(name=name),
                data=pt.KernelAppContainerData(
                    host="host:h",
                    image="busybox",
                    files=[pt.KernelAppServiceFile(path="/c", content=text)],
                    volumes=[
                        pt.Volume1(name="certs", mountPath="/c2", hostPath=path, readOnly=read_only)
                    ],
                ),
            )

        port = lrp("r", "lan", "ls:lan", "ipnet:ls:lan", 1)
        port.data.serviceRefs = [
            pt.ServiceRef(name="lan", service=f"kernel.app.container:{name}")
            for name in ("writer", "reader", "bad")
        ]
        nodes: list[pt.Model] = [
            ipnet("ipnet:ls:lan", "10.0.0.0/24"),
            pt.OvnLsNode(
                id="ls:lan",
                kind="ovn.ls",
                key=pt.OvnLsKey(name="lan"),
                data=pt.OvnLsData(interfaces=[]),
            ),
            port,
            container("writer", "/certs", False, "x"),
            container("reader", "/certs/a", True, "x"),
            container("bad", "/other", True, "{{addr:nobody:ipv4}}"),
        ]
        script, warnings = project(nodes)
        self.assertFalse(any("nothing here writes" in w for w in warnings))
        self.assertTrue(any(w.startswith("container bad: cannot resolve") for w in warnings))
        self.assertIn("/container add name=reader", script)
        self.assertNotIn("/container add name=bad", script)

    def test_what_routeros_cannot_split_or_quote(self) -> None:
        self.assertIsNone(_container_cmd(["--allow-read=/a,/b"]))
        self.assertEqual(_container_cmd(["echo hi"]), "'echo hi'")
        self.assertEqual(_q_text("\t\u00e4"), '"\\t\\C3\\A4"')

    def test_a_zerotier_docker_app_with_a_real_network_id_is_recognized(self) -> None:
        app = pt.DockerApp(
            image="ofab-zerotier",
            kind="docker",
            name="zt",
            stateFiles=[pt.StateFile(path="/x/zerotier/networks.d/8056c2e21c000001.conf")],
        )
        found = _zerotier_docker(app)
        assert found is not None
        self.assertEqual(found.network_id, "8056c2e21c000001")


class RouterOSTest(unittest.TestCase):
    def test_wan_vlan_vrf_masq_and_egress_rule(self) -> None:
        lan_iface = pt.OvnLsIfaceVlan(
            kind="vlan",
            vlanId=10,
            vlanParent=pt.VlanParent(kind="physical", name="eth1"),
            bridge="br-lan",
        )
        nodes: list[pt.Model] = [
            ipnet("ipnet:ls:lan", "192.168.10.0/24"),
            ipnet("ipnet:ls:wan", "192.168.132.0/24"),
            ipnet("ipnet:ls:transit", "10.12.80.0/28"),
            pt.OvnLsNode(
                id="ls:lan",
                kind="ovn.ls",
                key=pt.OvnLsKey(name="lan"),
                data=pt.OvnLsData(
                    interfaces=[pt.OvnLsInterface(host="chassis-1", iface=lan_iface)]
                ),
            ),
            # host=None: allocated low-high by fabric.addresses -> .1/24
            lrp("router-wan", "lan", "ls:lan", "ipnet:ls:lan", None),
            pt.KernelRouterNode(
                id="kernelrouter:router-wan|side:left",
                kind="kernel.router",
                key=pt.KernelRouterKey(name="router-wan", side=pt.Side.left),
                data=pt.KernelRouterData(
                    host="host:chassis-1",
                    ipaddrs=[
                        pt.LogicalIP(
                            net="ipnet:ls:transit",
                            owner="kernelrouter:router-wan|side:left",
                            host=14,
                        )
                    ],
                ),
            ),
            pt.KernelRouterNode(
                id="kernelrouter:router-wan|side:right",
                kind="kernel.router",
                key=pt.KernelRouterKey(name="router-wan", side=pt.Side.right),
                data=pt.KernelRouterData(
                    host="host:chassis-1",
                    ifaces=[
                        pt.KernelRouterInterface(
                            host="chassis-1",
                            iface=pt.KernelIfaceVlan(
                                kind="vlan",
                                vlanId=2280,
                                vlanParent=pt.VlanParent2(kind="physical", name="eth0"),
                            ),
                        )
                    ],
                    ipaddrs=[
                        pt.LogicalIP(
                            net="ipnet:ls:wan",
                            owner="kernelrouter:router-wan|side:right",
                            host=93,
                        )
                    ],
                    routes=[
                        pt.KernelRouterRoute(
                            dst="0.0.0.0/0",
                            via=pt.AddrRef(
                                family=pt.Family.ipv4,
                                net="ipnet:ls:wan",
                                owner="line",
                                host=1,
                            ),
                        )
                    ],
                    securityGroups=[
                        pt.SecurityGroupRef(name="masq-router-wan", render=pt.Render.kernel)
                    ],
                ),
            ),
            pt.Ipv4RouteNode(
                id="ovnrouter:router-wan|route:Default|0.0.0.0/0",
                kind="ipv4.route",
                key=pt.RouteKey(ovnrouter="router-wan", prefix="0.0.0.0/0"),
                data=pt.RouteData(
                    domain="Default",
                    metric=400,
                    nexthop=pt.AddrRef(
                        family=pt.Family.ipv4,
                        net="ipnet:ls:transit",
                        owner="kernelrouter:router-wan|side:left",
                    ),
                    securityGroups=[],
                ),
            ),
            masq_group("masq-router-wan"),
        ]
        script = emit(nodes, ifaces={"eth0": "ether1", "eth1": "ether2"})
        self.assertIn(
            "/interface vlan add name=vlan2280-ether1 interface=ether1 vlan-id=2280",
            script,
        )
        self.assertIn("/interface vlan add name=vlan10-ether2 interface=ether2 vlan-id=10", script)
        self.assertIn("/interface bridge add name=br-lan", script)
        self.assertIn(
            "/interface bridge port add bridge=br-lan interface=vlan10-ether2",
            script,
        )
        self.assertIn("/ip address add address=192.168.10.1/24 interface=br-lan", script)
        self.assertIn("/ip address add address=192.168.132.93/24 interface=vlan2280-ether1", script)
        self.assertIn("/ip vrf add name=vrf-router-wan interfaces=vlan2280-ether1", script)
        self.assertIn(
            "/ip route add dst-address=0.0.0.0/0 gateway=192.168.132.1@vrf-router-wan "
            "routing-table=vrf-router-wan",
            script,
        )
        self.assertIn(
            "/ip firewall nat add chain=srcnat action=masquerade out-interface=vlan2280-ether1",
            script,
        )
        self.assertIn(
            "/routing rule add dst-address=192.168.10.0/24 action=lookup-only-in-table table=main",
            script,
        )
        self.assertIn(
            "/routing rule add src-address=192.168.10.0/24 action=lookup table=vrf-router-wan",
            script,
        )
        self.assertLess(script.index("# --- part 1"), script.index("# --- part 2"))
        self.assertLess(script.index("/ip vrf add"), script.index("/ip route add"))
        self.assertNotIn("# Warnings:", script)

    def test_wireguard_tunnel_vrf_and_multihop_egress(self) -> None:
        peer = pt.WireguardPeerConfig(
            publicKey="p",
            endpoint="1.2.3.4:51820",
            allowedIps="0.0.0.0/0",
        )
        nodes: list[pt.Model] = [
            ipnet("ipnet:ls:neighbor", "192.168.130.0/24"),
            ipnet("ipnet:ls:backbone", "172.22.0.0/16"),
            ipnet("ipnet:ls:transit-t", "10.12.81.0/28"),
            ipnet("ipnet:ls:backdoor", "10.12.82.0/28"),
            pt.OvnLsNode(
                id="ls:neighbor",
                kind="ovn.ls",
                key=pt.OvnLsKey(name="neighbor"),
                data=pt.OvnLsData(
                    interfaces=[
                        pt.OvnLsInterface(
                            host="chassis-1",
                            iface=pt.OvnLsIfacePhysical(
                                kind="physical", name="eth9", bridge="br-neighbor"
                            ),
                        )
                    ]
                ),
            ),
            pt.OvnLsNode(
                id="ls:backbone",
                kind="ovn.ls",
                key=pt.OvnLsKey(name="backbone"),
                data=pt.OvnLsData(interfaces=[]),
            ),
            pt.OvnLsNode(
                id="ls:transit-t",
                kind="ovn.ls",
                key=pt.OvnLsKey(name="transit-t"),
                data=pt.OvnLsData(
                    interfaces=[
                        pt.OvnLsInterface(
                            host="chassis-1",
                            iface=pt.OvnLsIfaceVeth(
                                kind="veth",
                                ifaceName="veth-krn-x",
                                peerName="veth-ovn-x",
                                bridge="br-x",
                            ),
                        )
                    ]
                ),
            ),
            lrp("router-neighbor", "nb", "ls:neighbor", "ipnet:ls:neighbor", 1),
            lrp("router-mullvad-de", "bb", "ls:backbone", "ipnet:ls:backbone", 140),
            pt.KernelRouterNode(
                id="kernelrouter:router-mullvad-de|side:left",
                kind="kernel.router",
                key=pt.KernelRouterKey(name="router-mullvad-de", side=pt.Side.left),
                data=pt.KernelRouterData(
                    host="host:chassis-1",
                    ipaddrs=[
                        pt.LogicalIP(
                            net="ipnet:ls:transit-t",
                            owner="kernelrouter:router-mullvad-de|side:left",
                            host=14,
                        )
                    ],
                ),
            ),
            pt.KernelRouterNode(
                id="kernelrouter:router-mullvad-de|side:right",
                kind="kernel.router",
                key=pt.KernelRouterKey(name="router-mullvad-de", side=pt.Side.right),
                data=pt.KernelRouterData(
                    host="host:chassis-1",
                    ifaces=[
                        pt.KernelRouterInterface(
                            host="chassis-1",
                            iface=pt.KernelIfaceVeth(
                                kind="veth",
                                ifaceName="veth-up-x",
                                peerName="veth-up-x-peer",
                                shortName="abc123",
                            ),
                        )
                    ],
                    routes=[
                        pt.KernelRouterRoute(
                            dst="0.0.0.0/0",
                            via=pt.AddrRef(
                                family=pt.Family.ipv4,
                                net="ipnet:ls:backdoor",
                                owner="line",
                                host=1,
                            ),
                        )
                    ],
                    apps=[
                        pt.WireguardApp(
                            kind="wireguard",
                            ifaceName="mullvad-de",
                            config=pt.WireguardAppConfig(
                                privateKey="k",
                                address="10.64.56.207/32",
                                peer=peer,
                            ),
                            securityGroups=[
                                pt.SecurityGroupRef(name="masq-mullvad", render=pt.Render.kernel)
                            ],
                        )
                    ],
                ),
            ),
            pt.Ipv4RouteNode(
                id="ovnrouter:router-neighbor|route:D|0.0.0.0/0",
                kind="ipv4.route",
                key=pt.RouteKey(ovnrouter="router-neighbor", prefix="0.0.0.0/0"),
                data=pt.RouteData(
                    domain="D",
                    metric=400,
                    nexthop=pt.AddrRef(
                        family=pt.Family.ipv4,
                        net="ipnet:ls:backbone",
                        owner="ovnrouter:router-mullvad-de|lrp:bb",
                    ),
                    securityGroups=[],
                ),
            ),
            pt.Ipv4RouteNode(
                id="ovnrouter:router-mullvad-de|route:D|0.0.0.0/0",
                kind="ipv4.route",
                key=pt.RouteKey(ovnrouter="router-mullvad-de", prefix="0.0.0.0/0"),
                data=pt.RouteData(
                    domain="D",
                    metric=400,
                    nexthop=pt.AddrRef(
                        family=pt.Family.ipv4,
                        net="ipnet:ls:transit-t",
                        owner="kernelrouter:router-mullvad-de|side:left",
                    ),
                    securityGroups=[],
                ),
            ),
            masq_group("masq-mullvad"),
        ]
        script = emit(nodes)
        self.assertIn("/interface bridge add name=br-neighbor", script)
        self.assertIn("/interface bridge port add bridge=br-neighbor interface=eth9", script)
        self.assertIn('/interface wireguard add name=mullvad-de private-key="k"', script)
        self.assertIn(
            '/interface wireguard peers add interface=mullvad-de public-key="p" '
            "allowed-address=0.0.0.0/0 endpoint-address=1.2.3.4 endpoint-port=51820",
            script,
        )
        self.assertIn("/ip address add address=10.64.56.207/32 interface=mullvad-de", script)
        self.assertIn("/ip vrf add name=vrf-router-mullvad-de interfaces=mullvad-de", script)
        self.assertIn(
            "/ip route add dst-address=0.0.0.0/0 gateway=mullvad-de@vrf-router-mullvad-de "
            "routing-table=vrf-router-mullvad-de",
            script,
        )
        self.assertIn(
            "/ip firewall nat add chain=srcnat action=masquerade out-interface=mullvad-de",
            script,
        )
        self.assertIn(
            "/routing rule add dst-address=192.168.130.0/24 "
            "action=lookup-only-in-table table=main",
            script,
        )
        self.assertIn(
            "/routing rule add src-address=192.168.130.0/24 action=lookup "
            "table=vrf-router-mullvad-de",
            script,
        )
        # internal plumbing stays out of the projected configuration
        self.assertNotIn("veth-up-x", script)
        self.assertNotIn("veth-krn-x", script)
        self.assertIn("backdoor routes not projected", script)

    def test_zerotier_docker_app_and_unsupported_workload_warning(self) -> None:
        nodes: list[pt.Model] = [
            pt.KernelRouterNode(
                id="kernelrouter:router-zt|side:right",
                kind="kernel.router",
                key=pt.KernelRouterKey(name="router-zt", side=pt.Side.right),
                data=pt.KernelRouterData(
                    host="host:chassis-1",
                    apps=[
                        pt.DockerApp(
                            kind="docker",
                            name="router-zt",
                            image="ofab-router-zt-zerotier",
                            stateFiles=[
                                pt.StateFile(
                                    path="/var/lib/ovn-fabric/router-zt/zerotier/"
                                    "networks.d/02cfbec15c2319ff.conf"
                                )
                            ],
                            tunnel=pt.Tunnel(iface="zt0", routes=["192.168.0.0/16"]),
                            securityGroups=[
                                pt.SecurityGroupRef(name="masq-zt", render=pt.Render.kernel)
                            ],
                        )
                    ],
                ),
            ),
            masq_group("masq-zt"),
            pt.KernelAppContainerNode(
                id="kernel.app.container:dns",
                kind="kernel.app.container",
                key=pt.KernelServiceKey(name="dns"),
                data=pt.KernelAppContainerData(host="host:chassis-1", image="dns"),
            ),
        ]
        script = emit(nodes)
        self.assertIn("/zerotier/enable zt1", script)
        self.assertIn("/zerotier/interface/add network=02cfbec15c2319ff instance=zt1", script)
        self.assertIn("/ip vrf add name=vrf-router-zt interfaces=zerotier1", script)
        self.assertIn(
            "/ip route add dst-address=192.168.0.0/16 gateway=zerotier1@vrf-router-zt "
            "routing-table=vrf-router-zt",
            script,
        )
        self.assertIn(
            "/ip firewall nat add chain=srcnat action=masquerade out-interface=zerotier1",
            script,
        )
        self.assertIn("kernel.app.container", script)
        self.assertIn("is not projected", script)


if __name__ == "__main__":
    unittest.main()
