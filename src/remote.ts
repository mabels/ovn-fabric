// src/remote.ts — deploying the runtime and applying an IR from the
// admin's machine, over the system's ssh/scp (ADR 0016 §4).
//
// This is the operator half of ADR 0012's deploy, as
// fabric/runtime_store.py:deploy does it from a checkout: copy the PEX to
// the host and run `runtime-install` there. Everything that decides — the
// store by hash, the refs, the unit, the restart, the version check, the
// rollback — runs on the host, as the PEX being installed. No Python here.

import type { LocalPex } from "./pex.ts";

/** A host, as ssh reaches it — or this machine itself (`local`: the same
 * commands through `sh -c`, files copied instead of scp'd; for a box that
 * bootstraps itself, e.g. the binary run on the router). */
export interface SshTarget {
  /** user@host, or a name from ~/.ssh/config; "this machine" when local. */
  readonly target: string;
  readonly port?: number;
  readonly local?: boolean;
}

/** This machine as the target of `deploy --local`. */
export const LOCAL: SshTarget = { target: "this machine", local: true };

// The host side's paths (fabric/runtime_store.py).
const PEX_ROOT = "/var/cache/ovn-fabric/pex";
const FABRIC = "/usr/local/bin/fabric";

/** One shell word for the remote command line. */
export function shellQuote(word: string): string {
  return `'${word.replaceAll("'", `'\\''`)}'`;
}

/** The runtime's hash from `fabric version`'s output, if it has one. */
export function versionHash(output: string): string | undefined {
  return /sha256:([0-9a-f]{64})/.exec(output)?.[1];
}

/** "3.12" ≥ "3.11"? */
export function pythonAtLeast(have: string, need: string): boolean {
  const parse = (v: string) => v.trim().split(".").map((p) => Number(p));
  const [hMajor = 0, hMinor = 0] = parse(have);
  const [nMajor = 0, nMinor = 0] = parse(need);
  return hMajor !== nMajor ? hMajor > nMajor : hMinor >= nMinor;
}

interface Ran {
  readonly code: number;
  readonly stdout: string;
}

// ssh forwards LC_* — a locale the host may not have (fabric-remote.sh).
const ENV = { LC_ALL: "" };

async function ssh(
  t: SshTarget,
  command: string,
  opts: { stdin?: Uint8Array<ArrayBuffer>; capture?: boolean } = {},
): Promise<Ran> {
  const args = t.local ? ["-c", command] : [
    ...(t.port !== undefined ? ["-p", String(t.port)] : []),
    t.target,
    command,
  ];
  const child = new Deno.Command(t.local ? "sh" : "ssh", {
    args,
    env: ENV,
    stdin: opts.stdin !== undefined ? "piped" : "inherit",
    stdout: opts.capture ? "piped" : "inherit",
    stderr: "inherit",
  }).spawn();
  if (opts.stdin !== undefined) {
    const writer = child.stdin.getWriter();
    await writer.write(opts.stdin);
    await writer.close();
  }
  const out = await child.output();
  return {
    code: out.code,
    stdout: opts.capture ? new TextDecoder().decode(out.stdout) : "",
  };
}

async function scp(
  t: SshTarget,
  local: string,
  remote: string,
): Promise<number> {
  if (t.local) {
    await Deno.copyFile(local, remote);
    return 0;
  }
  const args = [
    "-q",
    ...(t.port !== undefined ? ["-P", String(t.port)] : []),
    local,
    `${t.target}:${remote}`,
  ];
  const out = await new Deno.Command("scp", {
    args,
    env: ENV,
    stdin: "null",
    stdout: "inherit",
    stderr: "inherit",
  }).output();
  return out.code;
}

// ssh's own exit code when it could not reach or log into the host (the
// remote command's code otherwise).
const SSH_FAILED = 255;

/** ssh itself failed: the host is unreachable or refuses the login. */
export class Unreachable extends Error {}

function reached(t: SshTarget, ran: Ran): Ran {
  if (!t.local && ran.code === SSH_FAILED) {
    throw new Unreachable(`cannot reach ${t.target} over ssh`);
  }
  return ran;
}

/** The hash of the runtime running on the host, if one answers. */
export async function runningHash(t: SshTarget): Promise<string | undefined> {
  const ran = reached(
    t,
    await ssh(t, `${FABRIC} version 2>/dev/null`, { capture: true }),
  );
  return ran.code === 0 ? versionHash(ran.stdout) : undefined;
}

/** The host's python3 as "major.minor", or undefined without one. */
export async function hostPython(t: SshTarget): Promise<string | undefined> {
  const ran = reached(
    t,
    await ssh(
      t,
      `python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])'`,
      { capture: true },
    ),
  );
  return ran.code === 0 ? ran.stdout.trim() : undefined;
}

export interface DeployOptions {
  /** Deploy even when the host already runs this PEX. */
  readonly force?: boolean;
  readonly minPython: string;
}

/** Make `pex` the host's deployed runtime unless it already runs it.
 * Returns the exit code (0: deployed, or already running). */
export async function deploy(
  t: SshTarget,
  pex: LocalPex,
  opts: DeployOptions,
): Promise<number> {
  try {
    return await deployReached(t, pex, opts);
  } catch (e) {
    if (!(e instanceof Unreachable)) throw e;
    console.error(`error: ${e.message}`);
    return 1;
  }
}

async function deployReached(
  t: SshTarget,
  pex: LocalPex,
  opts: DeployOptions,
): Promise<number> {
  if (!opts.force) {
    const running = await runningHash(t);
    if (running === pex.sha256) {
      console.error(`${t.target}: runtime sha256:${pex.sha256} already runs`);
      return 0;
    }
  }
  const python = await hostPython(t);
  if (python === undefined) {
    console.error(
      `error: ${t.target} has no python3 (needs ≥ ${opts.minPython})`,
    );
    return 2;
  }
  if (!pythonAtLeast(python, opts.minPython)) {
    console.error(
      `error: ${t.target} has python3 ${python}; the runtime needs ≥ ${opts.minPython}`,
    );
    return 2;
  }
  const remote = `/tmp/ovn-fabric-${pex.sha256.slice(0, 16)}.pex`;
  console.error(
    `${t.target}: deploying sha256:${pex.sha256} (${pex.bytes} bytes, ${pex.source})`,
  );
  if (await scp(t, pex.path, remote) !== 0) return 1;
  const q = shellQuote(remote);
  const ran = await ssh(
    t,
    `PEX_ROOT=${PEX_ROOT} python3 ${q} runtime-install; status=$?; rm -f ${q}; exit $status`,
  );
  return ran.code;
}

/** What the host does with the IR (`fabric ir-apply <action>`). */
export type IrAction = "run" | "create" | "delete";

/** What `deploy` passes on to `fabric ir-apply`. */
export interface ApplyOptions {
  readonly dryRun?: boolean;
  /** Which of the IR's hosts (ir-apply --host; default: the runtime's). */
  readonly chassis?: string;
  /** Keep the leftovers. */
  readonly noCleanup?: boolean;
  /** Wait for the run's background job (images, containers). */
  readonly waitBackground?: boolean;
}

/** `fabric ir-apply`'s arguments for `action`, the IR on stdin. */
export function irApplyArgs(action: IrAction, opts: ApplyOptions): string[] {
  return [
    "ir-apply",
    action,
    ...(opts.dryRun ? ["--dry-run"] : []),
    ...(opts.chassis !== undefined ? ["--host", opts.chassis] : []),
    ...(opts.noCleanup ? ["--no-cleanup"] : []),
    ...(opts.waitBackground ? ["--wait-background"] : []),
    "-",
  ];
}

/** Hand `ir` (generate-ir's JSON) to the host's deployed runtime:
 * `fabric ir-apply <action>` stores it and applies it. */
export async function applyIr(
  t: SshTarget,
  ir: string,
  action: IrAction,
  opts: ApplyOptions = {},
): Promise<number> {
  try {
    const ran = reached(
      t,
      await ssh(
        t,
        [FABRIC, ...irApplyArgs(action, opts)].map(shellQuote).join(" "),
        {
          stdin: new TextEncoder().encode(ir),
        },
      ),
    );
    return ran.code;
  } catch (e) {
    if (!(e instanceof Unreachable)) throw e;
    console.error(`error: ${e.message}`);
    return 1;
  }
}

/** `fabric prepare` on the host (fabric/prepare.py): every dependency
 * present before the network changes — with `ir`, only what this host needs
 * in it (`chassis`: another of its hosts). Changes nothing on the network. */
export async function prepareHost(
  t: SshTarget,
  ir?: string,
  chassis?: string,
): Promise<number> {
  const args = [
    "prepare",
    ...(ir !== undefined ? ["--ir", "-"] : []),
    ...(ir !== undefined && chassis !== undefined ? ["--host", chassis] : []),
  ];
  try {
    const ran = reached(
      t,
      await ssh(
        t,
        [FABRIC, ...args].map(shellQuote).join(" "),
        ir !== undefined ? { stdin: new TextEncoder().encode(ir) } : {},
      ),
    );
    return ran.code;
  } catch (e) {
    if (!(e instanceof Unreachable)) throw e;
    console.error(`error: ${e.message}`);
    return 1;
  }
}

/** --no-deploy: the host must already run a runtime — `sha256`, when this
 * package carries one (a source checkout carries none: any runtime). */
export async function expectRunning(
  t: SshTarget,
  sha256: string,
): Promise<number> {
  try {
    const running = await runningHash(t);
    if (running === undefined) {
      console.error(
        `error: ${t.target} runs no runtime (deploy without --no-deploy)`,
      );
      return 2;
    }
    if (sha256 !== "" && running !== sha256) {
      console.error(
        `error: ${t.target} runs sha256:${running}, not this package's ` +
          `sha256:${sha256} (deploy without --no-deploy)`,
      );
      return 2;
    }
    return 0;
  } catch (e) {
    if (!(e instanceof Unreachable)) throw e;
    console.error(`error: ${e.message}`);
    return 1;
  }
}
