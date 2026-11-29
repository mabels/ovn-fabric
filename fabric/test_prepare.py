from __future__ import annotations

import unittest

from protocol import generated as pt

from .deps import abstract_deps
from .hostos import ABSTRACT_DEPS
from .ir_fixture import NODES
from .prepare import all_names, dependencies_request, host_names

ROCKY = pt.HostOs(distro=pt.Distro.rocky, version="10", platform=pt.HostPlatform.generic)
DEBIAN = pt.HostOs(distro=pt.Distro.debian, version="13", platform=pt.HostPlatform.generic)


class PrepareTest(unittest.TestCase):
    def test_all_names_is_every_abstract_dependency_with_the_firewall(self) -> None:
        names = all_names()
        self.assertEqual(set(names), set(ABSTRACT_DEPS) | {"firewall"})
        for name in ("ovs", "ovn", "ovn-central", "docker", "wireguard"):
            self.assertIn(name, names)

    def test_a_host_of_the_ir_asks_for_its_own_dependencies(self) -> None:
        for host in ("central-1", "chassis-1"):
            names, node = host_names(NODES, host)
            self.assertEqual(node.key.host, host)
            self.assertEqual(names, [d["name"] for d in abstract_deps(node)])
            self.assertIn("firewall", names)  # every host's core dependency

    def test_an_unknown_host_names_the_known_ones(self) -> None:
        with self.assertRaises(LookupError) as caught:
            host_names(NODES, "nope")
        self.assertIn("central-1", str(caught.exception))

    def test_everything_on_rocky_brings_its_repositories_and_packages(self) -> None:
        target, names, req = dependencies_request(all_names(), ROCKY)
        self.assertEqual(req.packageManager.value, "dnf")
        repos = {repo.id for repo in req.repositories or []}
        self.assertIn("centos-nfv-openvswitch", repos)
        packages = {p for spec in req.deps for p in spec.systemDeps or []}
        self.assertIn("openvswitch3.5", packages)
        self.assertIn("ovn25.09-central", packages)
        self.assertEqual(target.firewall_style, pt.FirewallStyle.nft)
        self.assertEqual(names, [spec.name for spec in req.deps])

    def test_everything_on_debian_needs_no_repository(self) -> None:
        _, _, req = dependencies_request(all_names(), DEBIAN)
        self.assertEqual(req.packageManager.value, "apt")
        self.assertIsNone(req.repositories)
        packages = {p for spec in req.deps for p in spec.systemDeps or []}
        self.assertTrue({"openvswitch-switch", "ovn-host", "docker.io"} <= packages)


if __name__ == "__main__":
    unittest.main()
