// src/define.ts — NetworkBuilder + defineNetwork(): a Vite-defineConfig
// / Jest-describe style builder. Lets config/topology.ts read as a
// declaration rather than a set of raw object literals, and validates as
// it goes (e.g. a router can only reference a collision domain that was
// already declared in the same defineNetwork call).
//
// The builder SHAPES (RouterBuilder, EndpointBuilder, the service/docker
// app builders and their normalizers) live in builders.ts; the resolved
// NetworkDefinition in network-definition.ts; the security-group rule API
// in security-group.ts. All three are re-exported here so this module
// stays the one import surface configs (and mod.ts) use.

import type {
  EndpointBuilder,
  OvnRouterSpec,
  RouterBuilder,
  RouterBuildResult,
  RouterEndpointSpec,
  ServiceBuilder,
} from "./builders.ts";
import type { NetworkDefinition } from "./network-definition.ts";
import { macFromName } from "./addressing.ts";
import { shortIfaceName } from "./ir/names.ts";
import { defineService } from "./service.ts";
import {
  createPlatformContext,
  defaultPlatformServiceSetting,
  mergePlatformService,
  PLATFORM_SERVICE_IDS,
  platformSvc,
  resolvePlatformService,
  verinomPlatformService,
} from "./platform-service.ts";
import {
  buildKernelRouterEndpoint,
  buildOvnRouterEndpoint,
  buildTunnelRouterEndpoint,
  type RouterEndpointContext,
} from "./router-endpoints.ts";
import { SecurityGroupBuilder } from "./security-group.ts";
import {
  type CorePrefixes,
  Internet,
  Tenant,
  type TenantBuilder,
  type TenantSpec,
  Wan,
  type WanBuilder,
  type WanSpec,
} from "./tenant.ts";
import { type Addr, IpNet, type IpNetSpec, netOf, toAddrs } from "./ipnet.ts";
import {
  type CertIssuer,
  type CertIssuerSpec,
  CollisionDomain,
  type CollisionDomainOptions,
  type DnsProvider,
  type DnsProviderSpec,
  type Host,
  type HostSpec,
  type KernelRouter,
  type KernelRouterSide,
  localHost,
  type MacAllocator,
  type OvnClusterOptions,
  type OvnRouterEndpoint,
  type OvnRouterEndpointSpec,
  type OvnRouterOptions,
  type Platform,
  type PlatformContext,
  type PlatformEgressSpec,
  type PlatformServiceId,
  type PlatformServiceOptions,
  type PlatformServiceSetting,
  type PlatformServiceSpec,
  type PlatformSpec,
  type Publish,
  type PublishSpec,
  resolveOvnRouterOptions,
  type Resolver,
  type Router,
  type RouterEndpointRoute,
  type RouterEndpointService,
  type RoutingDomain,
  type RoutingDomainRoute,
  type SecurityGroup,
  type SecurityGroupRef,
  type SecurityGroupRender,
  type SecurityGroupTemplate,
  type Service,
  sshHost,
  type SshHostSpec,
} from "./types.ts";

// Re-export the pieces split out of this file, so configs and mod.ts keep
// importing them from the one place.
export * from "./builders.ts";
export type { NetworkDefinition } from "./network-definition.ts";
export { SecurityGroupBuilder } from "./security-group.ts";

/** k8s-style default: the leg's `.1` is the gateway, so an
 * auto-allocated service address starts at host +10 and counts up. */
/** The platform DNS's host number on the control plane: pinned, since its
 * address is handed to every workload as `--dns` (ADR 0011). */
const DNS_HOST = 10;

/** The appliance's own service platform — the IMPLEMENTATION of the
 * Platform interface (types.ts).
 *
 * The control-plane leg is built HERE from the `controlPlane` parameters;
 * the OTHER legs are collected via addRouterEndpoint(). The router itself
 * is defined by initialize(), which the BUILDER runs once, AFTER the
 * defineNetwork() callback has returned — deliberately NOT lazily, so that
 * a topology using platform.ingressService/platform.publish never depends
 * on WHICH of those ran first.
 *
 * Step 1 (2026-09-16): the router (control-plane leg + added legs) is real;
 * services on it (addService), the zone → provider/issuer resolution and
 * the ingress template come next. */
class PlatformImpl implements Platform {
  readonly name: string;
  readonly spec: PlatformSpec;
  readonly #netRef: NetworkBuilder;
  readonly #ingressService: Service;
  readonly #egress: PlatformEgressSpec[];
  readonly #services: PlatformServiceSpec[];
  readonly #platformServices: {
    [K in PlatformServiceId]?: PlatformServiceSetting<K>;
  };
  #initialized = false;

  constructor(netRef: NetworkBuilder, name: string, spec: PlatformSpec) {
    this.#netRef = netRef;
    this.name = name;
    this.spec = spec;
    // Seeded from the spec's `services: []` / `egress: []`, then extended
    // by addService() / addEgress().
    this.#services = [...(spec.services ?? [])];
    this.#egress = [...(spec.egress ?? [])];
    this.#platformServices = { ...(spec.platformServices ?? {}) };
    // The service description the topology attaches to PLACE the ingress;
    // a placeholder until the platform's ingress template exists.
    this.#ingressService = {
      name: `cp-${name}-ingress`,
      image: "busybox",
      // Stays up, so that its NICs have a namespace to go into.
      cmd: ["sleep", "infinity"],
      endpointRefs: [],
    };
  }

  get ingressService(): Service {
    return this.#ingressService;
  }

  publish(publishSpec: PublishSpec): Publish {
    return { ...publishSpec, platform: this };
  }

  /** Add an EGRESS leg to the platform's own router — the CONTROL-PLANE leg
   * is built from controlPlane params. Chainable. */
  addEgress(input: PlatformEgressSpec): Platform {
    this.#egress.push(input);
    return this;
  }

  /** Add a SERVICE (an admin NIC) to the CONTROL-PLANE leg — a plain spec;
   * the attachTo() call happens in initialize(), on this leg's own endpoint
   * builder. Chainable. */
  addService(spec: PlatformServiceSpec): Platform {
    this.#services.push(spec);
    return this;
  }

  /** Configure a BUILT-IN platform service (id → options, over its
   * defaults). Chainable. */
  cfgPlatformSvc<K extends PlatformServiceId>(
    id: K,
    options: PlatformServiceOptions[K],
  ): Platform {
    this.#platformServices[id] = options;
    return this;
  }

  /** DROP a built-in platform service from the active set (same as setting
   * it to platformSvc.IGNORE in the spec). Chainable. */
  delPlatformSvc(id: PlatformServiceId): Platform {
    this.#platformServices[id] = platformSvc.IGNORE;
    return this;
  }

  /** ONE-TIME, run by NetworkBuilder.build() after the topology callback
   * returned. Builds the platform's router from the control-plane leg
   * (controlPlane params) + the legs added via addRouterEndpoint. */
  initialize(): void {
    if (this.#initialized) return;
    this.#initialized = true;
    const cp = this.spec.controlPlane;
    // No wiring declared → the platform is just a tag (segment/domain/hosts).
    if (!cp.ipaddrs) {
      if (cp.ingress?.length) {
        throw new Error(
          `platform "${this.name}": controlPlane.ingress needs ipaddrs`,
        );
      }
      return;
    }
    const ipaddrs = toAddrs(cp.ipaddrs);
    // The control plane's net: the leg's own prefixes (ADR 0011). Its
    // services' addresses are allocated on it by the runtime — except the
    // DNS, pinned at host 10, whose address workloads get as `--dns`.
    const cpNet = netOf(ipaddrs, `platform "${this.name}" control plane`);
    // The BUILT-IN platform services that are in the active set, in REGISTRY
    // order (an omitted id takes its default; IGNORE / delPlatformSvc drops
    // it). Resolved BEFORE the leg is built, so they attach through the very
    // same path as the author's own admin NICs.
    // A services[] entry may CLAIM a built-in role (role: "dns"). It then
    // replaces that built-in: the built-in is not instantiated, and only
    // its platform semantics (attachment/address allocation/resolver)
    // carry over. The Service itself is used verbatim.
    const claimedRoles = new Map<PlatformServiceId, string>();
    const mergeOverrides = new Map<PlatformServiceId, PlatformServiceSpec>();
    const userServices: PlatformServiceSpec[] = [];
    for (const spec of this.#services) {
      if (spec.merge && spec.role !== undefined) {
        if (mergeOverrides.has(spec.role)) {
          throw new Error(
            `platform "${this.name}": built-in "${spec.role}" overridden more than once`,
          );
        }
        mergeOverrides.set(spec.role, spec);
        continue;
      }
      userServices.push(spec);
      if (spec.role === undefined) continue;
      const existing = claimedRoles.get(spec.role);
      if (existing !== undefined) {
        throw new Error(
          `platform "${this.name}": role "${spec.role}" is claimed by both ` +
            `service "${existing}" and "${spec.service.name}"`,
        );
      }
      claimedRoles.set(spec.role, spec.service.name);
    }
    const builtIns: PlatformServiceSpec[] = [];
    for (const id of PLATFORM_SERVICE_IDS) {
      const setting = this.#platformServices[id];
      const mergeOverride = mergeOverrides.get(id);
      if (claimedRoles.has(id)) {
        if (
          (setting !== undefined && setting !== platformSvc.IGNORE) ||
          mergeOverride !== undefined
        ) {
          throw new Error(
            `platform "${this.name}": role "${id}" is claimed by service ` +
              `"${claimedRoles.get(id)}" and also configured via ` +
              `platformServices/cfgPlatformSvc/pl.svc`,
          );
        }
        continue;
      }
      const effective = setting ??
        mergeOverride?.options ??
        defaultPlatformServiceSetting(id);
      if (effective === platformSvc.IGNORE) continue;
      const resolved = resolvePlatformService(id, effective);
      if (resolved) {
        builtIns.push(
          mergeOverride
            ? mergePlatformService(resolved, mergeOverride)
            : resolved,
        );
      }
    }
    const allDnsRecords = userServices.flatMap((s) =>
      (s.service.dnsRecords ?? []).map((record) => ({
        serviceName: `cp-${this.name}-${s.service.name}`,
        record,
      }))
    );
    const verinomSetting = this.#platformServices.verinom;
    const verinomOverride = mergeOverrides.get("verinom");
    let verinom: PlatformServiceSpec | undefined;
    if (
      !claimedRoles.has("verinom") &&
      verinomSetting !== platformSvc.IGNORE
    ) {
      verinom = verinomPlatformService(this.name, allDnsRecords, {
        cpIfaceName: shortIfaceName("", cp.collisionDomain.name),
        cpFamilies: {
          ipv4: ipaddrs.some((a) => a.is_ipv4()),
          ipv6: ipaddrs.some((a) => !a.is_ipv4()),
        },
      });
      if (verinom && verinomSetting !== undefined) {
        verinom = mergePlatformService(verinom, {
          service: {
            name: verinom.service.name,
            image: verinomSetting.image ?? "",
            endpointRefs: [],
          },
          ...(verinomSetting.ipaddrs !== undefined
            ? { ipaddrs: verinomSetting.ipaddrs }
            : {}),
        });
      }
      if (verinom && verinomOverride !== undefined) {
        verinom = mergePlatformService(verinom, verinomOverride);
      }
    }
    const attached = [
      ...userServices,
      ...builtIns,
      ...(verinom ? [verinom] : []),
    ];
    const allocateAddrs = (): Addr[] => cpNet.allocated().ipaddrs();
    // Captured while attaching: the DNS-role service's control-plane
    // address, which becomes the DEFAULT global resolver when the topology
    // doesn't set controlPlane.resolver (2026-09-19). Identified by ROLE,
    // not by the built-in's service name, so a custom DNS service works.
    const corednsNameservers: Addr[] = [];
    const extraLegs: Array<{
      readonly segment: CollisionDomain;
      readonly service: Service;
      readonly ipaddrs: readonly Addr[];
      readonly routes?: readonly RouterEndpointRoute[];
      readonly metric?: number;
      readonly resolver?: Resolver;
      readonly publish?: readonly Publish[];
    }> = [];
    const controlPlaneLeg = (
      ep: EndpointBuilder,
    ): Omit<OvnRouterEndpointSpec, "kind"> => {
      const cpServices: Extract<
        RouterEndpointService,
        { kind: "service.attach" }
      >[] = [];
      for (const spec of attached) {
        const localPrefix = "ofab-";
        const image = spec.service.image.startsWith(localPrefix) &&
            !spec.service.image.startsWith(
              `${localPrefix}${this.name}-`,
            )
          ? `${localPrefix}${this.name}-${
            spec.service.image.slice(localPrefix.length)
          }`
          : spec.service.image;
        const service: Service = {
          ...spec.service,
          name: `cp-${this.name}-${spec.service.name}`,
          image,
          endpointRefs: [],
        };

        const legs = spec.legs && spec.legs.length > 0 ? spec.legs : [{
          l2Segment: cp.collisionDomain,
          ...(spec.ipaddrs ? { ipaddrs: spec.ipaddrs } : {}),
          ...(spec.routes ? { routes: spec.routes } : {}),
        }];

        for (const leg of legs) {
          const isControlPlane = leg.l2Segment === undefined ||
            leg.l2Segment === cp.collisionDomain;
          const legPublish = leg.name
            ? [this.publish({ host: leg.name, via: "direct", tls: "auto" })]
            : (isControlPlane && spec.publish
              ? [this.publish(spec.publish)]
              : undefined);

          if (isControlPlane) {
            const addrs = leg.ipaddrs
              ? toAddrs(leg.ipaddrs)
              : spec.role === "dns"
              ? cpNet.host(DNS_HOST).ipaddrs()
              : allocateAddrs();
            if (spec.role === "dns") {
              for (const a of addrs) {
                if (a.is_ipv4()) corednsNameservers.push(a);
              }
            }
            cpServices.push(ep.attachTo(service, {
              ipaddrs: addrs,
              ...(leg.routes ? { routes: leg.routes } : {}),
              ...(leg.metric !== undefined ? { metric: leg.metric } : {}),
              ...(leg.resolver ? { resolver: leg.resolver } : {}),
              ...(legPublish ? { publish: legPublish } : {}),
            }));
          } else {
            if (!leg.ipaddrs || leg.ipaddrs.length === 0) {
              throw new Error(
                `platform "${this.name}" service "${spec.service.name}": ` +
                  `leg on "${leg.l2Segment.name}" requires ipaddrs`,
              );
            }
            extraLegs.push({
              segment: leg.l2Segment,
              service,
              ipaddrs: toAddrs(leg.ipaddrs),
              ...(leg.routes ? { routes: leg.routes } : {}),
              ...(leg.metric !== undefined ? { metric: leg.metric } : {}),
              ...(leg.resolver ? { resolver: leg.resolver } : {}),
              ...(legPublish ? { publish: legPublish } : {}),
            });
          }
        }
      }
      return {
        l2Segment: cp.collisionDomain,
        ipaddrs,
        ...(cp.ifaces ? { ifaces: cp.ifaces } : {}),
        ...(cpServices.length > 0 ? { services: cpServices } : {}),
      };
    };
    // The router NAME is inferred from the platform name. It lands in the
    // network's router set because the platform defines it THROUGH the
    // network reference it was created with — nothing to report.
    const routerName = `router-${this.name}`;
    this.#netRef.defineOvnRouter(routerName, (router) => ({
      routingDomains: cp.routingDomains ? [...cp.routingDomains] : [],
      endpoints: [
        router.ovnRouterEndpoint(controlPlaneLeg),
        ...this.#egress.map((input) => router.ovnRouterEndpoint(input)),
      ],
    }));
    for (const leg of extraLegs) {
      this.#netRef.attachServiceToSegment(
        leg.segment,
        leg.service,
        leg.ipaddrs,
        leg.routes,
        leg.metric,
        leg.resolver,
        leg.publish,
      );
    }
    // After the services: they keep the addresses they had without it. The
    // topology's routers all exist by now (initialize runs after its callback).
    for (const segment of cp.ingress ?? []) {
      this.#netRef.addPlatformIngressLeg(
        routerName,
        segment,
        cp.collisionDomain,
        cp.hosts[0],
        allocateAddrs,
      );
    }
    // The GLOBAL resolver: controlPlane.resolver wins; otherwise the
    // platform CoreDNS address (if the built-in is in the active set).
    const resolver: Resolver | undefined = cp.resolver ??
      (corednsNameservers.length > 0
        ? { nameservers: corednsNameservers }
        : undefined);
    this.#netRef.registerPlatformControlPlane(cp.collisionDomain, resolver);
  }
}

/**
 * The builder context passed into defineNetwork's callback. Each method
 * both registers the declared thing and returns a handle to it, so later
 * calls in the same callback can reference earlier ones directly
 * (`net.defineOvnRouter("home", (router) => {...})`), the same way
 * Jest's `describe`/`it` or Vite's defineConfig read top-to-bottom.
 */
export class NetworkBuilder implements RouterEndpointContext {
  private readonly hostsByName = new Map<string, Host>();
  private centralHostName: string | undefined;
  private ovnGlobalOptions: OvnClusterOptions | undefined;
  private readonly collisionDomainsByName = new Map<string, CollisionDomain>();
  private backboneDomain: CollisionDomain | undefined;
  private readonly routersByName = new Map<string, Router>();
  private readonly kernelRoutersByName = new Map<string, KernelRouter>();
  private readonly routingDomainsByName = new Map<string, RoutingDomain>();
  // Auto-metric sequence for routing domains: starts at 400; an explicit
  // metric advances the sequence to max(explicit, current) + 1.
  private nextRoutingDomainMetric = 400;
  private readonly securityGroupsByName = new Map<string, SecurityGroup>();
  private readonly dnsProvidersByName = new Map<string, DnsProvider>();
  private readonly platforms: PlatformImpl[] = [];
  // Set by createPlatform (see registerPlatformControlPlane): the platform's
  // control-plane leg + its resolved global resolver, so a workload
  // attachment there with no resolver of its own inherits it (2026-09-19).
  private platformControlPlane:
    | { collisionDomain: CollisionDomain; resolver?: Resolver }
    | undefined;
  private macAllocatorFn: MacAllocator = (input) => macFromName(input.name);

  /** Override the network's default MAC allocator (used whenever an interface
   * has no explicit `mac`). Return `undefined` to leave the MAC unset. */
  macAllocator(fn: MacAllocator): this {
    this.macAllocatorFn = fn;
    return this;
  }
  // Endpoint name → owning router. Endpoint names are the merge key across
  // the TS/Python boundary (EndpointBase.name, types.ts) AND the real
  // Logical_Router_Port names the deployer creates, which OVN treats as
  // globally unique — so a name may occur at most once in the whole
  // network, not just once per router. The derived form can't collide (it
  // folds the router name into the fnv1a64, define.ts/deriveEndpointName),
  // so this only ever fires for explicit `name` overrides — which is
  // exactly the case a per-router Set missed.
  private readonly endpointOwnerByName = new Map<string, string>();

  // Both host-declaring methods route through this — the "at most one
  // central chassis per cluster" check has to live in exactly one
  // place, not be duplicated between sshHost/localHost. HA central (a
  // 3-node clustered NB/SB, more than one "central" chassis) is real
  // OVN capability but not yet verified against a live cluster (ADR
  // 0003, "Open questions") — rejected here rather than silently
  // accepted and producing untested behavior.
  private registerHost(host: Host): Host {
    if (this.hostsByName.has(host.name)) {
      throw new Error(`host "${host.name}" declared more than once`);
    }
    if (host.ovn?.role.kind === "central") {
      if (this.centralHostName) {
        throw new Error(
          `host "${host.name}" declares a second central chassis — ` +
            `"${this.centralHostName}" already is one. HA central (multiple ` +
            `central chassis) isn't supported yet, see ADR 0003.`,
        );
      }
      this.centralHostName = host.name;
    }
    this.hostsByName.set(host.name, host);
    return host;
  }

  /** Declare a host reachable via SSH. Returns a handle for reuse. */
  sshHost(spec: SshHostSpec): Host {
    return this.registerHost(sshHost(spec));
  }

  /** Declare the generator's own host — no SSH needed. */
  localHost(spec: HostSpec): Host {
    return this.registerHost(localHost(spec));
  }

  /** Cluster-wide OVN settings (NB_Global) — see OvnClusterOptions,
   * types.ts. At most once per defineNetwork call, same "declared more
   * than once" fail-fast as every other builder method. */
  ovnGlobal(options: OvnClusterOptions): void {
    if (this.ovnGlobalOptions) {
      throw new Error("ovnGlobal() called more than once");
    }
    this.ovnGlobalOptions = options;
  }

  /** Declare a bare collision domain — L2 only. No `host`: an OVN
   * logical switch (cluster-wide). With `host`: a host-local OVS
   * bridge, never an OVN logical switch. See CollisionDomain
   * (types.ts). */
  collisionDomain(
    name: string,
    options: CollisionDomainOptions = {},
  ): CollisionDomain {
    if (this.collisionDomainsByName.has(name)) {
      throw new Error(`collision domain "${name}" declared more than once`);
    }
    const domain = new CollisionDomain(name, options);
    this.collisionDomainsByName.set(name, domain);
    return domain;
  }

  /** Declare THE cluster's backbone collision domain — OVN's own
   * internal transit switch (sw-backbone in real captured data),
   * previously always auto-created and never visible in topology.ts at
   * all. At most one per cluster, same "declared more than once"
   * fail-fast as the central-chassis check above — a cluster has
   * exactly one backbone, not several. */
  backbone(name: string): CollisionDomain {
    if (this.backboneDomain) {
      throw new Error(
        `backbone collision domain "${name}" declared more than once — ` +
          `"${this.backboneDomain.name}" already is one`,
      );
    }
    const domain = this.collisionDomain(name);
    this.backboneDomain = domain;
    return domain;
  }

  // Shared by both endpoints of a router — the "must already be
  // declared via this builder" fail-fast every reference in this file
  // follows.
  private checkRouterEndpoint(
    routerName: string,
    endpoint: OvnRouterEndpoint,
  ): void {
    if (
      !this.collisionDomainsByName.has(endpoint.l2Segment.name)
    ) {
      throw new Error(
        `router "${routerName}" references collision domain ` +
          `"${endpoint.l2Segment.name}", which was not declared via ` +
          `net.collisionDomain()/net.backbone() in this defineNetwork call`,
      );
    }
    if (endpoint.l2Segment.hostOnly) {
      throw new Error(
        `router "${routerName}" attaches an OVN endpoint to host-only ` +
          `collision domain "${endpoint.l2Segment.name}" — an OVN logical ` +
          `switch cannot be host-scoped`,
      );
    }
    if (
      endpoint.gatewayChassis &&
      !this.hostsByName.has(endpoint.gatewayChassis.name)
    ) {
      throw new Error(
        `router "${routerName}" pins an endpoint to gateway chassis ` +
          `"${endpoint.gatewayChassis.name}", which was not declared via ` +
          `net.sshHost()/net.localHost() in this defineNetwork call`,
      );
    }
  }

  /** Claim one endpoint name network-wide (endpointOwnerByName above) —
   * the enforcement half of EndpointBase.name (types.ts). The derived form
   * never reaches a collision (router name is folded into the hash), so
   * this only fires for an explicit `name` override: either twice in one
   * router or once each in two routers. */
  private registerEndpointName(routerName: string, endpointName: string): void {
    const owner = this.endpointOwnerByName.get(endpointName);
    if (owner === undefined) {
      this.endpointOwnerByName.set(endpointName, routerName);
      return;
    }
    throw new Error(
      owner === routerName
        ? `router "${routerName}": two endpoints resolve to the same name ` +
          `"${endpointName}" — give one an explicit \`name\``
        : `endpoint name "${endpointName}" is already used by router ` +
          `"${owner}" — endpoint names are unique across the whole ` +
          `network; give one an explicit \`name\``,
    );
  }

  // gatewayChassis's natural default when a config author leaves it
  // unset: whichever host `ifaces` already names for this endpoint, IF
  // there's exactly one. A distributed router port with no
  // gateway-chassis pin and no bound VIF anywhere never gets scheduled
  // onto ANY chassis at all (confirmed live, 2026-08-10: `ovn-appctl -t
  // ovn-controller debug/dump-local-datapaths` on a real test chassis
  // listed nothing for a topology whose routers left gatewayChassis
  // unset, despite northd having compiled correct logical flows for
  // them). the legacy generator's older model never hit this because it
  // pinned every LRP unconditionally (its own comment: "a chassis
  // cannot be scheduled for ANY of them without this flag") — there was
  // only ever one possible chassis to pin to. Injected HERE, at
  // declaration time, not left for toIR()/the deployer to guess later
  // — same "resolve it once, at the boundary that has the real Host
  // objects" reasoning as everything else resolved there. Ambiguous (0 or 2+ hosts
  // on ifaces) leaves gatewayChassis unset, same as an explicit
  // omission — this only fills in the unambiguous case.
  private deriveGatewayChassis(endpoint: OvnRouterEndpoint): OvnRouterEndpoint {
    if (endpoint.gatewayChassis) return endpoint;
    const hosts = new Set((endpoint.ifaces ?? []).map((hi) => hi.host));
    if (hosts.size !== 1) return endpoint;
    const [onlyHost] = hosts;
    if (onlyHost === undefined) return endpoint;
    return { ...endpoint, gatewayChassis: onlyHost };
  }

  /** Declare a named group of routers that should learn about each
   * other's routes — see RoutingDomain (types.ts). No `routes`
   * parameter here anymore: those live directly on whichever
   * RouterEndpoint is the real anchor (RouterEndpoint.routes) — this
   * only registers the membership tag, the same "register + fail fast
   * on duplicates, resolve later" split every other builder method
   * already follows.
   *
   * 2nd arg (2026-09-16): an explicit, non-empty `{ routes }` OVERRIDES the
   * destinations this domain would otherwise distribute; omit it (or pass
   * an empty array) to let them be CALCULATED from what the domain's
   * participants actually resolve — see RoutingDomain.routes (types.ts). */
  routingDomain(
    name: string,
    spec?: {
      readonly routes?: readonly RoutingDomainRoute[];
      readonly metric?: number;
    },
  ): RoutingDomain {
    if (this.routingDomainsByName.has(name)) {
      throw new Error(`routing domain "${name}" declared more than once`);
    }
    const metric = spec?.metric ?? this.nextRoutingDomainMetric;
    this.nextRoutingDomainMetric =
      Math.max(this.nextRoutingDomainMetric, metric) + 1;
    const domain: RoutingDomain = {
      name,
      ...(spec?.routes ? { routes: spec.routes } : {}),
      metric,
    };
    this.routingDomainsByName.set(name, domain);
    return domain;
  }

  /** An EXTERNAL DNS provider (Cloudflare, …) the platform may write
   * records through — a plain OBJECT referenced by PlatformZone entries,
   * same "register + fail fast on duplicates, resolve later" split as the
   * other builders. NOTE: the platform's OWN authoritative DNS is not a
   * provider; a zone without one is served by the platform itself. */
  dnsProvider(name: string, spec: DnsProviderSpec): DnsProvider {
    if (this.dnsProvidersByName.has(name)) {
      throw new Error(`dns provider "${name}" declared more than once`);
    }
    const provider: DnsProvider = { name, spec };
    this.dnsProvidersByName.set(name, provider);
    return provider;
  }

  /** Certificate issuer (e.g. ACME DNS-01), consumed by `platform.verinom`. */
  certIssuer(name: string, spec: CertIssuerSpec): CertIssuer {
    return { name, spec };
  }

  /** The appliance's own service platform — STEP 1 (2026-09-16): the
   * one-time initialize() is real (Platform.ingressService /
   * Platform.publish trigger it; it currently just runs the spec's
   * `initialize` callback, where the platform's own router gets DEFINED),
   * everything above that (zones → provider/issuer resolution, ingress
   * config, IR emission) is still to come. */
  createPlatform(
    name: string,
    spec: PlatformSpec | ((pl: PlatformContext) => PlatformSpec),
  ): Platform {
    const resolved = typeof spec === "function"
      ? spec(createPlatformContext())
      : spec;
    const platform = new PlatformImpl(this, name, resolved);
    this.platforms.push(platform);
    return platform;
  }

  /** A net: the prefixes of a collision domain and its allocator (ADR
   * 0011). Configuration only — `.host(n)` gives a pinned address on it. */
  ipNet(spec: string | IpNetSpec): IpNet {
    return new IpNet(spec);
  }

  private internetScope: Internet | undefined;

  /** The shared side every tenant leaves to (ADR 0009): `internet-core`,
   * its addresses allocated from `core`. Declared before any wan. */
  internet(spec: { readonly core: CorePrefixes }): Internet {
    if (this.internetScope) throw new Error("net.internet() declared twice");
    this.internetScope = new Internet(this, spec);
    return this.internetScope;
  }

  /** A physical uplink, `internet-wan-<name>`, on internet-core. */
  wan(name: string, build: (wan: WanBuilder) => WanSpec): Wan {
    if (!this.internetScope) {
      throw new Error(
        `net.wan("${name}"): declare net.internet({ core }) first`,
      );
    }
    return new Wan(this, this.internetScope, name, build);
  }

  /** An isolated group of cables and routers (ADR 0009). */
  tenant(name: string, build: (tenant: TenantBuilder) => TenantSpec): Tenant {
    return new Tenant(this, this.internetScope, name, build);
  }

  /** @internal — createPlatform registers the platform's control-plane leg
   * here during initialize(), so the global resolver reaches workload
   * attachments (2026-09-19). */
  registerPlatformControlPlane(
    collisionDomain: CollisionDomain,
    resolver?: Resolver,
  ): void {
    this.platformControlPlane = { collisionDomain, resolver };
  }

  /** @internal — createPlatform's `ingress`: the router that is `segment`'s
   * gateway gets a leg on the control plane, masquerading `segment` out of
   * it. Its gateway port, because OVN only does NAT on one. */
  attachServiceToSegment(
    segment: CollisionDomain,
    service: Service,
    ipaddrs: readonly Addr[],
    routes?: readonly RouterEndpointRoute[],
    metric?: number,
    resolver?: Resolver,
    publish?: readonly Publish[],
  ): void {
    const matches: { router: Router; index: number }[] = [];
    for (const router of this.routersByName.values()) {
      router.endpoints.forEach((endpoint, index) => {
        if (endpoint.l2Segment === segment) {
          matches.push({ router, index });
        }
      });
    }
    if (matches.length !== 1) {
      throw new Error(
        `platform service "${service.name}": segment "${segment.name}" needs ` +
          `exactly one router endpoint, found ${matches.length}`,
      );
    }
    const { router, index } = matches[0]!;
    const endpoint = router.endpoints[index]!;
    const attachment = {
      kind: "service.attach" as const,
      srvRef: service,
      ipaddrs,
      ...(routes ? { routes } : {}),
      ...(metric !== undefined ? { metric } : {}),
      ...(resolver ? { resolver } : {}),
      endpoint,
      ...(publish
        ? {
          publish: publish.map((item) => ({
            ...item,
            endpoint,
            service,
          })),
        }
        : {}),
    };
    service.endpointRefs.push(attachment);
    const updatedEndpoint: OvnRouterEndpoint = {
      ...endpoint,
      services: [...(endpoint.services ?? []), attachment],
    };
    const updatedEndpoints = [...router.endpoints];
    updatedEndpoints[index] = updatedEndpoint;
    this.routersByName.set(router.name, {
      ...router,
      endpoints: updatedEndpoints,
    });
  }

  addPlatformIngressLeg(
    platformRouter: string,
    segment: CollisionDomain,
    controlPlane: CollisionDomain,
    gatewayChassis: Host | undefined,
    allocate: () => Addr[],
  ): void {
    const gateways = [...this.routersByName.values()].filter((router) =>
      router.name !== platformRouter &&
      router.endpoints.some((endpoint) => endpoint.l2Segment === segment)
    );
    const [router] = gateways;
    if (router === undefined || gateways.length > 1) {
      throw new Error(
        `platform ingress: segment "${segment.name}" needs exactly one ` +
          `gateway router, found ${gateways.length}`,
      );
    }
    const sources = router.endpoints
      .filter((endpoint) => endpoint.l2Segment === segment)
      .flatMap((endpoint) => [...endpoint.ipaddrs])
      .map((address) => address.network());
    const ipaddrs = allocate();
    const has = (v4: boolean) => ipaddrs.some((a) => a.is_ipv4() === v4);
    const endpoint = buildOvnRouterEndpoint({
      l2Segment: controlPlane,
      ipaddrs,
      routeIsolated: true,
      ...(gatewayChassis ? { gatewayChassis } : {}),
      masq: [
        ...(has(true) ? ["ipv4" as const] : []),
        ...(has(false) ? ["ipv6" as const] : []),
      ],
      masqSources: sources,
    }, { routerName: router.name, role: "ovn" });
    this.checkRouterEndpoint(router.name, endpoint);
    this.registerEndpointName(router.name, endpoint.name);
    this.routersByName.set(router.name, {
      ...router,
      endpoints: [...router.endpoints, endpoint].sort(byName),
    });
  }

  /** Declare a reusable WORKLOAD — an image + command + optional build,
   * network-free. Bind it to segments by ATTACHING it at endpoints
   * (`endpoint.attachTo(svc, {...})`): each attachment is one NIC on that
   * endpoint's segment; attaching one service at N endpoints is one
   * container with N NICs (the k8s pod model, 2026-09-08). See Service
   * (types.ts). */
  service(name: string, spec: ServiceBuilder): Service;
  service(
    name: string,
    build: (svc: ServiceBuilder) => ServiceBuilder,
  ): Service;
  service(
    name: string,
    specOrBuild: ServiceBuilder | ((svc: ServiceBuilder) => ServiceBuilder),
  ): Service {
    return defineService(name, specOrBuild);
  }

  /** Declare a named security group — the ONE way a security group gets
   * built (see SecurityGroupBuilder for the per-call rule API; the
   * returned SecurityGroup is the fully-resolved name+rules object, not
   * a lazily-resolved reference). Any kernelRouterEndpoint() can then
   * attach it to its real-world-facing interface via its `securityGroup`
   * input — and the `kernel.*.masq` service shortcut builds one through
   * THIS same method (name `masq-<router>`), so implicit and explicit
   * groups are structurally identical by construction.
   *
   * Same "register + fail fast on duplicates, resolve later" split as
   * every other builder method here. The object returned is immutable
   * (a frozen copy of the builder's accumulation) — a caller can pass it
   * around by reference, like every other NetworkBuilder handle. */
  securityGroup(
    name: string,
    build: (group: SecurityGroupBuilder) => void,
  ): SecurityGroup<"kernel"> {
    if (this.securityGroupsByName.has(name)) {
      throw new Error(`security group "${name}" declared more than once`);
    }
    const builder = new SecurityGroupBuilder(name);
    build(builder);
    const group = builder.build();
    this.securityGroupsByName.set(name, group);
    return group;
  }

  /** A reusable, placeholder-typed template. The callback receives the
   * reference's typed values (real IPv4/IPv6 instances) and returns the
   * CONCRETE rules; `.ref(values)` registers that rendering and returns
   * the consumer handle. Only {render,name} reaches the IR. */
  securityGroupTemplate<P extends object, R extends SecurityGroupRender>(
    name: string,
    render: R,
    build: (values: P) => readonly SecurityGroupRef<R>["rules"][number][],
  ): SecurityGroupTemplate<P, R> {
    return {
      name,
      render,
      ref: (values: P) => {
        const group: SecurityGroup<R> = {
          name,
          render,
          rules: build(values),
        };
        this.#registerRenderedGroup(group);
        return group;
      },
    };
  }

  #registerRenderedGroup(group: SecurityGroup): void {
    const existing = this.securityGroupsByName.get(group.name);
    if (existing !== undefined) {
      if (JSON.stringify(existing.rules) !== JSON.stringify(group.rules)) {
        throw new Error(
          `security group "${group.name}" rendered with different rules`,
        );
      }
      return;
    }
    this.securityGroupsByName.set(group.name, group);
  }

  /** True iff a group/reference with this name was declared or rendered in
   * this call — the fail-fast check a kernelRouterEndpoint's explicit
   * securityGroups must pass (RouterEndpointContext). */
  securityGroupDeclared(group: SecurityGroupRef): boolean {
    return this.securityGroupsByName.has(group.name);
  }

  /** Declare a router connecting exactly two collision domains — see
   * Router/RouterEndpoint (types.ts) for why exactly two, not N. Named
   * defineOvnRouter(), not router(): kernelRouterEndpoint()/
   * ovnRouterEndpoint() (only reachable through the RouterBuilder this
   * passes into `build`, not as their own NetworkBuilder methods
   * anymore — 2026-08-12) already anticipate a future net.kernelRouter()
   * sibling — see that session's design discussion on why "OVN router"
   * needed a name of its own even before the kernel-side counterpart
   * existed.
   *
   * The `build` callback returns the router's `routingDomains` (REQUIRED
   * on the return type) — read AFTER the callback runs, so the endpoint
   * methods no longer depend on call-time ordering. The router-level
   * membership is stamped onto any KernelRouter the endpoints created,
   * when that endpoint didn't declare its own per-endpoint
   * routingDomains (2026-09-08, superseding the pre-2026-09-08 mutable
   * `router.routingDomains = [...]` attribute).
   * Declare-before-use discipline every other builder method in this file
   * requires (e.g. a collisionDomain must exist before a router references
   * it). */
  /** Resolve a kind-tagged endpoint spec (the defineOvnRouter() object
   * form's endpoints[]) into a stored OvnRouterEndpoint — dispatching to
   * the same builders the router.endpoint methods use (2026-09-08). */
  private resolveEndpointSpec(
    spec: RouterEndpointSpec,
    routingDomains: readonly RoutingDomain[],
    routerName: string,
    subRouters: Router[],
  ): OvnRouterEndpoint {
    if (spec.kind === "ovn") {
      const { kind: _kind, ...rest } = spec;
      return buildOvnRouterEndpoint(rest, { routerName, role: "ovn" });
    }
    if (spec.kind === "kernel") {
      const { kind: _kind, ...rest } = spec;
      return buildKernelRouterEndpoint(
        this,
        rest,
        routingDomains,
        routerName,
      );
    }
    const { kind: _kind, ...rest } = spec;
    return buildTunnelRouterEndpoint(this, rest, routerName, subRouters);
  }

  defineOvnRouter(
    name: string,
    build: OvnRouterSpec | ((router: RouterBuilder) => RouterBuildResult),
  ): Router {
    if (this.routersByName.has(name)) {
      throw new Error(`router "${name}" declared more than once`);
    }
    // Sub-routers a tunnel endpoint creates (its `<name>-upstream` peer)
    // are attached to THIS router, so the author lists only this top-level
    // router and the sub-router is flattened at IR time (2026-09-08).
    const subRouters: Router[] = [];
    const router: RouterBuilder = {
      ovnRouterEndpoint: (input) =>
        buildOvnRouterEndpoint(input, { routerName: name, role: "ovn" }),
      // Router-level routingDomains is only known from the callback's
      // RETURN value (read after the callback runs) — so it can't be
      // passed in at endpoint-call time anymore. Each endpoint may carry
      // its own per-endpoint routingDomains; the router-level default is
      // stamped onto the KernelRouter by defineOvnRouter() below (2026-09-08).
      kernelRouterEndpoint: (input) =>
        buildKernelRouterEndpoint(this, input, undefined, name),
      tunnelRouterEndpoint: (input) =>
        buildTunnelRouterEndpoint(this, input, name, subRouters),
    };
    // The object form carries routingDomains up-front, so its kernel/tunnel
    // specs are resolved with it directly (no deferred stamp needed); the
    // builder form returns routingDomains alongside its endpoints.
    let routingDomains: readonly RoutingDomain[];
    let resolved: readonly OvnRouterEndpoint[];
    // Both forms may carry the router's own OVN `options`; whatever is
    // unset (or the whole object) is defaulted, and a bad value throws
    // here, at declaration time.
    let options: Required<OvnRouterOptions>;
    if (typeof build === "function") {
      const result = build(router);
      routingDomains = result.routingDomains;
      resolved = result.endpoints;
      options = resolveOvnRouterOptions(name, result.options);
    } else {
      routingDomains = build.routingDomains;
      options = resolveOvnRouterOptions(name, build.options);
      resolved = build.endpoints.map((spec) =>
        this.resolveEndpointSpec(spec, build.routingDomains, name, subRouters)
      );
    }

    // A router exists to join domains: one endpoint joins nothing, so at
    // least two are required (2026-09-16). No fixed left/right — an
    // endpoint is addressed by its own `name`.
    if (resolved.length < 2) {
      throw new Error(
        `router "${name}": needs at least 2 endpoints, got ` +
          `${resolved.length} — return them from defineOvnRouter()'s ` +
          `callback as \`endpoints: [...]\`.`,
      );
    }
    for (const endpoint of resolved) {
      this.checkRouterEndpoint(name, endpoint);
    }
    // Endpoint names are the merge key (EndpointBase.name, types.ts) and
    // the real OVN port names — unique across the WHOLE network, not just
    // within this router (registerEndpointName, above).
    for (const endpoint of resolved) {
      this.registerEndpointName(name, endpoint.name);
    }
    for (const domain of routingDomains) {
      if (this.routingDomainsByName.get(domain.name) !== domain) {
        throw new Error(
          `router "${name}" references routing domain "${domain.name}", ` +
            `which was not declared via net.routingDomain() in this ` +
            `defineNetwork call`,
        );
      }
    }
    // Stamp the router-level membership onto the KernelRouter this router
    // created, when its endpoint didn't carry its own per-endpoint
    // routingDomains (2026-09-08).
    const kernelRouter = this.kernelRoutersByName.get(name);
    if (
      kernelRouter && !kernelRouter.routingDomains
    ) {
      this.kernelRoutersByName.set(name, {
        ...kernelRouter,
        routingDomains,
      });
    }
    const built: Router = {
      name,
      // Sorted by name (see Router.endpoints, types.ts) — declaration
      // order must not leak into the IR/deployer output.
      endpoints: resolved.map((endpoint) => this.deriveGatewayChassis(endpoint))
        .sort(byName),
      routingDomains,
      subRouters,
      options,
    };
    this.routersByName.set(name, built);
    return built;
  }

  /** Declare a kernel router — a real Linux netns forwarding between two
   * real interfaces, not an OVN Logical_Router (see KernelRouter/
   * KernelRouterSide, types.ts). Never called directly by a config
   * author — always a side effect of kernelRouterEndpoint() below,
   * which is the real public entry point; same "register + fail fast
   * on duplicates" split every other builder method here follows. */
  kernelRouter(
    name: string,
    endpoints: {
      readonly host: Host;
      readonly left: KernelRouterSide;
      readonly right: KernelRouterSide;
      readonly transitDomain: CollisionDomain;
      readonly transitPeerAddrs: readonly Addr[];
      readonly upstreamDomain?: CollisionDomain;
      readonly routingDomains?: readonly RoutingDomain[];
    },
  ): KernelRouter {
    if (this.kernelRoutersByName.has(name)) {
      throw new Error(`kernel router "${name}" declared more than once`);
    }
    const router: KernelRouter = { name, ...endpoints };
    this.kernelRoutersByName.set(name, router);
    return router;
  }

  /** @internal used by defineNetwork to extract the final declarations. The
   * returned `routers` (and optional `hosts`) are the SOURCE OF TRUTH —
   * every router/host registered during the callback must be listed in
   * `decl`, so an author can't forget to declare one (2026-09-08). The
   * derived sets (collision domains, kernel routers, routing domains,
   * security groups) come from the Maps — they're only ever created by the
   * returned routers' registration, so they stay consistent. */
  build(
    name: string,
    decl: NetworkDeclaration,
  ): NetworkDefinition {
    // PLATFORMS initialize HERE — once, after the topology callback has
    // returned. Each holds the network reference it was created with
    // (new PlatformImpl(netRef)) and defines its router THROUGH it, so that
    // router is registered like any other — the network simply KNOWS all its
    // routers, and nothing has to be listed or collected on the side.
    for (const platform of this.platforms) platform.initialize();
    const allRouters = [...this.routersByName.values()].sort(byName);
    if (decl.hosts) {
      for (const host of this.hostsByName.values()) {
        if (!decl.hosts.includes(host)) {
          throw new Error(
            `host "${host.name}" was declared but not listed in ` +
              `defineNetwork()'s returned hosts[]`,
          );
        }
      }
    }
    return {
      name,
      allHosts: [...(decl.hosts ?? this.hostsByName.values())].sort(byName),
      allCollisionDomains: [...this.collisionDomainsByName.values()].sort(
        byName,
      ),
      ...(this.backboneDomain ? { backbone: this.backboneDomain } : {}),
      allRouters,
      allKernelRouters: [...this.kernelRoutersByName.values()].sort(byName),
      allRoutingDomains: [...this.routingDomainsByName.values()].sort(byName),
      allSecurityGroups: [...this.securityGroupsByName.values()].sort(byName),
      ...(this.ovnGlobalOptions ? { ovnGlobal: this.ovnGlobalOptions } : {}),
      ...(this.platformControlPlane
        ? { platformControlPlane: this.platformControlPlane }
        : {}),
      macAllocator: this.macAllocatorFn,
    };
  }
}

/** What a defineNetwork() callback returns. Every router, tenant and wan
 * is registered when it is declared; the lists only document them. */
export interface NetworkDeclaration {
  readonly hosts?: readonly Host[];
  readonly routers?: readonly Router[];
  readonly tenants?: readonly Tenant[];
  readonly wans?: readonly Wan[];
}

export function defineNetwork(
  name: string,
  build: (net: NetworkBuilder) => NetworkDeclaration,
): NetworkDefinition {
  const builder = new NetworkBuilder();
  const decl = build(builder);
  return builder.build(name, decl);
}

// Lexical, UTF-16 code-unit order — deliberately NOT localeCompare(),
// which is locale/environment dependent and would make the IR (and so
// the deployer output) differ between machines for the same config. The
// whole point of sorting here is diff-STABLE output.
function byName(
  a: { readonly name: string },
  b: { readonly name: string },
): number {
  return a.name < b.name ? -1 : a.name > b.name ? 1 : 0;
}
