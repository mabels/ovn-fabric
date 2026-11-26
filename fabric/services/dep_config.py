"""A dependency's pre phase (ADR 0014 §3): what it needs configured before
its packages are installed — a sysctl, docker's daemon.json keys and
mirrors, a mirror's credentials.

The entries come with the abstract dependency (`AbstractDepSpec.config`,
resolved by fabric/hostos.py from the distro and the IR). Each kind has its
step in STEPS; a step gets all entries of its kinds at once, so docker's
entries make one change to daemon.json.

Every step checks first and writes only what is missing, merging into the
host's files: daemon.json, config.json and sysctl.d are the host's, other
users configure them too — keys we do not name stay as they are. There is
no state of our own: the check is the file itself.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from runtime import command
from runtime.command import Report

from .. import generated as g

log = logging.getLogger("fabric.dep_config")

DAEMON_JSON = "/etc/docker/daemon.json"
CLIENT_CONFIG_JSON = "/root/.docker/config.json"
SYSCTL_CONF = "/etc/sysctl.d/90-ovn-fabric.conf"

# The names docker.io goes by; daemon.json's `registry-mirrors` mirrors it
# and no other registry.
DOCKER_HUB = frozenset({"docker.io", "index.docker.io", "registry-1.docker.io"})

Log = Callable[[str, str], Awaitable[None]]
ConfigEntry = g.DepSysctl | g.DepDockerDaemon | g.DepDockerMirror
JsonObject = dict[str, Any]

READY = g.SystemDepState.ready
FAILED = g.SystemDepState.failed


class ConfigHost(Protocol):
    """What the steps do to the host."""

    def read(self, path: str) -> str | None:
        """The file's text; None when it does not exist."""

    def write(self, path: str, text: str, mode: int) -> None:
        """The file replaced atomically, its directory made."""

    async def sysctl(self, key: str, value: str, report: Report) -> tuple[bool, str]: ...

    async def active(self, unit: str, report: Report) -> bool: ...

    async def restart(self, unit: str, report: Report) -> tuple[bool, str]: ...


class SystemHost:
    """The real host."""

    def read(self, path: str) -> str | None:
        try:
            return Path(path).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    def write(self, path: str, text: str, mode: int) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.ovn-fabric.tmp")
        tmp.unlink(missing_ok=True)
        # Created with its mode: config.json's credentials are never readable
        # by others, not even until a chmod.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, mode)  # the umask may have taken bits away
        os.replace(tmp, target)

    async def sysctl(self, key: str, value: str, report: Report) -> tuple[bool, str]:
        return await command.run(["sysctl", "-w", f"{key}={value}"], log=log, report=report)

    async def active(self, unit: str, report: Report) -> bool:
        ok, _ = await command.run(
            ["systemctl", "is-active", "--quiet", unit], log=log, level="debug", report=report
        )
        return ok

    async def restart(self, unit: str, report: Report) -> tuple[bool, str]:
        return await command.run(["systemctl", "restart", unit], log=log, report=report)


class ConfigStep(Protocol):
    async def apply(
        self, entries: Sequence[ConfigEntry], host: ConfigHost, say: Log, report: Report
    ) -> list[g.DepStatus]: ...


def _status(dep: str, ok: bool, message: str) -> g.DepStatus:
    return g.DepStatus(dep=dep, state=READY if ok else FAILED, message=message)


def _same(have: object, want: object) -> bool:
    """JSON equality that keeps true and 1 apart."""
    return type(have) is type(want) and have == want


def _load(host: ConfigHost, path: str) -> tuple[JsonObject | None, str]:
    """The file as a JSON object ({} when missing), or None and why not —
    a file we cannot read is never overwritten."""
    text = host.read(path)
    if text is None or not text.strip():
        return {}, ""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return None, f"{path} is not JSON ({exc}): left as it is"
    if not isinstance(data, dict):
        return None, f"{path} is not a JSON object: left as it is"
    return data, ""


def _number(value: object) -> object:
    """A whole number as an int: the wire's JSON numbers arrive as float
    (6.0), daemon.json holds 6 — else the check never matches."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _dump(data: JsonObject) -> str:
    return json.dumps(data, indent=2) + "\n"


# ── docker: daemon.json (ADR 0014 §4) and config.json (§5) ─────────────────


class DockerDaemonStep:
    """All docker entries of a dependency: one daemon.json merge, then the
    mirrors' credentials; docker restarted when it runs and the daemon
    file changed."""

    async def apply(
        self, entries: Sequence[ConfigEntry], host: ConfigHost, say: Log, report: Report
    ) -> list[g.DepStatus]:
        mirrors = [e for e in entries if isinstance(e, g.DepDockerMirror)]
        other = [e.registry for e in mirrors if e.registry not in DOCKER_HUB]
        if other:
            return [
                _status(
                    "daemon.json",
                    False,
                    f"daemon.json mirrors docker.io only, not {', '.join(sorted(set(other)))}",
                )
            ]
        wanted: JsonObject = {}
        for entry in entries:
            if isinstance(entry, g.DepDockerDaemon):
                for key, value in entry.settings.items():
                    wanted.setdefault(key, _number(value))  # the first (the IR's) wins
        if mirrors:
            wanted["registry-mirrors"] = list(dict.fromkeys(m.mirror for m in mirrors))
        statuses = [await self._daemon(wanted, host, say, report)] if wanted else []
        for mirror in mirrors:
            if mirror.auth is not None:
                statuses.append(await self._auth(mirror.mirror, mirror.auth, host, say))
        return statuses

    async def _daemon(
        self, wanted: JsonObject, host: ConfigHost, say: Log, report: Report
    ) -> g.DepStatus:
        current, why = _load(host, DAEMON_JSON)
        if current is None:
            return _status("daemon.json", False, why)
        merged = dict(current)
        for key, value in wanted.items():
            have = current.get(key)
            if isinstance(value, list):
                theirs = have if isinstance(have, list) else []
                merged[key] = [*value, *(item for item in theirs if item not in value)]
            else:
                if key in current and not _same(have, value):
                    await say(
                        "warn", f"daemon.json: {key} {json.dumps(have)} -> {json.dumps(value)}"
                    )
                merged[key] = value
        if all(_same(merged.get(key), current.get(key)) for key in wanted):
            return _status("daemon.json", True, "has our keys")
        host.write(DAEMON_JSON, _dump(merged), 0o644)
        await say("info", f"daemon.json: wrote {', '.join(wanted)}")
        if not await host.active("docker", report):
            return _status("daemon.json", True, "written")  # its first start reads it
        ok, out = await host.restart("docker", report)
        if not ok:
            return _status("daemon.json", False, f"written; docker restart failed: {out.strip()}")
        await say("info", "docker restarted for daemon.json")
        return _status("daemon.json", True, "written, docker restarted")

    async def _auth(
        self, mirror: str, auth: g.RegistryAuth, host: ConfigHost, say: Log
    ) -> g.DepStatus:
        registry = urlsplit(mirror).netloc or mirror
        dep = f"config.json:{registry}"
        current, why = _load(host, CLIENT_CONFIG_JSON)
        if current is None:
            return _status(dep, False, why)
        if isinstance(auth, g.RegistryAuthBasic):
            token = base64.b64encode(f"{auth.username}:{auth.password}".encode()).decode()
            entry: JsonObject = {"auth": token}
        else:
            entry = {"identitytoken": auth.token}
        auths = current.get("auths")
        auths = dict(auths) if isinstance(auths, dict) else {}
        if _same(auths.get(registry), entry):
            return _status(dep, True, "has our credentials")
        auths[registry] = entry
        host.write(CLIENT_CONFIG_JSON, _dump({**current, "auths": auths}), 0o600)
        await say("info", f"config.json: credentials for {registry}")  # never the secret
        return _status(dep, True, "written")


# ── sysctl ─────────────────────────────────────────────────────────────────


class SysctlStep:
    """Each key set now (`sysctl -w`) and at boot: its line in our
    sysctl.d file, merged with what is there."""

    async def apply(
        self, entries: Sequence[ConfigEntry], host: ConfigHost, say: Log, report: Report
    ) -> list[g.DepStatus]:
        wanted: dict[str, str] = {}
        for entry in entries:
            if isinstance(entry, g.DepSysctl):
                wanted.setdefault(entry.key, entry.value)
        lines = (host.read(SYSCTL_CONF) or "").splitlines()
        have = {
            key.strip(): value.strip()
            for key, sep, value in (line.partition("=") for line in lines)
            if sep and not key.strip().startswith("#")
        }
        statuses: list[g.DepStatus] = []
        for key, value in wanted.items():
            ok, out = await host.sysctl(key, value, report)
            statuses.append(_status(f"sysctl:{key}", ok, value if ok else out.strip()))
        if any(have.get(key) != value for key, value in wanted.items()):
            kept = [
                line
                for line in lines
                if line.partition("=")[0].strip() not in wanted or not line.partition("=")[1]
            ]
            text = "\n".join([*kept, *(f"{k} = {v}" for k, v in wanted.items())]) + "\n"
            host.write(SYSCTL_CONF, text, 0o644)
            await say("info", f"{SYSCTL_CONF}: {', '.join(wanted)}")
        return statuses


_DOCKER = DockerDaemonStep()
_SYSCTL = SysctlStep()

# Which step makes an entry kind true (ADR 0014 §3's pre phase).
STEPS: dict[str, ConfigStep] = {
    "dep.sysctl": _SYSCTL,
    "dep.docker.daemon": _DOCKER,
    "dep.docker.mirror": _DOCKER,
}


async def apply_config(
    entries: Sequence[ConfigEntry],
    host: ConfigHost,
    say: Log,
    report: Report,
    steps: dict[str, ConfigStep] = STEPS,
) -> list[g.DepStatus]:
    """Every entry made true, by its kind's step; each step once, with all
    of its entries, in the order the kinds first appear."""
    groups: dict[int, tuple[ConfigStep, list[ConfigEntry]]] = {}
    statuses: list[g.DepStatus] = []
    for entry in entries:
        step = steps.get(entry.kind)
        if step is None:
            statuses.append(_status(entry.kind, False, "no step for this kind"))
            continue
        groups.setdefault(id(step), (step, []))[1].append(entry)
    for step, grouped in groups.values():
        statuses.extend(await step.apply(grouped, host, say, report))
    return statuses
