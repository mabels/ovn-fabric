// topology.cluster-tenants.ts — a complete, living example: the topology of a
// real site, run in production and by the smoke test in CI. One chassis
// carries:
//
//   - three wans: a cable box, a cable modem and a wireless link
//   - tenant home: lan and dmz, reachable through ZeroTier, Tailscale and NetBird
//   - tenant neighbor: one lan, out through the wans
//   - tenant usa: one lan, out only through a WireGuard VPN
//   - a platform: the control plane with CoreDNS, reachable from home's dmz
//
// Names on the host follow ADR 0009, <scope>-<code>[-<name>] with the codes
// core cable rt nat vpn svc wan; a `// → name` comment shows what a part is
// called there. Addresses follow ADR 0011: a router's own address is pinned
// (`.host(1)`), a leg on a core is allocated by the runtime.

import {
  ControlPlaneAddress,
  defineNetwork,
  dnsRecordsFor,
  IPv4,
  runtime,
  transitNetwork,
} from "../src/mod.ts";
import { type SecretsModule, transitBlocks } from "../src/secret-types.ts";
import * as exampleSecrets from "./topology.cluster-tenants.secrets.ts";

// Everything that is the site — keys, names, addresses, which interface
// carries which network — comes from the secrets, for the context the
// CLI names: `--runtime ctx=test` (prod when unset). This file holds none.
//
// Which secrets, first match wins:
//   1. the env var TOPOLOGY_SECRETS_TS holding the TypeScript source itself
//      (CI): imported as a data: module, so no file is ever written. Its
//      imports must use the specifiers deno.json maps, not relative paths.
//   2. `--runtime secrets=<file>` (relative to the working directory)
//   3. the made-up ones next to this file
const secretsTs = Deno.env.get("TOPOLOGY_SECRETS_TS");
const secretsFile = runtime().args["secrets"];
const { getSecrets }: SecretsModule = secretsTs !== undefined
  ? await importSecretsTs(secretsTs)
  : secretsFile !== undefined
  ? await import(new URL(secretsFile, `file://${Deno.cwd()}/`).href)
  : exampleSecrets;

function importSecretsTs(source: string): Promise<SecretsModule> {
  Deno.env.delete("TOPOLOGY_SECRETS_TS"); // no subprocess inherits it
  return import(
    "data:application/typescript;charset=utf-8," + encodeURIComponent(source)
  );
}
//
// This is one way to handle secrets, not a requirement: a topology can just
// as well write its addresses, keys and names inline. We split them out so
// this example can be the live topology of a real site and still be public
// without leaking anything about it — the real values sit in a secrets file
// next to it that is never committed; examples/ ships a made-up one.
const rawSecrets = getSecrets(runtime().args["ctx"]);
// The chassis can be overridden per run (an EC2 pair's hostname + address)
// without the secrets file knowing about runtime(); patch what it returned.
const chassisName = runtime().args["chassis.name"];
const chassisIpv4 = runtime().args["chassis.ipv4"];
const secrets = {
  ...rawSecrets,
  chassis: {
    name: chassisName ?? rawSecrets.chassis.name,
    ipv4: chassisIpv4 ? IPv4.parse(chassisIpv4) : rawSecrets.chassis.ipv4,
  },
};

// The transit cables (the svc of a wan or VPN gateway) take the next
// /28 + /124 of the site's pool, in the order they appear below.
const nextTransitBlock = transitBlocks(secrets.transitPool);

export const network = defineNetwork(secrets.names.network, (net) => {
  /** Routes into a tunnel, one per destination. */
  const routesTo = (dsts: readonly string[]) =>
    dsts.map((dst) => ({ dst: net.ipNet(dst) }));
  /** A transit cable: the next block of the pool. */
  const transit = () => transitNetwork(net.ipNet(nextTransitBlock()));

  const chassisSsh = net.sshHost({
    name: secrets.chassis.name,
    address: { ipv4: secrets.chassis.ipv4 },
    user: "root",
    ovn: { role: { kind: "central" } },
    reconcile: { hostInterfaces: ["host"] },
    // Docker's own config is an entry of the docker dependency (ADR 0014):
    // the images stay `traefik:v3`, the host pulls them through the mirror.
    ...(secrets.dockerMirrors
      ? { dependencyOverrides: { docker: secrets.dockerMirrors } }
      : {}),
  });

  // ── wans: scope `internet` ─────────────────────────────────────────────
  // Each wan → internet-wan-<name>; they all meet on internet-core (made by
  // the first wan). A wan masquerades what reaches it and knows no tenant
  // network: no return routes into the tenants, no routing domain.

  const internet = net.internet({
    // → internet-core
    core: net.ipNet(secrets.networks.internetCore),
  });

  const wanCableBoxNet = net.ipNet(secrets.networks.wanCableBox);
  const wanCableBoxHosts = secrets.hosts.wanCableBox;

  const wanCableBox = net.wan("cable-box", () => ({
    // → internet-wan-cable-box
    host: chassisSsh,
    iface: secrets.ifaces.wanCableBox,
    addressing: "static",
    // our address on the cable box's net: the gateway towards ovn-fabric
    ipaddrs: wanCableBoxNet.host(wanCableBoxHosts.toOvnFabricGateway).ipaddrs(),
    routes: [
      {
        dst: net.ipNet("0.0.0.0/0"),
        via: wanCableBoxNet.host(1).asIpv4(), // the cable box
      },
      { dst: net.ipNet("::/0") }, // SLAAC/RA on the WAN
    ],
    svc: transit(), // → internet-svc-cable-box-core
  }));

  const wanCableModem = net.wan("cable-modem", () => ({
    // → internet-wan-cable-modem
    host: chassisSsh,
    iface: secrets.ifaces.wanCableModem,
    addressing: "dhcp",
    active: false, // not built yet
  }));

  const wanWireless = net.wan("wireless", () => ({
    // → internet-wan-wireless
    host: chassisSsh,
    iface: secrets.ifaces.wanWireless,
    addressing: "dhcp",
    active: false, // not built yet
  }));

  // ── tenant home: lan, dmz, ZeroTier, Tailscale, NetBird ────────────────
  // → home-core, home-nat (the tenant is one routing domain; nothing to
  // declare).
  const home = net.tenant("home", (tenant) => ({
    wans: [wanCableBox, wanWireless], // in order: the first active one is used
    core: net.ipNet(secrets.networks.homeCore),
    routers: [
      tenant.defineOvnRouter("main", (router) => ({
        // → home-rt-main
        endpoints: [
          router.ovnRouterEndpoint({
            l2Segment: tenant.collisionDomain("lan"), // → home-cable-lan
            ipaddrs: net.ipNet(secrets.networks.homeLan).host(1).ipaddrs(),
            ifaces: [{ host: chassisSsh, iface: secrets.ifaces.homeLan }],
            services: [{ kind: "ipv6.slaac" }, { kind: "ipv6.ra" }],
          }),
          router.ovnRouterEndpoint({
            l2Segment: tenant.collisionDomain("dmz"), // → home-cable-dmz
            ipaddrs: net.ipNet(secrets.networks.homeDmz).host(1).ipaddrs(),
            ifaces: [{ host: chassisSsh, iface: secrets.ifaces.homeDmz }],
            services: [{ kind: "ipv6.slaac" }, { kind: "ipv6.ra" }],
          }),
        ],
      })),
      tenant.vpnGateway("zerotier", {
        // → home-vpn-zerotier
        kind: "zerotier",
        host: chassisSsh,
        ...secrets.zerotier, // networkId + identity (+ masq when the context wants it)
        routes: routesTo(secrets.routes.zerotier), // into home-core
        svc: {
          core: transit(), // → home-svc-zerotier-core
          nat: transit(), // → home-svc-zerotier-nat
        },
        wans: [wanCableBox, wanWireless], // its encrypted traffic, via → home-nat-zerotier
      }),
      tenant.vpnGateway("tailscale", {
        // → home-vpn-tailscale
        kind: "tailscale",
        host: chassisSsh,
        // loginServer, and optionally the node (tailscaled.state, seeded
        // when missing) and its pre-auth key (a file of mode 600 in its
        // state dir).
        ...secrets.tailscale,
        routes: routesTo(secrets.routes.tailscale), // into home-core
        masq: ["ipv4", "ipv6"], // out of tailscale0, like zt0
        svc: {
          core: transit(), // → home-svc-tailscale-core
          nat: transit(), // → home-svc-tailscale-nat
        },
        wans: [wanCableBox, wanWireless], // its encrypted traffic, via → home-nat-tailscale
      }),
      tenant.vpnGateway("netbird", {
        // → home-vpn-netbird
        kind: "netbird",
        host: chassisSsh,
        // managementUrl + hostname, and optionally the node profile
        // (default.json, seeded when missing) and its setup key (a file of
        // mode 600 in its state dir).
        ...secrets.netbird,
        routes: routesTo(secrets.routes.netbird), // into home-core
        masq: ["ipv4", "ipv6"], // out of wt0, like zt0
        svc: {
          core: transit(), // → home-svc-netbird-core
          nat: transit(), // → home-svc-netbird-nat
        },
        wans: [wanCableBox, wanWireless], // its encrypted traffic, via → home-nat-netbird
      }),
    ],
  }));

  // ── tenant neighbor ───────────────────────────────────────────────────
  const neighbor = net.tenant("neighbor", (tenant) => ({
    wans: [wanWireless, wanCableBox],
    core: net.ipNet(secrets.networks.neighborCore),
    routers: [
      tenant.defineOvnRouter("lan", (router) => ({
        // → neighbor-rt-lan
        endpoints: [
          router.ovnRouterEndpoint({
            l2Segment: tenant.collisionDomain("lan"), // → neighbor-cable-lan
            ipaddrs: net.ipNet(secrets.networks.neighborLan).host(1).ipaddrs(),
            ifaces: [{ host: chassisSsh, iface: secrets.ifaces.neighborLan }],
            services: [{ kind: "ipv6.slaac" }, { kind: "ipv6.ra" }],
          }),
        ],
      })),
    ],
  }));

  // ── tenant usa: out only through a VPN ────────────────────────────────
  // No `wans`: no usa-nat — when the tunnel is down, usa is offline.
  const usa = net.tenant("usa", (tenant) => ({
    core: net.ipNet(secrets.networks.usaCore),
    routers: [
      tenant.defineOvnRouter("lan", (router) => ({
        // → usa-rt-lan
        endpoints: [
          router.ovnRouterEndpoint({
            l2Segment: tenant.collisionDomain("lan"), // → usa-cable-lan
            ipaddrs: net.ipNet(secrets.networks.usaLan).host(1).ipaddrs(),
            ifaces: [{ host: chassisSsh, iface: secrets.ifaces.usaLan }],
            services: [{ kind: "ipv6.slaac" }, { kind: "ipv6.ra" }],
          }),
        ],
      })),
      tenant.vpnGateway("geo-vpn", {
        // → usa-vpn-geo-vpn; the tunnel device on the host is wg0
        kind: "wireguard",
        host: chassisSsh,
        default: true, // the tenant's only way out
        config: secrets.geoVpn, // its key, addresses and peer
        masq: ["ipv4", "ipv6"], // out of the tunnel (the provider gives one address)
        svc: {
          core: transit(), // → usa-svc-geo-vpn-core
          nat: transit(), // → usa-svc-geo-vpn-nat
        },
        wans: [wanCableBox, wanWireless], // its encrypted traffic, via → usa-nat-geo-vpn
      }),
    ],
  }));

  // ── the platform: control plane, DNS, certificates ─────────────────────
  const cpRoute = net.routingDomain("cp");

  const cloudflare = net.dnsProvider("cloudflare", {
    kind: "cloudflare",
    token: secrets.domain.cloudflareToken,
  });
  const letsencryptProd = net.certIssuer("letsencrypt-prod", {
    kind: "acme",
    directory: secrets.domain.acmeDirectory,
    email: secrets.domain.acmeEmail,
    challenge: { kind: "dns-01" },
  });

  const controlPlane = net.collisionDomain("control-plane");
  const homeLan = home.collisionDomains["lan"];
  if (homeLan === undefined) throw new Error('tenant "home" has no lan cable');
  const homeDmz = home.collisionDomains["dmz"];
  if (homeDmz === undefined) throw new Error('tenant "home" has no dmz cable');
  const neighborLan = neighbor.collisionDomains["lan"];
  if (neighborLan === undefined) {
    throw new Error('tenant "neighbor" has no lan cable');
  }
  const usaLan = usa.collisionDomains["lan"];
  if (usaLan === undefined) throw new Error('tenant "usa" has no lan cable');

  const technitiumConfigureScript = Deno.readTextFileSync(
    new URL("./technitium-configure.ts", import.meta.url),
  ).split("\n");

  const technitiumDns = (
    name: keyof typeof secrets.technitium,
    segment: typeof homeLan,
    segmentNet: typeof secrets.networks.homeLan,
  ) => {
    const cfg = secrets.technitium[name];
    const segNet = net.ipNet(segmentNet);
    const segNum = name.replace("dns-", "");
    const ipv4Dns = segNet.host(5).asIpv4().to_s();
    const ipv4Gw = segNet.host(1).asIpv4().to_s();
    const ipv6Dns = segNet.host(5).asIpv6().to_s();
    const ipv6Gw = segNet.host(1).asIpv6().to_s();
    const segmentJson = JSON.stringify(
      {
        name: segNum,
        zone: {
          forward: cfg.forwardZone,
          reverseV4: segNet.ipv4?.dns_reverse() ?? "",
          reverseV6: segNet.ipv6?.dns_reverse() ?? "",
        },
        ipv4: {
          subnet: typeof segmentNet === "string"
            ? segmentNet
            : segmentNet.ipv4 ?? "",
          dns: ipv4Dns,
          dhcp: ipv4Dns,
          gateway: ipv4Gw,
          ...(cfg.dhcpRange ? { range: cfg.dhcpRange } : {}),
        },
        ipv6: { dns: ipv6Dns, dhcp: ipv6Dns, gateway: ipv6Gw },
        ...(cfg.upstream ? { upstream: { ...cfg.upstream, dohPath: "" } } : {}),
        staticRecords: cfg.staticRecords ?? [],
        staticLeases: [],
      },
      null,
      2,
    );
    return {
      service: net.service(name, {
        image: "technitium/dns-server:15.6.2",
        env: {
          DNS_SERVER_ADMIN_PASSWORD: cfg.adminPassword,
          DNS_SERVER_DOMAIN: cfg.domain,
          DNS_SERVER_LOCAL_END_POINTS: "0.0.0.0:53,[::]:53",
          DNS_SERVER_WEB_SERVICE_HTTP_PORT: "5380",
          DNS_SERVER_WEB_SERVICE_ENABLE_HTTPS: "true",
          DNS_SERVER_WEB_SERVICE_HTTPS_PORT: "443",
          DNS_SERVER_WEB_SERVICE_USE_SELF_SIGNED_CERT: "true",
          DNS_SERVER_WEB_SERVICE_TLS_CERTIFICATE_PATH: "/certs/cert.pfx",
        },
        volumes: [
          { name: "data", mountPath: "/etc/dns" },
        ],
        dnsRecords: dnsRecordsFor({
          fqdn: cfg.ingressHost,
          ips: ControlPlaneAddress,
          dnsProvider: cloudflare,
          certProvider: {
            issuer: letsencryptProd,
            opts: { type: "Pfx", path: "/certs" },
          },
        }),
        sidecars: [
          {
            name: "configurator",
            image: "denoland/deno:alpine",
            cmd: [
              "run",
              "--allow-net",
              "--allow-read=/config,/certs",
              "--allow-env=ADMIN_PASSWORD,API_TOKEN",
              "/scripts/configure.ts",
            ],
            env: {
              ADMIN_PASSWORD: cfg.adminPassword,
            },
            volumes: [
              { name: "certs", mountPath: "/certs", readOnly: true },
            ],
            files: [
              {
                path: "/config/segment.json",
                content: segmentJson.split("\n"),
                mode: "644",
              },
              {
                path: "/scripts/configure.ts",
                content: technitiumConfigureScript,
                mode: "644",
              },
            ],
          },
        ],
      }),
      legs: [
        {
          l2Segment: controlPlane,
          name: cfg.ingressHost,
          metric: 200,
        },
        {
          l2Segment: segment,
          ipaddrs: segNet.host(5).ipaddrs(),
          metric: 100,
          routes: [
            { dst: net.ipNet("0.0.0.0/0"), via: segNet.host(1).asIpv4() },
            { dst: net.ipNet("::/0"), via: segNet.host(1).asIpv6() },
          ],
        },
      ],
    };
  };

  net.createPlatform(secrets.names.platform, {
    controlPlane: {
      routingDomains: [cpRoute],
      collisionDomain: controlPlane,
      hosts: [chassisSsh],
      ipaddrs: net.ipNet(secrets.networks.controlPlane).host(1).ipaddrs(),
      ifaces: [{ host: chassisSsh, iface: secrets.ifaces.controlPlane }],
      // The only crossing between tenants: the router of home's dmz
      // (home-rt-main) gets a leg on the control plane and masquerades the
      // dmz into it.
      ingress: [homeDmz],
    },
    services: [
      /*
      {
        service: net.service("platform.dns", {
          image: "ofab-coredns:netdebug",
          cmd: ["-conf", "/etc/coredns/Corefile"],
          files: [
            {
              path: "/etc/coredns/Corefile",
              content: [
                ".:53 {",
                "    errors",
                "    log",
                "    health :8080",
                "    ready :8181",
                "    cache 30",
                `    forward . ${secrets.dnsForwarders.join(" ")}`,
                "    reload",
                "}",
              ],
              // The image runs CoreDNS as root (netshoot, no USER); the
              // official coredns/coredns image would be uid/gid 65532.
              user: 0,
              group: 0,
              mode: "644",
            },
          ],
          build: {
            from: "nicolaka/netshoot:latest",
            dockerfile: `FROM coredns/coredns:latest AS coredns
FROM nicolaka/netshoot:latest
COPY --from=coredns /coredns /coredns
ENTRYPOINT ["/coredns"]
CMD ["-conf", "/etc/coredns/Corefile"]
`,
          },
        }),
        role: "dns",
      },
      */
      technitiumDns("dns-128", homeLan, secrets.networks.homeLan),
      technitiumDns("dns-129", homeDmz, secrets.networks.homeDmz),
      technitiumDns("dns-130", neighborLan, secrets.networks.neighborLan),
      technitiumDns("dns-131", usaLan, secrets.networks.usaLan),
    ],
    egress: [
      {
        // its leg on internet-core
        l2Segment: internet.core,
        ipaddrs: internet.net.allocated().ipaddrs(), // the runtime allocates
        gatewayChassis: chassisSsh,
        routes: wanCableBox.defaultRoutes(),
        routingDomains: [cpRoute],
        masq: ["ipv4", "ipv6"],
      },
    ],
  });

  return {
    hosts: [chassisSsh],
    wans: [wanCableBox, wanCableModem, wanWireless],
    tenants: [home, neighbor, usa],
  };
});
