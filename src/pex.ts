// src/pex.ts — the runtime (fabric.pex) this CLI carries (ADR 0016 §3).
//
// Where the PEX comes from, first match wins:
//   1. an explicit file (`--pex`): used as it is, no hash check;
//   2. $OVN_FABRIC_PEX: the npm shim (bin/ovn-fabric.js) points it at the
//      copy inside the npm package, so an npm install fetches nothing;
//   3. assets/fabric.pex next to this module: on JSR that is
//      https://jsr.io/@adviser/ovn-fabric/<version>/assets/fabric.pex, kept
//      in a cache by hash afterwards; in a source checkout a local file;
//   4. only in a source checkout: a fresh `python3 -m fabric bundle`.
// In the self-contained binary (scripts/build-binary.sh), 3 is the PEX
// compiled into it; there is no checkout to bundle from.
// Whenever PEX_META carries a hash (a release), 2 and 3 must match it.

import { fileURLToPath } from "node:url";

import { buildInfo, buildInfoEnv } from "./build-info.ts";
import { PEX_META, type PexMeta } from "./pex_meta.ts";

/** A PEX on the local disk, ready for scp. */
export interface LocalPex {
  readonly path: string;
  /** Hex sha256 of the file. */
  readonly sha256: string;
  readonly bytes: number;
  /** Where it came from, for the log. */
  readonly source: string;
}

export async function sha256Hex(
  bytes: Uint8Array<ArrayBuffer>,
): Promise<string> {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  return Array.from(digest, (b) => b.toString(16).padStart(2, "0")).join("");
}

/** The per-user cache directory of this OS (ADR 0016 open 3). */
export function cacheRoot(
  os: typeof Deno.build.os,
  env: (name: string) => string | undefined,
): string {
  const home = env("HOME") ?? env("USERPROFILE") ?? ".";
  switch (os) {
    case "windows":
      return env("LOCALAPPDATA") ?? `${home}\\AppData\\Local`;
    case "darwin":
      return env("XDG_CACHE_HOME") ?? `${home}/Library/Caches`;
    default:
      return env("XDG_CACHE_HOME") ?? `${home}/.cache`;
  }
}

function pexCacheDir(): string {
  const root = cacheRoot(Deno.build.os, (n) => Deno.env.get(n));
  return `${root}/ovn-fabric/pex`;
}

async function readIfThere(
  url: URL,
): Promise<Uint8Array<ArrayBuffer> | undefined> {
  if (url.protocol === "file:") {
    try {
      return await Deno.readFile(url);
    } catch (e) {
      if (e instanceof Deno.errors.NotFound) return undefined;
      throw e;
    }
  }
  const res = await fetch(url);
  if (res.status === 404) {
    await res.body?.cancel();
    return undefined;
  }
  if (!res.ok) throw new Error(`${url.href}: HTTP ${res.status}`);
  return new Uint8Array(await res.arrayBuffer());
}

function checked(
  sha256: string,
  where: string,
  meta: PexMeta,
): void {
  if (meta.sha256 !== "" && sha256 !== meta.sha256) {
    throw new Error(
      `${where}: sha256 ${sha256} is not the runtime this CLI ` +
        `(${meta.version}) carries (${meta.sha256}) — refusing it`,
    );
  }
}

async function fromFile(path: string, source: string): Promise<LocalPex> {
  const bytes = await Deno.readFile(path);
  return { path, sha256: await sha256Hex(bytes), bytes: bytes.length, source };
}

/** The checkout's root when this module runs from one, else undefined. */
function checkoutRoot(): string | undefined {
  const url = new URL("..", import.meta.url);
  return url.protocol === "file:" ? fileURLToPath(url) : undefined;
}

async function bundleFromCheckout(root: string): Promise<LocalPex> {
  const venvPython = `${root}/.venv-build/bin/python`;
  let python = "python3";
  try {
    await Deno.stat(venvPython);
    python = venvPython;
  } catch { /* no build venv: the system's python3 */ }
  const output = `${root}/dist/fabric.pex`;
  console.error(
    `building ${output} (source checkout: python3 -m fabric bundle)`,
  );
  const { success } = await new Deno.Command(python, {
    args: ["-m", "fabric", "bundle", "--output", output],
    cwd: root,
    env: { ...Deno.env.toObject(), ...buildInfoEnv(await buildInfo(root)) },
    stdout: "null",
    stderr: "inherit",
  }).output();
  if (!success) throw new Error("python3 -m fabric bundle failed");
  return fromFile(output, `fresh bundle ${output}`);
}

/** The PEX to deploy, on the local disk (see the header for the order). */
export async function localPex(
  explicit?: string,
  meta: PexMeta = PEX_META,
): Promise<LocalPex> {
  if (explicit !== undefined) return fromFile(explicit, explicit);

  const fromEnv = Deno.env.get("OVN_FABRIC_PEX");
  if (fromEnv !== undefined && fromEnv !== "") {
    const pex = await fromFile(fromEnv, `$OVN_FABRIC_PEX ${fromEnv}`);
    checked(pex.sha256, fromEnv, meta);
    return pex;
  }

  const asset = new URL("../assets/fabric.pex", import.meta.url);
  if (asset.protocol !== "file:" && meta.sha256 !== "") {
    const cached = `${pexCacheDir()}/${meta.sha256}.pex`;
    try {
      const pex = await fromFile(cached, `cache ${cached}`);
      if (pex.sha256 === meta.sha256) return pex;
    } catch (e) {
      if (!(e instanceof Deno.errors.NotFound)) throw e;
    }
  }
  const bytes = await readIfThere(asset);
  if (bytes !== undefined) {
    const sha256 = await sha256Hex(bytes);
    checked(sha256, asset.href, meta);
    if (asset.protocol === "file:") {
      return {
        path: fileURLToPath(asset),
        sha256,
        bytes: bytes.length,
        source: asset.href,
      };
    }
    const dir = pexCacheDir();
    await Deno.mkdir(dir, { recursive: true });
    const path = `${dir}/${sha256}.pex`;
    const tmp = `${path}.${crypto.randomUUID()}.tmp`;
    await Deno.writeFile(tmp, bytes);
    await Deno.rename(tmp, path);
    return { path, sha256, bytes: bytes.length, source: asset.href };
  }

  const root = Deno.build.standalone ? undefined : checkoutRoot();
  if (root !== undefined && meta.sha256 === "") return bundleFromCheckout(root);
  throw new Error(
    `this package carries no runtime (${asset.href} is missing): ` +
      "pass --pex <file>",
  );
}
