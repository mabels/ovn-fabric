// Print OVN_FABRIC_* shell assignments for a source-checkout build.
//
//   eval "$(deno run --allow-read --allow-run --allow-env scripts/build-info-env.ts)"
import { buildInfo, buildInfoEnv } from "../src/build-info.ts";

const env = buildInfoEnv(await buildInfo(Deno.cwd()));
for (const [key, value] of Object.entries(env)) {
  console.log(`export ${key}='${value.replaceAll("'", "'\\''")}'`);
}
