# runtime — the event runtime (ADR 0007): messages, peers, transports,
# services. Its own message parts are runtime/schema/ -> runtime/generated.py.
# It never imports application code (fabric, deployer, ladops, protocol).

from . import build_info

# The package release version (deno.json/package.json, patched from the git
# tag in CI and embedded at PEX build time); 0.0.0 in a source checkout.
__version__ = build_info.RELEASE or "0.0.0"

# The wire protocol's version, answered by VersionReq. Bumped on an
# incompatible change of the message format.
PROTOCOL = 1
