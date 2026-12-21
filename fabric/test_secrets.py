from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import unittest
from collections.abc import Sequence
from typing import Any
from unittest import mock

from . import __main__ as cli
from .secrets import SecretsError, extract


class FakeDocker:
    """A docker exec that answers from a fixed table of file/command outputs."""

    def __init__(
        self,
        files: dict[str, str] | None = None,
        commands: dict[tuple[str, ...], str] | None = None,
    ) -> None:
        self.files = files or {}
        self.commands = commands or {}
        self.calls: list[tuple[str, ...]] = []

    async def exec(self, container: str, argv: Sequence[str]) -> tuple[bool, str]:
        self.calls.append(tuple(argv))
        if len(argv) == 2 and argv[0] == "cat":
            value = self.files.get(argv[1])
            if value is None:
                return False, f"cat: {argv[1]}: No such file or directory"
            return True, value
        value = self.commands.get(tuple(argv))
        if value is None:
            return False, f"unknown command: {' '.join(argv)}"
        return True, value


class ExtractTest(unittest.TestCase):
    def test_zerotier_identity_and_network_id(self) -> None:
        docker = FakeDocker(
            files={
                "/var/lib/zerotier-one/identity.public": "abcd123456:0:public\n",
                "/var/lib/zerotier-one/identity.secret": "abcd123456:0:public:secret\n",
                "/var/lib/zerotier-one/devicemap": "02cfbec15c2319ff=zt0\n",
            }
        )
        out = asyncio.run(extract("zerotier", "home-vpn-zerotier", docker))
        self.assertEqual(
            out,
            {
                "zerotier": {
                    "networkId": "02cfbec15c2319ff",
                    "identity": {
                        "public": "abcd123456:0:public",
                        "secret": "abcd123456:0:public:secret",
                    },
                }
            },
        )

    def test_zerotier_network_id_falls_back_to_env(self) -> None:
        docker = FakeDocker(
            files={
                "/var/lib/zerotier-one/identity.public": "abcd123456:0:public",
                "/var/lib/zerotier-one/identity.secret": "abcd123456:0:public:secret",
                "/var/lib/zerotier-one/devicemap": "",
            },
            commands={("printenv", "ZT_NETWORK_ID"): "02cfbec15c2319ff\n"},
        )
        out = asyncio.run(extract("zerotier", "c", docker))
        self.assertEqual(out["zerotier"]["networkId"], "02cfbec15c2319ff")

    def test_tailscale_prefs_state_and_auth_key(self) -> None:
        state = '{"_machinekey":"secret"}'
        prefs = json.dumps({"ControlURL": "https://headscale.example.com", "Hostname": "home-ts"})
        docker = FakeDocker(
            files={
                "/var/lib/tailscale/tailscaled.state": state,
                "/var/lib/tailscale/authkey": "hskey-auth-test\n",
            },
            commands={("tailscale", "debug", "prefs"): prefs},
        )
        out = asyncio.run(extract("tailscale", "home-vpn-tailscale", docker))
        self.assertEqual(
            out,
            {
                "tailscale": {
                    "loginServer": "https://headscale.example.com",
                    "hostname": "home-ts",
                    "authKey": "hskey-auth-test",
                    "state": state,
                }
            },
        )

    def test_tailscale_without_auth_key_file_omits_it(self) -> None:
        state = '{"_machinekey":"secret"}'
        prefs = json.dumps({"ControlURL": "https://headscale.example.com"})
        docker = FakeDocker(
            files={"/var/lib/tailscale/tailscaled.state": state},
            commands={("tailscale", "debug", "prefs"): prefs},
        )
        out = asyncio.run(extract("tailscale", "c", docker))
        self.assertEqual(
            out,
            {"tailscale": {"loginServer": "https://headscale.example.com", "state": state}},
        )

    def test_netbird_profile_and_status(self) -> None:
        profile = {
            "ManagementURL": {
                "Scheme": "https",
                "Host": "netbird.adviser.com:443",
                "Path": "",
            },
            "Name": "",
        }
        state = json.dumps(profile)
        docker = FakeDocker(
            files={"/var/lib/netbird/default.json": state},
            commands={
                ("netbird", "status", "--json"): json.dumps(
                    {"fqdn": "home-vpn-netbird.netbird.selfhosted"}
                )
            },
        )
        out = asyncio.run(extract("netbird", "home-vpn-netbird", docker))
        self.assertEqual(
            out,
            {
                "netbird": {
                    "managementUrl": "https://netbird.adviser.com",
                    "hostname": "home-vpn-netbird",
                    "state": state,
                }
            },
        )

    def test_netbird_keeps_non_default_port(self) -> None:
        profile = {"ManagementURL": {"Scheme": "https", "Host": "nb.example:8443", "Path": "/api"}}
        docker = FakeDocker(
            files={"/var/lib/netbird/default.json": json.dumps(profile)},
            commands={("netbird", "status", "--json"): json.dumps({"fqdn": "nb.test"})},
        )
        out = asyncio.run(extract("netbird", "c", docker))
        self.assertEqual(out["netbird"]["managementUrl"], "https://nb.example:8443/api")
        self.assertEqual(out["netbird"]["hostname"], "nb")

    def test_bad_container_and_unknown_kind(self) -> None:
        with self.assertRaises(SecretsError):
            asyncio.run(extract("zerotier", "-bad", FakeDocker()))
        with self.assertRaises(SecretsError):
            asyncio.run(extract("wireguard", "c", FakeDocker()))

    def test_missing_file_is_a_secrets_error(self) -> None:
        with self.assertRaises(SecretsError) as err:
            asyncio.run(extract("tailscale", "c", FakeDocker()))
        self.assertIn("cannot read /var/lib/tailscale/tailscaled.state", str(err.exception))

    def test_cli_prints_site_secrets_fragment(self) -> None:
        args = argparse.Namespace(kind="zerotier", container="c")
        out, err = io.StringIO(), io.StringIO()

        async def fake_extract(kind: str, container: str) -> dict[str, Any]:
            return {kind: {"container": container}}

        with (
            mock.patch.object(cli, "extract_secrets", fake_extract),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = asyncio.run(cli._secrets(args))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), {"zerotier": {"container": "c"}})
        self.assertEqual(err.getvalue(), "")

    def test_cli_reports_secrets_error(self) -> None:
        args = argparse.Namespace(kind="netbird", container="c")
        out, err = io.StringIO(), io.StringIO()

        async def fake_extract(kind: str, container: str) -> dict[str, Any]:
            raise SecretsError("boom")

        with (
            mock.patch.object(cli, "extract_secrets", fake_extract),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = asyncio.run(cli._secrets(args))
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("error: boom", err.getvalue())


if __name__ == "__main__":
    unittest.main()
