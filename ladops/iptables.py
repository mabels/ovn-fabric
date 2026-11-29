# ladops/iptables.py — `nft -j list ruleset` -> plain rule facts.
# Read-only for now: no add_*/remove_*/replace_* here. nft rule handles
# aren't stable identity (reassigned on reload), so there's no per-row
# write operation to build against the reconciler's own canonical key —
# see docs/adr/0002-intermediate-representation.md, "Firewall /
# security-group subschema". Whatever the real write primitive turns
# out to be (whole table+chain replace, most likely) is a decision for
# the deployer to make once it's actually being built, not something to
# speculatively design into this module first.
#
# `nft -j list ruleset`, not `iptables-save`/`ip6tables-save` text: the
# real router's rules are all `-A`-style additions, but its own
# `iptables-save` output header ("v1.8.11 (nf_tables)") confirms the
# kernel backend is actually nftables — and nftables has a real,
# documented JSON schema (nft(8), JSON OUTPUT section), covering both
# ip/ip6 families in one call, unlike text `iptables-save`/`ip6tables-
# save` which need two separate invocations and have no formal grammar
# at all beyond "whatever xtables prints."

from __future__ import annotations

import json
import shlex
import shutil
from typing import Any

from . import JsonObject
from .netns import run as run_in_netns

_PAYLOAD_FIELD_TO_KEY = {"saddr": "src", "daddr": "dst", "sport": "sport", "dport": "dport"}
# A protocol matched on its own (no port): iptables-nft's `ip protocol`
# (a payload field), nft's and ip6tables' `meta l4proto`.
_META_KEY_TO_KEY = {"oifname": "oif", "iifname": "iif", "l4proto": "proto"}
# A negated match (`!=`) is a field of its own: `ip saddr != X` excludes X,
# it does not match it.
_NEGATED = {"src": "srcNot", "dst": "dstNot", "iif": "iifNot", "oif": "oifNot"}

# native nftables verdicts, for rules authored directly in nft rather
# than translated from an `iptables -j <TARGET>` call — none of the real
# rules captured use this form (every real rule is xt-wrapped
# MASQUERADE), but nft's own JSON schema documents both shapes.
_NATIVE_VERDICTS = {
    "accept",
    "drop",
    "reject",
    "masquerade",
    "snat",
    "dnat",
    "redirect",
    "continue",
    "return",
    "jump",
    "goto",
}


def _format_right(right: Any) -> str:
    if isinstance(right, dict) and "prefix" in right:
        p = right["prefix"]
        return f"{p['addr']}/{p['len']}"
    if isinstance(right, dict) and "range" in right:
        first, last = right["range"]
        return f"{first}-{last}"
    if isinstance(right, dict) and "set" in right:  # `ct state { a, b }`
        return _format_right(right["set"])
    if isinstance(right, list):  # flags (`ct state established,related`): sorted
        return ",".join(sorted(str(item) for item in right))
    return str(right)


def _field(fields: dict[str, str], key: str, op: Any, right: Any) -> None:
    value = _format_right(right)
    if op == "!=" and key in _NEGATED:
        # Every exclusion counts (`ip saddr != a ip saddr != b`), in order.
        key = _NEGATED[key]
        value = f"{fields[key]},{value}" if key in fields else value
    fields[key] = value


def _jump_target(expr: list[JsonObject]) -> str | None:
    """The chain a rule jumps (or goes) to — nft's own `jump`/`goto`
    verdict, or an iptables `-j CHAIN` translated as one."""
    for item in expr:
        for verdict in ("jump", "goto"):
            target = item.get(verdict)
            if isinstance(target, dict) and isinstance(target.get("target"), str):
                return str(target["target"])
    return None


def _parse_rule_expr(expr: list[JsonObject]) -> tuple[dict[str, str], str]:
    # A dimension with no real match present is omitted, not filled with
    # a "*" sentinel — "*" would be one more magic string a real value
    # could (in principle) collide with, and every unset field would
    # otherwise still cost a key/data slot for a constraint that isn't
    # there. Omission is the more direct way to say "no constraint."
    fields: dict[str, str] = {}
    action = "*"
    for item in expr:
        match = item.get("match")
        if match is not None:
            left = match.get("left", {})
            payload = left.get("payload")
            meta = left.get("meta")
            ct = left.get("ct")
            if isinstance(ct, dict) and ct.get("key") == "state":
                fields["ctstate"] = _format_right(match["right"])
            elif isinstance(payload, dict) and payload.get("field") == "protocol":
                fields["proto"] = _format_right(match["right"])  # `ip protocol icmp`
            elif isinstance(payload, dict):
                field = payload.get("field")
                mapped = _PAYLOAD_FIELD_TO_KEY.get(field) if isinstance(field, str) else None
                if mapped:
                    _field(fields, mapped, match.get("op"), match["right"])
                    # a sport/dport match's own "protocol" says which L4
                    # header the port field was read from (tcp/udp) —
                    # the only source of `proto` nft's JSON gives us,
                    # since these rules never match protocol directly.
                    if mapped in ("sport", "dport") and payload.get("protocol") in ("tcp", "udp"):
                        fields["proto"] = payload["protocol"]
            elif isinstance(meta, dict):
                key = meta.get("key")
                mapped = _META_KEY_TO_KEY.get(key) if isinstance(key, str) else None
                if mapped:
                    _field(fields, mapped, match.get("op"), match["right"])
            continue
        xt = item.get("xt")
        if xt is not None and xt.get("type") == "target":
            action = xt["name"]
            continue
        if xt is not None and xt.get("type") == "match":
            # An xtables match nft's JSON does not show the inside of
            # (iptables-nft's `-m conntrack`): only its name — not guessed.
            fields["xt"] = str(xt.get("name"))
            continue
        verdict_keys = _NATIVE_VERDICTS & item.keys()
        if verdict_keys:
            action = next(iter(verdict_keys)).upper()
    return fields, action


def list_rules(netns: str | None) -> list[JsonObject]:
    """Every real nat/filter/mangle rule in ip/ip6 families, in real
    application order (order is per table+chain, zero-padded — see
    reconciler/iptables/reconcile.py for why this isn't real
    fractional-indexing)."""
    out = run_in_netns(["nft", "-j", "list", "ruleset"], netns).stdout
    doc = json.loads(out)

    order_counters: dict[tuple[str, str, str], int] = {}
    rules = []
    for item in doc.get("nftables", []):
        rule = item.get("rule")
        if rule is None:
            continue
        family = rule["family"]
        if family not in ("ip", "ip6"):
            continue  # this project has no inet/bridge/netdev tables
        table = rule["table"]
        chain = rule["chain"]
        fields, action = _parse_rule_expr(rule.get("expr", []))
        target = _jump_target(rule.get("expr", []))
        counter_key = (family, table, chain)
        idx = order_counters.get(counter_key, 0)
        order_counters[counter_key] = idx + 1
        rules.append(
            {
                "family": family,
                "table": table,
                "chain": chain,
                "fields": fields,
                "action": action,
                "target": target,
                "order": f"{idx:03d}",
                "nftHandle": rule.get("handle"),
                "comment": rule.get("comment"),
            }
        )
    return rules


# -- iptables-legacy: its rules are not nf_tables, nft cannot see them ------
#
# Read from iptables-legacy-save / ip6tables-legacy-save, into the same
# rule facts as list_rules — with the rule's arguments as saved
# (`legacyArgs`): a legacy rule has no nft handle, it is deleted by them.
# Only where legacy tables exist (/proc/net/ip_tables_names, per netns):
# reading must not load the legacy modules on a host that writes nft.

_LEGACY_SAVE = (
    ("ip", "iptables-legacy-save", "/proc/net/ip_tables_names"),
    ("ip6", "ip6tables-legacy-save", "/proc/net/ip6_tables_names"),
)
# `-j` targets that are a verdict, not a chain to jump to.
_LEGACY_TARGETS = frozenset(
    {"ACCEPT", "DROP", "REJECT", "RETURN", "MASQUERADE", "SNAT", "DNAT", "REDIRECT", "MARK", "LOG"}
)
_LEGACY_OPTIONS = {
    "-s": "src",
    "-d": "dst",
    "-i": "iif",
    "-o": "oif",
    "-p": "proto",
    "--dport": "dport",
    "--sport": "sport",
}
# Match modules whose options are read; any other one is opaque (`xt`).
_LEGACY_KNOWN_MODULES = frozenset({"tcp", "udp", "icmp", "icmp6", "conntrack", "state", "comment"})


def _legacy_address(value: str) -> str:
    """As nft prints it: an address of its whole length without it."""
    if value.endswith("/32") and ":" not in value:
        return value.removesuffix("/32")
    if value.endswith("/128") and ":" in value:
        return value.removesuffix("/128")
    return value


def parse_legacy_save(text: str, family: str) -> list[JsonObject]:
    """`iptables-legacy-save` output -> rule facts (list_rules' shape)."""
    rules: list[JsonObject] = []
    table = ""
    order: dict[tuple[str, str], int] = {}
    for line in text.splitlines():
        if line.startswith("*"):
            table = line[1:].strip()
            continue
        if not line.startswith("-A "):
            continue
        words = shlex.split(line)
        chain, args = words[1], words[2:]
        fields: dict[str, str] = {}
        action, target, comment = "*", None, None
        negate = False
        index = 0
        while index < len(args):
            word = args[index]
            value = args[index + 1] if index + 1 < len(args) else ""
            if word == "!":
                negate = True
                index += 1
                continue
            if word in _LEGACY_OPTIONS:
                key = _LEGACY_OPTIONS[word]
                if key in ("src", "dst"):
                    value = _legacy_address(value)
                if key in ("dport", "sport"):
                    value = value.replace(":", "-")
                if negate and key in _NEGATED:
                    key = _NEGATED[key]
                    value = f"{fields[key]},{value}" if key in fields else value
                fields[key] = value
                index += 2
            elif word == "-m":
                if value not in _LEGACY_KNOWN_MODULES:
                    fields["xt"] = value
                index += 2
            elif word in ("--ctstate", "--state"):
                fields["ctstate"] = ",".join(sorted(value.lower().split(",")))
                index += 2
            elif word == "--comment":
                comment = value
                index += 2
            elif word in ("-j", "-g"):
                if word == "-j" and value in _LEGACY_TARGETS:
                    action = value
                else:
                    action, target = ("JUMP" if word == "-j" else "GOTO"), value
                index += 2
            else:
                index += 1  # a target's own option (--reject-with …)
            negate = False
        key_ = (table, chain)
        position = order.get(key_, 0)
        order[key_] = position + 1
        rules.append(
            {
                "family": family,
                "table": table,
                "chain": chain,
                "fields": fields,
                "action": action,
                "target": target,
                "order": f"{position:03d}",
                "nftHandle": None,
                "comment": comment,
                "legacyArgs": args,
            }
        )
    return rules


def list_legacy_rules(netns: str | None) -> list[JsonObject]:
    """Every iptables-legacy rule in `netns`, both families."""
    rules: list[JsonObject] = []
    for family, program, names in _LEGACY_SAVE:
        if shutil.which(program) is None:
            continue
        # /proc files say size 0: read, not `test -s`.
        script = f'[ -n "$(cat {names} 2>/dev/null)" ] && exec {program} || true'
        rules += parse_legacy_save(run_in_netns(["sh", "-c", script], netns).stdout, family)
    return rules
