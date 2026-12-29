// src/vpn/netbird.ts — the NetBird tunnel gateway's container (docker app).

import type {
  KernelApp,
  RouterEndpointService,
  SecurityGroupRef,
} from "../types.ts";
import { defineService, dockerAppOf } from "../service.ts";

// A netbird tunnel's device (`netbird up --interface-name`).
const NETBIRD_IFACE = "wt0";

// Our weekly-built NetBird client image, pinned to its version (a rebuild
// moves the tag; a host that has it keeps its copy until it pulls).
// ovn-fabric runs netbird up with its own args (no entrypoint).
const NETBIRD_IMAGE = "ghcr.io/mabels/netbird:0.86.1";

/** A NetBird node as the container that owns its tunnel: the daemon in the
 * background only until it listens, `netbird up` once with its management URL,
 * hostname, setup key (from a 600-mode file, never on the command line) and
 * typed options, then waiting on the daemon. Its profile (`default.json`) is
 * seeded from `state` when missing: the same node after its state directory
 * was lost. DNS and firewall are off by default (the host/OVN own the
 * resolver and firewall); its device is wired from the host (masq, routes)
 * like Tailscale's and ZeroTier's. */
export function netbirdApp(
  routerName: string,
  workload: Extract<RouterEndpointService, { kind: "netbird" }>,
  masqGroup: SecurityGroupRef<"kernel"> | undefined,
): KernelApp {
  const state = `/var/lib/ovn-fabric/${routerName}/netbird`;
  const inside = "/var/lib/netbird";
  const hostname = workload.hostname ??
    ((workload.upArgs ?? []).some((a) => a.startsWith("--hostname"))
      ? undefined
      : routerName);
  const port = workload.wireguardPort;
  if (
    port !== undefined && (!Number.isInteger(port) || port < 1 || port > 65535)
  ) {
    throw new Error(
      `tunnelRouterEndpoint "${routerName}": netbird wireguardPort must be 1..65535`,
    );
  }
  const mtu = workload.mtu;
  if (
    mtu !== undefined && (!Number.isInteger(mtu) || mtu < 576 || mtu > 65535)
  ) {
    throw new Error(
      `tunnelRouterEndpoint "${routerName}": netbird mtu must be 576..65535`,
    );
  }
  const up = [
    "netbird",
    "up",
    `--management-url=${workload.managementUrl}`,
    ...(workload.setupKey !== undefined
      ? [`--setup-key-file=${inside}/setupkey`]
      : []),
    `--interface-name=${NETBIRD_IFACE}`,
    ...(hostname !== undefined ? [`--hostname=${hostname}`] : []),
    "--no-browser",
    ...(port !== undefined ? [`--wireguard-port=${port}`] : []),
    ...(mtu !== undefined ? [`--mtu=${mtu}`] : []),
    ...((workload.disableDns ?? true) ? ["--disable-dns"] : []),
    ...((workload.disableFirewall ?? true) ? ["--disable-firewall"] : []),
    ...(workload.disableClientRoutes ? ["--disable-client-routes"] : []),
    ...(workload.disableServerRoutes ? ["--disable-server-routes"] : []),
    ...(workload.disableIpv6 ? ["--disable-ipv6"] : []),
    ...(workload.blockInbound ? ["--block-inbound"] : []),
    ...(workload.blockLanAccess ? ["--block-lan-access"] : []),
    ...(workload.forceRelay ? ["--force-relay"] : []),
    ...(workload.allowServerSsh ? ["--allow-server-ssh"] : []),
    ...(workload.upArgs ?? []),
  ].join(" ");
  const script = [
    "exec >/proc/1/fd/1 2>&1",
    "netbird service run --log-level info --daemon-addr unix:///var/run/netbird.sock --log-file console &",
    "daemon=$!",
    "for i in $(seq 1 30); do",
    "  [ -S /var/run/netbird.sock ] && break",
    "  sleep 1",
    "done",
    `${up} || echo "netbird-up: up failed"`,
    'wait "$daemon"',
  ].join("\n");
  const service = defineService(routerName, {
    image: NETBIRD_IMAGE,
    cmd: ["/bin/sh", "-c", script],
    securityEnable: ["TUN"],
  });
  return {
    kind: "docker",
    ...dockerAppOf(service),
    name: routerName,
    volumes: [{ host: state, container: inside }],
    run: [
      "--entrypoint",
      "",
      "-e",
      "NB_LOG_FILE=console",
      "--cap-add",
      "SYS_ADMIN",
      "--cap-add",
      "SYS_RESOURCE",
      "--dns",
      "1.1.1.1",
    ],
    stateFiles: [
      ...(workload.setupKey !== undefined
        ? [{
          path: `${state}/setupkey`,
          content: `${workload.setupKey}\n`,
          mode: "600",
        }]
        : []),
      ...(workload.state !== undefined
        ? [{
          path: `${state}/default.json`,
          content: workload.state,
          mode: "600",
          keep: true,
        }]
        : []),
    ],
    securityGroups: masqGroup ? [masqGroup] : [],
    tunnel: {
      iface: NETBIRD_IFACE,
      // NetBird installs its own overlay connected route (its address is
      // assigned with the account prefix, e.g. /16 or /64) and any network
      // routes from management; a static `ip route add` for the account
      // range would fail with "File exists" and roll the container back.
      // The OVN side still gets the declared routes from `routes`.
      routes: [],
    },
  };
}
