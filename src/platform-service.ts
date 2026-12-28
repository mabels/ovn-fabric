// platform-service.ts — the platform's BUILT-IN services ("platform.*") and
// the sentinel that removes one from the active set.
//
// Built-ins land ONE BY ONE (dns → ingress → ca → …). This module owns what
// they ARE — image, defaults, generated config, how they resolve into the
// admin NIC the platform attaches — while types.ts only carries their
// SHAPES and the topology-facing surface (PlatformSpec.platformServices,
// platform.cfgPlatformSvc()/delPlatformSvc()).
//
// Split out of types.ts so that file stays shape-only, and out of define.ts
// so the built-in definitions don't grow inside the builder.

import { toAddr } from "./ipnet.ts";
import {
  type CertIssuer,
  type DnsProvider,
  isControlPlaneAddress,
  type PlatformContext,
  type PlatformServiceCoreDns,
  type PlatformServiceId,
  type PlatformServiceOptions,
  type PlatformServiceOverride,
  type PlatformServiceSpec,
  type Service,
  type ServiceDnsRecord,
} from "./types.ts";

/** A forwarder-less CoreDNS answers nothing, so the built-in ships with a
 * sensible upstream: Cloudflare, matching the draft's dnsmasq
 * `--server=1.1.1.1`. Override with forwarders[] — e.g. "tls://1.1.1.1" or
 * "https://cloudflare-dns.com/dns-query" for encrypted upstreams, or the
 * ISP's resolvers. NOTE: forwarding needs EGRESS — the control-plane leg
 * must join a routing domain that carries a default (and masq), otherwise
 * CoreDNS has no route to 1.1.1.1. */
const DEFAULT_DNS_FORWARDERS: readonly string[] = ["1.1.1.1"];

const IGNORE: unique symbol = Symbol("platformSvc.IGNORE");

/** Settings for the platform's BUILT-IN services. Assign platformSvc.IGNORE
 * in PlatformSpec.platformServices — or call platform.delPlatformSvc(id) —
 * to DROP a built-in from the active set. A named, unique constant rather
 * than `false`, so the intent reads at the call site and can't be confused
 * with a falsy "disabled" value later. */
export const platformSvc = { IGNORE } as const;

/** Registry ORDER of the built-ins — the active set is instantiated in THIS
 * order (not in the order of the topology's object literal), so upgrades and
 * rollbacks are deterministic. Keep in step with PlatformServiceOptions. */
export const PLATFORM_SERVICE_IDS: readonly PlatformServiceId[] = ["dns"];

// ── built-in: dns (CoreDNS) ─────────────────────────────────────────
// The platform's own internal resolver: answers for the platform's local
// names and forwards everything else. Named `platform.dns` — built-ins live
// under the `platform.` prefix so they're unmistakable in the IR / deployer
// output and clearly not an author's service.
//
// Its config is a Corefile, generated here and carried through the IR as a
// FILE (Service.files) — section of the filesystem primitive the deployer
// writes on the host and bind-mounts read-only.
// TODO: the `zones` option (authoritative for the platform's own names)
// needs the published-name records, which aren't in the IR yet.
function renderCorefile(opts: PlatformServiceCoreDns): string[] {
  const lines = [".:53 {"];
  if (opts.forwarders && opts.forwarders.length > 0) {
    lines.push(`    forward . ${opts.forwarders.join(" ")}`);
  }
  lines.push("    cache 30", "}");
  return lines;
}

function coreDnsService(opts: PlatformServiceCoreDns): Service {
  return {
    name: "platform.dns",
    image: "coredns/coredns:latest",
    cmd: ["-conf", "/etc/coredns/Corefile"],
    files: [{ path: "/etc/coredns/Corefile", content: renderCorefile(opts) }],
    endpointRefs: [],
  };
}

/** A built-in's DEFAULT setting when the id isn't mentioned at all. ON by
 * default (the "batteries included" platform) — now that addresses are
 * ALLOCATED (+10 off the control-plane network), a built-in no longer needs
 * the author to declare anything to be runnable. Use platformSvc.IGNORE /
 * delPlatformSvc(id) to drop one. */
export function defaultPlatformServiceSetting(
  id: PlatformServiceId,
): PlatformServiceOptions[PlatformServiceId] | typeof IGNORE {
  switch (id) {
    case "dns":
      // Defaults only when the id is ABSENT: an explicit `dns: {}` means
      // "no forwarders" (options replace, they don't merge).
      return { forwarders: DEFAULT_DNS_FORWARDERS };
    default:
      return IGNORE;
  }
}

/** Resolve one built-in id + its setting into the admin NIC the platform
 * should attach (PlatformServiceSpec). IGNORE (or an id with no
 * implementation yet) → undefined = not in the active set. */
export function resolvePlatformService(
  id: PlatformServiceId,
  options: PlatformServiceOptions[PlatformServiceId],
): PlatformServiceSpec | undefined {
  switch (id) {
    case "dns": {
      // The id keys the map, so the value is already the right shape; the
      // widening is only because a switch doesn't narrow a separately-typed
      // union. One cast per built-in, right next to its definition.
      const dns = options as PlatformServiceCoreDns;
      return {
        service: coreDnsService(dns),
        ipaddrs: dns.ipaddrs,
        role: "dns",
      };
    }
    default:
      return undefined;
  }
}

const DEFAULT_VERINOM_IMAGE = "ghcr.io/mabels/verinom:0.0.3";

function splitFqdn(fqdn: string): { zone: string; name: string } {
  const clean = fqdn.replace(/\.$/, "");
  const parts = clean.split(".");
  if (parts.length < 2) {
    return { zone: `${clean}.`, name: "@" };
  }
  const zone = `${parts.slice(-2).join(".")}.`;
  const name = parts.length === 2 ? "@" : parts.slice(0, -2).join(".");
  return { zone, name };
}

// ── built-in: verinom (external-dns + ACME DNS-01 cert issuer) ────────
// `verinom` (veri + nom — certified names) is the platform's built-in service
// for external DNS record synchronization and ACME DNS-01 TLS certificate
// issuance (`role: "verinom"`, `service: "platform.verinom"`).
// Unlike `platform.dns`, it is started LAZILY: only instantiated when at least
// one service declares `dnsRecords` (with a `dnsProvider` and optional
// `certProvider`). Deduplicates providers and cert FQDNs so an A + AAAA pair
// for the same FQDN only requests one certificate.
export function verinomPlatformService(
  ownerId: string,
  records: readonly {
    readonly serviceName: string;
    readonly record: ServiceDnsRecord;
  }[],
  opts?: {
    readonly cpIfaceName?: string;
    readonly cpFamilies?: { readonly ipv4: boolean; readonly ipv6: boolean };
  },
): PlatformServiceSpec | undefined {
  if (records.length === 0) return undefined;

  const cpIface = opts?.cpIfaceName ?? "control-plane";
  const providers = new Map<string, DnsProvider>();
  const zoneRecords = new Map<
    string,
    {
      provider: string;
      entries: Array<
        { name: string; type: string; value: string; ttl: number }
      >;
    }
  >();
  const certDomainsByProvider = new Map<string, Set<string>>();
  let acmeIssuer: CertIssuer | undefined;

  for (const { serviceName, record: rec } of records) {
    let value: string;
    if (rec.type === "CNAME") {
      value = rec.target;
    } else if (isControlPlaneAddress(rec.ip)) {
      const family = rec.type === "A" ? "ipv4" : "ipv6";
      if (opts?.cpFamilies && !opts.cpFamilies[family]) {
        continue;
      }
      value =
        `{{addr:kernel.app.container:${serviceName}|nic:${cpIface}:${family}}}`;
    } else {
      value = toAddr(rec.ip).to_s();
    }
    providers.set(rec.dnsProvider.name, rec.dnsProvider);
    const { zone, name } = splitFqdn(rec.fqdn);
    const zoneKey = `${rec.dnsProvider.name}|${zone}`;
    let bucket = zoneRecords.get(zoneKey);
    if (!bucket) {
      bucket = { provider: rec.dnsProvider.name, entries: [] };
      zoneRecords.set(zoneKey, bucket);
    }
    bucket.entries.push({
      name,
      type: rec.type,
      value,
      ttl: rec.ttl ?? 300,
    });

    if (rec.certProvider) {
      if (!acmeIssuer) acmeIssuer = rec.certProvider.issuer;
      let set = certDomainsByProvider.get(rec.dnsProvider.name);
      if (!set) {
        set = new Set<string>();
        certDomainsByProvider.set(rec.dnsProvider.name, set);
      }
      set.add(rec.fqdn.replace(/\.$/, ""));
    }
  }

  if (zoneRecords.size === 0) return undefined;

  const q = (s: string): string => JSON.stringify(s);
  const lines: string[] = [
    `owner_id: ${q(ownerId)}`,
    'sync_interval: "1m"',
    'storage_dir: "/var/lib/verinom/certmagic"',
    'export_dir: "/var/lib/verinom/certs"',
  ];
  if (acmeIssuer) {
    lines.push("acme:");
    if (acmeIssuer.spec.email) {
      lines.push(`  email: ${q(acmeIssuer.spec.email)}`);
    }
    lines.push(`  ca: ${q(acmeIssuer.spec.directory)}`);
    lines.push("  agreed: true");
  }
  lines.push("providers:");
  for (const [pName, prov] of providers) {
    lines.push(`  ${q(pName)}:`);
    lines.push(`    type: ${q(prov.spec.kind)}`);
    if (prov.spec.kind === "cloudflare") {
      lines.push(`    api_token: ${q(prov.spec.token)}`);
    }
  }
  lines.push("zones:");
  for (const [zoneKey, bucket] of zoneRecords) {
    const zone = zoneKey.split("|", 2)[1]!;
    lines.push(`  - zone: ${q(zone)}`);
    lines.push(`    provider: ${q(bucket.provider)}`);
    lines.push("    records:");
    for (const e of bucket.entries) {
      lines.push(`      - name: ${q(e.name)}`);
      lines.push(`        type: ${q(e.type)}`);
      lines.push(`        value: ${q(e.value)}`);
      lines.push(`        ttl: ${q(`${e.ttl}s`)}`);
    }
  }
  if (certDomainsByProvider.size > 0) {
    lines.push("certificates:");
    for (const [pName, domains] of certDomainsByProvider) {
      lines.push(`  - provider: ${q(pName)}`);
      lines.push("    domains:");
      for (const d of [...domains].sort()) {
        lines.push(`      - ${q(d)}`);
      }
    }
  }

  return {
    service: {
      name: "platform.verinom",
      image: DEFAULT_VERINOM_IMAGE,
      cmd: ["-config", "/etc/verinom/verinom.yaml"],
      files: [{
        path: "/etc/verinom/verinom.yaml",
        content: lines,
        mode: "600",
      }],
      volumes: [
        {
          name: "certmagic",
          mountPath: "/var/lib/verinom/certmagic",
        },
        {
          name: "certs",
          mountPath: "/var/lib/verinom/certs",
          hostPath: "/var/lib/ovn-fabric/certs",
        },
      ],
      endpointRefs: [],
    },
    role: "verinom",
  };
}

function mergeByKey<T>(
  base: readonly T[] | undefined,
  override: readonly T[] | undefined,
  key: (item: T) => string,
): readonly T[] | undefined {
  if (!override || override.length === 0) return base;
  if (!base || base.length === 0) return override;
  const out = [...base];
  for (const item of override) {
    const k = key(item);
    const idx = out.findIndex((b) => key(b) === k);
    if (idx >= 0) {
      out[idx] = item;
    } else {
      out.push(item);
    }
  }
  return out;
}

/** Merge a `pl.svc.<role>(overrides)` spec on top of a generated built-in
 * `PlatformServiceSpec`, preserving generated config/volumes unless
 * explicitly overridden. */
export function mergePlatformService(
  base: PlatformServiceSpec,
  override: PlatformServiceSpec,
): PlatformServiceSpec {
  const b = base.service;
  const o = override.service;
  const files = mergeByKey(b.files, o.files, (f) => f.path);
  const volumes = mergeByKey(b.volumes, o.volumes, (v) => v.name);
  const sidecars = mergeByKey(b.sidecars, o.sidecars, (s) => s.name);
  const env = b.env || o.env ? { ...b.env, ...o.env } : undefined;
  const cmd = o.cmd ?? b.cmd;
  const build = o.build ?? b.build;
  const securityEnable = o.securityEnable ?? b.securityEnable;
  const service: Service = {
    ...b,
    image: o.image || b.image,
    ...(cmd && cmd.length > 0 ? { cmd } : {}),
    ...(build ? { build } : {}),
    ...(files && files.length > 0 ? { files } : {}),
    ...(env && Object.keys(env).length > 0 ? { env } : {}),
    ...(volumes && volumes.length > 0 ? { volumes } : {}),
    ...(sidecars && sidecars.length > 0 ? { sidecars } : {}),
    ...(securityEnable && securityEnable.length > 0 ? { securityEnable } : {}),
  };
  const ipaddrs = override.ipaddrs ?? base.ipaddrs;
  const routes = override.routes ?? base.routes;
  const publish = override.publish ?? base.publish;
  const legs = override.legs ?? base.legs;
  return {
    service,
    ...(base.role !== undefined ? { role: base.role } : {}),
    ...(ipaddrs !== undefined ? { ipaddrs } : {}),
    ...(routes !== undefined ? { routes } : {}),
    ...(publish !== undefined ? { publish } : {}),
    ...(legs !== undefined ? { legs } : {}),
  };
}

function buildMergeOverride(
  role: PlatformServiceId,
  overrides: PlatformServiceOverride | undefined,
  options?: PlatformServiceOptions[PlatformServiceId],
): PlatformServiceSpec {
  const rawCmd = overrides?.cmd;
  const cmd = typeof rawCmd === "string"
    ? rawCmd.trim().split(/\s+/).filter(Boolean)
    : rawCmd;
  const service: Service = {
    name: `platform.${role}`,
    image: overrides?.image ?? "",
    ...(cmd && cmd.length > 0 ? { cmd } : {}),
    ...(overrides?.build ? { build: overrides.build } : {}),
    ...(overrides?.files && overrides.files.length > 0
      ? { files: overrides.files }
      : {}),
    ...(overrides?.env && Object.keys(overrides.env).length > 0
      ? { env: overrides.env }
      : {}),
    ...(overrides?.volumes && overrides.volumes.length > 0
      ? { volumes: overrides.volumes }
      : {}),
    ...(overrides?.sidecars && overrides.sidecars.length > 0
      ? { sidecars: overrides.sidecars }
      : {}),
    ...(overrides?.securityEnable && overrides.securityEnable.length > 0
      ? { securityEnable: overrides.securityEnable }
      : {}),
    endpointRefs: [],
  };
  return {
    service,
    role,
    merge: true,
    ...(options !== undefined ? { options } : {}),
    ...(overrides?.ipaddrs !== undefined ? { ipaddrs: overrides.ipaddrs } : {}),
    ...(overrides?.routes !== undefined ? { routes: overrides.routes } : {}),
    ...(overrides?.publish !== undefined ? { publish: overrides.publish } : {}),
    ...(overrides?.legs !== undefined ? { legs: overrides.legs } : {}),
  };
}

/** Build the `pl` context passed to `net.createPlatform(name, (pl) => …)`. */
export function createPlatformContext(): PlatformContext {
  return {
    svc: {
      dns: (overrides) => {
        const hasDnsOpts = overrides?.forwarders !== undefined ||
          overrides?.zones !== undefined;
        const opts: PlatformServiceCoreDns | undefined = hasDnsOpts
          ? {
            forwarders: overrides?.forwarders ?? DEFAULT_DNS_FORWARDERS,
            ...(overrides?.ipaddrs !== undefined
              ? { ipaddrs: overrides.ipaddrs }
              : {}),
            ...(overrides?.zones !== undefined
              ? { zones: overrides.zones }
              : {}),
          }
          : undefined;
        return buildMergeOverride("dns", overrides, opts);
      },
      verinom: (overrides) => {
        const opts: PlatformServiceOptions["verinom"] = {
          ...(overrides?.image !== undefined ? { image: overrides.image } : {}),
          ...(overrides?.ipaddrs !== undefined
            ? { ipaddrs: overrides.ipaddrs }
            : {}),
        };
        return buildMergeOverride("verinom", overrides, opts);
      },
    },
  };
}
