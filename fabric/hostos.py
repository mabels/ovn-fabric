"""The host's OS target: discovery, the resolved translation input, and the
package translation itself.

The runtime runs on the host itself, so discovery is local: `/etc/os-release`
names the distro and its release, and the device tree names a Raspberry Pi.
A declared distro wins; a missing os, version, or platform comes from
discovery. The resolved `HostTarget` carries the derived package manager and
the effective overrides — the IR's `dependencyOverrides` with the platform's
defaults merged into the same RHS arrays.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping, Sequence

from protocol import generated as pt

Reader = Callable[[str], str | None]

OS_RELEASE_PATHS = ("/etc/os-release", "/usr/lib/os-release")
DEVICE_TREE_MODEL_PATHS = (
    "/proc/device-tree/model",
    "/sys/firmware/devicetree/base/model",
)
DEVICE_TREE_COMPATIBLE_PATHS = (
    "/proc/device-tree/compatible",
    "/sys/firmware/devicetree/base/compatible",
)

_DISTROS = {
    "debian": pt.Distro.debian,
    "fedora": pt.Distro.fedora,
    "raspbian": pt.Distro.debian,
    "rocky": pt.Distro.rocky,
    "ubuntu": pt.Distro.ubuntu,
}

MANAGER_BY_DISTRO: dict[pt.Distro, str] = {
    pt.Distro.ubuntu: "apt",
    pt.Distro.debian: "apt",
    pt.Distro.fedora: "dnf",
    pt.Distro.rocky: "dnf",
}

DISTRO_DEPS: dict[pt.Distro, dict[str, tuple[str, ...]]] = {
    pt.Distro.ubuntu: {
        "arp": ("net-tools",),
        "dhclient": ("isc-dhcp-client",),
        "dhcpcd": ("dhcpcd",),
        "docker": ("docker.io",),
        "ip": ("iproute2",),
        "ovn": ("ovn-host",),
        "ovn-central": ("ovn-central",),
        "ovs": ("openvswitch-switch",),
        "ping": ("iputils-ping",),
        "python": ("python-is-python3",),
        "traceroute": ("traceroute",),
        "wireguard": ("wireguard-tools",),
    },
    pt.Distro.debian: {
        "arp": ("net-tools",),
        "dhclient": ("isc-dhcp-client",),
        "dhcpcd": ("dhcpcd",),
        "docker": ("docker.io",),
        "ip": ("iproute2",),
        "ovn": ("ovn-host",),
        "ovn-central": ("ovn-central",),
        "ovs": ("openvswitch-switch",),
        "ping": ("iputils-ping",),
        "python": ("python-is-python3",),
        "traceroute": ("traceroute",),
        "wireguard": ("wireguard-tools",),
    },
    pt.Distro.fedora: {
        "arp": ("net-tools",),
        "dhclient": ("dhcp-client",),
        "dhcpcd": ("dhcpcd",),
        "docker": ("moby-engine",),
        "ip": ("iproute",),
        "ovn": ("ovn-host",),
        "ovn-central": ("ovn-central",),
        "ovs": ("openvswitch",),
        "ping": ("iputils",),
        "python": ("python-unversioned-command",),
        "traceroute": ("traceroute",),
        "wireguard": ("wireguard-tools",),
    },
    pt.Distro.rocky: {
        "arp": ("net-tools",),
        "dhclient": ("dhcp-client",),
        "dhcpcd": ("dhcpcd",),
        "docker": ("docker-ce",),
        "ip": ("iproute",),
        "ovn": ("ovn25.09-host",),
        "ovn-central": ("ovn25.09-central",),
        "ovs": ("openvswitch3.5",),
        "ping": ("iputils",),
        "python": ("python-unversioned-command",),
        "traceroute": ("traceroute",),
        "wireguard": ("wireguard-tools",),
    },
}

# How ovn-fabric writes its firewall rules (ADR 0015): the `firewall`
# dependency's `dep.firewall.style` entry — the IR's, else the distro's
# (DISTRO_FIREWALL_STYLE), else iptables-nft.
# Its packages depend on the style; a style missing for a distro is not
# available there (Rocky 10 has no iptables-legacy in BaseOS). Every style
# brings `nft`: the live RawIR collector reads the rules with it, which
# makes the firewall a core dependency of every host (fabric/deps.py).
#
# Rocky 10 ships the xtables modules (nft_compat, xt_MASQUERADE,
# xt_addrtype, …) in kernel-modules-extra, which its cloud images do not
# install — iptables-nft needs them, nft does not. The newest one comes
# with its own kernel: until a reboot into it the running kernel still
# lacks them.
FIREWALL = "firewall"
DEFAULT_FIREWALL_STYLE = pt.FirewallStyle.iptables_nft
# The styles the rule writers implement so far; the others are refused.
BUILT_FIREWALL_STYLES = frozenset(pt.FirewallStyle)
# Each distro's style, injected as a distro entry of `firewall` behind the
# IR's (ADR 0015 §4). Rocky writes nft: its kernel needs no xtables layer
# (kernel-modules-extra) for that.
DISTRO_FIREWALL_STYLE: dict[pt.Distro, pt.FirewallStyle] = {
    pt.Distro.ubuntu: pt.FirewallStyle.iptables_nft,
    pt.Distro.debian: pt.FirewallStyle.iptables_nft,
    pt.Distro.fedora: pt.FirewallStyle.iptables_nft,
    pt.Distro.rocky: pt.FirewallStyle.nft,
}
FIREWALL_DEPS: dict[pt.Distro, dict[pt.FirewallStyle, tuple[str, ...]]] = {
    pt.Distro.ubuntu: {
        pt.FirewallStyle.iptables_legacy: ("iptables", "nftables"),
        pt.FirewallStyle.iptables_nft: ("iptables", "nftables"),
        pt.FirewallStyle.nft: ("nftables",),
    },
    pt.Distro.debian: {
        pt.FirewallStyle.iptables_legacy: ("iptables", "nftables"),
        pt.FirewallStyle.iptables_nft: ("iptables", "nftables"),
        pt.FirewallStyle.nft: ("nftables",),
    },
    pt.Distro.fedora: {
        pt.FirewallStyle.iptables_legacy: ("iptables-legacy", "nftables"),
        pt.FirewallStyle.iptables_nft: ("iptables-nft", "nftables"),
        pt.FirewallStyle.nft: ("nftables",),
    },
    pt.Distro.rocky: {
        pt.FirewallStyle.iptables_nft: ("iptables-nft", "nftables", "kernel-modules-extra"),
        pt.FirewallStyle.nft: ("nftables",),  # native NAT is in kernel-modules-core
    },
}

ABSTRACT_DEPS = tuple(sorted({name for deps in DISTRO_DEPS.values() for name in deps} | {FIREWALL}))

_NFV_REPO = pt.DepRepo(
    kind="dep.repo",
    id="centos-nfv-openvswitch",
    baseurl=(
        "https://mirror.stream.centos.org/SIGs/$releasever-stream/nfv/" "$basearch/openvswitch-2/"
    ),
    gpgkey="https://www.centos.org/keys/RPM-GPG-KEY-CentOS-SIG-NFV",
)

_DOCKER_CE_REPO = pt.DepRepo(
    kind="dep.repo",
    id="docker-ce-stable",
    baseurl=("https://download.docker.com/linux/centos/$releasever/$basearch/stable"),
    gpgkey="https://download.docker.com/linux/centos/gpg",
)

DISTRO_REPOS: dict[pt.Distro, dict[str, tuple[pt.DepRepo, ...]]] = {
    pt.Distro.rocky: {
        "ovn": (_NFV_REPO,),
        "ovs": (_NFV_REPO,),
        "docker": (_DOCKER_CE_REPO,),
    },
}

# What a dependency needs configured on the distro (ADR 0014 §2), as entries
# of the same kinds the IR carries. Rocky 10's kernel can lack the xt_*
# modules docker's default iptables backend needs: docker runs on its
# nftables backend, which does not raise ip_forward itself.
DISTRO_CONFIG: dict[pt.Distro, dict[str, tuple[pt.DependencyEntry, ...]]] = {
    pt.Distro.rocky: {
        "docker": (
            pt.DepDockerDaemon(kind="dep.docker.daemon", settings={"firewall-backend": "nftables"}),
            pt.DepSysctl(kind="dep.sysctl", key="net.ipv4.ip_forward", value="1"),
        ),
    },
}

# The entry kinds by what they are: packages the manager installs, the
# host-global repositories, and the config the dependency's pre phase makes
# true (fabric/services/abstract_deps.py). Docker's own kinds are allowed
# under `docker` only, the firewall style under `firewall` only.
PACKAGE_KINDS = frozenset({"dep.pkg", "dep.pkgFile"})
REPO_KINDS = frozenset({"dep.repo"})
CONFIG_KINDS = frozenset({"dep.sysctl", "dep.docker.daemon", "dep.docker.mirror"})
SCOPED_KINDS: dict[str, str] = {
    "dep.docker.daemon": "docker",
    "dep.docker.mirror": "docker",
    "dep.firewall.style": FIREWALL,
}

ConfigEntry = pt.DepSysctl | pt.DepDockerDaemon | pt.DepDockerMirror

PLATFORM_DEPS: dict[
    tuple[pt.Distro, pt.HostPlatform],
    dict[str, tuple[pt.DependencyEntry, ...]],
] = {
    (pt.Distro.ubuntu, pt.HostPlatform.rpi): {
        "platform": (
            pt.DepPkg(kind="dep.pkg", name="raspi-config"),
            pt.DepPkg(kind="dep.pkg", name="linux-firmware"),
        ),
    },
    # Debian / Raspberry Pi OS has no `linux-firmware` (Ubuntu's name); the
    # Pi's GPU firmware and bootloaders ship as `raspi-firmware`.
    (pt.Distro.debian, pt.HostPlatform.rpi): {
        "platform": (
            pt.DepPkg(kind="dep.pkg", name="raspi-config"),
            pt.DepPkg(kind="dep.pkg", name="raspi-firmware"),
        ),
    },
}


class HostOsError(ValueError):
    """The host's OS cannot be discovered reliably."""


@dataclasses.dataclass(frozen=True)
class HostTarget:
    """What the lower layers need: the resolved OS, its package manager, and
    the effective overrides (platform defaults merged with the IR's)."""

    os: pt.HostOs
    package_manager: str
    dependencies: Mapping[str, tuple[pt.DependencyEntry, ...]]
    # The distro's packages per abstract name, the firewall's for its style.
    distro_deps: Mapping[str, tuple[str, ...]]
    firewall_style: pt.FirewallStyle = DEFAULT_FIREWALL_STYLE

    def system_deps(self, name: str) -> list[str] | None:
        """The concrete packages for an abstract dependency, or None when
        neither the distro table nor an override knows it. Repositories are
        excluded: they are host-global and have their own phase."""
        entries = self.dependencies.get(name)
        if entries is not None:
            packages = [
                _render_package(entry, self.package_manager)
                for entry in entries
                if entry.kind in PACKAGE_KINDS
            ]
            if packages:
                return packages
        base = self.distro_deps.get(name)
        return None if base is None else list(base)

    def repositories(self) -> tuple[pt.DepRepo, ...]:
        """Every repository named by the effective dependencies, by id."""
        repos: dict[str, pt.DepRepo] = {}
        for entries in self.dependencies.values():
            for entry in entries:
                if entry.kind in REPO_KINDS:
                    assert isinstance(entry, pt.DepRepo)  # its kind says so
                    repos.setdefault(entry.id, entry)
        return tuple(repos.values())

    def config(self, name: str) -> list[ConfigEntry]:
        """What the dependency needs configured before its packages (its
        pre phase): sysctls and docker's daemon.json/config.json entries,
        in the effective order — the IR's first."""
        out: list[ConfigEntry] = []
        for entry in self.dependencies.get(name, ()):
            if entry.kind in CONFIG_KINDS:
                assert isinstance(entry, ConfigEntry)  # its kind says so
                out.append(entry)
        return out


def resolve_host_os(
    declared: pt.HostOs | None,
    overrides: Mapping[str, Sequence[pt.DependencyEntry]] | None = None,
    abstract_names: Sequence[str] = (),
) -> HostTarget:
    """The declared OS, else the discovered one, plus manager and overrides.

    A declared distro is authoritative. Missing version/platform are filled
    from discovery; a version is only taken when discovery sees the same
    distro (so a declared Rocky host never inherits an Ubuntu version)."""
    os = _fill_from_discovery(declared) if declared is not None else discover_host_os()
    platform = os.platform if os.platform is not None else pt.HostPlatform.generic
    resolved = pt.HostOs(distro=os.distro, version=os.version, platform=platform)
    manager = MANAGER_BY_DISTRO.get(resolved.distro)
    if manager is None:
        raise HostOsError(f"unsupported distro {resolved.distro!r}")
    _check_scopes(overrides or {})
    defaults = _distro_entries(resolved.distro, platform, abstract_names)
    dependencies = _merge(defaults, overrides or {})
    style = _firewall_style(dependencies)
    return HostTarget(
        os=resolved,
        package_manager=manager,
        dependencies=dependencies,
        distro_deps=_distro_deps(resolved.distro, style),
        firewall_style=style,
    )


def _firewall_style(
    dependencies: Mapping[str, Sequence[pt.DependencyEntry]],
) -> pt.FirewallStyle:
    """The firewall's style: its `dep.firewall.style` entry — the IR's,
    else the distro's (dedupe keeps the first) — else the default. A style the rule writers do not
    implement yet is refused here, before anything is installed."""
    style = DEFAULT_FIREWALL_STYLE
    for entry in dependencies.get(FIREWALL, ()):
        if entry.kind == "dep.firewall.style":
            assert isinstance(entry, pt.DepFirewallStyle)  # its kind says so
            style = entry.style
            break
    if style not in BUILT_FIREWALL_STYLES:
        raise HostOsError(f"firewall style {style.value!r} is not built yet (ADR 0015)")
    return style


def _distro_deps(distro: pt.Distro, style: pt.FirewallStyle) -> dict[str, tuple[str, ...]]:
    """The distro's packages per abstract name, with the firewall's for the
    style."""
    firewall = FIREWALL_DEPS.get(distro, {}).get(style)
    if firewall is None:
        raise HostOsError(f"firewall style {style.value!r} is not available on {distro.value}")
    return {**DISTRO_DEPS.get(distro, {}), FIREWALL: firewall}


def _distro_entries(
    distro: pt.Distro,
    platform: pt.HostPlatform,
    names: Sequence[str],
) -> dict[str, tuple[pt.DependencyEntry, ...]]:
    entries: dict[str, tuple[pt.DependencyEntry, ...]] = dict(
        PLATFORM_DEPS.get((distro, platform), {})
    )
    for name in names:
        repos = DISTRO_REPOS.get(distro, {}).get(name)
        config = DISTRO_CONFIG.get(distro, {}).get(name)
        if repos or config:
            entries[name] = (*entries.get(name, ()), *(repos or ()), *(config or ()))
    style = pt.DepFirewallStyle(
        kind="dep.firewall.style",
        style=DISTRO_FIREWALL_STYLE.get(distro, DEFAULT_FIREWALL_STYLE),
    )
    entries[FIREWALL] = (*entries.get(FIREWALL, ()), style)
    return entries


def _check_scopes(overrides: Mapping[str, Sequence[pt.DependencyEntry]]) -> None:
    """A kind scoped to one abstract name (docker's own) under another is
    the IR's mistake: the TS type forbids it for the known names only."""
    for name, entries in overrides.items():
        for entry in entries:
            scope = SCOPED_KINDS.get(entry.kind)
            if scope is not None and scope != name:
                raise HostOsError(f"{entry.kind} belongs to {scope!r}, not {name!r}")


def _fill_from_discovery(declared: pt.HostOs) -> pt.HostOs:
    if declared.version is not None and declared.platform is not None:
        return declared
    try:
        discovered = discover_host_os()
    except HostOsError:
        return declared
    version = declared.version
    if version is None and discovered.distro is declared.distro:
        version = discovered.version
    platform = declared.platform if declared.platform is not None else discovered.platform
    return pt.HostOs(distro=declared.distro, version=version, platform=platform)


def fallback_system_deps(name: str) -> dict[str, list[str]]:
    """The manager-keyed view the CLI/docker paths still use: apt is Ubuntu,
    dnf is Fedora. IR apply supplies explicit packages instead."""
    deps: dict[str, list[str]] = {}
    for manager, distro in (("apt", pt.Distro.ubuntu), ("dnf", pt.Distro.fedora)):
        packages = _distro_deps(distro, DEFAULT_FIREWALL_STYLE).get(name)
        if packages is not None:
            deps[manager] = list(packages)
    return deps


def discover_host_os(read: Reader | None = None) -> pt.HostOs:
    """The running host's distro, release, and platform."""
    reader: Reader = read if read is not None else _read_text
    fields = _os_release(reader)
    distro = _distro(fields)
    version = fields.get("VERSION_ID") or None
    return pt.HostOs(
        distro=distro,
        version=version,
        platform=_platform(reader),
    )


def _merge(
    defaults: Mapping[str, Sequence[pt.DependencyEntry]],
    overrides: Mapping[str, Sequence[pt.DependencyEntry]],
) -> dict[str, tuple[pt.DependencyEntry, ...]]:
    names = list(defaults) + [name for name in overrides if name not in defaults]
    return {name: _dedupe((*overrides.get(name, ()), *defaults.get(name, ()))) for name in names}


def _dedupe(
    entries: Sequence[pt.DependencyEntry],
) -> tuple[pt.DependencyEntry, ...]:
    """The first entry per key wins — the overrides come first. A daemon
    entry counts per settings key, so an IR value replaces the distro's
    value for that key without dropping its other keys."""
    seen: set[tuple[str, str]] = set()
    out: list[pt.DependencyEntry] = []
    for entry in (part for entry in entries for part in _split(entry)):
        key = (entry.kind, _KEYS[entry.kind](entry))
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
    return tuple(out)


def _split(entry: pt.DependencyEntry) -> tuple[pt.DependencyEntry, ...]:
    """A daemon entry as one entry per settings key; any other as itself."""
    if entry.kind != "dep.docker.daemon":
        return (entry,)
    assert isinstance(entry, pt.DepDockerDaemon)  # its kind says so
    return tuple(
        pt.DepDockerDaemon(kind="dep.docker.daemon", settings={key: value})
        for key, value in entry.settings.items()
    )


def _attr(name: str) -> Callable[[pt.DependencyEntry], str]:
    return lambda entry: str(getattr(entry, name))


# What makes two entries of one kind the same entry (for the dedupe).
_KEYS: dict[str, Callable[[pt.DependencyEntry], str]] = {
    "dep.pkg": _attr("name"),
    "dep.pkgFile": _attr("path"),
    "dep.repo": _attr("id"),
    "dep.sysctl": _attr("key"),
    "dep.docker.daemon": lambda entry: next(iter(getattr(entry, "settings"))),
    "dep.docker.mirror": lambda entry: f"{getattr(entry, 'registry')} {getattr(entry, 'mirror')}",
    "dep.firewall.style": lambda entry: "style",  # one per host
}


def _render_package(entry: pt.DependencyEntry, manager: str) -> str:
    """A package entry as the manager's argument."""
    if isinstance(entry, pt.DepPkgFile):
        return entry.path
    assert isinstance(entry, pt.DepPkg), entry.kind  # PACKAGE_KINDS only
    if entry.version is None:
        return entry.name
    return f"{entry.name}={entry.version}" if manager == "apt" else f"{entry.name}-{entry.version}"


def _read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return None


def _os_release(read: Reader) -> dict[str, str]:
    for path in OS_RELEASE_PATHS:
        text = read(path)
        if text is None:
            continue
        fields = _parse_os_release(text)
        if fields:
            return fields
    raise HostOsError("no usable /etc/os-release or /usr/lib/os-release")


def _parse_os_release(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator:
            continue
        fields[key.strip()] = _unquote(value.strip())
    return fields


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _distro(fields: dict[str, str]) -> pt.Distro:
    name = fields.get("ID", "").strip().lower()
    distro = _DISTROS.get(name)
    if distro is None:
        raise HostOsError(f"unsupported distro {name!r} in os-release")
    return distro


def _platform(read: Reader) -> pt.HostPlatform:
    for path in DEVICE_TREE_MODEL_PATHS:
        model = read(path)
        if model is not None and "raspberry pi" in _text(model).lower():
            return pt.HostPlatform.rpi
    for path in DEVICE_TREE_COMPATIBLE_PATHS:
        compatible = read(path)
        if compatible is not None and "raspberrypi" in _text(compatible).lower():
            return pt.HostPlatform.rpi
    return pt.HostPlatform.generic


def _text(value: str) -> str:
    return value.replace("\x00", " ").strip()
