# ADR 0017: Single-VM IR sandbox via cloud-init

Status: draft (2026-12-24). Recorded as a design direction for future work;
nothing is implemented yet.

## Context

Testing a real site topology before deploying it to the live gateway is hard for
two opposing reasons:

- Altering a production topology to fit a shared test network (different IPs,
  different VLAN IDs, different interface names) introduces drift between what
  was tested and what actually ships — bugs in addressing, WAN DHCP/SLAAC,
  NAT/MASQ, or interface moves only show up on the live router, where a broken
  deploy also cuts off internet access.
- Maintaining a separate multi-VM test harness per site (`ec2-pair`, local QEMU
  pairs) works well for OS/distro matrix CI, but does not give a quick way to
  boot **any** real site's unmodified configuration, log into a client segment,
  and verify it interactively — or rehearse an upgrade from a previous IR.

One real-world constraint stays unavoidable: external VPNs (ZeroTier, Tailscale,
NetBird, WireGuard) cannot join production meshes with production identities
from a test machine. Swapping only VPN identities/secrets via
`--runtime ctx=test` keeps 100% of the network graph — real IPs, real VLANs,
real interface names, real routing domains, NAT/MASQ rules, and tunnel routes —
identical to production.

Meanwhile, the IR JSON (`src/protocol.ts`) already carries almost every fact
needed to synthesize the outside world around a single-host router: its external
NICs and VLAN IDs, every WAN's addressing mode and static gateway, and every
client-facing segment's subnet, gateway, and RA settings.

## Proposal

### 1. One self-contained VM generated from the IR

Add a sandbox generator (e.g. `fabric sim cloudinit <ir.json>`) that builds on
`fabric/cloudinit.py` (`fabric ir-apply cloudinit`) to emit a single cloud-init
user-data document for a fresh VM (Proxmox, QEMU, EC2, etc.).

On first boot the VM:

1. Sets the guest hostname and renames its management NIC to match the IR's
   `infra.host` (`key.host` and `reconcile.hostInterfaces`), keeping SSH and
   package/image pulls on the management NIC.
2. Wires up the simulated outside world (fake ISPs + fake client segments) in
   isolated namespaces before `ovn-fabric` runs.
3. Installs the bundled `fabric.pex` and converges the bundled IR
   (`fabric ir-apply run`), leaving the user ready to SSH in and test.

### 2. Hidden namespaces (`unshare --net`) so `ovn-fabric` stays unmodified

Simulated ISP and client namespaces MUST NOT be mounted under `/var/run/netns`:

- `raw_reconciler/collect.py` enumerates `/var/run/netns` (`ip netns list`) and
  Docker containers. Unnamed namespaces held by a lightweight supervisor process
  (`unshare --net`, entered via `nsenter -t <pid> -n`) are invisible to
  `raw_reconciler` and `fabric/cleanup.py`.
- As a result, the production topology requires **zero** `reconcile.netns`
  changes to coexist with the simulator.
- On the root-netns side, each simulated wire is a `veth` whose peer lives in an
  external unnamed namespace — kernel-identical to how Proxmox LXC presents
  dedicated NICs (`o200`, `o19`).

A small CLI helper dropped on the VM (e.g. `/usr/local/bin/sim`) wraps `nsenter`
for interactive inspection:

```sh
sim list                              # fake ISPs, client segments, IPs, PIDs
sim exec internal-cable-lan bash      # enter a user segment to ping/curl/dig
sim exec isp-wan tcpdump -ni sim-o200 # observe NATted packets arriving at ISP
sim link isp-wan down                 # test multi-WAN failover
```

### 3. Deriving the simulated world from the IR

No separate per-site simulator config is required; everything is read from the
IR (`src/protocol.ts`) for a selected host:

| IR source                                                                      | What the sandbox creates                                                                                                                                                                                                                                                                                                                  |
| ------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `infra.host`                                                                   | Hostname + management NIC name matching `reconcile.hostInterfaces`                                                                                                                                                                                                                                                                        |
| `ovn.ls.interfaces`, `bridge.ports`, `kernel.router` (`side="right"`) `ifaces` | Root-netns `veth` per dedicated `physical` NIC (`o200`, `o19`), or one trunk `veth` (`ovnkern`) into a hidden world bridge with per-VLAN sub-interfaces                                                                                                                                                                                   |
| `kernel.router` (`side="right"`, non-VPN)                                      | One hidden `sim-isp-<name>` namespace per WAN wire (or per shared WAN `bridge`): static gateway IP from `routes[].via` + `ip.net`, `dnsmasq` when `apps` has `dhcp-client`, `radvd` when `supervised` / SLAAC, plus a well-known loopback probe target (e.g. `198.51.100.1` / `2001:db8:ffff::1`) and optional NAT out the management NIC |
| `ovn.ls` (externally bound) + matching `ovn.lrp` + `ip.net`                    | One hidden `sim-client-<segment>` namespace per client segment: static unused IPv4 from `ip.net.ipv4` with default route via the LRP gateway; IPv6 left to real SLAAC (`accept_ra=2`) when `ovn.lrp.ipv6RaConfigs` is set, else static from `ip.net.ipv6`                                                                                 |

For pure dynamic WANs (DHCP/SLAAC with no static `ip.net`), the sandbox assigns
a deterministic ISP subnet per WAN (e.g. `100.64.<n>.0/24` and
`2001:db8:<n>::/64`) so DHCP/RA acquisition is exercised end-to-end without the
topology hardcoding ISP prefixes.

### 4. VPNs and dirty-host / upgrade rehearsal

- **VPNs:** Production topologies already separate secrets by context
  (`--runtime ctx=test`, `examples/topology.cluster-tenants.ts`). Swapping only
  VPN identities/endpoints leaves all routes and addresses unchanged. When
  `sim-isp` NAT out the management NIC is enabled (opt-in), test VPNs can join a
  test mesh; when disabled (default), nothing can leak onto live VPNs.
- **WireGuard (optional extension):** Passing a test peer's private key to the
  sandbox could also spin up a local `sim-wg-<name>` peer inside `sim-isp` for
  fully offline end-to-end tunnel tests.
- **Upgrade & coexistence rehearsal:** Because the VM runs the real
  `ovn-fabric.service` and full systemd, the same VM can test:
  - deploying an older IR first, then running `fabric ir-apply run` with a new
    IR (exercising `release before claim`, `replace what differs`, and cleanup);
  - rebooting the VM to verify `ovn-fabric.service` boot replay;
  - optionally seeding synthetic foreign state (e.g. `cni0`, a `cni-*` netns,
    `KUBE-*` iptables rules, or a stale OVS bridge holding a WAN NIC) before
    apply.

## Limits and non-goals

- **Single-chassis only:** OVS (`ovs-vswitchd` / `br-int`) is kernel-global, so
  one VM represents one OVN chassis. Multi-chassis Geneve clusters still need
  one VM per chassis (as in `scripts/ec2-pair/`).
- **Hardware datapath quirks:** Native/zero-copy `AF_XDP` requires real NIC
  drivers (`veth` supports only `skb`/generic mode). Physical switch VLAN
  offloading, real modem DHCP quirks, and NIC firmware issues are out of scope.
- **Pure L2 segments without an `ovn.lrp` / `ip.net`:** The sandbox can attach a
  client namespace to the wire, but cannot synthesize client IPs for it.
- **Live production VPN meshes:** Never joined with production identities; the
  sandbox isolates egress by default unless management NAT is explicitly
  enabled.

## Open questions

- **Where the generator lives:** A subcommand under `fabric`
  (`fabric sim
  cloudinit`) working purely from `ir.json` vs. a TS CLI command
  under `src/` that can also invoke `generate-ir` + bundle `fabric.pex` in one
  step.
- **Management NAT default:** Whether `sim-isp-*` should be completely offline
  by default (only answering local test targets + DNS) with an explicit
  `--internet-nat` flag, or allow outbound NAT while blocking prod VPN ports.
- **Built-in smoke verifier (`sim verify`):** Whether to also derive an
  automated pass/fail check script from the IR (gateway pings, SLAAC check, WAN
  masquerade check, cross-tenant isolation, CoreDNS lookup) alongside
  interactive `sim exec`.
- **Target hypervisors:** Whether cloud-init output should pair with thin
  launchers for Proxmox (`scripts/proxmox-fedora-vm.sh`) and local QEMU
  (`scripts/local-qemu-test.sh`).
