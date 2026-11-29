# ADR 0016: Packaging — the JSR package carries the runtime

Status: accepted, built (2026-11-29). Decided with Meno: Deno/npm is the one
anchor that gets installed, on the machine where the admin, the topology and
the secrets are; a target needs nothing but `python3`; everything else on the
target is what we send as the PEX. Settled here: the release ships the
**built** PEX inside both packages (JSR and npm), not the Python sources to
build it.
Out of scope: scheduled package updates (ADR 0013), signing, brew/scoop/apt
wrappers.

## Context

ovn-fabric has two halves, in two languages, and that split stays:

- **TypeScript** (`src/`): the DSL, topology → IR, runtime args and secrets.
  Published to JSR as `@adviser/ovn-fabric`. The npm package of the same
  name holds only `bin/ovn-fabric.js`, a shim that starts Deno (the `deno`
  npm package) on `jsr:@adviser/ovn-fabric@<its own version>/cli`. So an
  admin machine already needs only Node or Deno: macOS, Linux, Windows.
- **Python** (`fabric/`, `runtime/`, `protocol/`, `ladops/`,
  `raw_reconciler/`): the runtime that applies the IR on a host. `bundle`
  (`fabric/bundle.py`) packs it and `mabels-ipaddress` into one PEX
  (`dist/fabric.pex`, 1.3 MB, pure Python, `#!/usr/bin/env python3`).

ADR 0012 deploys that PEX into a store by hash on the host
(`/var/lib/ovn-fabric/runtime/<hex>.pex`, refs `deployed`/`previous`, roll
back if the new one does not answer `version`). Its operator side
(`runtime_store.deploy`) is only `scp` of the PEX to `/tmp` and
`ssh … python3 <pex> runtime-install`. Everything that decides runs **on the
host**, as the PEX being installed.

What is missing is the link between the two: today the PEX exists only where
someone ran `bundle` in a source checkout, with a Python build venv. An admin
who installed ovn-fabric from npm or JSR has the IR side but no runtime to
deploy.

## Decision

### 1. One anchor: the JSR package, with the PEX in it

The release builds `fabric.pex` **once**, in CI, from the tagged commit, and
publishes it **inside** the JSR package of the same version
(`assets/fabric.pex`). The npm package stays the shim that pins that JSR
version, and carries the same file too, so an npm install fetches nothing at
deploy time. Nothing else is installed anywhere:

```
release vX.Y.Z (CI)
 ├─ generate (protocol/runtime/fabric generated.py) → bundle → dist/fabric.pex
 ├─ scripts/stage-pex.ts → assets/fabric.pex
 │                         src/pex_meta.ts { version, sha256, bytes, minPython }
 └─ deno publish  → jsr:@adviser/ovn-fabric@X.Y.Z  (TS + assets/fabric.pex)
    npm publish   → @adviser/ovn-fabric@X.Y.Z      (shim + assets/fabric.pex,
                                                    shim → that JSR version)

admin machine   Node or Deno only. topology + secrets → IR (TS, as today)
                fetch fabric.pex of the same version → ssh to the target
target          python3 (≥ minPython) only
```

### 2. Ship the built PEX, not the sources to build it

- **No Python on the admin machine.** Building a PEX needs `python3`, `pex`,
  pip and network access to PyPI. That is fine on a dev Mac and fragile on
  Windows. A built PEX is just bytes the CLI copies over ssh.
- **One hash per release.** ADR 0012 decides "is the deployed runtime the
  one I carry?" by the PEX's sha256. Two builds on one machine gave the same
  bytes (2026-11-29), but nothing guarantees that across machines, Python
  versions and pip resolutions. Two admins building the same version could
  get two hashes and keep redeploying over each other. Built once in CI, a
  release has exactly one hash.
- **One file for every distro and architecture.** The PEX is pure Python, so
  the same file runs on Ubuntu, Debian, Fedora and Rocky, on x86 and arm. A
  future native dependency would change that and needs a new decision.
- **IR and runtime never drift.** The IR a CLI version writes is applied by
  the runtime of the same version.

### 3. How the CLI gets the PEX

`src/pex.ts` (`localPex`) uses the first that applies:

1. `--pex <file>`: taken as it is, with no hash check (testing a build).
2. `$OVN_FABRIC_PEX`: the npm shim sets it to the package's own
   `assets/fabric.pex`, so npm users fetch nothing.
3. `assets/fabric.pex` next to the module, as described below (JSR).
4. Only in a source checkout without a carried hash: a fresh bundle (§5).

Whenever `pex_meta.ts` carries a hash (a release), 2 and 3 must match it.

- The JSR case reads it relative to its own module:
  `fetch(new URL("../assets/fabric.pex", import.meta.url))`. Installed via JSR
  (directly or through the npm shim), `import.meta.url` is
  `https://jsr.io/@adviser/ovn-fabric/X.Y.Z/src/pex.ts`, so this is the
  published file of exactly that version. In a source checkout it is a
  `file:` URL into the checkout.
- **Integrity:** the bytes must match `pex_meta.ts`'s `sha256`, otherwise the
  CLI refuses. `pex_meta.ts` is a module, so Deno's lockfile and JSR's
  manifest already protect it. (JSR's `<version>_meta.json` also lists a
  sha256 per file. That is a second check, not needed for the first.)
- **Cache:** the checked bytes go to `<cache>/ovn-fabric/pex/<sha256>.pex`
  (Deno's module cache does not hold fetched files). Later applies work
  offline. The cache is keyed by content, so it never goes stale. `<cache>`
  is `$XDG_CACHE_HOME` when set, else `~/.cache` (Linux),
  `~/Library/Caches` (macOS) or `%LOCALAPPDATA%` (Windows).
- **Not a bytes import.** `import pex from "../assets/fabric.pex" with
  { type: "bytes" }` would put the PEX into the module graph (cached,
  `deno compile`-able), but it is still unstable in Deno 2.9
  (`--unstable-raw-imports`), and every consumer would need the flag.
  Reconsider once it is stable.

### 4. Deploying from the TS CLI

One command (`src/cli.ts`, `src/remote.ts`), for everything that goes onto a
host:

```
ovn-fabric deploy --host root@host [--topology FILE [--action run|create|delete]
                  [--runtime k=v …] [--chassis NAME] [--dry-run] [--no-cleanup]
                  [--wait-background] [--save-ir FILE]]
                  [--port N] [--pex FILE] [--force | --no-deploy]
```

It does what `runtime_store.deploy` does today, without Python on the admin
machine, and then hands over the IR:

1. With `--topology`: build the IR here (as `generate-ir`), before the host
   is touched; `--save-ir` keeps a copy.
2. `ssh host /usr/local/bin/fabric version` → the hash of the runtime that
   is *running* (nothing deployed or not answering: "differs"). If it is the
   PEX's hash, nothing is deployed (unless `--force`). `--no-deploy` never
   deploys and fails when the host runs another runtime.
3. `ssh host python3 -c …` → its version must be ≥ `pex_meta.minPython`,
   or the CLI stops with a clear error before copying anything.
4. `scp` the PEX to `/tmp/ovn-fabric-<hash16>.pex`, then
   `ssh host python3 /tmp/… runtime-install` (and remove the file).
   Everything else, including the store, refs, unit, restart, the `version`
   check and rollback, stays on the host, exactly as ADR 0012 describes.
5. With `--topology`: the IR on stdin to
   `ssh host /usr/local/bin/fabric ir-apply <action> -` (`run` by default;
   `--chassis` becomes its `--host`, the IR's host name), which stores it
   and applies it.

`--host` is the ssh target, as a user reads it. The IR's host name, which
`ir-apply` calls `--host`, is `--chassis` here (the topology's
`chassis.name`). Without `--topology` only the runtime is deployed; the IR
options then are an error. (An earlier `apply <topology> <target>` was
folded into this before any release, 2026-11-29.)

The npm shim grants Deno `--allow-run=ssh,scp`, and `--allow-write` only for
the path given to `--save-ir`.

ssh's own failure (exit 255: unreachable, login refused) is reported as
"cannot reach", not mistaken for an answer from the host. The npm shim grants
Deno `--allow-run=ssh,scp` for this.

ADR 0012 §0 still holds: the deployed PEX is the CLI on the host, and a PEX
anywhere else only deploys. The TS CLI simply takes the place of "a PEX
started elsewhere", using the same two commands.

`ssh` and `scp` are the system's OpenSSH (it ships with macOS, Linux and
Windows 10+), so keys, agents and `~/.ssh/config` work as usual.

### 4a. `prepare` and `--local` (2026-11-29)

A router gets its packages over the very connection ovn-fabric replaces.
`deploy --action prepare` (on the host: `fabric prepare`, fabric/prepare.py)
resolves the abstract dependencies — repositories, packages, their config —
and changes nothing on the network: without `--topology` every dependency
ovn-fabric knows for the distro, with it only that host's. The request is
the one a run's dependency step sends (shared code), and with the package
state document (sysdeps) a run afterwards needs no package server.

`deploy --local` runs the same steps on this machine (`sh -c` instead of
ssh, a copy instead of scp) — for the binary run on the router itself:

```sh
./ovn-fabric deploy --local --action prepare      # with temporary internet
./ovn-fabric deploy --local --topology topology.ts  # the switch, offline
```

### 5. The source checkout keeps its own path

Without a published `assets/fabric.pex` (a dev checkout), the CLI builds one
through the existing `python3 -m fabric bundle` (with `.venv-build`'s Python
when it exists) into `dist/fabric.pex`. That is the developer path, and the
only one that needs Python and `pex` locally. Its hash may differ from
build to build, which is fine for development. In git, `src/pex_meta.ts` is a
placeholder with no hash, and `assets/` is gitignored.

### 6. CI

- **Every push** (`ci` job): bundle the PEX, stage it, then
  `deno publish --dry-run` and `npm pack --dry-run` must both list
  `assets/fabric.pex`, so a broken include fails before a tag does.
- **Tag** (`publish` job): patch the version, generate the Python modules,
  bundle, stage, then publish to npm and JSR, as before. Both packages
  carry the same file, from the same job.
- **EC2 smoke test** (`ec2-net-test.yml`, the release gate and manual runs):
  it first builds the runtime and publishes a **release candidate** (job
  `publish-rc`), and the matrix deploys that one, as a user would.
  - Version: `<tag version, else 0.0.0>-rc.<run number>.<run attempt>.g<sha7>`
    (`scripts/patch-version.mjs --rc`). The run number keeps it unique per
    run, the attempt per re-run; the `g` keeps an all-digit sha with a
    leading 0 from being an invalid semver number.
  - npm: dist-tag `rc`, so `latest` does not move. JSR: a prerelease, which
    no version range picks. Both stay listed (JSR can only yank).
  - npm trusted publishing checks the workflow the run *started* from:
    `ci.yaml` on a tag; a manual run of `ec2-net-test.yml` needs that file
    added as a second trusted publisher on npmjs.com.
  - The matrix (`matrix.ts --package <version>`) waits until both registries
    answer for the version, then works from a directory **outside** the
    checkout, laid out as a user's: the example topology with `../src`
    imports rewritten to `jsr:@adviser/ovn-fabric`, and a `deno.json` that
    pins those unversioned specifiers (which `TOPOLOGY_SECRETS_TS` uses too)
    to the rc. Outside, so the checkout's `deno.json` (mapping them to
    `./src`) does not apply. Per pair:
    `npx -p @adviser/ovn-fabric@<rc> ovn-fabric deploy --host root@<tested>
    --topology topology.ts --chassis <hostname> --no-cleanup
    --wait-background --save-ir <file>` (the IR kept for debugging). That
    covers the npm tarball, the shim and its permissions, the carried PEX,
    `deploy` and the Python check on every distro. Without `--package`, `matrix.ts` still deploys
    from the checkout.
  - The final `publish` job still builds its PEX anew. Builds have been
    byte-identical so far, but the release does not yet reuse the rc's PEX.

### 7. The self-contained binary (Linux first)

Node or Deno on the admin's machine only moves the "install something"
problem there — and a box that bootstraps itself (no workstation at all)
has neither. So each release also ships **one file per platform**:
`ovn-fabric-<os>-<arch>`, made by `deno compile` (`scripts/build-binary.sh`):

- the CLI, the library a topology imports (`jsr:@adviser/ovn-fabric` and
  `/secret-types`, mapped by `deno.json` to the copy inside, included with
  `--include`), and the runtime (`assets/fabric.pex`, the staged one, checked
  against `pex_meta.ts` as any release copy is);
- nothing to install: download, run, delete. It runs on the workstation and
  on the router itself (tested on `net-offline`, a Debian 13 container with
  neither Node nor Deno);
- about 72 MB, of which ~68 MB is Deno itself.

Limits: a topology may import only ovn-fabric and its own relative files —
anything else (`jsr:@std/…`, npm) is not inside, and fails with "Module not
found". `serve-graph` needs `deno bundle` and does not work from the binary;
`generate-pytypes` is a development command.

Built from a staging directory holding only `src/`, `assets/` and
`deno.json`, without the lockfile: in the repository root the `package.json`
and `deno.lock` put every npm package of the repository into the binary
(242 MB: eslint, the AWS SDK, the `deno` npm package itself). The cost: the
binary's npm versions follow `deno.json`'s ranges (and its
`minimumDependencyAge`), not the lockfile.

CI: every push builds the binary **natively** on x64 and arm64 runners from
the PEX the `ci` job staged, and runs it — a topology outside the checkout
importing `jsr:@adviser/ovn-fabric`, `generate-ir`, and `deploy` to a closed
port (it must find the embedded PEX and stop at ssh). A tag cross-compiles
both from the publish job's staged PEX and attaches them, with `SHA256SUMS`,
to the GitHub release. macOS and Windows come later: they need their own
answers (signing, Gatekeeper, SmartScreen).

## Spike (2026-11-29, Deno 2.9.8, nothing published)

A throwaway package `@adviser/ovn-fabric-spike` with `src/mod.ts` and
`assets/fabric.pex` (the real 1,329,641-byte PEX) in `publish.include`:

| Question | Result |
| --- | --- |
| Does `deno publish --dry-run` accept a binary non-TS file? | Yes, it lists `assets/fabric.pex (1.27MB)`. A `.gitignore`d `dist/` would need `publish.include`/`"!dist"`; `assets/` avoids that. |
| Does it enforce size limits? | No, 4.77 MB and 20.03 MB files pass the dry run too. Limits are checked on upload only. |
| Size limits | JSR docs: 20 MB per package and per file (quotas page). The troubleshooting page says 4 MB per file. 1.27 MB is under both. |
| Does JSR serve non-TS files of a package? | Yes, `https://jsr.io/@adviser/ovn-fabric/0.3.2/LICENSE` → 200, the raw bytes, no content type. `0.3.2_meta.json` lists them with `sha256-…` (it matched the downloaded file). |
| URL of a JSR module at runtime | `https://jsr.io/@adviser/ovn-fabric/0.3.2/src/…` (`deno info`), so a relative `URL` reaches the package's own files. |
| Fetch relative to `import.meta.url` | Works from `file:` (`--allow-read`) and from a remote `http:` module (`--allow-net`; without it: `NotCapable`). The sha256 of the bytes matched the PEX. |
| bytes import | Rejected without `--unstable-raw-imports`, even by the dry run, so ruled out (§3). |

Not proven yet: a real upload of a package with the 1.3 MB file. The next
release tag is the proof. (The spike's claim that the shim runs Deno with
`-A` was wrong: it grants `--allow-read --allow-env` only. §3's
`$OVN_FABRIC_PEX` means the npm path needs no network for the PEX.)

Built version, tested 2026-11-29 with the checkout served over HTTP as a
remote module (like JSR) and `XDG_CACHE_HOME` in a scratch directory:
first run fetched `assets/fabric.pex`, checked it and cached it under its
hash; with the server stopped and `--cached-only`, the PEX came from the
cache; a tampered served file was refused ("is not the runtime this CLI
carries"). Both packages' dry runs list the file (npm: 5 files, 1.3 MB). The
host half (scp, `runtime-install`, `ir-apply run`) is the unchanged ADR 0012
path, but it has not yet run from the TS CLI against a host: ssh to VM 302
refused the key.

## Open

1. **Minimum Python on the target: 3.11** (decided 2026-11-29), as
   `pyproject.toml` targets. It covers every distro in the EC2 matrix: Rocky
   10 (3.12), Debian 13 (3.13), current Ubuntu and Fedora. EL9 (stock
   `python3` 3.9) is not supported. Built: `stage-pex.ts` takes it from
   `pyproject.toml` (ruff `target-version`) into `pex_meta.ts`, and the CLI
   checks it before `scp` (§4). Not done: an `--interpreter-constraint` in
   the PEX itself. It would also bind the *build* to a matching interpreter
   and could break `bundle` on dev machines with an older `python3`.
2. **Skew.** The host runs a different runtime than the CLI carries: the
   default is "deploy mine" (§4). Should a *newer* one on the host be
   refused, or overwritten silently?
3. **The cache is never pruned.** One 1.3 MB file per release used; fine
   for now.
4. **`deno compile` / brew / scoop** come later, if at all. They would need a
   test of whether a compiled binary can import a user's `topology.ts`. With
   this ADR, npm and JSR already cover every admin OS.
