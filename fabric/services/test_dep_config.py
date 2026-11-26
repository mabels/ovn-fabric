from __future__ import annotations

import asyncio
import base64
import json
import unittest
from collections.abc import Sequence

from runtime.command import Report

from .. import generated as g
from .dep_config import (
    CLIENT_CONFIG_JSON,
    DAEMON_JSON,
    SYSCTL_CONF,
    ConfigEntry,
    apply_config,
)

READY, FAILED = g.SystemDepState.ready, g.SystemDepState.failed


class FakeHost:
    """The host's files, sysctl and systemd, in memory."""

    def __init__(self, files: dict[str, str] | None = None, docker_active: bool = False) -> None:
        self.files = dict(files or {})
        self.writes: list[str] = []
        self.modes: dict[str, int] = {}
        self.sysctls: list[tuple[str, str]] = []
        self.restarts: list[str] = []
        self.docker_active = docker_active
        self.restart_fails = False

    def read(self, path: str) -> str | None:
        return self.files.get(path)

    def write(self, path: str, text: str, mode: int) -> None:
        self.files[path] = text
        self.writes.append(path)
        self.modes[path] = mode

    async def sysctl(self, key: str, value: str, report: Report) -> tuple[bool, str]:
        self.sysctls.append((key, value))
        return True, ""

    async def active(self, unit: str, report: Report) -> bool:
        return self.docker_active

    async def restart(self, unit: str, report: Report) -> tuple[bool, str]:
        self.restarts.append(unit)
        return (False, "Job for docker.service failed.") if self.restart_fails else (True, "")


def _report(level: str, line: str) -> None:
    pass


def _apply(host: FakeHost, *entries: ConfigEntry) -> tuple[list[g.DepStatus], list[str]]:
    said: list[str] = []

    async def say(level: str, message: str) -> None:
        said.append(f"{level}: {message}")

    async def run() -> list[g.DepStatus]:
        return await apply_config(list(entries), host, say, _report)

    return asyncio.run(run()), said


def _daemon(**settings: str | bool | float | list[str]) -> g.DepDockerDaemon:
    return g.DepDockerDaemon(kind="dep.docker.daemon", settings=dict(settings))


def _mirror(
    mirror: str = "https://mirror.gcr.io",
    registry: str = "docker.io",
    auth: g.RegistryAuth | None = None,
) -> g.DepDockerMirror:
    return g.DepDockerMirror(kind="dep.docker.mirror", registry=registry, mirror=mirror, auth=auth)


def _json(host: FakeHost, path: str) -> object:
    return json.loads(host.files[path])


def _states(statuses: Sequence[g.DepStatus]) -> list[tuple[str, g.SystemDepState]]:
    return [(s.dep, s.state) for s in statuses]


class DaemonJsonTest(unittest.TestCase):
    def test_a_missing_file_is_written_without_a_restart_when_docker_is_not_running(self) -> None:
        host = FakeHost()
        statuses, _ = _apply(host, _daemon(**{"firewall-backend": "nftables"}), _mirror())
        self.assertEqual(
            _json(host, DAEMON_JSON),
            {"firewall-backend": "nftables", "registry-mirrors": ["https://mirror.gcr.io"]},
        )
        self.assertEqual(_states(statuses), [("daemon.json", READY)])
        self.assertEqual(statuses[0].message, "written")
        self.assertEqual(host.restarts, [])
        self.assertEqual(host.modes[DAEMON_JSON], 0o644)

    def test_keys_already_there_mean_no_write_and_no_restart(self) -> None:
        text = json.dumps(
            {"registry-mirrors": ["https://mirror.gcr.io", "https://other"], "debug": True}
        )
        host = FakeHost({DAEMON_JSON: text}, docker_active=True)
        statuses, _ = _apply(host, _mirror())
        self.assertEqual(host.writes, [])
        self.assertEqual(host.restarts, [])
        self.assertEqual(statuses[0].message, "has our keys")

    def test_foreign_keys_and_mirrors_are_kept_ours_come_first(self) -> None:
        text = json.dumps({"log-driver": "journald", "registry-mirrors": ["https://theirs"]})
        host = FakeHost({DAEMON_JSON: text})
        _apply(host, _mirror())
        self.assertEqual(
            _json(host, DAEMON_JSON),
            {
                "log-driver": "journald",
                "registry-mirrors": ["https://mirror.gcr.io", "https://theirs"],
            },
        )

    def test_a_scalar_we_replace_is_a_warning(self) -> None:
        host = FakeHost({DAEMON_JSON: json.dumps({"firewall-backend": "iptables"})})
        _, said = _apply(host, _daemon(**{"firewall-backend": "nftables"}))
        self.assertEqual(_json(host, DAEMON_JSON), {"firewall-backend": "nftables"})
        self.assertIn('warn: daemon.json: firewall-backend "iptables" -> "nftables"', said)

    def test_a_whole_number_from_the_wire_matches_the_files_int(self) -> None:
        host = FakeHost({DAEMON_JSON: json.dumps({"max-concurrent-downloads": 6})})
        _apply(host, _daemon(**{"max-concurrent-downloads": 6.0}))  # as hydrated
        self.assertEqual(host.writes, [])

    def test_true_is_not_one(self) -> None:
        host = FakeHost({DAEMON_JSON: json.dumps({"live-restore": 1})})
        _apply(host, _daemon(**{"live-restore": True}))
        self.assertEqual(_json(host, DAEMON_JSON), {"live-restore": True})

    def test_a_running_docker_is_restarted_once_when_the_file_changed(self) -> None:
        host = FakeHost(docker_active=True)
        statuses, _ = _apply(host, _daemon(**{"firewall-backend": "nftables"}), _mirror())
        self.assertEqual(host.restarts, ["docker"])
        self.assertEqual(statuses[0].message, "written, docker restarted")

    def test_a_failed_restart_fails_the_step(self) -> None:
        host = FakeHost(docker_active=True)
        host.restart_fails = True
        statuses, _ = _apply(host, _mirror())
        self.assertEqual(statuses[0].state, FAILED)
        self.assertIn("docker restart failed", statuses[0].message or "")

    def test_a_file_that_is_not_json_is_left_alone(self) -> None:
        host = FakeHost({DAEMON_JSON: "{ broken"})
        statuses, _ = _apply(host, _mirror())
        self.assertEqual(statuses[0].state, FAILED)
        self.assertEqual(host.writes, [])

    def test_a_mirror_of_another_registry_fails(self) -> None:
        host = FakeHost()
        statuses, _ = _apply(host, _mirror(registry="ghcr.io"))
        self.assertEqual(_states(statuses), [("daemon.json", FAILED)])
        self.assertIn("docker.io only, not ghcr.io", statuses[0].message or "")
        self.assertEqual(host.writes, [])

    def test_the_first_value_of_a_key_wins(self) -> None:
        host = FakeHost()
        _apply(
            host,
            _daemon(**{"firewall-backend": "iptables"}),
            _daemon(**{"firewall-backend": "nftables"}),
        )
        self.assertEqual(_json(host, DAEMON_JSON), {"firewall-backend": "iptables"})


class ConfigJsonTest(unittest.TestCase):
    def test_basic_auth_is_merged_by_the_mirrors_host(self) -> None:
        theirs = {"auths": {"ghcr.io": {"auth": "x"}}, "credsStore": "pass"}
        host = FakeHost({CLIENT_CONFIG_JSON: json.dumps(theirs)})
        auth = g.RegistryAuthBasic(kind="auth.basic", username="_json_key", password="secret")
        statuses, said = _apply(host, _mirror(auth=auth))
        token = base64.b64encode(b"_json_key:secret").decode()
        self.assertEqual(
            _json(host, CLIENT_CONFIG_JSON),
            {
                "auths": {"ghcr.io": {"auth": "x"}, "mirror.gcr.io": {"auth": token}},
                "credsStore": "pass",
            },
        )
        self.assertEqual(host.modes[CLIENT_CONFIG_JSON], 0o600)
        self.assertEqual(
            _states(statuses), [("daemon.json", READY), ("config.json:mirror.gcr.io", READY)]
        )
        self.assertFalse(any("secret" in line or token in line for line in said))

    def test_a_token_already_there_means_no_write(self) -> None:
        current = {"auths": {"mirror.gcr.io": {"identitytoken": "t"}}}
        host = FakeHost({CLIENT_CONFIG_JSON: json.dumps(current)})
        auth = g.RegistryAuthToken(kind="auth.token", token="t")
        _apply(host, _mirror(auth=auth))
        self.assertNotIn(CLIENT_CONFIG_JSON, host.writes)


class SysctlTest(unittest.TestCase):
    def test_set_now_and_at_boot(self) -> None:
        host = FakeHost()
        statuses, _ = _apply(
            host, g.DepSysctl(kind="dep.sysctl", key="net.ipv4.ip_forward", value="1")
        )
        self.assertEqual(host.sysctls, [("net.ipv4.ip_forward", "1")])
        self.assertEqual(host.files[SYSCTL_CONF], "net.ipv4.ip_forward = 1\n")
        self.assertEqual(_states(statuses), [("sysctl:net.ipv4.ip_forward", READY)])

    def test_other_lines_are_kept_and_a_present_line_is_not_rewritten(self) -> None:
        host = FakeHost({SYSCTL_CONF: "# ours\nnet.ipv4.ip_forward = 1\nvm.swappiness = 10\n"})
        _apply(host, g.DepSysctl(kind="dep.sysctl", key="net.ipv4.ip_forward", value="1"))
        self.assertEqual(host.writes, [])
        _apply(host, g.DepSysctl(kind="dep.sysctl", key="net.ipv4.ip_forward", value="0"))
        self.assertEqual(
            host.files[SYSCTL_CONF], "# ours\nvm.swappiness = 10\nnet.ipv4.ip_forward = 0\n"
        )


if __name__ == "__main__":
    unittest.main()
