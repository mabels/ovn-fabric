// examples/topology.lan-wan.ts — one WAN, one LAN: the first thing to try
// with `fabric routeros`. On a router whose WAN already works, keep it:
//   --keep-wan --wan-gateway <its gateway> --iface ether1=<its WAN>
//   --iface ether2=<a free port>

import { defineNetwork, IPv4, transitNetwork } from "../src/mod.ts";

export const network = defineNetwork("lan-wan", (net) => {
  const host = net.sshHost({
    name: "router",
    address: { ipv4: IPv4.parse("10.99.0.1/32") },
    user: "root",
    ovn: { role: { kind: "central" } },
  });

  net.internet({ core: net.ipNet("10.99.1.0/28") });
  const wanNet = net.ipNet("192.0.2.0/24");
  const wan = net.wan("main", () => ({
    host,
    iface: { kind: "physical", name: "ether1" },
    addressing: "static",
    ipaddrs: wanNet.host(2).ipaddrs(), // the router's address on the WAN
    routes: [{ dst: net.ipNet("0.0.0.0/0"), via: wanNet.host(1).asIpv4() }],
    svc: transitNetwork(net.ipNet("10.99.2.0/28")),
  }));

  const home = net.tenant("home", (tenant) => ({
    wans: [wan],
    core: net.ipNet("10.99.3.0/28"),
    routers: [
      tenant.defineOvnRouter("main", (router) => ({
        endpoints: [
          router.ovnRouterEndpoint({
            l2Segment: tenant.collisionDomain("lan"),
            ipaddrs: net.ipNet("192.168.57.0/24").host(1).ipaddrs(),
            ifaces: [{ host, iface: { kind: "physical", name: "ether2" } }],
          }),
        ],
      })),
    ],
  }));

  return { hosts: [host], wans: [wan], tenants: [home] };
});
