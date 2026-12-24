import { assertEquals } from "jsr:@std/assert@1";

import { buildInfo, buildInfoEnv } from "./build-info.ts";
import { generatorInfo } from "./generator-info.ts";

Deno.test("buildInfo: env overrides win", async () => {
  assertEquals(
    await buildInfo("/nonexistent", {
      OVN_FABRIC_COMMIT: "abc123",
      OVN_FABRIC_DIRTY: "1",
      OVN_FABRIC_VERSION: "1.2.3",
    }),
    { commit: "abc123", dirty: true, release: "1.2.3" },
  );
});

Deno.test("buildInfo: absent deno.json has no release", async () => {
  assertEquals(
    await buildInfo("/nonexistent-ovn-fabric-test", {
      OVN_FABRIC_COMMIT: "abc123",
      OVN_FABRIC_DIRTY: "false",
    }),
    { commit: "abc123", dirty: false, release: "" },
  );
});

Deno.test("buildInfoEnv: serialises for the bundler", () => {
  assertEquals(buildInfoEnv({ commit: "a", dirty: false, release: "1.0.0" }), {
    OVN_FABRIC_COMMIT: "a",
    OVN_FABRIC_DIRTY: "false",
    OVN_FABRIC_VERSION: "1.0.0",
  });
});

Deno.test("generatorInfo: env supplies generator release and commit", async () => {
  assertEquals(
    await generatorInfo({
      OVN_FABRIC_COMMIT: "abc123",
      OVN_FABRIC_DIRTY: "true",
      OVN_FABRIC_VERSION: "0.9.0",
    }),
    { version: "0.9.0", commit: "abc123", dirty: true },
  );
});
