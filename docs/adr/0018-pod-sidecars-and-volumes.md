# ADR 0018: Pod Sidecars and Shared Volumes for Workloads

- **Status:** Accepted
- **Date:** 2026-12-27

## Context

Real-world workloads (such as Technitium DNS/DHCP + its `configurator` sidecar, Prometheus exporters, or a `verinom` certificate sidecar) need:
1. **Persistent/shared volumes** mounted read-write (or read-only) into one or more containers of the same workload (e.g., `/etc/dns` for Technitium state, `/certs` for `cert.pfx`).
2. **Sidecar containers** sharing the primary container's **network namespace** (`127.0.0.1` + all OVN NICs/routes) and **named volumes**, without needing extra OVN Logical Switch Ports or internal IP allocations.

## Decision

Extend `Service` (`net.service()`) and `KernelAppContainerData` with two optional, backwards-compatible fields:

1. **`volumes?: readonly ServiceVolume[]`**
   - `{ name: string, mountPath: string, readOnly?: boolean }`
   - Materialised on the host at `/var/lib/ovn-fabric/volumes/<service>/<name>` (created with `make_dir`, preserved across container restarts).
   - Mounted into the container at `mountPath` (`:ro` when `readOnly: true`, read-write otherwise).

2. **`sidecars?: readonly ServiceSidecar[]`**
   - `{ name: string, image: string, cmd?, files?, env?, volumes?, securityEnable?, build? }`
   - Each sidecar runs as container `ovn-fabric-<service>-<sidecar>` with `--network=container:ovn-fabric-<service>` so it shares the primary container's network namespace (`127.0.0.1` and all OVN NICs).
   - Sidecar `volumes` reference the **same** pod volume directory `/var/lib/ovn-fabric/volumes/<service>/<name>`, enabling zero-copy file sharing (e.g., `verinom` writing `cert.pfx` to `/certs`, `technitium` reading `/certs/cert.pfx`).
   - Each sidecar gets its own scoped `image:` unit and `sidecar:` unit after the primary container is up.

## Consequences

- **Backwards compatible:** Existing services without `volumes` or `sidecars` emit identical IR and plans.
- **No extra OVN ports:** Sidecars talk to the primary container over `127.0.0.1` and inherit all multihomed `legs` automatically.
