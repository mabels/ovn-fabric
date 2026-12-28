// src/builders.ts — the small mutable builder shapes a topology config
// interacts with (endpoint/service/docker-app callbacks), plus their
// normalizers. Pure shapes + construction; NetworkBuilder (define.ts)
// owns the state.

import type { TransitNetwork } from "./addressing.ts";
import type { AddrLike } from "./ipnet.ts";
import type {
  Host,
  HostInterface,
  KernelRouterEndpoint,
  OvnRouterEndpoint,
  OvnRouterEndpointSpec,
  OvnRouterOptions,
  Publish,
  Resolver,
  RouterEndpointRoute,
  RouterEndpointService,
  RoutingDomain,
  SecurityEnable,
  SecurityGroup,
  Service,
  ServiceDnsRecord,
  ServiceFile,
  ServiceSidecar,
  ServiceVolume,
  TunnelRouterEndpoint,
} from "./types.ts";

/** The mutable builder passed to `endpoint.buildAppDocker(name, (app) => {...})`
 * (2026-08-31). `image` is OPTIONAL — it defaults to the router name at
 * resolve time. */
export interface DockerAppBuilder {
  /** Optional — the image; defaults to the router name when omitted. */
  image(image: string): void;
  /** The container's command. */
  cmd(cmd: string | readonly string[]): void;
  /** Build the image on first use if missing (packages installed at
   * image-build time; `from` determines apk vs apt, `dockerfile` the
   * full-escape-hatch). */
  build(build: {
    from: string;
    packages?: readonly string[];
    dockerfile?: string;
  }): void;
  /** veth-mode only — the container's address on the router's segment. */
  ip(ip: string): void;
}

/** The mutable builder passed to `router.kernelRouterEndpoint((endpoint) =>
 * {...})` (2026-08-31) — configure the endpoint's fields directly and use
 * `buildAppDocker` to add docker apps (a method that ONLY exists on kernel
 * endpoints, not ovn/tunnel). */
export interface KernelRouterEndpointBuilder {
  host: Host;
  transit: TransitNetwork;
  ipaddrs?: readonly AddrLike[];
  ifaces?: readonly HostInterface[];
  services?: RouterEndpointService[];
  securityGroups?: readonly SecurityGroup[];
  routes?: readonly RouterEndpointRoute[];
  routingDomains?: readonly RoutingDomain[];
  buildAppDocker(name: string, build: (app: DockerAppBuilder) => void): void;
}

/** `router.kernelRouterEndpoint()` accepts EITHER a plain input object (the
 * pre-2026-08-31 form) OR a builder function (the new form, which exposes
 * `endpoint.buildAppDocker`). */
export type KernelEndpointBuilderFn =
  | Omit<KernelRouterEndpoint, "kind">
  | ((endpoint: KernelRouterEndpointBuilder) => void);

export function normalizeKernelEndpoint(
  input: KernelEndpointBuilderFn,
): Omit<KernelRouterEndpoint, "kind"> {
  if (typeof input !== "function") return input;
  const services: RouterEndpointService[] = [];
  const endpoint: KernelRouterEndpointBuilder = {
    host: undefined as unknown as Host,
    transit: undefined as unknown as TransitNetwork,
    services,
    buildAppDocker: (name, build) => {
      const app: {
        kind: "kernel.app.docker";
        name: string;
        image?: string;
        cmd?: string | readonly string[];
        build?: {
          from: string;
          packages?: readonly string[];
          dockerfile?: string;
        };
        ip?: string;
      } = { kind: "kernel.app.docker", name };
      const b: DockerAppBuilder = {
        image: (image) => {
          app.image = image;
        },
        cmd: (cmd) => {
          app.cmd = cmd;
        },
        build: (bd) => {
          app.build = bd;
        },
        ip: (ip) => {
          app.ip = ip;
        },
      };
      build(b);
      services.push(app);
    },
  };
  input(endpoint);
  if (!endpoint.host || !endpoint.transit) {
    throw new Error(
      "kernelRouterEndpoint: builder must set `host` and `transit`",
    );
  }
  return {
    host: endpoint.host,
    transit: endpoint.transit,
    ipaddrs: endpoint.ipaddrs ?? [],
    ...(endpoint.ifaces ? { ifaces: endpoint.ifaces } : {}),
    ...(services.length > 0 ? { services } : {}),
    ...(endpoint.securityGroups && endpoint.securityGroups.length > 0
      ? { securityGroups: endpoint.securityGroups }
      : {}),
    ...(endpoint.routes ? { routes: endpoint.routes } : {}),
    ...(endpoint.routingDomains
      ? { routingDomains: endpoint.routingDomains }
      : {}),
  } as Omit<KernelRouterEndpoint, "kind">;
}

/** The context passed to `router.ovnRouterEndpoint((ep) => ({...}))` — the
 * callback RETURNS the endpoint spec (so required fields like `ipaddrs`
 * are enforced), and `ep.attachTo(sv, {...})` produces a NIC for a service
 * on THIS endpoint's segment (2026-09-08). */
export interface EndpointBuilder {
  attachTo(
    service: Service,
    attachment: {
      readonly ipaddrs: readonly AddrLike[];
      readonly routes?: readonly RouterEndpointRoute[];
      /** Default metric for THIS NIC's routes (lower wins) — ranks a
       * workload's default routes, e.g. management-v2 over a control-plane
       * fallback. A route's own `metric` still wins; neither set → the
       * generator assigns one by execution order (2026-09-19). */
      readonly metric?: number;
      /** DNS resolver for this NIC (wins over the control-plane default).
       * See Resolver (types.ts). */
      readonly resolver?: Resolver;
      /** Name + cert bindings, created via platform.publish(...). The
       * builder injects `endpoint` + `service` at attach time. */
      readonly publish?: readonly Publish[];
    },
  ): Extract<RouterEndpointService, { kind: "service.attach" }>;
}

export function endpointBuilder(): EndpointBuilder {
  return {
    attachTo: (service, attachment) => ({
      kind: "service.attach",
      srvRef: service,
      ...attachment,
    }),
  };
}

export type OvnEndpointFn = (
  ep: EndpointBuilder,
) => Omit<OvnRouterEndpointSpec, "kind">;

/** The spec handed to `net.service()`. Either pass it directly (merged over
 * the default builder), or use a callback that RETURNS it
 * (`(svc) => ({ ...svc, image, cmd })`). `image` is required. Returns a
 * re-usable Service handle. */
export interface ServiceBuilder {
  image: string;
  cmd?: string | readonly string[];
  /** Files put into the workload's filesystem — see Service.files. */
  files?: readonly ServiceFile[];
  /** Environment variables for the container — see Service.env. */
  env?: Readonly<Record<string, string>>;
  /** Named persistent/shared volumes mounted into the container. */
  volumes?: readonly ServiceVolume[];
  /** Sidecar containers sharing the container's network namespace and volumes. */
  sidecars?: readonly ServiceSidecar[];
  /** DNS records (and optional TLS certs) managed for this service. */
  dnsRecords?: readonly ServiceDnsRecord[];
  /** What it may do beyond Docker's defaults, e.g. ["TUN"] — see
   * Service.securityEnable. Default: nothing special. */
  securityEnable?: readonly SecurityEnable[];
  build?: {
    readonly from: string;
    readonly packages?: readonly string[];
    readonly dockerfile?: string;
  };
}

/**
 * The builder context passed into defineNetwork's callback per router —
 * same "context object" idiom as defineNetwork's own `net`, one level
 * down. It exposes ONLY the endpoint factory methods
 * (ovnRouterEndpoint()/kernelRouterEndpoint()/tunnelRouterEndpoint(),
 * never NetworkBuilder methods); the callback RETURNS the router's
 * endpoints and its routingDomains together (RouterBuildResult below), so
 * an author can't forget the membership and position stops being
 * meaningful (an endpoint is addressed by its own `name`, not by being
 * "left"/"right"). Always the OVN side: every endpoint builder
 * (ovn/kernel/tunnel) returns a plain OvnRouterEndpoint; the
 * KernelRouterEndpoint and TunnelRouterEndpoint shapes are INPUT types,
 * never stored here.
 */
export interface RouterBuilder {
  ovnRouterEndpoint(
    input: Omit<OvnRouterEndpointSpec, "kind"> | OvnEndpointFn,
  ): OvnRouterEndpoint;
  kernelRouterEndpoint(
    input: KernelEndpointBuilderFn,
  ): OvnRouterEndpoint;
  tunnelRouterEndpoint(
    input: Omit<TunnelRouterEndpoint, "kind">,
  ): OvnRouterEndpoint;
}

/** What a defineOvnRouter() callback returns: the router's own
 * routingDomains plus the endpoints it built (>= 2, enforced). */
export interface RouterBuildResult {
  readonly routingDomains: readonly RoutingDomain[];
  readonly endpoints: readonly OvnRouterEndpoint[];
  /** The router's own OVN options (OvnRouterOptions, types.ts) — omitted,
   * or any field left unset, takes its default. */
  readonly options?: OvnRouterOptions;
}

/** A kind-tagged endpoint INPUT in the declarative object form — resolved
 * by resolveEndpointSpec (define.ts) into a stored OvnRouterEndpoint. */
export type RouterEndpointSpec =
  | OvnRouterEndpointSpec
  | KernelRouterEndpoint
  | TunnelRouterEndpoint;

/** The DECLARATIVE object form of defineOvnRouter() (2026-09-08): a router
 * as one typed value — routingDomains (required) up-front, and an
 * `endpoints` array of kind-tagged endpoint specs. RoutingDomains is known
 * here BEFORE the endpoints are resolved, so a kernel/tunnel spec is built
 * with it directly (no deferred stamp). Endpoint services are plain
 * objects in each spec's `services` array. */
export interface OvnRouterSpec {
  readonly routingDomains: readonly RoutingDomain[];
  readonly endpoints: readonly RouterEndpointSpec[];
  /** The router's own OVN options (OvnRouterOptions, types.ts) — omitted,
   * or any field left unset, takes its default. */
  readonly options?: OvnRouterOptions;
}
