# ADR 0013: Scheduled package updates, and a reboot when one needs it

Status: proposed (2026-11-17). Decided with Meno: the runtime updates the
host's packages on a schedule, set per host in the topology; the scope is
ovn-fabric's own dependencies or the whole system; a reboot is allowed when
the topology says so — it is harmless, the boot replay (ADR 0012 §6) brings
the network back.

## Context

sysdeps (`fabric/services/sysdeps.py`) already keeps packages current: once
an apply has made dependencies ready, its `_refresher` refreshes the index
every `UPDATE_EVERY` (24 h, persisted in `/var/lib/ovn-fabric/last-<manager>-update`)
and upgrades the packages it made ready (`_known`). That has four gaps:

1. **Nothing is configurable**: the interval is a constant, and only our
   own packages are upgraded — never the rest of the system (openssl, the
   kernel).
2. **It ignores applies**: the upgrade runs whenever it is due, also in the
   middle of an apply that is creating the containers docker is about to
   restart.
3. **Nothing follows an upgrade**: upgrading docker restarts it and kills
   every container with its veths; upgrading openvswitch restarts
   ovs-vswitchd. Today supervise notices the containers (ADR 0012 §4) —
   nothing notices anything else, and a new kernel waits for a reboot no
   one does.
4. **It is forgotten on a restart**: `_known` lives in memory; after the
   runtime restarts it upgrades nothing until the next apply.

## Decision

### 1. The setting is the topology's, per host

```ts
net.sshHost({
  …,
  updates: { every: "24h", hour: 3, scope: "ours", reboot: false },
});
```

- `every` — how long after the last update the next one is due: a number
  with `m`, `h` or `d` (`"30m"`, `"24h"`, `"7d"`). Default `"24h"`.
- `hour` — the hour of the day (0–23, the host's local time) an update
  may start in: it waits for that hour once it is due. Unset: it starts as
  soon as it is due.
- `scope` — `"off"`: none; `"ours"`: the packages of the host's abstract
  dependencies (ovs, ovn, docker, …); `"system"`: every package
  (`apt-get upgrade`, `dnf upgrade`). Default `"ours"` — what runs today.
- `reboot` — reboot the host when an update needs it (a new kernel, libc).
  Default `false`: it is only reported.

It rides the IR on the host: `infra.host.data.updates`
`{ everySeconds, hour?, scope, reboot }`, absent when the topology says nothing (the
defaults apply). A topology that wants test and prod to differ puts it in
its secrets' context.

### 2. The runtime reads it from the deployed IR

The apply service already resolves the deployed IR (supervise, ADR 0012 §4);
the update task takes the host's `updates` and its dependencies from there.
No IR deployed (never, or after a delete): no update. Nothing about the
schedule lives in memory that the deployed IR cannot give back — a restart
reads it again. When the last update ran is the existing stamp file.

### 3. An update never runs during an apply

The task is part of the apply service and takes its lock: an update waits
for a running apply, an apply waits for a running update. It also waits for
the boot replay and for a background job (ADR 0012 §4) to finish.

### 4. sysdeps upgrades on request

A new request to sysdeps, through its one queue (the package manager still
never runs twice):

    UpgradeSystemDepsReq { packageManager, scope: "ours" | "system", deps? }
      → UpgradeSystemDepsRes { ok, message?, changed: [{dep, from, to}],
                               rebootRequired }

`deps` are the host's packages for `"ours"` (from the deployed IR, translated
as for an install). `changed` compares the versions before and after.
`rebootRequired`: on apt `/var/run/reboot-required`; on dnf
`dnf needs-restarting -r`.

### 5. What follows an update

In this order, after the lock is released:

1. `rebootRequired` and `reboot: true` → `systemctl reboot`. The boot replay
   (ADR 0012 §6) rebuilds the network; nothing else is done first.
2. anything in `changed` → a repair run: the deployed IR again, `run`
   without cleanup — what supervise does for a missing container, here for
   whatever the upgrade restarted. It is `fabric status`'s new why `update`.
3. `rebootRequired` and `reboot: false` → a warning, and `fabric status`
   says a reboot is pending.

**No reboot loop**: the runtime remembers the boot id it rebooted from
(`allocator.json`, `updateRebootFrom`); when the host comes back and still
says a reboot is required, it does not reboot again — it warns.

### 6. When

Due `every` after the last successful update (the stamp). After a failure,
again an hour later. At start the task waits for the boot replay; an update
that is overdue then runs at once.

With `hour`, it starts at the beginning of that hour, on the first day on
which it is due — counted with an hour's slack (`every` − 1 h), so a daily
update that started at 03:00:05 is due again at 03:00 the next day, not a
day later. A failure is tried again in the next such hour, not an hour
later: the window is where the topology wants the outage. A host that was
off during its hour waits for the next one.

### 7. `fabric status`

The last update (when, scope, outcome, what changed), the next one, and a
pending reboot.

## Consequences

- An update is a short outage when it touches the data path: docker's
  restart stops the workloads until the repair run; openvswitch's restart
  drops the flows until ovn-controller has them again; a reboot is the
  boot replay's minutes. Hosts are updated independently — the central
  host's reboot takes the cluster's control plane with it for that time.
- `scope: "system"` changes the host beyond ovn-fabric. That is the
  topology's choice, per host.
- sysdeps' own refresher (`_refresher`, `_known`) and `_Refresh` job are
  replaced by the request; the install path's stale-index refresh stays.

## Open questions

- Spreading the hosts of one cluster (they share `hour` when they share a
  setting): a per-host offset, or jitter inside the hour.
- dnf5's `needs-restarting` comes with dnf5-plugins; without it, compare
  the running kernel with the newest installed one.
