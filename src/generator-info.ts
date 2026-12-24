// src/generator-info.ts — the CLI/generator identity recorded in every IR.

import { buildInfo, type BuildInfoEnv, packageRoot } from "./build-info.ts";
import { PEX_META } from "./pex_meta.ts";

export interface GeneratorInfo {
  readonly version: string;
  readonly commit?: string;
  readonly dirty?: boolean;
}

/** This CLI's release version and commit: from PEX_META in a published
 * package, else from the checkout's deno.json/git. */
export async function generatorInfo(
  env: BuildInfoEnv = Deno.env.toObject(),
): Promise<GeneratorInfo> {
  const root = packageRoot();
  const info = root === undefined
    ? { commit: "", dirty: false, release: "" }
    : await buildInfo(root, env);
  const published = PEX_META.version !== "0.0.0";
  const version = env.OVN_FABRIC_VERSION ||
    (published ? PEX_META.version : (info.release || PEX_META.version));
  const commit = env.OVN_FABRIC_COMMIT || PEX_META.commit || info.commit ||
    undefined;
  const dirtyEnv =
    env.OVN_FABRIC_DIRTY === undefined || env.OVN_FABRIC_DIRTY === ""
      ? undefined
      : ["1", "true", "yes", "on"].includes(
        env.OVN_FABRIC_DIRTY.trim().toLowerCase(),
      );
  const dirty = dirtyEnv ?? PEX_META.dirty ??
    (commit !== undefined ? info.dirty : undefined);
  return {
    version,
    ...(commit !== undefined ? { commit } : {}),
    ...(dirty !== undefined ? { dirty } : {}),
  };
}
