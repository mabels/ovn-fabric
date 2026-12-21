"""Extract a tunnel node's secrets from its running docker container.

    fabric secrets zerotier <container>
    fabric secrets tailscale <container>
    fabric secrets netbird <container>

The JSON on stdout is a SiteSecrets fragment (`{<kind>: {...}}`, see
src/secret-types.ts): the same fields `topology.cluster-tenants.secrets.ts`
puts under `zerotier`, `tailscale` and `netbird`, ready to paste into
`prodSecrets()` or `testSecrets()`.

- zerotier: networkId (devicemap, else ZT_NETWORK_ID) + identity.public /
  identity.secret from /var/lib/zerotier-one.
- tailscale: loginServer + hostname (`tailscale debug prefs`), authKey
  (the seeded authkey file, when present) and state (tailscaled.state) from
  /var/lib/tailscale. The state is the node identity; authKey is what the
  node was enrolled with (for tests, which enroll fresh).
- netbird: managementUrl + hostname (`netbird status --json` fqdn) + state
  (default.json) from /var/lib/netbird. The setup key is not recoverable;
  the profile is the node identity.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import Sequence
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

_KINDS = ("zerotier", "tailscale", "netbird")
_CONTAINER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")

_ZT_DIR = "/var/lib/zerotier-one"
_TS_DIR = "/var/lib/tailscale"
_NB_DIR = "/var/lib/netbird"


class SecretsError(ValueError):
    """The container could not be read, or what it holds is not as expected."""


class DockerExec(Protocol):
    """Run a command inside a running container: (ok, stdout or error)."""

    async def exec(self, container: str, argv: Sequence[str]) -> tuple[bool, str]: ...


class SystemDockerExec:
    """`docker exec` on the host's docker CLI."""

    async def exec(self, container: str, argv: Sequence[str]) -> tuple[bool, str]:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "exec",
            container,
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode == 0:
            return True, out.decode(errors="replace")
        return False, err.decode(errors="replace") or out.decode(errors="replace")


async def _read(docker: DockerExec, container: str, path: str) -> str:
    ok, out = await docker.exec(container, ["cat", path])
    if not ok:
        raise SecretsError(f"{container}: cannot read {path}: {out.strip()}")
    return out


async def _run(docker: DockerExec, container: str, argv: Sequence[str]) -> str:
    ok, out = await docker.exec(container, argv)
    if not ok:
        raise SecretsError(f"{container}: {' '.join(argv)} failed: {out.strip()}")
    return out


def _zerotier_network_id(raw: str, env_id: str) -> str:
    for line in raw.splitlines():
        network_id, sep, _iface = line.partition("=")
        if sep and network_id.strip():
            return network_id.strip()
    if env_id.strip():
        return env_id.strip()
    raise SecretsError("zerotier: no network id in devicemap or ZT_NETWORK_ID")


async def _zerotier(docker: DockerExec, container: str) -> dict[str, Any]:
    public = (await _read(docker, container, f"{_ZT_DIR}/identity.public")).strip()
    secret = (await _read(docker, container, f"{_ZT_DIR}/identity.secret")).strip()
    if not public or not secret:
        raise SecretsError(f"{container}: empty ZeroTier identity")
    devicemap = await _read(docker, container, f"{_ZT_DIR}/devicemap")
    env_id = ""
    ok, out = await docker.exec(container, ["printenv", "ZT_NETWORK_ID"])
    if ok:
        env_id = out
    network_id = _zerotier_network_id(devicemap, env_id)
    return {
        "zerotier": {
            "networkId": network_id,
            "identity": {"public": public, "secret": secret},
        }
    }


def _tailscale_prefs(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SecretsError(f"tailscale debug prefs is not JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SecretsError("tailscale debug prefs is not a JSON object")
    return parsed


async def _tailscale(docker: DockerExec, container: str) -> dict[str, Any]:
    state = await _read(docker, container, f"{_TS_DIR}/tailscaled.state")
    prefs = _tailscale_prefs(await _run(docker, container, ["tailscale", "debug", "prefs"]))
    login_server = prefs.get("ControlURL")
    if not isinstance(login_server, str) or not login_server:
        raise SecretsError(f"{container}: tailscale prefs have no ControlURL")
    out: dict[str, Any] = {"loginServer": login_server}
    hostname = prefs.get("Hostname")
    if isinstance(hostname, str) and hostname:
        out["hostname"] = hostname
    ok, auth_key = await docker.exec(container, ["cat", f"{_TS_DIR}/authkey"])
    if ok and auth_key.strip():
        out["authKey"] = auth_key.strip()
    out["state"] = state
    return {"tailscale": out}


def _netbird_management_url(value: object) -> str:
    if isinstance(value, dict):
        scheme = value.get("Scheme") or "https"
        host = value.get("Host") or ""
        path = value.get("Path") or ""
        raw = f"{scheme}://{host}{path}"
    elif isinstance(value, str):
        raw = value
    else:
        raise SecretsError("netbird default.json has no ManagementURL")
    parts = urlsplit(raw)
    if not parts.scheme or not parts.hostname:
        raise SecretsError(f"netbird: bad ManagementURL {raw!r}")
    host = parts.hostname
    default_port = 443 if parts.scheme == "https" else 80 if parts.scheme == "http" else None
    if parts.port is not None and parts.port != default_port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path.rstrip("/"), parts.query, ""))


def _netbird_hostname(raw: str, fallback: str) -> str:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SecretsError(f"netbird status --json is not JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SecretsError("netbird status --json is not a JSON object")
    fqdn = parsed.get("fqdn")
    if isinstance(fqdn, str) and fqdn:
        suffix = ".netbird.selfhosted"
        return fqdn[: -len(suffix)] if fqdn.endswith(suffix) else fqdn.split(".", 1)[0]
    if fallback:
        return fallback
    raise SecretsError("netbird: no fqdn in status --json")


async def _netbird(docker: DockerExec, container: str) -> dict[str, Any]:
    state = await _read(docker, container, f"{_NB_DIR}/default.json")
    try:
        profile = json.loads(state)
    except json.JSONDecodeError as exc:
        raise SecretsError(f"{container}: default.json is not JSON: {exc}") from exc
    if not isinstance(profile, dict):
        raise SecretsError(f"{container}: default.json is not a JSON object")
    management_url = _netbird_management_url(profile.get("ManagementURL"))
    raw_name = profile.get("Name")
    fallback = raw_name if isinstance(raw_name, str) else ""
    status = await _run(docker, container, ["netbird", "status", "--json"])
    hostname = _netbird_hostname(status, fallback)
    return {
        "netbird": {
            "managementUrl": management_url,
            "hostname": hostname,
            "state": state,
        }
    }


_EXTRACTORS = {
    "zerotier": _zerotier,
    "tailscale": _tailscale,
    "netbird": _netbird,
}


async def extract(kind: str, container: str, docker: DockerExec | None = None) -> dict[str, Any]:
    """The SiteSecrets fragment of `kind` from the running `container`."""
    if kind not in _EXTRACTORS:
        raise SecretsError(f"unknown kind {kind!r} (one of {', '.join(_KINDS)})")
    if not _CONTAINER.match(container):
        raise SecretsError(f"not a container name or id: {container!r}")
    return await _EXTRACTORS[kind](docker if docker is not None else SystemDockerExec(), container)


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2 or args[0] not in _KINDS:
        print("usage: fabric secrets zerotier|tailscale|netbird CONTAINER", file=sys.stderr)
        return 2
    kind, container = args
    try:
        data = asyncio.run(extract(kind, container))
    except SecretsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(data, indent=2))
    return 0
