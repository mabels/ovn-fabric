"""VersionReq → VersionRes: the runtime's and the wire protocol's version."""

from __future__ import annotations

from runtime import PROTOCOL, __version__, build_info
from runtime.message import BodySpec, register_bodies
from runtime.peer import Call
from runtime.service import Service

from .. import generated as g
from ..runtime_store import own_hash

BODIES = {
    "VersionReq": BodySpec(g.VersionReq, "request"),
    "VersionRes": BodySpec(g.VersionRes, "response"),
}
register_bodies(BODIES)  # clients decode these too


async def version(call: Call) -> object:
    await call.log("info", f"version requested by {call.msg.header.source}")
    commit = build_info.COMMIT or None
    return g.VersionRes(
        kind="VersionRes",
        runtime=__version__,
        protocol=PROTOCOL,
        hash=own_hash(),
        commit=commit,
        dirty=build_info.DIRTY if commit else None,
    )


def service() -> Service:
    return Service(name="version", bodies=BODIES, handlers={"VersionReq": version})
