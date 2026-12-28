// fabric/schema/protocol.ts — the parts of fabric's services: their
// requests, responses and events. They travel next to the runtime's own
// parts (MsgHeader, LogMsg, ErrorRes: runtime/schema/protocol.ts) in a
// message's collection.
//
// This schema is not ovn-fabric's IR (src/protocol.ts), though IrCollection
// carries that IR (ADR 0007). Python dataclasses are generated from it by
// `deno run -A fabric/schema/generate.ts`.

import { type } from "arktype";
import {
  DepDockerDaemon,
  DepDockerMirror,
  DepRepo,
  DepSysctl,
  IRNode,
  PackageManager,
} from "../../src/protocol.ts";

export const VersionReq = type({
  kind: "'VersionReq'",
});

export const VersionRes = type({
  kind: "'VersionRes'",
  // The package release version (from deno.json/package.json, tag-derived in
  // CI; 0.0.0 in a source checkout) — baked into the PEX at build time.
  runtime: "string",
  protocol: "number.integer",
  // The sha256 of the PEX the runtime runs from (ADR 0012) — absent when it
  // runs from a source checkout.
  "hash?": "string",
  // Build provenance baked into the PEX (fabric/bundle.py) — absent when it
  // runs from a source checkout.
  "commit?": "string",
  "dirty?": "boolean",
});

// ── system dependency resolver (fabric/services/sysdeps.py) ─────────────────

/** Where one system dependency ended up: installed and usable, not
 * there within the request's timeout (the install may still finish), or
 * the install failed. */
export const SystemDepState = type("'ready' | 'timeout' | 'failed'");

export const DepStatus = type({
  dep: "string",
  state: SystemDepState,
  "message?": "string",
});

/** Make these system dependencies (apt packages) present. `timeout` in
 * seconds; without it the request waits as long as the installs take. */
export const ResolveSystemDepsReq = type({
  kind: "'ResolveSystemDepsReq'",
  /** The host's package manager — named by the host's config (the IR's
   * infra.host os), never detected. */
  packageManager: PackageManager,
  deps: "string[]",
  // Enabled before the packages are installed (dnf only, for now).
  "repositories?": DepRepo.array(),
  "timeout?": "number",
});

/** Emitted (with the request's reqId) as each dependency settles. */
export const ResolveSystemDep = type({
  kind: "'ResolveSystemDep'",
  dep: "string",
  state: SystemDepState,
  "message?": "string",
});

/** The final answer: one status per requested dependency. */
export const ResolveSystemDepsRes = type({
  kind: "'ResolveSystemDepsRes'",
  deps: DepStatus.array(),
});

// ── docker prepare pipeline (fabric/services/docker.py) ─────────────────────

/** One image a host runs: built from `dockerfile` when given, else pulled. */
export const ImageSpec = type({
  image: "string",
  "dockerfile?": "string",
});

export const ImageState = type("'ready' | 'failed'");

export const ImageStatus = type({
  image: "string",
  state: ImageState,
  "message?": "string",
});

/** Make docker usable (its system dependencies resolved, the daemon
 * reachable), then make every image present (pull or build). */
export const DockerPrepareReq = type({
  kind: "'DockerPrepareReq'",
  images: ImageSpec.array(),
  /** To make docker's own packages present first; without it, docker
   * must already be installed (only its daemon is waited for). */
  "packageManager?": PackageManager,
});

/** Emitted (with the request's reqId) once docker and every image are
 * ready — what a service that runs the IR waits for. */
export const DockerReady = type({
  kind: "'DockerReady'",
  images: ImageStatus.array(),
});

/** The final answer: one status per requested image. */
export const DockerPrepareRes = type({
  kind: "'DockerPrepareRes'",
  images: ImageStatus.array(),
});

// ── docker run (fabric/services/docker_run.py) ──────────────────────────────

export const EnvVar = type({ name: "string", value: "string" });

export const Mount = type({
  host: "string",
  container: "string",
  "readOnly?": "boolean",
});

/** A file the container gets, bind-mounted read-only at `path`. */
export const ContainerFile = type({ path: "string", content: "string" });

/** One container to run, with its options from the IR. Its image is made
 * present first (DockerPrepareReq): built from `dockerfile`, else pulled. */
export const ContainerSpec = type({
  name: "string",
  image: "string",
  "dockerfile?": "string",
  "command?": "string[]",
  "privileged?": "boolean",
  "network?": "string",
  "env?": EnvVar.array(),
  "mounts?": Mount.array(),
  "files?": ContainerFile.array(),
  /** Extra `docker run` flags, as the IR gives them. */
  "flags?": "string[]",
});

/** Run a container. By default the request ends once it is started: the
 * runtime owns it from then on (follows it into its own log, removes it
 * when it stops, stops it when the runtime stops). With `follow` the
 * request owns it instead and lasts until it stops: its stdout/stderr come
 * as LogMsg (info/warn); ending the request early (the client goes away)
 * stops it. Its lifecycle comes as DockerContainer events either way. */
export const DockerRunReq = type({
  kind: "'DockerRunReq'",
  container: ContainerSpec,
  "follow?": "boolean",
  /** As DockerPrepareReq's. */
  "packageManager?": PackageManager,
});

export const ContainerState = type(
  "'starting' | 'started' | 'stopped' | 'failed'",
);

/** A lifecycle step of the container (with the request's reqId). */
export const DockerContainer = type({
  kind: "'DockerContainer'",
  name: "string",
  state: ContainerState,
  "exitCode?": "number.integer",
  "message?": "string",
});

/** The final answer: how the container ended. */
export const DockerRunRes = type({
  kind: "'DockerRunRes'",
  name: "string",
  state: ContainerState,
  "exitCode?": "number.integer",
  "message?": "string",
});

// ── abstract dependencies (fabric/services/abstract_deps.py) ───────────────

/** What a dependency needs configured before its packages — its pre
 * phase (ADR 0014 §3): a sysctl, docker's daemon.json keys and mirrors. */
export const DepConfigEntry = DepSysctl.or(DepDockerDaemon).or(DepDockerMirror);

/** An abstract dependency ("ovn", "docker"). Without `systemDeps` the
 * service's own table says which system dependencies (apt packages) it
 * means; with them the request says so (e.g. the IR's per-host choice:
 * `ovn` on the central is ovn-central + ovn-host). `config` is made true
 * before any package is installed. */
export const AbstractDepSpec = type({
  name: "string",
  "systemDeps?": "string[]",
  "config?": DepConfigEntry.array(),
});

/** Resolve these abstract dependencies: their system dependencies are
 * made present (one ResolveSystemDepsReq for all of them). */
export const AbstractDepsReq = type({
  kind: "'AbstractDepsReq'",
  /** As ResolveSystemDepsReq's: picks the packages' column. */
  packageManager: PackageManager,
  deps: AbstractDepSpec.array(),
  // Every repository named by the effective dependencies, host-global.
  "repositories?": DepRepo.array(),
  "timeout?": "number",
});

export const AbstractDepStatus = type({
  name: "string",
  state: SystemDepState,
  deps: DepStatus.array(),
});

/** Emitted (with the request's reqId) as each abstract dependency
 * settles: ready once all its system dependencies are, else failed or
 * timeout as the worst of them. */
export const AbstractDep = type({
  kind: "'AbstractDep'",
  name: "string",
  state: SystemDepState,
  deps: DepStatus.array(),
});

/** Emitted once every requested abstract dependency is ready. */
export const AbstractDepsReady = type({
  kind: "'AbstractDepsReady'",
  names: "string[]",
});

/** The final answer: one status per requested abstract dependency. */
export const AbstractDepsRes = type({
  kind: "'AbstractDepsRes'",
  deps: AbstractDepStatus.array(),
});

// ── IR manager (fabric/services/ir.py) ──────────────────────────────────

/** The CLI/generator that produced an IR. */
export const IrGenerator = type({
  version: "string",
  "commit?": "string",
  "dirty?": "boolean",
});

/** The IR as a part: its nodes, typed by ovn-fabric's own IR schema
 * (src/protocol.ts), and the generator that produced it (metadata, not
 * part of the content hash). */
export const IrCollection = type({
  kind: "'IrCollection'",
  collection: IRNode.array(),
  "generator?": IrGenerator,
});

/** What storing did: a new IR, the same content again, or the name now
 * points to different content. */
export const IrPutStatus = type("'created' | 'unchanged' | 'replaced'");

export const IrInfo = type({
  /** Its name — or its hash, when it was stored without one. */
  name: "string",
  /** sha256 of the normalized IR: "sha256:<hex>". */
  hash: "string",
  nodes: "number.integer",
  /** The infra.host names in it. */
  hosts: "string[]",
  bytes: "number.integer",
  /** When this content was stored (seconds since the epoch). */
  storedAt: "number",
  /** The CLI/generator that produced it, when it was stored with one. */
  "generator?": IrGenerator,
});

/** Validate, normalize and store an IR — under `name`, or (without one)
 * under its hash. */
export const IrPutReq = type({
  kind: "'IrPutReq'",
  "name?": "string",
  ir: IrCollection,
});

export const IrPutRes = type({
  kind: "'IrPutRes'",
  /** The name it is stored under: the given one, or its hash. */
  name: "string",
  hash: "string",
  nodes: "number.integer",
  status: IrPutStatus,
  /** The hash the name pointed to before (status replaced). */
  "previous?": "string",
});

export const IrListReq = type({ kind: "'IrListReq'" });

export const IrListRes = type({
  kind: "'IrListRes'",
  irs: IrInfo.array(),
});

/** `ref` is a name or a hash. */
export const IrGetReq = type({ kind: "'IrGetReq'", ref: "string" });

export const IrGetRes = type({
  kind: "'IrGetRes'",
  info: IrInfo,
  ir: IrCollection,
});

/** Remove a name — or, by hash, an IR stored without one (refused while
 * names still point to it). Content goes once nothing refers to it. */
export const IrDeleteReq = type({ kind: "'IrDeleteReq'", ref: "string" });

export const IrDeleteRes = type({
  kind: "'IrDeleteRes'",
  name: "string",
  hash: "string",
});

// ── IR apply (fabric/services/apply.py) ─────────────────────────────────

/** What applying does: create what the IR declares, or delete it (rewound).
 * Later: 'reconcile' (diff against what is there). */
/** create and delete as declared; run converges the host to the IR that is
 * deployed: it creates what is missing from the live RawIR — for the
 * primitives that are reconciled so far — and leaves the rest alone. */
export const ApplyAction = type("'create' | 'delete' | 'run'");

/** A value captured during the run, JSON-encoded, handed between units. */
export const UnitValue = type({ name: "string", json: "string" });

/** Apply a stored IR on this host. */
export const IrApplyReq = type({
  kind: "'IrApplyReq'",
  /** A stored IR: its hash or its name (IrPutReq first). */
  ref: "string",
  action: ApplyAction,
  /** Which of the IR's infra.hosts this runtime is. Default: the runtime's
   * own (from `serve --host`, else its hostname). */
  "host?": "string",
  /** Only describe what would run (per unit of work), run nothing. */
  "dryRun?": "boolean",
  /** Seconds one command may run before it is killed and its unit has
   * failed (a command may set its own); 0: no limit. Default: 300. */
  "commandTimeout?": "number",
  /** delete: keep the store's name `deployed` pointing to the deleted IR
   * (by default a delete of the deployed IR drops the name). */
  "keepDeployed?": "boolean",
  /** run: keep what is ours on the host but no step of the IR fulfilled
   * (by default it is removed once every unit is done). */
  "noCleanup?": "boolean",
  /** How many images are built or pulled at once in the background
   * (ADR 0012 §4); 0 or absent: all at once. */
  "imageJobs?": "number.integer",
  /** The part a create or a run leaves behind (ADR 0012 §3): only the
   * units of the scopes with an image — the images first, then each
   * container and what is in it, in plan order. A create or a run starts
   * it itself, as a job, once its network is done. */
  "background?": "boolean",
  /** Values captured before (the network part's, for its background). */
  "inputs?": UnitValue.array(),
});

export const ApplyState = type(
  "'pending' | 'running' | 'done' | 'failed' | 'skipped'",
);

/** One unit of work of an apply: a scope of the IR on this host
 * (host, configure, a router, a workload, the cluster objects, …). */
export const ApplyUnit = type({
  name: "string",
  state: ApplyState,
  /** Operations it ran (or would run, dry-run). */
  "operations?": "number.integer",
  "message?": "string",
});

/** Emitted (with the request's reqId) as each unit of work changes state;
 * its commands and their output come as LogMsg from it, as usual. */
export const IrApplyProgress = type({
  kind: "'IrApplyProgress'",
  unit: ApplyUnit,
});

export const IrApplyOutcome = type("'done' | 'failed'");

/** The job a create or a run left behind (ADR 0012 §3): its images and
 * workloads. `fabric follow <reqId>`. */
export const BackgroundJob = type({
  reqId: "string",
  units: "string[]",
  /** A job of an earlier run with the same work goes on (§5). */
  "kept?": "boolean",
});

/** The final answer: what was applied, and how each unit of work ended. */
export const IrApplyRes = type({
  kind: "'IrApplyRes'",
  /** The IR's hash: what was really applied, whatever `ref` was. */
  hash: "string",
  action: ApplyAction,
  host: "string",
  /** The network's outcome (ADR 0012 §3) — the background job reports
   * its own. */
  state: IrApplyOutcome,
  units: ApplyUnit.array(),
  "background?": BackgroundJob,
});

// ── status (ADR 0012 §3) ──────────────────────────────────────────────────

export const StatusReq = type({ kind: "'StatusReq'" });

/** Who started an apply: a client, the runtime at boot, the runtime
 * bringing a container back, or a create/run leaving its background job. */
export const ApplyWhy = type("'client' | 'boot' | 'repair' | 'background'");

export const TrackState = type("'running' | 'done' | 'failed' | 'released'");

/** One apply as the runtime remembers it. */
export const ApplyTrack = type({
  reqId: "string",
  action: ApplyAction,
  hash: "string",
  why: ApplyWhy,
  state: TrackState,
  startedAt: "number",
  "finishedAt?": "number",
  /** Each unit's last state (the background job's; empty for others). */
  units: ApplyUnit.array(),
});

/** A container of the applied IR, as the runtime keeps it alive. */
export const ContainerStatus = type({
  name: "string",
  /** The plan's unit that starts it. */
  unit: "string",
  /** docker's state (running, exited, …) or 'missing'. */
  state: "string",
  restarts: "number.integer",
  "lastRestart?": "number",
  /** When it is started again at the earliest (it keeps dying: backoff). */
  "nextRestart?": "number",
});

export const StatusRes = type({
  kind: "'StatusRes'",
  host: "string",
  "bootId?": "string",
  /** The IR named `deployed`, and the one the last create or run applied
   * (none after a delete): containers are kept alive only when they are
   * the same. */
  "deployed?": "string",
  "applied?": "string",
  "lastApply?": ApplyTrack,
  "background?": ApplyTrack,
  supervising: "boolean",
  containers: ContainerStatus.array(),
});

// ── unit executor (fabric/services/unit.py) ──────────────────────────────
// A unit of work is data: its steps are the lifecycle operations of the
// deployer (fabric/lifecycle.py), serialized. The executor turns them
// back into those operations and runs them on a LifecycleController:
// create forward (strict), delete rewound (best effort).

/** A value produced by a Capture of this run (deployer's RuntimeRef):
 * filled in right before the operation using it runs. `key` picks one
 * field of a captured result object. */
export const RefArg = type({ ref: "string", "key?": "string" });

export const Arg = type("string").or(RefArg);

export const StepCommand = type({
  label: "string",
  argv: Arg.array(),
  "optional?": "boolean",
  /** Seconds it may run before it is killed and has failed; default: the
   * run's commandTimeout; 0: no limit. */
  "timeout?": "number",
});

/** What a step creates in the object graph (ADR 0006); `fields` is JSON. */
export const RawNode = type({ id: "string", kind: "string", fields: "string" });

/** Who decides, in a run, whether a step is applied, skipped or replaced.
 * Without one: its footprint against the RawIR graph (fabric/desired.py),
 * decided by apply before the unit. The others are decided by the unit
 * executor right before the step, from the step's own live state
 * (fabric/decide.py) — the generator picks one per primitive. */
export const AlwaysDecide = type({
  /** Applied every run (a sysctl, an image build: no undo, idempotent). */
  kind: "'always'",
});
export const WireguardDecide = type({
  kind: "'wireguard'",
  netns: "string",
  iface: "string",
  confPath: "string",
  /** sha256 (hex) of the config it brings up, as the file is written —
   * compared with the file on the host (the config holds its key). */
  confSha256: "string",
});
export const DockerContainerDecide = type({
  kind: "'docker.container'",
  name: "string",
  image: "string",
  /** A hash of everything it is run with — set as the container's label. */
  spec: "string",
});
export const DockerImageDecide = type({
  kind: "'docker.image'",
  image: "string",
  /** A hash of what it is built from — set as the image's label. */
  spec: "string",
});
export const DockerPullDecide = type({
  /** Pulled while deciding (the container's decider compares with it). */
  kind: "'docker.pull'",
  image: "string",
});
export const DockerExecDecide = type({
  kind: "'docker.exec'",
  /** Applied when this container was applied or replaced in the unit. */
  container: "string",
});
export const DhclientDecide = type({
  kind: "'dhclient'",
  netns: "string",
  dev: "string",
  /** The pid file dhclient writes; matched with the process's netns and
   * command line to tell whether it is running. */
  pid: "string",
});
export const StepDecide = AlwaysDecide.or(WireguardDecide).or(
  DockerContainerDecide,
).or(DockerImageDecide).or(DockerPullDecide).or(DockerExecDecide).or(
  DhclientDecide,
);

export const PrimitiveStep = type({
  kind: "'Primitive'",
  key: "string",
  nodes: RawNode.array(),
  create: StepCommand.array(),
  delete: StepCommand.array(),
  "decide?": StepDecide,
});

export const WriteFileStep = type({
  kind: "'WriteFile'",
  path: "string",
  content: "string",
  "mode?": "number.integer",
  /** Written only when missing: a seed the app keeps up to date itself
   * (a tailscaled.state) — never written over. */
  "keep?": "boolean",
  /** Its owner and group (uid/gid), set before it is in place. */
  "uid?": "number.integer",
  "gid?": "number.integer",
});

export const CaptureStep = type({
  kind: "'Capture'",
  name: "string",
  label: "string",
  argv: Arg.array(),
  "optional?": "boolean",
  "retries?": "number.integer",
  "restartUnit?": "string",
  "resultKey?": "string",
});

export const SymlinkNetnsStep = type({
  kind: "'SymlinkNetns'",
  container: "string",
  pid: Arg,
});

/** A directory: created with its parents; deleted with its content when
 * owned, else only while empty (with its empty parents). */
export const DirectoryStep = type({
  kind: "'Directory'",
  path: "string",
  "owned?": "boolean",
  "user?": "number.integer",
  "group?": "number.integer",
  "mode?": "string",
});

/** The mode of a file, octal ("600"). */
export const ChmodStep = type({
  kind: "'Chmod'",
  path: "string",
  mode: "string",
});

/** A path that only goes away: removed on delete (a tree if recursive). */
export const RemovePathStep = type({
  kind: "'RemovePath'",
  path: "string",
  "recursive?": "boolean",
});

export const UnitStepSpec = PrimitiveStep.or(WriteFileStep).or(CaptureStep).or(
  SymlinkNetnsStep,
).or(DirectoryStep).or(ChmodStep).or(RemovePathStep);

/** One unit of work: a section of the IR's declarations on this host
 * ("router port: lrp-x (home)"). */
export const Unit = type({
  /** The section: "<kind>: <name>". */
  name: "string",
  kind: "string",
  /** The IR node it comes from, if one. */
  "key?": "string",
  /** What it belongs to: "configure", "cluster", or the router/workload it
   * is part of. A unit needs the units before it in its scope. */
  "scope?": "string",
  steps: UnitStepSpec.array(),
});

export const UnitExecReq = type({
  kind: "'UnitExecReq'",
  unit: Unit,
  action: ApplyAction,
  /** Values captured by earlier units, for this one's refs. */
  "inputs?": UnitValue.array(),
  "host?": "string",
  /** Describe the commands, run nothing. */
  "dryRun?": "boolean",
  /** As IrApplyReq's. */
  "commandTimeout?": "number",
  /** Steps (by index) not to run: their object is already there — apply
   * found their predicted RawIR in the live RawIR (fabric/desired.py). */
  "skip?": "number.integer[]",
  /** run: steps with their own `decide` are decided here, right before
   * they run (create applies every step). */
  "decide?": "boolean",
});

export const Decision = type("'skip'|'apply'|'replace'");

/** What the executor decided for a step with its own `decide`. */
export const StepDecision = type({
  index: "number.integer",
  decision: Decision,
});

export const UnitExecRes = type({
  kind: "'UnitExecRes'",
  unit: "string",
  state: IrApplyOutcome,
  "message?": "string",
  /** Every value known after the unit (inputs and its own captures). */
  outputs: UnitValue.array(),
  "decisions?": StepDecision.array(),
});
