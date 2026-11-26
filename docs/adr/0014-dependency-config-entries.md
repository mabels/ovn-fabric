# ADR 0014: Dependency config entries, and docker's daemon.json

Status: proposed (2026-11-25). Decided with Meno: a host's docker mirror (and
the distro's docker config) are entries of the docker dependency in
`dependencyOverrides`, typed per abstract name; they are merged into
`/etc/docker/daemon.json` — checked first, written only when missing, no state
file of our own; the distro's knowledge comes in as entries of the same kinds.

## Context

The CI smoke test starts 16 machines that install everything at the same time;
Docker Hub's rate limit kicks in now and then (pulling traefik, coredns). The
pulls should go through a mirror (GCP's `mirror.gcr.io`) — without the topology
changing a single image name. Like containerd's node config in k8s, the mirror
is a fact of the host's docker, not of each workload.

The distro already needs docker config: Rocky 10's kernel can lack the `xt_*`
netfilter modules docker's default iptables backend needs, so docker has to run
with `"firewall-backend": "nftables"`, and that backend does not raise
`net.ipv4.ip_forward` itself. Today the CI's cloud-init does both
(`scripts/ec2-pair/tested.cloud-init.yaml`, f34d5b8) — knowledge that belongs in
`fabric/hostos.py`, next to Rocky's docker-ce repository.

A host's dependencies are abstract names (`docker`, `ovn`, …) that
`fabric/hostos.py` translates into entries for the host's distro; the topology's
`dependencyOverrides` replaces or adds to that, by abstract name. The entries
today are only packages and repositories (`dep.pkg`, `dep.pkgFile`, `dep.repo`),
and resolving them has three phases that are not named as such
(`fabric/services/abstract_deps.py`): the repositories first (host-global), then
one package install, then the units the dependency needs running (the `SERVICES`
table: `systemctl enable --now` on dnf).

## Decision

### 1. Config is an entry of its dependency

`dependencyOverrides` keeps its name and its place. New entry kinds carry
config; which kinds an abstract name accepts is its type:

```ts
/** Credentials for one registry — what a docker config.json `auths`
 * entry is generated from. */
type RegistryAuth =
  | { kind: "auth.basic"; username: string; password: string }
  | { kind: "auth.token"; token: string };

/** Pull `registry`'s images through `mirror`; several = in order, the
 * registry itself stays the last fallback (docker's own behaviour). */
interface DepDockerMirror {
  kind: "dep.docker.mirror";
  registry: string; // "docker.io"
  mirror: string; // "https://mirror.gcr.io"
  auth?: RegistryAuth;
}

/** daemon.json keys as they are — what the distro needs. */
interface DepDockerDaemon {
  kind: "dep.docker.daemon";
  settings: Record<string, JsonValue>;
}

/** A kernel parameter, now and at boot. */
interface DepSysctl {
  kind: "dep.sysctl";
  key: string; // "net.ipv4.ip_forward"
  value: string; // "1"
}

type DependencyEntry = DepPkg | DepPkgFile | DepRepo | DepSysctl; // any name
type DockerDependencyEntry =
  | DependencyEntry
  | DepDockerMirror
  | DepDockerDaemon;

type DependencyOverrides =
  & { docker?: DockerDependencyEntry[] }
  & Record<string, DependencyEntry[]>;
```

A `dep.docker.mirror` under `ovn` does not type-check, and the IR schema
(`src/protocol.ts`) rejects it. A topology says it once, per host:

```ts
net.sshHost({
  …,
  dependencyOverrides: {
    docker: [{ kind: "dep.docker.mirror", registry: "docker.io", mirror: "https://mirror.gcr.io" }],
  },
});
```

Where a network runs is often the context's, not the topology's (CI is
`ctx=test`): `examples/topology.cluster-tenants.ts` takes the mirror from its
secrets' `Context.dockerMirrors` and passes it into the host.

### 2. The distro's knowledge is entries of the same kinds

`fabric/hostos.py` gets `DISTRO_CONFIG` next to `DISTRO_REPOS`:

```py
pt.Distro.rocky: {
    "docker": (
        DepDockerDaemon(settings={"firewall-backend": "nftables"}),
        DepSysctl(key="net.ipv4.ip_forward", value="1"),
    ),
},
```

It merges with the IR's entries as the repositories do (`_merge`): the IR's
first, and per key — a `dep.docker.daemon` per settings key, a `dep.sysctl` per
`key` — the IR's wins.

### 3. Phases are the entry kind's

Resolving an abstract dependency runs its entries in three phases; the phase is
the kind's, in one kind-keyed table:

| kind                                     | phase   | does                                             |
| ---------------------------------------- | ------- | ------------------------------------------------ |
| `dep.repo`                               | pre     | the repository, host-global (as today)           |
| `dep.sysctl`                             | pre     | `sysctl -w` + `/etc/sysctl.d/90-ovn-fabric.conf` |
| `dep.docker.daemon`, `dep.docker.mirror` | pre     | daemon.json (§4)                                 |
| `dep.pkg`, `dep.pkgFile`                 | install | one sysdeps request for all (as today)           |
| `dep.unit`                               | post    | `systemctl enable --now` (today's `SERVICES`)    |

Built (2026-11-25): the pre phase's config kinds. `AbstractDepSpec` gains
`config` (the sysctl and docker entries, resolved by `HostTarget.config`) next
to `systemDeps`; `fabric/services/dep_config.py`'s `STEPS` maps each kind to its
step, and a step's statuses join the dependency's `deps` as `daemon.json`,
`config.json:<host>`, `sysctl:<key>` — as the units' `service:<unit>` do.

Not yet: `SERVICES` as the distro's `dep.unit` entries, and the request carrying
every entry instead of package strings. The CLI and the docker service only know
a package manager; moving them onto entries is its own step.

A new kind is a row in the table and a step; the resolver does not change.

### 4. daemon.json: check, then merge

All docker entries of a host make one change to `/etc/docker/daemon.json`:

1. **Gather**: `dep.docker.daemon` gives its settings; the mirrors give
   `registry-mirrors`, in order. daemon.json mirrors docker.io only — a mirror
   for any other registry fails, with that as the message.
2. **Check**: read the file (missing is `{}`). A scalar of ours must be there
   with our value; a list of ours must be in the file's, in our order. All
   there: ready, nothing written.
3. **Merge**: our scalars win — a value we replace is logged as a warning; our
   list items come first, the file's others follow. Keys we do not name stay as
   they are: the daemon is the host's, other users configure it too. Written
   atomically (temp file + rename).
4. **Restart**: the phase is pre, so on a fresh host docker's first start reads
   the file. When dockerd already runs and the file changed,
   `systemctl restart docker` — it stops the containers; supervise and the
   repair run bring ours back (ADR 0012 §4). The step's status says it
   restarted.

There is no state file: the check is the file itself.

### 5. Credentials: config.json

daemon.json holds no credentials. A mirror's `auth` is merged the same way —
check, then merge — into `/root/.docker/config.json`:
`auths["<mirror host>"] = { auth: base64("user:password") }`, or
`{ identitytoken }` for a token. The runtime pulls as root, so its pulls use it;
other `auths` entries stay.

## Consequences

- A topology keeps plain image names; a mirror is one entry per host.
- Every pull on the host uses the mirror, not only ours — the daemon has one
  config.
- An auth's secret rides the IR to the host, as a wireguard key does today; the
  IR on the host is as protected as config.json is.
- Changing a mirror on a running host restarts docker once: a short outage of
  its containers.
- Rocky's nftables backend and ip_forward move from the CI's cloud-init into the
  runtime; the cloud-init lines go once that is verified.

## Open questions

- Whether dockerd uses the mirror host's `auths` entry when it pulls through a
  `registry-mirrors` mirror, or only the credentials of docker.io itself — not
  verified; GCP's `mirror.gcr.io` needs none.
- The TS type is strict for the known abstract names only (`KnownDependency`); a
  name outside it accepts docker's kinds and is refused by the runtime
  (`hostos._check_scopes`) — TypeScript cannot exclude known keys from an index
  signature.

- Mirrors of other registries (ghcr.io, quay.io) need containerd's `hosts.toml`
  or a pull that rewrites the reference — not now.
- Whether a `dep.docker.daemon` from the topology (not only the distro) should
  be allowed for keys that need a restart, or only at create.
- Spreading 16 hosts' first pulls is not this ADR's; the mirror makes them
  cheap.
