from __future__ import annotations

import unittest
from collections.abc import Callable
from unittest import mock

from protocol import generated as pt

from .hostos import (
    DISTRO_FIREWALL_STYLE,
    FIREWALL_DEPS,
    HostOsError,
    discover_host_os,
    resolve_host_os,
)

Reader = Callable[[str], str | None]


def _reader(files: dict[str, str]) -> Reader:
    def read(path: str) -> str | None:
        return files.get(path)

    return read


def _style(style: pt.FirewallStyle) -> pt.DepFirewallStyle:
    return pt.DepFirewallStyle(kind="dep.firewall.style", style=style)


class DiscoverHostOsTest(unittest.TestCase):
    def test_ubuntu(self) -> None:
        os = discover_host_os(_reader({"/etc/os-release": 'ID=ubuntu\nVERSION_ID="24.04"\n'}))
        self.assertIs(os.distro, pt.Distro.ubuntu)
        self.assertEqual(os.version, "24.04")
        self.assertIs(os.platform, pt.HostPlatform.generic)

    def test_rocky(self) -> None:
        os = discover_host_os(_reader({"/etc/os-release": "ID=rocky\nVERSION_ID=10.2\n"}))
        self.assertIs(os.distro, pt.Distro.rocky)
        self.assertEqual(os.version, "10.2")

    def test_raspbian_is_debian(self) -> None:
        os = discover_host_os(_reader({"/etc/os-release": "ID=raspbian\nVERSION_ID=12\n"}))
        self.assertIs(os.distro, pt.Distro.debian)

    def test_quoted_values(self) -> None:
        os = discover_host_os(_reader({"/etc/os-release": "ID='fedora'\nVERSION_ID=\"44\"\n"}))
        self.assertIs(os.distro, pt.Distro.fedora)
        self.assertEqual(os.version, "44")

    def test_usr_lib_os_release_is_the_fallback(self) -> None:
        os = discover_host_os(_reader({"/usr/lib/os-release": "ID=debian\nVERSION_ID=13.7\n"}))
        self.assertIs(os.distro, pt.Distro.debian)
        self.assertEqual(os.version, "13.7")

    def test_raspberry_pi_model(self) -> None:
        os = discover_host_os(
            _reader(
                {
                    "/etc/os-release": "ID=ubuntu\nVERSION_ID=24.04\n",
                    "/proc/device-tree/model": "Raspberry Pi 5 Model B Rev 1.0\x00",
                }
            )
        )
        self.assertIs(os.platform, pt.HostPlatform.rpi)

    def test_raspberry_pi_compatible(self) -> None:
        os = discover_host_os(
            _reader(
                {
                    "/etc/os-release": "ID=debian\nVERSION_ID=12\n",
                    "/proc/device-tree/compatible": "raspberrypi,5-model-b\x00brcm,bcm2712\x00",
                }
            )
        )
        self.assertIs(os.platform, pt.HostPlatform.rpi)

    def test_missing_os_release_is_refused(self) -> None:
        with self.assertRaises(HostOsError):
            discover_host_os(_reader({}))

    def test_unknown_distro_is_refused(self) -> None:
        with self.assertRaises(HostOsError):
            discover_host_os(_reader({"/etc/os-release": "ID=centos\nVERSION_ID=10\n"}))


def _declared(
    distro: pt.Distro,
    version: str = "1",
    platform: pt.HostPlatform = pt.HostPlatform.generic,
) -> pt.HostOs:
    return pt.HostOs(distro=distro, version=version, platform=platform)


class ResolveHostOsTest(unittest.TestCase):
    def test_ubuntu_packages(self) -> None:
        target = resolve_host_os(_declared(pt.Distro.ubuntu))
        self.assertEqual(target.package_manager, "apt")
        self.assertEqual(target.system_deps("ovs"), ["openvswitch-switch"])
        self.assertEqual(target.system_deps("docker"), ["docker.io"])

    def test_rocky_packages(self) -> None:
        target = resolve_host_os(_declared(pt.Distro.rocky, "10.2"))
        self.assertEqual(target.package_manager, "dnf")
        self.assertEqual(target.system_deps("ovs"), ["openvswitch3.5"])
        self.assertEqual(target.system_deps("ovn"), ["ovn25.09-host"])
        self.assertEqual(target.system_deps("ovn-central"), ["ovn25.09-central"])
        self.assertEqual(target.system_deps("docker"), ["docker-ce"])

    def test_rocky_repositories(self) -> None:
        target = resolve_host_os(
            _declared(pt.Distro.rocky, "10.2"),
            abstract_names=["ovn", "ovs", "docker"],
        )
        self.assertEqual(
            {repo.id for repo in target.repositories()},
            {"centos-nfv-openvswitch", "docker-ce-stable"},
        )
        # A repository on its own does not replace the distro's packages.
        self.assertEqual(target.system_deps("ovn"), ["ovn25.09-host"])
        self.assertEqual(target.system_deps("docker"), ["docker-ce"])

    def test_rpi_defaults(self) -> None:
        target = resolve_host_os(_declared(pt.Distro.ubuntu, platform=pt.HostPlatform.rpi))
        self.assertEqual(target.system_deps("platform"), ["raspi-config", "linux-firmware"])

    def test_rpi_defaults_debian(self) -> None:
        target = resolve_host_os(_declared(pt.Distro.debian, platform=pt.HostPlatform.rpi))
        self.assertEqual(target.system_deps("platform"), ["raspi-config", "raspi-firmware"])

    def test_platform_defaults_merge_with_user_overrides(self) -> None:
        target = resolve_host_os(
            _declared(pt.Distro.ubuntu, platform=pt.HostPlatform.rpi),
            {"platform": [pt.DepPkg(kind="dep.pkg", name="ifstat")]},
        )
        self.assertEqual(
            target.system_deps("platform"),
            ["ifstat", "raspi-config", "linux-firmware"],
        )

    def test_unknown_name_without_override_is_none(self) -> None:
        target = resolve_host_os(_declared(pt.Distro.ubuntu))
        self.assertIsNone(target.system_deps("quantum"))

    def test_version_and_file_rendering(self) -> None:
        target = resolve_host_os(
            _declared(pt.Distro.ubuntu),
            {
                "traceroute": [pt.DepPkg(kind="dep.pkg", name="traceroute", version="1:2.1.6-1")],
                "ovn": [
                    pt.DepPkgFile(
                        kind="dep.pkgFile",
                        path="/root/ovn-host_26.03.0-2+ravlocal11_amd64.deb",
                    )
                ],
            },
        )
        self.assertEqual(target.system_deps("traceroute"), ["traceroute=1:2.1.6-1"])
        self.assertEqual(
            target.system_deps("ovn"),
            ["/root/ovn-host_26.03.0-2+ravlocal11_amd64.deb"],
        )

    def test_dnf_version_rendering(self) -> None:
        target = resolve_host_os(
            _declared(pt.Distro.fedora),
            {"traceroute": [pt.DepPkg(kind="dep.pkg", name="traceroute", version="2.1.6-3.el10")]},
        )
        self.assertEqual(target.system_deps("traceroute"), ["traceroute-2.1.6-3.el10"])

    def test_discovery_is_the_fallback(self) -> None:
        discovered = pt.HostOs(distro=pt.Distro.debian, version="12")
        with mock.patch("fabric.hostos.discover_host_os", return_value=discovered):
            target = resolve_host_os(None)
        self.assertIs(target.os.distro, pt.Distro.debian)
        self.assertIs(target.os.platform, pt.HostPlatform.generic)
        self.assertEqual(target.package_manager, "apt")

    def test_platform_is_discovered_when_omitted(self) -> None:
        discovered = pt.HostOs(
            distro=pt.Distro.ubuntu,
            version="24.04",
            platform=pt.HostPlatform.rpi,
        )
        with mock.patch("fabric.hostos.discover_host_os", return_value=discovered):
            target = resolve_host_os(pt.HostOs(distro=pt.Distro.ubuntu, version="24.04"))
        self.assertIs(target.os.platform, pt.HostPlatform.rpi)
        self.assertEqual(target.system_deps("platform"), ["raspi-config", "linux-firmware"])

    def test_declared_platform_wins_over_discovery(self) -> None:
        discovered = pt.HostOs(
            distro=pt.Distro.ubuntu,
            version="24.04",
            platform=pt.HostPlatform.rpi,
        )
        with mock.patch("fabric.hostos.discover_host_os", return_value=discovered):
            target = resolve_host_os(_declared(pt.Distro.ubuntu, "24.04"))
        self.assertIs(target.os.platform, pt.HostPlatform.generic)
        self.assertIsNone(target.system_deps("platform"))

    def test_version_is_not_taken_from_another_distro(self) -> None:
        discovered = pt.HostOs(
            distro=pt.Distro.ubuntu,
            version="24.04",
            platform=pt.HostPlatform.generic,
        )
        with mock.patch("fabric.hostos.discover_host_os", return_value=discovered):
            target = resolve_host_os(pt.HostOs(distro=pt.Distro.rocky))
        self.assertIsNone(target.os.version)
        self.assertIs(target.os.platform, pt.HostPlatform.generic)

    def test_repo_entries_are_kept(self) -> None:
        repo = pt.DepRepo(
            kind="dep.repo",
            id="centos-nfv-openvswitch",
            baseurl="https://example.invalid/nfv",
            gpgkey="https://example.invalid/key",
        )
        target = resolve_host_os(_declared(pt.Distro.rocky, "10.2"), {"ovn": [repo]})
        self.assertEqual(target.dependencies["ovn"], (repo,))

    def test_repo_entries_are_separate_from_packages(self) -> None:
        repo = pt.DepRepo(
            kind="dep.repo",
            id="centos-nfv-openvswitch",
            baseurl="https://example.invalid/nfv",
        )
        target = resolve_host_os(_declared(pt.Distro.rocky, "10.2"), {"ovn": [repo]})
        self.assertEqual(target.system_deps("ovn"), ["ovn25.09-host"])
        self.assertEqual(target.repositories(), (repo,))

    def test_rocky_writes_nft_without_extra_kernel_modules(self) -> None:
        target = resolve_host_os(_declared(pt.Distro.rocky, "10.2"))
        self.assertIs(target.firewall_style, pt.FirewallStyle.nft)
        self.assertEqual(target.system_deps("firewall"), ["nftables"])

    def test_other_distros_get_no_extra_kernel_modules(self) -> None:
        target = resolve_host_os(_declared(pt.Distro.ubuntu))
        self.assertEqual(target.system_deps("firewall"), ["iptables", "nftables"])

    def test_the_irs_firewall_style_is_taken(self) -> None:
        target = resolve_host_os(
            _declared(pt.Distro.rocky, "10.2"),
            {"firewall": [_style(pt.FirewallStyle.iptables_nft)]},
        )
        self.assertIs(target.firewall_style, pt.FirewallStyle.iptables_nft)
        self.assertEqual(
            target.system_deps("firewall"),
            ["iptables-nft", "nftables", "kernel-modules-extra"],
        )

    def test_the_distros_style_is_injected_behind_the_irs(self) -> None:
        nft = pt.FirewallStyle.nft
        with (
            mock.patch("fabric.hostos.BUILT_FIREWALL_STYLES", frozenset(pt.FirewallStyle)),
            mock.patch.dict("fabric.hostos.DISTRO_FIREWALL_STYLE", {pt.Distro.rocky: nft}),
        ):
            rocky = resolve_host_os(_declared(pt.Distro.rocky, "10.2"))
            self.assertIs(rocky.firewall_style, nft)
            self.assertEqual(rocky.system_deps("firewall"), ["nftables"])
            self.assertEqual(rocky.dependencies["firewall"], (_style(nft),))
            ubuntu = resolve_host_os(_declared(pt.Distro.ubuntu))
            self.assertIs(ubuntu.firewall_style, pt.FirewallStyle.iptables_nft)
            ours = resolve_host_os(
                _declared(pt.Distro.rocky, "10.2"),
                {"firewall": [_style(pt.FirewallStyle.iptables_nft)]},
            )
            self.assertIs(ours.firewall_style, pt.FirewallStyle.iptables_nft)
            self.assertEqual(
                ours.dependencies["firewall"], (_style(pt.FirewallStyle.iptables_nft),)
            )

    def test_every_distro_has_a_style_it_can_install(self) -> None:
        for distro, style in DISTRO_FIREWALL_STYLE.items():
            self.assertIn(style, FIREWALL_DEPS[distro], distro)

    def test_the_legacy_style_takes_the_legacy_programs(self) -> None:
        legacy = pt.FirewallStyle.iptables_legacy
        ubuntu = resolve_host_os(_declared(pt.Distro.ubuntu), {"firewall": [_style(legacy)]})
        self.assertIs(ubuntu.firewall_style, legacy)
        self.assertEqual(ubuntu.system_deps("firewall"), ["iptables", "nftables"])
        fedora = resolve_host_os(_declared(pt.Distro.fedora, "44"), {"firewall": [_style(legacy)]})
        self.assertEqual(fedora.system_deps("firewall"), ["iptables-legacy", "nftables"])

    def test_a_style_a_distro_lacks_is_refused(self) -> None:
        legacy = pt.FirewallStyle.iptables_legacy
        with mock.patch("fabric.hostos.BUILT_FIREWALL_STYLES", frozenset(pt.FirewallStyle)):
            ubuntu = resolve_host_os(_declared(pt.Distro.ubuntu), {"firewall": [_style(legacy)]})
            self.assertEqual(ubuntu.system_deps("firewall"), ["iptables", "nftables"])
            nft = resolve_host_os(
                _declared(pt.Distro.rocky, "10.2"),
                {"firewall": [_style(pt.FirewallStyle.nft)]},
            )
            self.assertEqual(nft.system_deps("firewall"), ["nftables"])
            with self.assertRaisesRegex(HostOsError, "'iptables-legacy' is not available on rocky"):
                resolve_host_os(_declared(pt.Distro.rocky, "10.2"), {"firewall": [_style(legacy)]})

    def test_the_firewall_style_under_another_name_is_refused(self) -> None:
        with self.assertRaisesRegex(HostOsError, "belongs to 'firewall', not 'docker'"):
            resolve_host_os(_declared(pt.Distro.ubuntu), {"docker": [_style(pt.FirewallStyle.nft)]})

    def test_rocky_docker_gets_its_config(self) -> None:
        target = resolve_host_os(_declared(pt.Distro.rocky, "10.2"), abstract_names=["docker"])
        self.assertEqual(
            target.config("docker"),
            [
                pt.DepDockerDaemon(
                    kind="dep.docker.daemon", settings={"firewall-backend": "nftables"}
                ),
                pt.DepSysctl(kind="dep.sysctl", key="net.ipv4.ip_forward", value="1"),
            ],
        )
        self.assertEqual(target.system_deps("docker"), ["docker-ce"])  # config is no package

    def test_ubuntu_docker_has_no_config(self) -> None:
        target = resolve_host_os(_declared(pt.Distro.ubuntu), abstract_names=["docker"])
        self.assertEqual(target.config("docker"), [])

    def test_a_mirror_keeps_the_distro_packages_and_config(self) -> None:
        mirror = pt.DepDockerMirror(
            kind="dep.docker.mirror", registry="docker.io", mirror="https://mirror.gcr.io"
        )
        target = resolve_host_os(
            _declared(pt.Distro.rocky, "10.2"), {"docker": [mirror]}, abstract_names=["docker"]
        )
        self.assertEqual(target.system_deps("docker"), ["docker-ce"])
        self.assertEqual(target.config("docker")[0], mirror)  # the IR's first
        self.assertEqual(len(target.config("docker")), 3)

    def test_an_ir_daemon_key_replaces_the_distros_only_for_that_key(self) -> None:
        ours = pt.DepDockerDaemon(
            kind="dep.docker.daemon",
            settings={"firewall-backend": "iptables", "live-restore": True},
        )
        target = resolve_host_os(
            _declared(pt.Distro.rocky, "10.2"), {"docker": [ours]}, abstract_names=["docker"]
        )
        daemon = [e.settings for e in target.config("docker") if isinstance(e, pt.DepDockerDaemon)]
        self.assertEqual(daemon, [{"firewall-backend": "iptables"}, {"live-restore": True}])

    def test_a_docker_kind_under_another_name_is_refused(self) -> None:
        mirror = pt.DepDockerMirror(kind="dep.docker.mirror", registry="docker.io", mirror="m")
        with self.assertRaisesRegex(HostOsError, "belongs to 'docker', not 'ovn'"):
            resolve_host_os(_declared(pt.Distro.ubuntu), {"ovn": [mirror]})

    def test_discovery_failure_keeps_the_declared_os(self) -> None:
        with mock.patch("fabric.hostos.discover_host_os", side_effect=HostOsError("no os-release")):
            target = resolve_host_os(pt.HostOs(distro=pt.Distro.ubuntu, version="24.04"))
        self.assertIs(target.os.distro, pt.Distro.ubuntu)
        self.assertEqual(target.os.version, "24.04")
        self.assertIs(target.os.platform, pt.HostPlatform.generic)


if __name__ == "__main__":
    unittest.main()
