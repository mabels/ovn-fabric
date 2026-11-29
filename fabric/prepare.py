"""Preparing a host: every dependency present before the network changes.

A host gets its packages over the very connection ovn-fabric replaces with
its own uplink. So whatever needs a package server has to happen before the
switch: `fabric prepare` resolves the abstract dependencies — repositories,
packages, their config entries — and changes nothing on the network. A
`run` after it finds every package present and no repository new
(fabric/services/sysdeps.py's state document), and needs no package server.

    fabric prepare                  every dependency ovn-fabric can install on this distro
    fabric prepare --ir FILE|-      only what this host needs in that IR (--host NAME: another host)

Docker images are not part of it: workloads come after the switch, through
the new uplink, in the run's background job.

The request is built here for both `prepare` and IR apply's dependency step
(fabric/services/apply.py), so the two ask for exactly the same thing.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from protocol import generated as pt
from runtime.message import hydrate_part, plain

from . import generated as g
from .deps import CORE_DEPS, abstract_deps
from .hostos import ABSTRACT_DEPS, ConfigEntry, HostTarget, resolve_host_os


def all_names() -> list[str]:
    """Every abstract dependency ovn-fabric knows: the full set a prepared
    host has, whatever topology comes later."""
    return list(dict.fromkeys([*ABSTRACT_DEPS, *CORE_DEPS]))


def host_names(nodes: Sequence[object], host: str) -> tuple[list[str], pt.InfraHostNode]:
    """The abstract dependencies of `host` in the IR, and its node."""
    hosts = {n.key.host: n for n in nodes if isinstance(n, pt.InfraHostNode)}
    node = hosts.get(host)
    if node is None:
        known = ", ".join(sorted(hosts)) or "none"
        raise LookupError(f"no host {host!r} in the IR (its hosts: {known})")
    return [d["name"] for d in abstract_deps(node)], node


def dep_spec(
    name: str, system_deps: list[str] | None, config: list[ConfigEntry]
) -> g.AbstractDepSpec:
    """One abstract dependency as the request carries it: its config
    entries are the IR's, on the wire as fabric's own (same shape)."""
    raw: dict[str, object] = {"name": name}
    if system_deps is not None:
        raw["systemDeps"] = system_deps
    if config:
        raw["config"] = [plain(entry) for entry in config]
    spec: g.AbstractDepSpec = hydrate_part(g.AbstractDepSpec, raw)
    return spec


def dependencies_request(
    names: Sequence[str],
    declared: pt.HostOs | None = None,
    overrides: Mapping[str, Sequence[pt.DependencyEntry]] | None = None,
    timeout: float | None = None,
) -> tuple[HostTarget, list[str], g.AbstractDepsReq]:
    """The resolved target (declared OS, else discovered), the names asked
    for (the given ones plus what the target adds: the platform's, the
    overrides'), and the AbstractDepsReq for them. Raises HostOsError."""
    wanted = list(dict.fromkeys(names))
    target = resolve_host_os(declared, overrides, wanted)
    for name in target.dependencies:
        if name not in wanted:
            wanted.append(name)
    repositories = [
        g.DepRepo(kind=repo.kind, id=repo.id, baseurl=repo.baseurl, gpgkey=repo.gpgkey)
        for repo in target.repositories()
    ]
    req = g.AbstractDepsReq(
        kind="AbstractDepsReq",
        packageManager=g.PackageManager(target.package_manager),
        deps=[dep_spec(n, target.system_deps(n), target.config(n)) for n in wanted],
        repositories=repositories or None,
        timeout=timeout,
    )
    return target, wanted, req
