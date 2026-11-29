import { assertEquals, assertRejects } from "jsr:@std/assert@1";

import { cacheRoot, localPex, sha256Hex } from "./pex.ts";
import type { PexMeta } from "./pex_meta.ts";
import {
  irApplyArgs,
  pythonAtLeast,
  shellQuote,
  versionHash,
} from "./remote.ts";

// Any file of the checkout stands in for a PEX: only its bytes matter.
const STANDIN = new URL("../LICENSE", import.meta.url).pathname;

function meta(sha256: string): PexMeta {
  return { version: "9.9.9", sha256, bytes: 0, minPython: "3.11" };
}

Deno.test("sha256Hex", async () => {
  assertEquals(
    await sha256Hex(new TextEncoder().encode("abc")),
    "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
  );
});

Deno.test("cacheRoot per OS", () => {
  const env = (vars: Record<string, string>) => (n: string) => vars[n];
  assertEquals(cacheRoot("linux", env({ HOME: "/h" })), "/h/.cache");
  assertEquals(
    cacheRoot("linux", env({ HOME: "/h", XDG_CACHE_HOME: "/x" })),
    "/x",
  );
  assertEquals(cacheRoot("darwin", env({ HOME: "/h" })), "/h/Library/Caches");
  assertEquals(
    cacheRoot("windows", env({ LOCALAPPDATA: "C:\\L" })),
    "C:\\L",
  );
});

Deno.test("localPex: $OVN_FABRIC_PEX must match the carried hash", async () => {
  const sha = await sha256Hex(await Deno.readFile(STANDIN));
  Deno.env.set("OVN_FABRIC_PEX", STANDIN);
  try {
    const pex = await localPex(undefined, meta(sha));
    assertEquals(pex.sha256, sha);
    assertEquals(pex.path, STANDIN);
    await assertRejects(
      () => localPex(undefined, meta("0".repeat(64))),
      Error,
      "refusing it",
    );
  } finally {
    Deno.env.delete("OVN_FABRIC_PEX");
  }
});

Deno.test("localPex: --pex is taken as it is", async () => {
  const pex = await localPex(STANDIN, meta("0".repeat(64)));
  assertEquals(pex.path, STANDIN);
});

Deno.test("versionHash reads `fabric version`", () => {
  const hex = "a".repeat(64);
  assertEquals(
    versionHash(`runtime 1.2 (protocol 3, sha256:${hex})\n`),
    hex,
  );
  assertEquals(
    versionHash("runtime 1.2 (protocol 3, from a source checkout)"),
    undefined,
  );
});

Deno.test("pythonAtLeast", () => {
  assertEquals(pythonAtLeast("3.12", "3.11"), true);
  assertEquals(pythonAtLeast("3.11\n", "3.11"), true);
  assertEquals(pythonAtLeast("3.9", "3.11"), false);
  assertEquals(pythonAtLeast("4.0", "3.11"), true);
});

Deno.test("shellQuote", () => {
  assertEquals(shellQuote("a b"), "'a b'");
  assertEquals(shellQuote("it's"), `'it'\\''s'`);
});

Deno.test("irApplyArgs: the action and the matrix's options", () => {
  assertEquals(irApplyArgs("run", {}), ["ir-apply", "run", "-"]);
  assertEquals(irApplyArgs("delete", { dryRun: true }), [
    "ir-apply",
    "delete",
    "--dry-run",
    "-",
  ]);
  assertEquals(
    irApplyArgs("run", {
      chassis: "h1",
      noCleanup: true,
      waitBackground: true,
    }),
    [
      "ir-apply",
      "run",
      "--host",
      "h1",
      "--no-cleanup",
      "--wait-background",
      "-",
    ],
  );
});
