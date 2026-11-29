---
layout: page
title: Installation
---

# Installation

ovn-fabric runs in two places:

```text
 your workstation                                  each router (central, chassis)
 ───────────────────────────────                   ──────────────────────────────────
 topology.ts + secrets                             python3 ≥ 3.11, root over ssh
 ovn-fabric CLI (npx or Deno)   ── ssh / scp ──▶   ovn-fabric.service  (the runtime, fabric.pex)
   topology → IR                                   `fabric` CLI on the host
   carries the runtime (fabric.pex)                OVS · OVN · netns · nft · WireGuard · docker
```

- **The workstation** is where you work: the topology, its secrets, the CLI.
  Nothing is installed there except the CLI itself, which comes from npm or
  JSR on demand.
- **A router** gets nothing installed by hand except its operating system,
  `python3` and your ssh key. ovn-fabric brings its runtime along (the
  package carries it) and installs everything else itself.

This page lists what both need, then walks through bringing up a router for
the first time. [Deploying](deploying.html) covers day-to-day work after
that.

## 1. Prerequisites

### The workstation

| | |
| --- | --- |
| OS | macOS, Linux or Windows 10+ |
| Runtime | **Node** (for `npx`) or **Deno 2** |
| ssh | OpenSSH client: `ssh` and `scp` (macOS, Linux and Windows 10+ ship it) |
| Network | npm/JSR on the first run of a version; then the routers over ssh |
| Python | not needed |

The topology and its secrets live here. Keep the secrets out of version
control: the examples split them into a separate file for that reason (see
`examples/topology.cluster-tenants.ts`).

### Each router

| | |
| --- | --- |
| OS | a supported distribution, below |
| Init | systemd |
| Python | `python3` **≥ 3.11** on the `PATH` |
| Access | **root** over ssh with a key, no password prompt (`ssh root@ROUTER true` must work) |
| Hostname | the name the topology gives this host, or pass `--chassis NAME` on every deploy |
| Network | the distribution's package repositories; a container registry (or a mirror) when the topology has docker workloads |
| NICs | every NIC the topology names exists under that name and is up after boot ([details](hosts.html)) |
| Management | ssh reaches the router over an interface the topology does not use, listed in `reconcile.hostInterfaces` |

Supported distributions. The ones marked *tested* run in the EC2 smoke test
on every release, on x86_64 and arm64:

| distribution | python3 | status |
| --- | --- | --- |
| Ubuntu 26.04 | 3.14 | tested |
| Debian 13 | 3.13 | tested |
| Fedora 44 | 3.14 | tested |
| Rocky Linux 10 | 3.12 | tested; OVS/OVN come from the CentOS NFV SIG repository, docker-ce from Docker's, both added by the runtime |
| Raspberry Pi OS (Debian 13 based) | 3.13 | in use, not in the smoke test; firmware packages added by the runtime |
| Rocky Linux / RHEL 9 | 3.9 | **not supported** (python too old) |

What the runtime installs, depending on what the topology uses: Open vSwitch,
OVN (host, and central on the central), iproute2, nftables/iptables,
docker, wireguard-tools, dhclient/dhcpcd and a few tools (ping, traceroute,
arp). A host's `dependencyOverrides` pins versions, points at local package
files or adds repositories; `dep.docker.mirror` sends image pulls through a
mirror (ADR 0014).

### Between the routers

- TCP 6641/6642 from every chassis to the central (OVN northbound and
  southbound)
- UDP 6081 (Geneve) between all chassis

More in [Host requirements](hosts.html#network-between-hosts).

## 2. Bootstrapping a router

### Step 0: prepare the router (once, by hand or by your provisioning)

1. Install the distribution. A cloud image or a minimal install is enough.
2. Put your public key into `/root/.ssh/authorized_keys`.
3. Set the hostname to the host's name in the topology.
4. Name the uplink NIC as the topology does, for example with a systemd
   `.link` file, and make sure it comes up at boot
   ([Host requirements](hosts.html#the-uplink-nic-must-exist-under-its-name)).
5. Keep ssh on a management interface the topology doesn't touch.

Check it from the workstation:

```sh
ssh root@ROUTER 'python3 --version; hostname; ip -br link'
```

### Step 1: the CLI on the workstation

Nothing to install with `npx`; the first run fetches the package:

```sh
npx -p @adviser/ovn-fabric ovn-fabric --help
```

Or as a permanent command through Deno:

```sh
deno install -g -A -n ovn-fabric jsr:@adviser/ovn-fabric/cli
ovn-fabric --help
```

The examples below write `ovn-fabric` for either form. Pin a version
(`@adviser/ovn-fabric@1.2.3`) to get the same runtime on every router.

### Step 2: check the topology

```sh
ovn-fabric generate topology.ts          # what it declares
ovn-fabric serve-graph topology.ts       # draw it in the browser
ovn-fabric generate-ir topology.ts > ir.json
```

Topology parameters go along as `--runtime key=val`, here and on `deploy`.

### Step 3: a dry run

```sh
ovn-fabric deploy --host root@ROUTER --topology topology.ts --dry-run
```

This already puts the runtime on the router (the dry run needs it to compare
with), and then only describes what `run` would do. It checks on the way:

- ssh works (`cannot reach root@ROUTER over ssh` otherwise);
- `python3` is new enough (`has python3 3.9; the runtime needs ≥ 3.11`);
- the topology loads, before the router is touched.

### Step 4: deploy

```sh
ovn-fabric deploy --host root@ROUTER --topology topology.ts
```

The first run installs the packages, so it takes minutes; later runs only
change what differs. Docker images are pulled or built in the background,
and `--wait-background` waits for them.

With several routers, deploy each one with the same topology; each applies
its own part. Start with the central, so the chassis find it.

### Step 5: verify

```sh
ssh root@ROUTER fabric version             # the runtime and its hash
ssh root@ROUTER fabric status              # deployed IR, last apply, background job
ssh root@ROUTER systemctl status ovn-fabric
ssh root@ROUTER ovn-sbctl show             # on the central: every chassis listed
```

After a reboot the runtime replays the deployed IR by itself.

## 3. Without ssh: cloud-init

A host can come up already deployed from one cloud-init user-data file that
carries the runtime and the IR (`fabric ir-apply cloudinit`). Today that
command lives in the Python CLI of a source checkout:

```sh
ovn-fabric generate-ir topology.ts > ir.json
python3 -m fabric ir-apply cloudinit --host ROUTER-NAME -o user-data < ir.json
```

`scripts/cloud-init-test.sh` boots such a file end to end on QEMU.

## 4. Updating and going back

- **Update:** use a newer ovn-fabric version on the workstation. The next
  `deploy` sees that the router runs another runtime and replaces it; the
  router keeps the last 10 runtimes.
- **Go back to the previous runtime:**
  `ssh root@ROUTER fabric runtime-install --ref previous`.
  `ssh root@ROUTER fabric runtime-list` shows what is stored.
- **Only the IR, never the runtime:** `deploy … --no-deploy` fails instead
  of replacing a runtime.

## 5. Removing it

1. Rewind what the topology made:
   `ovn-fabric deploy --host root@ROUTER --topology topology.ts --action delete`.
2. Remove the runtime by hand:

   ```sh
   systemctl disable --now ovn-fabric
   rm -rf /etc/systemd/system/ovn-fabric.service /usr/local/bin/fabric \
          /usr/local/lib/ovn-fabric /var/lib/ovn-fabric /var/cache/ovn-fabric
   systemctl daemon-reload
   ```

   The packages the runtime installed (OVS, OVN, docker, …) stay.

## 6. When the first deploy fails

| message | cause |
| --- | --- |
| `cannot reach root@ROUTER over ssh` | no key, wrong user, host or port: try `ssh root@ROUTER true` |
| `has no python3` / `needs ≥ 3.11` | install a newer `python3`, or use a supported distribution |
| `is not the runtime this CLI … carries — refusing it` | a damaged download or cache; remove `~/.cache/ovn-fabric/pex` (macOS: `~/Library/Caches/ovn-fabric/pex`) |
| `Cannot find device "…"` | a NIC the topology names doesn't exist under that name |
| package installation errors | the router can't reach its repositories, or a package is missing for this distribution |

[Troubleshooting](troubleshooting.html) has more on reading a failed run.

<!-- REVIEW (Meno), drafted 2026-11-29 — remove before publishing:
  - python3 versions of Ubuntu 26.04 and Fedora 44 (3.14) are from memory,
    not read off the EC2 hosts; Rocky 10 (3.12) and Debian 13 (3.13) are.
  - "Start with the central, so the chassis find it": a recommendation, not
    verified that the order matters.
  - cloud-init exists only in the Python CLI; the npm/JSR CLI has no
    `cloudinit` yet (a gap of ADR 0016).
  - Going back to a runtime: only on the host (`fabric runtime-install
    --ref previous`); `ovn-fabric deploy` has no `--ref`.
  - sudo / a non-root user is not supported: commands run directly as the
    ssh user.
-->
