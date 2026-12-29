// src/vpn/tailscale.ts — the Tailscale/Headscale tunnel gateway's container.

import { prefixOf } from "../ipnet.ts";
import { defineService, dockerAppOf } from "../service.ts";
import type {
  KernelApp,
  RouterEndpointRoute,
  RouterEndpointService,
  SecurityGroupRef,
} from "../types.ts";

// A tailscale tunnel's device (`tailscaled --tun`).
const TAILSCALE_IFACE = "tailscale0";

// Our weekly-built image, pinned to its version (a rebuild moves the tag; a
// host that has it keeps its copy until it pulls). Its program is
// ovn-fabric's `tailscale up`.
const TAILSCALE_IMAGE = "ghcr.io/mabels/tailscale:1.106.6";

/** The image built from `base`: tailscale installed, `script` its program. */
function builtImage(routerName: string, base: string, script: string[]) {
  const lines = ["#!/bin/sh", ...script]
    .map((line) => `      '${line.replaceAll("'", `'\\''`)}'`)
    .join(" \\\n");
  const dockerfile = `
FROM ${base}
RUN apt-get update && apt-get install -y --no-install-recommends \\
      ca-certificates curl \\
 && curl -fsSL https://tailscale.com/install.sh | sh \\
 && rm -rf /var/lib/apt/lists/*
RUN printf '%s\\n' \\
${lines} \\
      > /usr/local/bin/tailscale-up \\
 && chmod 755 /usr/local/bin/tailscale-up
`;
  return {
    image: `ofab-${routerName}-tailscale`,
    cmd: ["/usr/local/bin/tailscale-up"],
    build: { from: base, dockerfile },
  };
}

/** A Tailscale (or headscale) node as the container that owns its tunnel:
 * `tailscaled` in the foreground, `tailscale up` once — with the pre-auth
 * key from its state directory (mode 600) when there is one. Its
 * `tailscaled.state` is seeded from `state` when missing: the same node
 * after its directory was lost, logged in without a key. Its own netfilter rules are off
 * (`--netfilter-mode=off`): its device is wired from the host (masq, routes)
 * like ZeroTier's. The image is pulled; with a `base` image one is
 * built from it instead. */
export function tailscaleApp(
  routerName: string,
  workload: Extract<RouterEndpointService, { kind: "tailscale" }>,
  routes: readonly RouterEndpointRoute[],
  masqGroup: SecurityGroupRef<"kernel"> | undefined,
  base: string | undefined,
): KernelApp {
  const state = `/var/lib/ovn-fabric/${routerName}/tailscale`;
  const inside = "/var/lib/tailscale";
  // The node's name at the control server: the router's, not the
  // container's random hostname — a reinstall shows up as the same name.
  // A typed hostname wins; otherwise an explicit --hostname in upArgs wins.
  const hostname = workload.hostname ??
    ((workload.upArgs ?? []).some((a) => a.startsWith("--hostname"))
      ? undefined
      : routerName);
  const advertiseRoutes = (workload.advertiseRoutes ?? [])
    .map((r) => r.trim())
    .filter((r) => r.length > 0);
  const tags = (workload.tags ?? [])
    .flatMap((t) => t.split(","))
    .map((t) => t.trim())
    .filter((t) => t.length > 0)
    .map((t) => t.startsWith("tag:") ? t : `tag:${t}`);
  const up = [
    "tailscale",
    "up",
    `--login-server=${workload.loginServer}`,
    ...(workload.authKey !== undefined
      ? [`--auth-key=file:${inside}/authkey`]
      : []),
    "--netfilter-mode=off",
    ...(hostname !== undefined ? [`--hostname=${hostname}`] : []),
    `--accept-dns=${workload.acceptDns ?? false}`,
    `--accept-routes=${workload.acceptRoutes ?? false}`,
    `--snat-subnet-routes=${workload.snatSubnetRoutes ?? false}`,
    ...(advertiseRoutes.length > 0
      ? [`--advertise-routes=${advertiseRoutes.join(",")}`]
      : []),
    ...(workload.advertiseExitNode ? ["--advertise-exit-node"] : []),
    ...(workload.advertiseConnector ? ["--advertise-connector"] : []),
    ...(tags.length > 0 ? [`--advertise-tags=${tags.join(",")}`] : []),
    ...(workload.exitNode !== undefined && workload.exitNode.trim() !== ""
      ? [`--exit-node=${workload.exitNode.trim()}`]
      : []),
    ...(workload.exitNodeAllowLanAccess
      ? ["--exit-node-allow-lan-access"]
      : []),
    ...(workload.ssh ? ["--ssh"] : []),
    ...(workload.upArgs ?? []),
  ].join(" ");
  // The container's program: the daemon in the background only until it
  // listens, `tailscale up`, then waiting on the daemon — the container
  // loses its app when tailscaled ends (a run starts it again).
  const script = [
    "exec >/proc/1/fd/1 2>&1",
    `tailscaled --state=${inside}/tailscaled.state --tun=${TAILSCALE_IFACE} &`,
    "daemon=$!",
    "for i in $(seq 1 30); do",
    "  [ -S /var/run/tailscale/tailscaled.sock ] && break",
    "  sleep 1",
    "done",
    `${up} || echo "tailscale-up: up failed"`,
    'wait "$daemon"',
  ];
  // The container, as a Service: it makes its tun device itself
  // (tailscaled --tun) — that, and nothing else.
  const service = defineService(routerName, {
    ...(base === undefined
      ? { image: TAILSCALE_IMAGE, cmd: ["/bin/sh", "-c", script.join("\n")] }
      : builtImage(routerName, base, script)),
    securityEnable: ["TUN"],
  });
  return {
    kind: "docker",
    ...dockerAppOf(service),
    name: routerName, // the container is the gateway (its netns)
    volumes: [{ host: state, container: inside }],
    run: ["--dns", "1.1.1.1"],
    stateFiles: [
      ...(workload.authKey !== undefined
        ? [{
          path: `${state}/authkey`,
          content: `${workload.authKey}\n`,
          mode: "600",
        }]
        : []),
      ...(workload.state !== undefined
        ? [{
          path: `${state}/tailscaled.state`,
          content: workload.state,
          mode: "600",
          keep: true,
        }]
        : []),
    ],
    securityGroups: masqGroup ? [masqGroup] : [],
    tunnel: {
      iface: TAILSCALE_IFACE,
      routes: routes.filter((r) => !r.via).map((r) =>
        prefixOf(r.dst).to_string()
      ),
    },
  };
}
