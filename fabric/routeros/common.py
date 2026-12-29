"""What both RouterOS mappings share: string quoting and reading the IR."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any, cast

from protocol import generated as pt
from protocol.hydrate import hydrate_nodes


def tok(value: str) -> str:
    """A RouterOS CLI token, quoted only when it needs it."""
    return value if re.fullmatch(r"[A-Za-z0-9_.:@+\-/]+", value) else quote(value)


def quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$") + '"'


def cmt(text: str) -> str:
    return f"comment={quote(text)}"


def ident(value: str) -> str:
    out = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip()).strip("-")
    return out if out else "x"


def iface_map(pairs: Sequence[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in pairs:
        at = pair.find("=")
        if at <= 0:
            raise ValueError(f"--iface {pair!r}: expected FROM=TO")
        out[pair[:at]] = pair[at + 1 :]
    return out


def nodes_from_json(text: str) -> list[pt.Model]:
    raw: Any = json.loads(text)
    if isinstance(raw, dict):
        collection = raw.get("collection")
        if not isinstance(collection, list):
            raise ValueError("IR JSON must have a 'collection' list")
        raw_nodes = cast(list[Mapping[str, object]], collection)
    elif isinstance(raw, list):
        raw_nodes = cast(list[Mapping[str, object]], raw)
    else:
        raise ValueError("expected an IrCollection object or a list of IR nodes")
    return hydrate_nodes(raw_nodes)


# /file add refuses longer contents.
FILE_LIMIT = 61439
_SCRIPT_ESCAPES = {
    "\\": "\\\\",
    '"': '\\"',
    "$": "\\$",
    "?": "\\?",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}


def quote_text(value: str) -> str:
    """A quoted RouterOS string that may span lines: control and non-ASCII
    bytes are escaped, so the command stays on one line."""
    out: list[str] = []
    for char in value:
        if char in _SCRIPT_ESCAPES:
            out.append(_SCRIPT_ESCAPES[char])
        elif " " <= char <= "~":
            out.append(char)
        else:
            out.extend(f"\\{byte:02X}" for byte in char.encode())
    return '"' + "".join(out) + '"'


def container_cmd(cmd: Sequence[str]) -> str | None:
    """`cmd` as RouterOS splits it: several items at commas, a single one at
    spaces (single quotes keep it whole). None: it cannot be written."""
    if any("," in item or '"' in item for item in cmd):
        return None
    if len(cmd) == 1 and " " in cmd[0]:
        return None if "'" in cmd[0] else f"'{cmd[0]}'"
    return ",".join(cmd)
