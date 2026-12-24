// scripts/stage-pex.ts — put a built runtime into the package (ADR 0016 §1).
//
// Copies the PEX (default dist/fabric.pex, from `python3 -m fabric bundle`)
// to assets/fabric.pex, which both the JSR and the npm package publish, and
// writes src/pex_meta.ts with its hash, its size, the package version (from
// deno.json, so run scripts/patch-version.mjs first) and the lowest Python
// the code targets (pyproject.toml's ruff target-version).
//
//   deno run --allow-read --allow-write --allow-env --allow-run scripts/stage-pex.ts [dist/fabric.pex]

import { buildInfo, type BuildInfoEnv } from "../src/build-info.ts";
import { sha256Hex } from "../src/pex.ts";

function envOr(key: string): string | undefined {
  try {
    return Deno.env.get(key) ?? undefined;
  } catch {
    return undefined;
  }
}

const buildEnv: BuildInfoEnv = {
  OVN_FABRIC_COMMIT: envOr("OVN_FABRIC_COMMIT"),
  OVN_FABRIC_DIRTY: envOr("OVN_FABRIC_DIRTY"),
  OVN_FABRIC_VERSION: envOr("OVN_FABRIC_VERSION"),
};

const source = Deno.args[0] ?? "dist/fabric.pex";
const bytes = await Deno.readFile(source);
const sha256 = await sha256Hex(bytes);

const version: unknown =
  JSON.parse(await Deno.readTextFile("deno.json")).version;
if (typeof version !== "string") throw new Error("deno.json has no version");

const pyproject = await Deno.readTextFile("pyproject.toml");
const target = /target-version\s*=\s*"py3(\d+)"/.exec(pyproject)?.[1];
if (target === undefined) {
  throw new Error("pyproject.toml: no ruff target-version");
}
const minPython = `3.${target}`;
const info = await buildInfo(Deno.cwd(), buildEnv);
const provenance = info.commit
  ? `  commit: ${JSON.stringify(info.commit)},\n  dirty: ${
    JSON.stringify(info.dirty)
  },\n`
  : "";

await Deno.mkdir("assets", { recursive: true });
await Deno.writeFile("assets/fabric.pex", bytes);

const meta = await Deno.readTextFile("src/pex_meta.ts");
const start = meta.indexOf("export const PEX_META");
if (start < 0) throw new Error("src/pex_meta.ts: no PEX_META");
await Deno.writeTextFile(
  "src/pex_meta.ts",
  meta.slice(0, start) +
    `export const PEX_META: PexMeta = {
  version: ${JSON.stringify(version)},
  sha256: ${JSON.stringify(sha256)},
  bytes: ${bytes.length},
  minPython: ${JSON.stringify(minPython)},
${provenance}};
`,
);
console.log(
  `staged assets/fabric.pex: ${version} sha256:${sha256} ${bytes.length} bytes, python ≥ ${minPython}`,
);
