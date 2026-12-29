// src/vpn/zerotier.ts — the ZeroTier tunnel gateway's container.

import { prefixOf } from "../ipnet.ts";
import { defineService, dockerAppOf } from "../service.ts";
import type {
  KernelApp,
  RouterEndpointRoute,
  RouterEndpointService,
  SecurityGroupRef,
} from "../types.ts";

// A zerotier tunnel's device: the container's netns holds only this one.
const ZEROTIER_IFACE = "zt0";

// Our weekly-built image, pinned to its version (a rebuild moves the tag; a
// host that has it keeps its copy until it pulls).
const ZEROTIER_IMAGE = "ghcr.io/mabels/zerotier:1.16.2";

// Only the daemon, in the foreground, so that it is gone from the container
// when it ends (a run starts it again). It is started with `docker exec -d`,
// so its output would go nowhere: it writes to the container's main process
// instead — `docker logs <container>` shows it.
const START = ["exec >/proc/1/fd/1 2>&1", "exec"];

/** The image built from `base`: ZeroTier installed, its daemon the program. */
function builtImage(routerName: string, base: string, networkId: string) {
  const script = [
    "#!/bin/sh",
    START[0]!,
    `${START[1]} /usr/sbin/zerotier-one /var/lib/zerotier-one`,
  ];
  // Written with printf, one single-quoted argument per line — works
  // with every docker builder (a Dockerfile heredoc needs BuildKit).
  const lines = script
    .map((line) => `      '${line.replaceAll("'", `'\\''`)}'`)
    .join(" \\\n");
  const dockerfile = `
FROM ${base}
RUN apt-get update && apt-get install -y --no-install-recommends \\
  ca-certificates curl \\
 && curl -fsSL https://install.zerotier.com | bash \\
 && rm -rf /var/lib/apt/lists/*
RUN mkdir -p /var/lib/zerotier-one
ENV ZT_NETWORK_ID=${networkId}
RUN printf '%s\\n' \\
${lines} \\
  > /usr/local/bin/zerotier-up \\
 && chmod 755 /usr/local/bin/zerotier-up
`;
  return {
    image: `ofab-${routerName}-zerotier`,
    cmd: ["/usr/local/bin/zerotier-up"],
    build: { from: base, dockerfile },
  };
}

export function zerotierApp(
  routerName: string,
  workload: Extract<RouterEndpointService, { kind: "zerotier" }>,
  routes: readonly RouterEndpointRoute[],
  masqGroup: SecurityGroupRef<"kernel"> | undefined,
  base: string | undefined,
): KernelApp {
  const ztNetworkId = workload.networkId;
  const ztRoutes = (routes ?? [])
    .filter((route) => !route.via)
    .map((route) => prefixOf(route.dst).to_string());
  const ztState = `/var/lib/ovn-fabric/${routerName}/zerotier`;
  // What it joins and how its device is named is in its state files; its
  // device is wired from the host (DockerApp's `tunnel`).
  // The container, as a Service: it makes its tun device itself
  // (zt0) — that, and nothing else.
  const service = defineService(routerName, {
    ...(base === undefined
      ? {
        image: ZEROTIER_IMAGE,
        cmd: [
          "/bin/sh",
          "-c",
          `${START[0]}\n${START[1]} zerotier-one /var/lib/zerotier-one`,
        ],
      }
      : builtImage(routerName, base, ztNetworkId)),
    securityEnable: ["TUN"],
  });
  return {
    kind: "docker",
    ...dockerAppOf(service),
    name: routerName, // the container is the gateway (its netns)
    volumes: [
      {
        host: ztState,
        container: "/var/lib/zerotier-one",
      },
    ],
    run: ["--dns", "1.1.1.1"],
    identity: workload.identity,
    stateFiles: [
      // ZeroTier names its device from this file, else by itself.
      {
        path: `${ztState}/devicemap`,
        content: `${ztNetworkId}=${ZEROTIER_IFACE}\n`,
      },
      // The network's file there is what joins it. The daemon keeps
      // the network's config in it: kept when there.
      { path: `${ztState}/networks.d/${ztNetworkId}.conf` },
    ],
    securityGroups: masqGroup ? [masqGroup] : [],
    tunnel: { iface: ZEROTIER_IFACE, routes: ztRoutes },
  };
}
