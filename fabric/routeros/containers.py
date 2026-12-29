"""`kernel.app.container` workloads as RouterOS containers.

A container gets one veth per serviceRefs entry (the router port that
references it), on that network's L2, plus its env, mounts and files. A sidecar
is a container of its own on the same veths, so they share one network
(127.0.0.1 included; seen on RouterOS 7.25.3).
This module only plans; flat.py writes the commands.
"""

from __future__ import annotations

import shlex
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field

from protocol import generated as pt

from ..addresses import Addresses
from ..emit.service import _resolve_file_addrs
from .common import FILE_LIMIT, container_cmd, ident, quote_text, tok


@dataclass
class Nic:
    segment: str  # the ovn.ls it sits on
    veth: str
    args: str  # of `/interface veth add`


@dataclass
class Container:
    id: str
    name: str
    nics: list[Nic]
    add_args: str
    envs: list[tuple[str, str]] = field(default_factory=list)  # key, quoted value
    mounts: list[tuple[str, str, bool]] = field(default_factory=list)  # src, dst, ro
    files: list[tuple[str, str]] = field(default_factory=list)  # path, quoted contents
    keep: list[tuple[str, str]] = field(default_factory=list)  # written only when missing


LAUNCHER = "/ovn-fabric-cmd.sh"


def _launcher(cmd: Sequence[str]) -> str:
    """A start script for a command RouterOS cannot be given: it splits at
    commas whatever the quoting. Official images run their arguments through
    docker-entrypoint.sh, which `entrypoint=` replaces."""
    args = " ".join(shlex.quote(item) for item in cmd)
    return (
        f"set -- {args}\n"
        'command -v docker-entrypoint.sh >/dev/null && exec docker-entrypoint.sh "$@"\n'
        'exec "$@"\n'
    )


@dataclass
class _Spec:
    """What a container and a sidecar have alike."""

    name: str
    image: str
    cmd: Sequence[str]
    env: Mapping[str, str]
    files: Sequence[pt.KernelAppServiceFile]
    volumes: Sequence[pt.Volume1]


class _Planner:
    def __init__(self, addrs: Addresses, disk: str, warn: Callable[[str], None]) -> None:
        self.addrs = addrs
        self.disk = disk
        self.warn = warn
        self.dirs: set[str] = set()
        self.readers: list[tuple[str, str, str]] = []  # (container, host path, disk path)
        self.writers: list[str] = []  # host paths a container writes

    def container(
        self, id: str, spec: _Spec, nics: list[Nic], veths: list[str], dns: str
    ) -> Container | None:
        name = spec.name
        try:
            contents = [
                (
                    f,
                    _resolve_file_addrs(
                        "\n".join(f.content) if isinstance(f.content, list) else f.content,
                        self.addrs,
                    ),
                )
                for f in spec.files
            ]
        except ValueError as exc:
            self.warn(f"container {name}: {exc}; skipped")
            return None
        if any(len(body.encode()) > FILE_LIMIT for _f, body in contents):
            self.warn(f"container {name}: a file is over {FILE_LIMIT} bytes; skipped")
            return None
        args = [
            f"name={tok(name)}",
            f"remote-image={tok(spec.image)}",
            f"interface={','.join(tok(veth) for veth in veths)}",
            f"root-dir={tok(f'{self.disk}/images/{name}')}",
        ]
        launcher = None
        cmd = container_cmd(spec.cmd)
        if cmd is None:
            launcher = _launcher(spec.cmd)
            args += ["entrypoint=/bin/sh", f"cmd={tok(LAUNCHER)}"]
        elif cmd:
            args.append(f"cmd={quote_text(cmd)}")
        if dns:
            args.append(f"dns={dns}")
        container = Container(id=id, name=name, nics=nics, add_args="")

        for key, value in sorted(spec.env.items()):
            container.envs.append((key, quote_text(value)))
            if "<<" in value:
                self.warn(f"container {name}: env {key} holds a placeholder; fill it in")
        if container.envs:
            args.append(f"envlists={tok(name)}")

        own = f"{self.disk}/var/lib/ovn-fabric/{name}"
        for f, body in contents:
            self._file(container, f"{own}{f.path}", f.path, body)
            if "<<" in body:
                self.warn(f"container {name}: {f.path} holds a placeholder; fill it in")
            if (f.user, f.group, f.mode) != (None, None, None):
                self.warn(f"container {name}: owner/mode of {f.path} are not applied")
        if launcher is not None:
            self._file(container, f"{own}{LAUNCHER}", LAUNCHER, launcher)
        for volume in spec.volumes:
            # The host path as it is (under the disk): containers share it.
            host = volume.hostPath or f"/var/lib/ovn-fabric/volumes/{name}/{volume.name}"
            src = f"{self.disk}{host}"
            self.dirs.add(src)
            container.mounts.append((src, volume.mountPath, bool(volume.readOnly)))
            if (volume.user, volume.group, volume.mode) != (None, None, None):
                self.warn(f"container {name}: owner/mode of {volume.name} are not applied")
            if volume.hostPath is not None:
                if volume.readOnly:
                    self.readers.append((name, volume.hostPath, src))
                else:
                    self.writers.append(volume.hostPath)
        if container.mounts:
            args.append(f"mountlists={tok(name)}")
        container.add_args = f"{' '.join(args)} start-on-boot=yes logging=yes"
        return container

    def _file(self, container: Container, src: str, dst: str, body: str) -> None:
        self.dirs.add(src.rsplit("/", 1)[0])
        container.files.append((src, quote_text(body)))
        container.mounts.append((src, dst, True))


def plan(
    nodes: list[pt.Model],
    addrs: Addresses,
    segments: Collection[str],
    disk: str,
    warn: Callable[[str], None],
) -> tuple[list[Container], list[str]]:
    """The containers to create on `segments` (the mapped networks), and the
    directories under `disk` they need, parents first."""
    lrps = [node for node in nodes if isinstance(node, pt.OvnLrpNode)]
    out: list[Container] = []
    planner = _Planner(addrs, disk, warn)
    for node in sorted(nodes, key=lambda n: n.id):
        if not isinstance(node, pt.KernelAppContainerNode):
            continue
        name = ident(node.key.name)
        data = node.data
        if data.build is not None:
            warn(f"container {name}: RouterOS cannot build its image; skipped")
            continue
        refs = sorted(
            (
                (ref, lrp.data.l2Segment)
                for lrp in lrps
                if lrp.data.l2Segment in segments
                for ref in lrp.data.serviceRefs or []
                if ref.service == node.id
            ),
            key=lambda nic: nic[0].name,
        )
        if not refs:
            warn(f"container {name}: not on a mapped network; skipped")
            continue

        # One default gateway per family: the lowest metric.
        gateways: dict[bool, tuple[float, str, str]] = {}
        for ref, _segment in refs:
            for route in ref.routes or []:
                if route.dst not in ("0.0.0.0/0", "::/0") or route.via is None:
                    warn(f"container {name}: route {route.dst} on {ref.name} not mapped")
                    continue
                v6 = ":" in route.dst
                metric = route.metric if route.metric is not None else 0
                if v6 not in gateways or metric < gateways[v6][0]:
                    gateways[v6] = (metric, ref.name, addrs.ref(route.via))

        nics: list[Nic] = []
        for ref, segment in refs:
            veth = f"veth-{name}-{ident(ref.name)}"
            args = [f"name={tok(veth)}"]
            addresses = addrs.list(ref.ipaddrs)
            if addresses:
                args.append(f"address={','.join(addresses)}")
            for v6, key in ((False, "gateway"), (True, "gateway6")):
                if v6 in gateways and gateways[v6][1] == ref.name:
                    args.append(f"{key}={tok(gateways[v6][2])}")
            if ref.mac is not None:
                args.append(f"container-mac-address={tok(ref.mac)}")
            nics.append(Nic(segment=segment, veth=veth, args=" ".join(args)))
        if len(nics) > 1:
            warn(
                f"container {name}: {len(nics)} interfaces but one default gateway; "
                "replies to the other may leave the wrong way"
            )

        dns = ""
        for ref, _segment in refs:
            if ref.resolver is not None and ref.resolver.nameservers:
                dns = ",".join(addrs.ref(s) for s in ref.resolver.nameservers)
                break
        veths = [nic.veth for nic in nics]
        spec = _Spec(
            name, data.image, data.cmd or [], data.env or {}, data.files or [], data.volumes or []
        )
        container = planner.container(node.id, spec, nics, veths, dns)
        if container is None:
            continue
        out.append(container)

        # After its container: they are started in this order.
        for sidecar in data.sidecars or []:
            side = f"{name}-{ident(sidecar.name)}"
            if sidecar.build is not None:
                warn(f"container {side}: RouterOS cannot build its image; skipped")
                continue
            spec = _Spec(
                side,
                sidecar.image,
                sidecar.cmd or [],
                sidecar.env or {},
                sidecar.files or [],
                sidecar.volumes or [],
            )
            extra = planner.container(f"{node.id}|sidecar:{sidecar.name}", spec, [], veths, dns)
            if extra is not None:
                out.append(extra)
                if sidecar.securityEnable:
                    warn(f"container {side}: securityEnable is not mapped")
        if data.securityEnable:
            warn(f"container {name}: securityEnable is not mapped")
        if data.deps:
            warn(f"container {name}: start order (deps) is not mapped")

    for name, host, src in planner.readers:
        if not any(host == w or host.startswith(w.rstrip("/") + "/") for w in planner.writers):
            warn(f"container {name}: nothing here writes {host}; copy its content to {src}")
    return out, with_parents(planner.dirs, disk)


def with_parents(dirs: Collection[str], disk: str) -> list[str]:
    """Every directory with its parents, the disk itself excluded, parents first."""
    every = set(dirs)
    for path in dirs:
        parts = path[len(disk) + 1 :].split("/")
        every.update(f"{disk}/{'/'.join(parts[:i])}" for i in range(1, len(parts) + 1))
    return sorted(every)
