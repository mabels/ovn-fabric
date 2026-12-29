"""An IR as a RouterOS (MikroTik) script: `fabric routeros` (flat.py)."""

from .common import iface_map, nodes_from_json
from .flat import project

__all__ = ["iface_map", "nodes_from_json", "project"]
