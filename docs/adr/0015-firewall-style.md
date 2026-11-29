# ADR 0015: The firewall dependency and its style

Status: accepted (2026-11-26), partly built. Decided with Meno: the abstract
dependency `iptables` is renamed `firewall`, and `nftables` is no abstract name
of its own; how ovn-fabric writes its rules is configurable per host, as the
entry `dep.firewall.style` with `iptables-legacy`, `iptables-nft` or `nft` — the
same mechanism as docker's config (ADR 0014). Security groups use only what
every style can express; the runtime has two writers and two readers, one per
syntax. Each distro has a default style, injected as a distro entry; Rocky's is
`nft`.

Built (2026-11-26): the rename, the entry, the packages per distro and style,
all three styles — writers, readers, cleanup — and run checking every rule in
each (learned masq, verified predictions), the distro default: Rocky writes
`nft`, the others `iptables-nft`. `iptables-legacy` is refused on Rocky, which
has no package for it.

## Context

ovn-fabric writes its rules (a security group's filter, default and masq rules,
a wireguard app's masq) with `iptables`/`ip6tables`
(`fabric/primitives/net.py`); the live RawIR reads them back as `iptables.rule`
from `nft -j list ruleset` (`ladops/iptables.py`, `raw_reconciler/collect.py`).

On every supported distro that `iptables` is already iptables-nft: its rules are
nf_tables rules, but a target or match without a native translation goes through
the xtables compatibility layer (`nft_compat` + `xt_*` modules). Rocky 10 moved
that layer into `kernel-modules-extra`, which its cloud images do not install:
the EC2 smoke test fails on `iptables -t nat -A POSTROUTING … -j MASQUERADE`
("Extension MASQUERADE revision 0 not supported"), as docker failed on
`xt_addrtype` before.

One style cannot fit every host. A host that also runs Kubernetes (kube-proxy in
iptables mode), docker on its iptables backend, or a firewall someone manages
with iptables-legacy has its own rules in the same hooks; rules written through
a different backend into the same network namespace are evaluated side by side,
cannot see each other, and their order is not ours to decide. The host's owner
knows which style lives there; the topology says it.

## Decision

### 1. An entry of the firewall dependency

```ts
interface DepFirewallStyle {
  kind: "dep.firewall.style";
  style: "iptables-legacy" | "iptables-nft" | "nft";
}

net.sshHost({
  …,
  dependencyOverrides: { firewall: [{ kind: "dep.firewall.style", style: "iptables-nft" }] },
});
```

Like docker's kinds it is scoped: only under `firewall` (the TS type for the
known names, `hostos._check_scopes` at runtime). The name says what the
dependency is for, not which tool writes it: a host on `nft` needs no iptables.

`firewall` is a core dependency of every host (`fabric/deps.py` `CORE_DEPS`):
the live RawIR collector reads every host's rules with `nft`, so each style's
packages include `nftables`. `nftables` is a package, not an abstract name.

### 2. Security groups use what every style can express

A security group's vocabulary — filter by direction, source/destination prefix,
protocol and port ranges with allow/deny/reject; a default per direction; accept
the replies of what was accepted; masquerade out of a device — is plain in both
iptables and nft. A feature goes into security groups only when both syntaxes
can express it. What only one backend has (nft sets and maps, one `inet` rule
for both families, atomic replace of a rule set) is an optimisation a writer may
use, never a meaning a topology may depend on.

### 3. Two syntaxes, the style picks syntax and program

The style is two choices: the syntax rules are written in, and the program that
takes them. `iptables-legacy` and `iptables-nft` share the syntax; only the
program differs.

| style             | syntax   | program                                | packages (`FIREWALL_DEPS`)                                       |
| ----------------- | -------- | -------------------------------------- | ---------------------------------------------------------------- |
| `iptables-legacy` | iptables | `iptables-legacy` / `ip6tables-legacy` | Debian/Ubuntu `iptables`, Fedora `iptables-legacy`; not on Rocky |
| `iptables-nft`    | iptables | `iptables` / `ip6tables`               | `iptables`(`-nft`); Rocky + `kernel-modules-extra`               |
| `nft`             | nft      | `nft`                                  | `nftables` (native NAT is in `kernel-modules-core`)              |

Every row also carries `nftables` (§1).

- **Writers** (`fabric/emit/firewall.py`, a style-keyed table `WRITERS`): the
  iptables writer builds the `FirewallRule`s (`FilterRule`, `MasqRule`, …); the
  nft writer the same rules as `NftFilterRule`, `NftMasqRule`, `NftDefaultRule`
  and `NftStatefulAccept` (`fabric/primitives/net.py`) — own classes, since the
  learned footprints are keyed by class. They go into a table of our own per
  family and netns, `ip ovn_fabric` and `ip6 ovn_fabric` (per family as
  iptables' programs are, so the collector and cleanup read them as they read
  iptables-nft's), with base chains `input`, `forward`, `output` (filter,
  priority filter) and `postrouting` (nat, priority srcnat), policy accept.
  Create adds table and chain (`nft add` leaves existing ones alone) and appends
  the rules; delete looks each rule's handle up by its comment.
- **The comment** every nft rule carries (`nft_comment`: its step's key and
  index) is how a delete finds the rule's handle; in RawIR it is a volatile
  field, never part of an id.
- **One reader**: `nft -j list ruleset` (`ladops/iptables.py`) reads
  iptables-nft's rules and ours alike, into the fields `src`, `dst`, `srcNot`,
  `dstNot`, `iif`, `oif`, `iifNot`, `oifNot`, `proto`, `sport`, `dport` (`22`,
  `8000-8100`), `ctstate` and `xt` (an xtables match whose inside nft's JSON
  does not show: iptables-nft's `-m conntrack`) — not guessed. A rule is named
  by what it matches and does. Captured rulesets of each style are the reader's
  tests (`ladops/testdata`).
- **iptables-legacy's reader**: nft cannot see legacy rules, so the collector
  also reads `iptables-legacy-save` / `ip6tables-legacy-save` into the same
  fields (`parse_legacy_save`) — only where a netns has legacy tables
  (`/proc/net/ip_tables_names`; read, since `/proc` files say size 0), so a host
  that writes nft never gets the legacy modules loaded by reading. A legacy rule
  has no nft handle: it keeps the arguments it was saved with (`legacyArgs`,
  volatile) and cleanup deletes it by them (`-D chain …`). The writer is the
  iptables one with the `iptables-legacy` programs (`Legacy*` classes,
  `programs`).
- **Planning** gets the host's resolved style: the runtime resolves the host
  (`resolve_host_os`) before it plans, and the default depends on the distro it
  discovers, so the IR alone cannot decide it. Create, delete, run and the
  background job use the same style.
- **Predicted, verified on a real system** (`fabric/rawir_predicted.py`). The
  masq rules are learned (ADR 0008) like every primitive; the filter, default
  and stateful rules are predicted from their fields, because a filter rule is
  the cross product of its sources, destinations and ports and its family,
  direction, action and protocol are choices — a shape per combination, where
  primate learns one footprint per shape. primate verifies each prediction
  instead of learning it: its samples (`primate/samples.py`, one per shape that
  reads back differently) are applied, and what the collector reads must be the
  prediction, but for the rule's place (`handle`, `nftHandle`), and the delete
  must undo it — a wrong one fails `learn` (it caught the legacy reader's
  `test -s` on a `/proc` file). Verified 2026-11-26 on Ubuntu 26.04 (all three
  styles, 26 samples) and Rocky 10 (nft). The masq rules are learned, but
  iptables-legacy's, which is predicted (nft sees nothing to learn it from).
- **Excluded sources in iptables** get a chain of the rule's own
  (`ovnf-<hash>`): iptables takes one source per rule
  (`-s 10.0.0.0/8 ! -s
  10.9.0.0/16`: "multiple --source options not allowed"),
  so the rule's lines jump there, the excluded sources `RETURN` to the next
  rule, the rest gets the action. nft writes `ip saddr != a ip saddr != b` into
  the rule itself.

What stays different and is not hidden:

- **Ownership.** In iptables our rules sit in the shared built-in chains next to
  everyone else's and are recognised by content, as today. In nft they are our
  table; cleaning up everything is deleting it.
- **Other tools' tables are never ours** (`raw_reconciler/owners.py`): a rule is
  ovn-fabric's only in the iptables tables, `ovn_fabric` or wg-quick's; every
  other nft table (firewalld's, kube-proxy's) is the host's, docker's nftables
  backend (`docker-bridges`) docker's. Found 2026-11-26: a run removed
  docker-bridges' jumps on Rocky as leftovers, and containers lost their
  network.
- **Order next to foreign rules.** In iptables ours are interleaved with foreign
  rules in the same chain; in nft our base chains run as their own hook at a
  priority we choose — the answer to the Kubernetes case.

### 4. The default is the distro's, injected as an entry

`fabric/hostos.py` `DISTRO_FIREWALL_STYLE` names each distro's style;
`_distro_entries` adds it as a `dep.firewall.style` entry under `firewall`, the
same way docker's Rocky config is a distro entry. `_merge` puts the IR's entries
first and `_dedupe` keeps one style per host, so an IR entry replaces the
distro's and without one the distro's stays. `DEFAULT_FIREWALL_STYLE`
(`iptables-nft`) is only the fallback for a distro missing from the table.

Rocky's default is `nft`: its kernel needs no xtables layer for that — an image
rolled back to an older kernel than the repository's keeps working, where
iptables-nft needs `kernel-modules-extra` for the running kernel, which the
repository may no longer have (seen 2026-11-26: the 10.2 image's kernel against
the 10.3 repository). A table of our own makes ownership "our table". The other
distros stay on `iptables-nft`.

`fabric/hostos.py` refuses a style the writers do not implement yet
(`BUILT_FIREWALL_STYLES`) or the distro has no packages for, before anything is
installed.

## Consequences

- A host with Kubernetes or another iptables user is told to stay on that user's
  style instead of being mixed into it.
- Two writers and two readers, one node kind; a security-group feature costs
  both syntaxes.
- Switching a host's style is a delete with the old style and a create with the
  new one: the runtime does not translate rules between backends.

## Open questions

- `iptables-legacy` on Rocky 10 / RHEL 10 is not in BaseOS (EPEL at best):
  refused there for now; a repository entry could add it.
- An excluded-source chain (`ovnf-<hash>`) is not a RawIR node: a leftover
  rule's cleanup deletes its rules, the empty chain stays.
- An unpinned `kernel-modules-extra` is the repository's newest: when the
  image's kernel is older, dnf installs the modules for (and with) the newer
  kernel, and the running one only has them after a reboot.
- Which rules live in the host's own namespace (where Kubernetes and docker are)
  versus a router's netns, where only ours are — the conflict zone is the first.
- The nft base chains' priority relative to docker's and kube-proxy's.
