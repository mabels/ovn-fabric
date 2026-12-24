// src/cli.ts — the CLI entry point.
// Library code: defines the command surface. Does not know about any
// concrete topology — the config module path is supplied at the
// command line, imported dynamically. The config module must export a
// NetworkDefinition (the return value of defineNetwork()), under any
// export name — the loader looks for the first export matching that
// shape rather than requiring a specific name, since defineNetwork
// already collects the hosts/routers/collision-domains and a second,
// separately named re-export of the same data would just be duplication.

import {
  array,
  boolean,
  command,
  extendType,
  flag,
  multioption,
  number,
  oneOf,
  option,
  optional,
  positional,
  run,
  string,
  subcommands,
} from "npm:cmd-ts@0.13.0";
import { pathToFileURL } from "node:url";

import { generatorInfo } from "./generator-info.ts";
import { buildGraph } from "./graph.ts";
import { toIR } from "./ir.ts";
import { buildJsonSchema } from "./protocol.ts";
import { buildRawJsonSchema } from "./raw.ts";
import { localPex } from "./pex.ts";
import { PEX_META } from "./pex_meta.ts";
import {
  applyIr,
  deploy,
  expectRunning,
  LOCAL,
  prepareHost,
  type SshTarget,
} from "./remote.ts";
import { parseRuntimeArgs, setRuntimeArgs } from "./runtime.ts";
import type { NetworkDefinition } from "./define.ts";
import type { Host, InterfaceKind } from "./types.ts";

function describeAccess(host: Host): string {
  // host.connectAddress (a derived string), not host.address (a
  // HostAddress object) — template-literal interpolation of an object
  // is valid TypeScript (implicit toString()) but silently wrong at
  // runtime ("[object Object]"), not something the type checker flags.
  return host.access.method === "ssh"
    ? `ssh ${host.access.user}@${host.connectAddress}`
    : `local`;
}

function describeInterface(ifc: InterfaceKind): string {
  switch (ifc.kind) {
    case "vlan": {
      const parent = typeof ifc.vlanParent === "string"
        ? ifc.vlanParent
        : ifc.vlanParent.name;
      return `vlan ${ifc.vlanId} on ${parent}` +
        (ifc.ifaceName ? ` (as ${ifc.ifaceName})` : "");
    }
    case "physical":
      return `physical ${ifc.name}`;
    case "xdp":
      return `xdp ${ifc.name}` +
        (ifc.mode ? ` (${ifc.mode})` : "");
    case "bridge-port":
      return `bridge-port ${ifc.port} on ${ifc.bridge}`;
    case "veth":
      return `veth ${ifc.ifaceName} <-> ${ifc.peerName}`;
    case "wireguard":
      return `wireguard ${ifc.ifaceName} -> ${ifc.config.peer.endpoint}`;
    case "zerotier":
      return `zerotier network ${ifc.networkId} (home ${ifc.instanceDir})`;
    case "dummy":
      return `dummy (placeholder, no real interface)`;
  }
}

function isNetworkDefinition(value: unknown): value is NetworkDefinition {
  return (
    typeof value === "object" &&
    value !== null &&
    "name" in value &&
    "allHosts" in value &&
    "allRouters" in value &&
    "allCollisionDomains" in value &&
    Array.isArray((value as NetworkDefinition).allHosts) &&
    Array.isArray((value as NetworkDefinition).allRouters) &&
    Array.isArray((value as NetworkDefinition).allCollisionDomains)
  );
}

// `--runtime key=val`, repeatable — parameters for the topology being
// loaded, which reads them back through runtime().args (src/runtime.ts).
// Parsed as part of the option's own type, so a malformed pair is
// reported like any other bad argument, before anything is loaded.
const runtimeArgs = multioption({
  long: "runtime",
  description: "A parameter for the topology, read there via " +
    "runtime().args — repeat the option for several",
  type: extendType(array(string), {
    displayName: "key=val",
    from: (pairs) => Promise.resolve(parseRuntimeArgs(pairs)),
  }),
});

async function loadConfig(
  configPath: string,
  args: Readonly<Record<string, string>>,
  fresh = false,
): Promise<NetworkDefinition> {
  // BEFORE the import: a topology is evaluated as it is imported, and
  // that is when it calls runtime().
  setRuntimeArgs(args);
  const resolved = await Deno.realPath(configPath);
  // pathToFileURL (not a hand-rolled "file://" + string template) is
  // deliberate: something in the JSR publish pipeline appears to
  // rewrite a literal `` `file://${resolved}` `` dynamic-import
  // specifier into a broken relative path (confirmed live, 2026-07-06
  // — v0.1.3/v0.1.4 were both published with that exact line silently
  // corrupted into `../../../../../../${resolved}`, despite the
  // committed source and a fresh git clone both showing the correct
  // "file://" form — the JSR manifest's own recorded file size for
  // src/cli.ts, 6020 bytes, matched the broken variant to the byte,
  // not the correct 6009-byte original). Constructing the URL via the
  // standard API instead of a string literal that merely starts with
  // "file://" sidesteps whatever static pattern that transform keys on.
  const url = pathToFileURL(resolved);
  // A changed topology is evaluated anew (serve-graph's reload).
  if (fresh) url.search = `?t=${Date.now()}`;
  const mod = await import(url.href);

  const found = Object.values(mod).find(isNetworkDefinition);
  if (!found) {
    throw new Error(
      `${configPath} does not export a NetworkDefinition ` +
        `(the return value of defineNetwork(...))`,
    );
  }
  return found;
}

const generate = command({
  name: "generate",
  description: "Load a topology config and report what it declares.",
  args: {
    configPath: positional({
      type: string,
      displayName: "config-path",
      description: "Path to a topology config module (e.g. config/topology.ts)",
    }),
    runtime: runtimeArgs,
  },
  handler: async ({ configPath, runtime }) => {
    const net = await loadConfig(configPath, runtime);

    console.log(`Loaded network: ${net.name} (from ${configPath})`);
    console.log(`  hosts: ${net.allHosts.length}`);
    for (const h of net.allHosts) {
      console.log(`    - ${h.name} [${describeAccess(h)}]`);
    }
    console.log(`  collision domains: ${net.allCollisionDomains.length}`);
    for (const d of net.allCollisionDomains) {
      console.log(`    - ${d.name}`);
    }
    console.log(`  routers: ${net.allRouters.length}`);
    for (const r of net.allRouters) {
      console.log(`    - ${r.name}`);
      for (const ep of r.endpoints) {
        const addrs = ep.ipaddrs.map((a) => a.toString());
        const ifaces = (ep.ifaces ?? [])
          .map((hi) => describeInterface(hi.iface))
          .join(", ");
        console.log(
          `        ${ep.name}: ls=${ep.l2Segment.name}` +
            (addrs.length > 0 ? ` addrs=[${addrs.join(", ")}]` : "") +
            (ifaces.length > 0 ? ` ifaces=[${ifaces}]` : ""),
        );
      }
    }
    if (net.allKernelRouters.length > 0) {
      console.log(
        `  kernel routers: ${net.allKernelRouters.length} ` +
          `(${net.allKernelRouters.map((k) => k.name).join(", ")})`,
      );
    }
  },
});

const generateIr = command({
  name: "generate-ir",
  description: "Emit the desired-state IR (toIR(), src/ir.ts) as JSON: one " +
    "{id, kind, key, data} node per host/collision-domain/router-port, " +
    "the same envelope shape the reconciler produces from live state. " +
    "Feed this to the runtime: `fabric ir-apply run` on the host.",
  args: {
    configPath: positional({
      type: string,
      displayName: "config-path",
      description: "Path to a topology config module (e.g. config/topology.ts)",
    }),
    runtime: runtimeArgs,
  },
  handler: async ({ configPath, runtime }) => {
    const net = await loadConfig(configPath, runtime);
    const nodes = toIR(net);
    console.log(
      JSON.stringify(
        {
          kind: "IrCollection",
          collection: Object.values(nodes),
          generator: await generatorInfo(),
        },
        null,
        2,
      ),
    );
  },
});

// ── serve-graph: the topology as a graph in the browser ─────────────
// The page (ui/graph, bundled when it starts) and
// /graph.json (src/graph.ts), built from the topology on every request: an
// edit shows on the page's Reload.
// The page's files (ui/graph). main.js is main.tsx bundled for the
// browser when serve-graph starts (`deno bundle`, held in memory).
const GRAPH_UI = new URL("../ui/graph/", import.meta.url);
const GRAPH_FILES: Readonly<Record<string, { path: string; type: string }>> = {
  "/index.html": { path: "index.html", type: "text/html; charset=utf-8" },
  "/style.css": { path: "style.css", type: "text/css; charset=utf-8" },
};
const JS = "text/javascript; charset=utf-8";

async function bundleGraphUi(): Promise<string> {
  const main = new URL("main.tsx", GRAPH_UI);
  const out = await new Deno.Command(Deno.execPath(), {
    args: ["bundle", "--platform", "browser", "--minify", main.pathname],
    stdout: "piped",
    stderr: "piped",
  }).output();
  if (!out.success) {
    throw new Error(
      `bundling ${main.pathname} failed:\n${
        new TextDecoder().decode(out.stderr)
      }`,
    );
  }
  return new TextDecoder().decode(out.stdout);
}

const serveGraph = command({
  name: "serve-graph",
  description: "Serve a page that draws the topology: segments, routers, " +
    "kernel routers and workloads, with their addresses and routes.",
  args: {
    configPath: positional({
      type: string,
      displayName: "config-path",
      description: "Path to a topology config module (e.g. config/topology.ts)",
    }),
    runtime: runtimeArgs,
    port: option({ type: number, long: "port", defaultValue: () => 8090 }),
    hostname: option({
      type: string,
      long: "hostname",
      description: "Where to listen (default 127.0.0.1: this machine only)",
      defaultValue: () => "127.0.0.1",
    }),
  },
  handler: async ({ configPath, runtime, port, hostname }) => {
    const mainJs = await bundleGraphUi();
    Deno.serve({ port, hostname }, async (req) => {
      const path = new URL(req.url).pathname;
      if (path === "/main.js") {
        return new Response(mainJs, { headers: { "content-type": JS } });
      }
      if (path === "/graph.json") {
        try {
          const graph = buildGraph(await loadConfig(configPath, runtime, true));
          return Response.json(graph);
        } catch (err) {
          return Response.json({ error: String(err) }, { status: 500 });
        }
      }
      const file = GRAPH_FILES[path === "/" ? "/index.html" : path];
      if (file !== undefined) {
        const body = await Deno.readFile(new URL(file.path, GRAPH_UI));
        return new Response(body, { headers: { "content-type": file.type } });
      }
      return new Response("not found", { status: 404 });
    });
  },
});

// ── generate-pytypes: the protocol, TS -> Python ────────────────────
// src/protocol.ts's ArkType schema is the one contract both languages
// agree on for the desired-state IR crossing the boundary (toIR()'s
// JSON -> fabric/emit.py) — the stabilizing factor against
// version skew between the two sides, built and deployed independently.
// This command regenerates BOTH artifacts from that one schema:
// protocol/ir-nodes.schema.json (JSON Schema, draft 2020-12) and
// protocol/generated.py (plain stdlib dataclasses via datamodel-
// codegen) — bootstrapping a build-only .venv-build/ with
// datamodel-code-generator installed if it isn't already there.
//
// .venv-build/ is build-time-only tooling on GENERATOR hardware, never
// shipped to a router — same "zero pip-installed dependencies on the
// router itself" boundary the eventual single-file deployer engine
// needs (ADR 0002, "Type stability across the TypeScript/Python
// boundary": the generated dataclasses module imports only
// dataclasses/enum/typing from stdlib).

const BUILD_VENV = ".venv-build";
const SCHEMA_PATH = "protocol/ir-nodes.schema.json";
const GENERATED_PY_PATH = "protocol/generated.py";
const RAW_SCHEMA_PATH = "protocol/raw-snapshot.schema.json";
const RAW_GENERATED_PY_PATH = "protocol/raw_generated.py";

async function pathExists(path: string): Promise<boolean> {
  try {
    await Deno.stat(path);
    return true;
  } catch {
    return false;
  }
}

async function runCommand(cmd: string, args: string[]): Promise<void> {
  const { success, stderr } = await new Deno.Command(cmd, {
    args,
    stderr: "piped",
  }).output();
  if (!success) {
    throw new Error(
      `${cmd} ${args.join(" ")} failed:\n${new TextDecoder().decode(stderr)}`,
    );
  }
}

/** Bootstraps .venv-build/ (creates it, installs datamodel-code-
 * generator) only when it isn't already usable — every subsequent
 * `generate-pytypes` run reuses the same venv instead of reinstalling. */
async function ensureDatamodelCodegen(): Promise<string> {
  const codegenPath = `${BUILD_VENV}/bin/datamodel-codegen`;
  if (await pathExists(codegenPath)) return codegenPath;

  if (!await pathExists(BUILD_VENV)) {
    console.error(
      `# creating build-only venv at ${BUILD_VENV}/ (never shipped to a router)`,
    );
    await runCommand("python3", ["-m", "venv", BUILD_VENV]);
  }

  console.error(`# installing datamodel-code-generator into ${BUILD_VENV}/`);
  await runCommand(`${BUILD_VENV}/bin/pip`, [
    "install",
    "--quiet",
    "datamodel-code-generator",
  ]);

  return codegenPath;
}

const generatePytypes = command({
  name: "generate-pytypes",
  description: "Regenerate the protocol between ovn-fabric's TypeScript and " +
    "Python halves (src/protocol.ts's ArkType schema for the " +
    "desired-state IR): writes protocol/ir-nodes.schema.json, then " +
    "runs datamodel-codegen (bootstrapping a build-only .venv-build/ " +
    "with it installed, if needed) to produce protocol/generated.py " +
    "— plain stdlib dataclasses, build-time-only, never shipped to a " +
    "router.",
  args: {},
  handler: async () => {
    const schema = buildJsonSchema();

    await Deno.mkdir("protocol", { recursive: true });
    await Deno.writeTextFile(
      SCHEMA_PATH,
      JSON.stringify(schema, null, 2) + "\n",
    );
    console.error(`wrote ${SCHEMA_PATH}`);

    const codegen = await ensureDatamodelCodegen();
    await runCommand(codegen, [
      "--input",
      SCHEMA_PATH,
      "--input-file-type",
      "jsonschema",
      "--output",
      GENERATED_PY_PATH,
      "--output-model-type",
      "dataclasses.dataclass",
      "--target-python-version",
      "3.11",
      "--disable-timestamp",
    ]);
    console.error(`wrote ${GENERATED_PY_PATH}`);

    const rawSchema = buildRawJsonSchema();
    await Deno.writeTextFile(
      RAW_SCHEMA_PATH,
      JSON.stringify(rawSchema, null, 2) + "\n",
    );
    console.error(`wrote ${RAW_SCHEMA_PATH}`);
    await runCommand(codegen, [
      "--input",
      RAW_SCHEMA_PATH,
      "--input-file-type",
      "jsonschema",
      "--output",
      RAW_GENERATED_PY_PATH,
      "--output-model-type",
      "dataclasses.dataclass",
      "--target-python-version",
      "3.11",
      "--disable-timestamp",
    ]);
    console.error(`wrote ${RAW_GENERATED_PY_PATH}`);
  },
});

// ── deploy: the runtime and the IR onto a host (ADR 0016 §4) ──────
// One command for everything that goes onto a host: the runtime (this
// package's fabric.pex, src/pex.ts) is checked every time and deployed when
// the host runs another one; with --topology, the IR built from it is then
// handed to `fabric ir-apply <action>` there. ssh and scp are the system's,
// so ~/.ssh/config, keys and agents work as usual.
const ACTIONS = ["run", "create", "delete", "prepare"] as const;

/** A refused or missing PEX is an error message, not a stack trace. */
async function reported(work: () => Promise<number>): Promise<void> {
  try {
    Deno.exitCode = await work();
  } catch (e) {
    if (!(e instanceof Error)) throw e;
    console.error(`error: ${e.message}`);
    Deno.exitCode = 1;
  }
}

const deployCmd = command({
  name: "deploy",
  description: "Onto a host: make sure it runs this package's runtime " +
    "(deployed only when it runs another one), then — with --topology — " +
    "build the IR here and `fabric ir-apply <action>` it there.",
  args: {
    host: option({
      long: "host",
      type: optional(string),
      description: "The host over ssh, e.g. root@192.0.2.10",
    }),
    local: flag({
      long: "local",
      type: boolean,
      description: "This machine itself instead of a host over ssh " +
        "(run as root on the router, e.g. with the ovn-fabric binary)",
    }),
    topology: option({
      long: "topology",
      type: optional(string),
      description: "A topology config module (e.g. config/topology.ts); " +
        "without it, only the runtime is deployed",
    }),
    action: option({
      long: "action",
      type: optional(oneOf(ACTIONS)),
      description: "What the host does: run (converge to the IR, the " +
        "default), create, delete (rewind it), or prepare (install every " +
        "dependency before the network changes — without --topology all " +
        "ovn-fabric knows, with it what this host needs)",
    }),
    runtime: runtimeArgs,
    chassis: option({
      long: "chassis",
      type: optional(string),
      description: "Which of the IR's hosts the runtime applies " +
        "(ir-apply --host; default: the runtime's hostname)",
    }),
    dryRun: flag({
      long: "dry-run",
      type: boolean,
      description: "ir-apply --dry-run: describe what it would do",
    }),
    noCleanup: flag({
      long: "no-cleanup",
      type: boolean,
      description: "ir-apply --no-cleanup: keep the leftovers",
    }),
    waitBackground: flag({
      long: "wait-background",
      type: boolean,
      description: "ir-apply --wait-background: wait for the run's " +
        "background job",
    }),
    saveIr: option({
      long: "save-ir",
      type: optional(string),
      description: "Also write the IR sent to the host to this file",
    }),
    port: option({
      long: "port",
      type: optional(number),
      description: "The host's ssh port (default 22)",
    }),
    pex: option({
      long: "pex",
      type: optional(string),
      description: "Deploy this PEX file instead of the one this package " +
        "carries",
    }),
    force: flag({
      long: "force",
      type: boolean,
      description: "Deploy the runtime even when the host already runs it",
    }),
    noDeploy: flag({
      long: "no-deploy",
      type: boolean,
      description: "Never deploy the runtime: the host must already run " +
        "the one this package carries",
    }),
  },
  handler: (a) =>
    reported(async () => {
      const preparing = a.action === "prepare";
      if (preparing) {
        const runOnly = [
          a.dryRun && "--dry-run",
          a.noCleanup && "--no-cleanup",
          a.waitBackground && "--wait-background",
        ].filter((x): x is string => typeof x === "string");
        if (runOnly.length > 0) {
          throw new Error(`${runOnly.join(", ")}: not with --action prepare`);
        }
      }
      if (a.topology === undefined) {
        const irOnly = [
          a.action !== undefined && !preparing && "--action",
          a.chassis !== undefined && "--chassis",
          a.dryRun && "--dry-run",
          a.noCleanup && "--no-cleanup",
          a.waitBackground && "--wait-background",
          a.saveIr !== undefined && "--save-ir",
          a.runtime && Object.keys(a.runtime).length > 0 && "--runtime",
        ].filter((x): x is string => typeof x === "string");
        if (irOnly.length > 0) {
          throw new Error(`${irOnly.join(", ")}: needs --topology`);
        }
      }
      if ((a.host === undefined) === !a.local) {
        throw new Error("give either --host USER@HOST or --local");
      }
      if (a.local && a.port !== undefined) {
        throw new Error("--port: not with --local");
      }
      if (a.force && a.noDeploy) {
        throw new Error("--force and --no-deploy: choose one");
      }
      // The IR first: a topology that does not load stops before the host
      // is touched.
      let ir: string | undefined;
      if (a.topology !== undefined) {
        const net = await loadConfig(a.topology, a.runtime);
        ir = JSON.stringify(
          {
            kind: "IrCollection",
            collection: Object.values(toIR(net)),
            generator: await generatorInfo(),
          },
          null,
          2,
        );
        if (a.saveIr !== undefined) {
          await Deno.writeTextFile(a.saveIr, ir + "\n");
        }
      }
      const host: SshTarget = a.host === undefined
        ? LOCAL
        : a.port !== undefined
        ? { target: a.host, port: a.port }
        : { target: a.host };
      const ready = a.noDeploy
        ? await expectRunning(host, PEX_META.sha256)
        : await deploy(host, await localPex(a.pex), {
          force: a.force,
          minPython: PEX_META.minPython,
        });
      if (ready !== 0) return ready;
      if (a.action === "prepare") return prepareHost(host, ir, a.chassis);
      if (ir === undefined) return ready;
      return applyIr(host, ir, a.action ?? "run", {
        dryRun: a.dryRun,
        ...(a.chassis !== undefined ? { chassis: a.chassis } : {}),
        noCleanup: a.noCleanup,
        waitBackground: a.waitBackground,
      });
    }),
});

const app = subcommands({
  name: "ovn-fabric",
  description: "Declarative OVN/OVS topology generator CLI",
  cmds: {
    generate,
    "generate-ir": generateIr,
    "serve-graph": serveGraph,
    "generate-pytypes": generatePytypes,
    deploy: deployCmd,
  },
});

if (import.meta.main) {
  await run(app, Deno.args);
}
