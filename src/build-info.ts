import { fileURLToPath } from "node:url";

// src/build-info.ts — build provenance for a locally built runtime PEX.
//
// The Python bundler never inspects git or deno.json: the Deno CLI (and CI)
// compute this here and pass it as OVN_FABRIC_* env into `fabric bundle`.

export interface BuildInfo {
  readonly commit: string;
  readonly dirty: boolean;
  readonly release: string;
}

export interface BuildInfoEnv {
  readonly OVN_FABRIC_COMMIT?: string;
  readonly OVN_FABRIC_DIRTY?: string;
  readonly OVN_FABRIC_VERSION?: string;
}

async function capture(
  cmd: string,
  args: string[],
  cwd: string,
): Promise<string | undefined> {
  try {
    const out = await new Deno.Command(cmd, {
      args,
      cwd,
      stdout: "piped",
      stderr: "null",
    }).output();
    if (!out.success) return undefined;
    return new TextDecoder().decode(out.stdout).trim();
  } catch {
    return undefined;
  }
}

function envBool(raw: string | undefined): boolean | undefined {
  if (raw === undefined || raw === "") return undefined;
  return ["1", "true", "yes", "on"].includes(raw.trim().toLowerCase());
}

/** The checkout/package root of this module, when running from a file. */
export function packageRoot(): string | undefined {
  const url = new URL("..", import.meta.url);
  return url.protocol === "file:" ? fileURLToPath(url) : undefined;
}

/** The checkout's (commit, dirty, release), honoring OVN_FABRIC_* overrides. */
export async function buildInfo(
  root: string,
  env: BuildInfoEnv = Deno.env.toObject(),
): Promise<BuildInfo> {
  let commit = env.OVN_FABRIC_COMMIT ?? "";
  if (!commit) {
    commit = (await capture("git", ["rev-parse", "HEAD"], root)) ?? "";
  }
  const dirtyOverride = envBool(env.OVN_FABRIC_DIRTY);
  const dirty = dirtyOverride ??
    Boolean(
      commit &&
        await capture(
          "git",
          ["status", "--porcelain", "--untracked-files=no"],
          root,
        ),
    );
  let release = env.OVN_FABRIC_VERSION ?? "";
  if (!release) {
    try {
      const data: unknown = JSON.parse(
        await Deno.readTextFile(`${root.replace(/\/+$/, "")}/deno.json`),
      );
      if (typeof data === "object" && data !== null && "version" in data) {
        const version = (data as { version?: unknown }).version;
        if (
          typeof version === "string" && version !== "" && version !== "0.0.0"
        ) {
          release = version;
        }
      }
    } catch {
      // no deno.json (or not readable): no release version
    }
  }
  return { commit, dirty, release };
}

export function buildInfoEnv(info: BuildInfo): Record<string, string> {
  return {
    OVN_FABRIC_COMMIT: info.commit,
    OVN_FABRIC_DIRTY: info.dirty ? "1" : "false",
    OVN_FABRIC_VERSION: info.release,
  };
}
