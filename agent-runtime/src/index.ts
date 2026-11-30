/**
 * Composition root for the agent-runtime sidecar (Task 17).
 *
 * This file's only job is to construct every piece Tasks 7-16 already built
 * and wire their callbacks/event flow together, then register a clean
 * shutdown order -- no business logic of its own. The one deliberate
 * exception (per this task's own spec) is routing an inbound
 * `voice.transcript.final` RealtimeEvent into a durable Task Nest entry,
 * which itself lives in its own small module (./tasks/inbound-event-router.js),
 * not inline here.
 *
 * `createAgentRuntime()` is importable and startable in-process (no
 * subprocess required), so integration tests can start/stop a real instance
 * directly -- see test/integration/recovery.test.ts. When this module is run
 * directly (`node dist/index.js`), the bottom of the file boots one instance
 * from environment-derived config (see ./config.ts) and wires SIGINT/SIGTERM
 * to a graceful shutdown; that is the real subprocess entry point a
 * companion Python-side task launches and health-checks.
 *
 * Wiring order (fixed by this task's spec): config -> DatabaseClient.open()
 * -> RuntimeMetrics -> RuntimeWebSocketServer -> RoleManifestRegistry
 * (all 7 manifests) -> PiRoleSessionManager -> TaskNest ->
 * CapabilityGateway+DiplomacyOfficer -> the routing/voice layer -> economy
 * -> ecology (PopulationRegistry, Queen, GeneBank, RoleIncubator,
 * PheromoneMap) -> RpcChamber. Inspector and MemoryCurator (Task 16) are
 * also constructed, one step after RpcChamber: they are not named in this
 * task's own ordered wiring list, but the task's own "complete inventory"
 * flags them as existing Task 16 deliverables, and leaving two whole
 * modules completely unconstructed by the "wire everything into one
 * running process" composition root seemed like an oversight worth
 * closing rather than repeating -- both are side-effect-free to construct
 * and need no shutdown of their own (see the final report for this
 * flagged as a deliberate, documented deviation).
 *
 * Startup never requires real Pi/LLM provider credentials: registering a
 * RoleManifest and constructing PiRoleSessionManager never builds a Pi
 * Session -- that only happens lazily, the moment something actually calls
 * ensure()/prompt() for a given role (see ./roles/session-manager.ts).
 * Resident Pi Sessions all share this one Node process; only isolated/trial
 * roles ever use RpcChamber's separate OS processes, and RpcChamber.spawn()
 * is likewise never called at startup.
 */

import { mkdir } from "node:fs/promises";
import { dirname, join } from "node:path";
import { pathToFileURL } from "node:url";

import { config as defaultConfig, type AgentRuntimeConfig } from "./config.js";
import type { RealtimeEvent } from "./protocol/events.js";
import { randomUUID } from "node:crypto";
import { RuntimeWebSocketServer } from "./transport/websocket-server.js";
import { RuntimeMetrics } from "./telemetry/runtime-metrics.js";
import { DatabaseClient } from "./storage/database.js";
import { EventRecorder } from "./storage/event-recorder.js";
import { EventSequencer } from "./protocol/sequence.js";
import { DecisionEngine, type DecisionRecord } from "./decision/decision-engine.js";
import { JevClient } from "./decision/jev-client.js";
import { TurnDecider } from "./decision/turn-decision.js";
import { createSearchProviders } from "./search/factory.js";
import { searchPlanSpec } from "./search/planner.js";
import { SearchRouter } from "./search/router.js";
import { TaskNest, type TaskRecord } from "./tasks/task-nest.js";
import { createInboundEventRouter } from "./tasks/inbound-event-router.js";
import { createTaskAssimilationHook } from "./tasks/task-assimilation.js";
import { TaskExecutor } from "./tasks/task-executor.js";
import { RoleManifestRegistry } from "./roles/registry.js";
import { PiRoleSessionManager, createDefaultPiSessionProvider } from "./roles/session-manager.js";
import type { PiSessionProvider } from "./roles/types.js";
import {
  GENERAL_ROLE_MANIFEST,
  CODE_ROLE_MANIFEST,
  WEB_ROLE_MANIFEST,
  DEVICE_ROLE_MANIFEST,
  MAIL_ROLE_MANIFEST,
  INSPECTOR_ROLE_MANIFEST,
  MEMORY_ROLE_MANIFEST,
  SCRIBE_ROLE_MANIFEST,
} from "./roles/manifests.js";
import { CapabilityGateway } from "./tools/capability-gateway.js";
import { DiplomacyOfficer } from "./tools/diplomacy-officer.js";
import { createDiplomacyPersistenceHooks } from "./tools/diplomacy-persistence.js";
import { WebTools } from "./tools/web-tools.js";
import { createWebToolDefinitions } from "./tools/web-tool-definitions.js";
import { AgentlyMailClient } from "./tools/mail/agently-mail.js";
import { MailConfirmationGate } from "./tools/mail/mail-confirmation.js";
import { createMailToolDefinitions } from "./tools/mail/mail-tool-definitions.js";
import { DeviceTools } from "./tools/device-tools.js";
import { OWN_SERVICE_NAMES, createMarcusDeviceStatusProvider, createMarcusServiceController } from "./tools/device-system.js";
import { createDeviceToolDefinitions } from "./tools/device-tool-definitions.js";
import { ReflexRouter } from "./routing/reflex-router.js";
import { TrafficCommander } from "./voice/traffic-commander.js";
import { AckGenerator } from "./voice/ack-generator.js";
import { VoiceHerald } from "./voice/voice-herald.js";
import { ApiBudgetLedger } from "./economy/api-budget.js";
import { ProviderRouter } from "./economy/provider-router.js";
import { PopulationRegistry } from "./ecology/population.js";
import { Queen } from "./ecology/queen.js";
import { GeneBank } from "./ecology/gene-bank.js";
import { RoleIncubator } from "./ecology/role-incubator.js";
import { PheromoneMap } from "./ecology/pheromone-map.js";
import { RoleExperienceTracker } from "./ecology/role-experience.js";
import { RpcChamber } from "./isolation/rpc-chamber.js";
import { Inspector } from "./inspection/inspector.js";
import { MemoryCurator } from "./memory/memory-curator.js";
import { Scribe } from "./scribe/scribe.js";
import { TranscriptBoard } from "./scribe/transcript-board.js";
import { InfoHub } from "./hub/info-hub.js";

const ALL_ROLE_MANIFESTS = [
  GENERAL_ROLE_MANIFEST,
  CODE_ROLE_MANIFEST,
  WEB_ROLE_MANIFEST,
  DEVICE_ROLE_MANIFEST,
  MAIL_ROLE_MANIFEST,
  INSPECTOR_ROLE_MANIFEST,
  MEMORY_ROLE_MANIFEST,
  SCRIBE_ROLE_MANIFEST,
];


/** Assigned inside createAgentRuntime() once Scribe exists; see onConnectionClose. */
let resetSessionForNewConnection: () => void = () => {};

/** Assigned inside createAgentRuntime() once Scribe exists; poked by TaskExecutor on task terminal. */
let pokeScribe: () => void = () => {};

export interface CreateAgentRuntimeOptions {
  /** Overrides config.dbPath (e.g. a temp file in tests). */
  readonly dbPath?: string;
  /** Overrides config.port. Use 0 for an OS-assigned ephemeral port (see server.address). */
  readonly port?: number;
  /** Overrides the production createDefaultPiSessionProvider() -- inject a fake in tests so nothing ever touches a real Pi backend. */
  readonly piSessionProvider?: PiSessionProvider;
  /** Injectable clock, forwarded to TaskNest. Default: the real wall clock. */
  readonly now?: () => Date;
  /**
   * Whether startup automatically calls TaskNest.recoverPending() before the
   * WebSocket server starts accepting connections. Default true: a freshly
   * started process should always pick up whatever SQLite still holds
   * durable from before a prior crash/restart. See recoveredTasks below and
   * test/integration/recovery.test.ts.
   */
  readonly autoRecoverPending?: boolean;
}

/** Every constructed piece of the composed runtime, plus a single ordered close(). */
export interface AgentRuntime {
  readonly config: AgentRuntimeConfig;
  readonly db: DatabaseClient;
  readonly metrics: RuntimeMetrics;
  readonly server: RuntimeWebSocketServer;
  readonly roleRegistry: RoleManifestRegistry;
  readonly sessionManager: PiRoleSessionManager;
  readonly taskNest: TaskNest;
  readonly taskExecutor: TaskExecutor;
  readonly capabilityGateway: CapabilityGateway;
  readonly diplomacyOfficer: DiplomacyOfficer;
  readonly reflexRouter: ReflexRouter;
  readonly trafficCommander: TrafficCommander;
  readonly voiceHerald: VoiceHerald;
  readonly apiBudget: ApiBudgetLedger;
  readonly providerRouter: ProviderRouter;
  readonly population: PopulationRegistry;
  readonly queen: Queen;
  readonly geneBank: GeneBank;
  readonly roleIncubator: RoleIncubator;
  readonly pheromoneMap: PheromoneMap;
  readonly rpcChamber: RpcChamber;
  readonly inspector: Inspector;
  readonly memoryCurator: MemoryCurator;
  /** Tasks reloaded from SQLite during startup (empty unless autoRecoverPending, default true, found something to recover). */
  readonly recoveredTasks: readonly TaskRecord[];
  /**
   * Ordered shutdown: (1) stop accepting new inbound work, (2) close the
   * WebSocket server, (3) close the SessionManager and RpcChamber, (4) close
   * the DB Worker last. Idempotent.
   */
  close(): Promise<void>;
}

/**
 * Builds and starts one complete agent-runtime instance: every module Tasks
 * 7-16 built, wired together, listening for connections. Never throws due to
 * missing Pi/LLM provider credentials -- those are only ever needed the
 * moment a role session is actually prompted, never at construction time.
 */
export async function createAgentRuntime(options: CreateAgentRuntimeOptions = {}): Promise<AgentRuntime> {
  const runtimeConfig: AgentRuntimeConfig = Object.freeze({
    ...defaultConfig,
    port: options.port ?? defaultConfig.port,
    dbPath: options.dbPath ?? defaultConfig.dbPath,
  });

  await mkdir(dirname(runtimeConfig.dbPath), { recursive: true });

  // Startup rollback stack: used only if construction fails partway through
  // (e.g. the WebSocket port is already bound), so a failed startup never
  // leaks the DB Worker's OS thread or a running metrics timer. Runs in
  // reverse (last-opened-first-closed) -- the same discipline as close()'s
  // documented shutdown order below.
  const rollbacks: Array<() => Promise<void>> = [];
  async function rollback(): Promise<void> {
    for (const step of rollbacks.reverse()) {
      await step().catch(() => {});
    }
  }

  try {
    // 1. DB Worker. `metricsRef` breaks the construction-order cycle: this
    // callback is wired before RuntimeMetrics exists, but is only ever
    // invoked (on a successful db.request()) once metricsRef.current is set.
    const metricsRef: { current: RuntimeMetrics | undefined } = { current: undefined };
    const db = await DatabaseClient.open(runtimeConfig.dbPath, {
      onLatencySample: (ms) => metricsRef.current?.recordDbLatency(ms),
    });
    rollbacks.push(() => db.close());

    // 2. RuntimeMetrics.
    const metrics = new RuntimeMetrics({ db });
    metricsRef.current = metrics;
    metrics.start();
    rollbacks.push(async () => metrics.stop());

    // 3. RuntimeWebSocketServer. `routeInboundEvent`/`acceptingInboundWork`
    // are forward references: TaskNest (step 6) does not exist yet, but this
    // handler is only ever invoked once a client connects, which cannot
    // happen before server.start() runs at the very end of this function.
    let acceptingInboundWork = true;
    let routeInboundEvent: (event: RealtimeEvent, connectionId: string) => Promise<void> = async () => {};

    // Every event crossing the transport -- inbound from Pipecat and outbound
    // from the runtime -- is logged to the `events` table for HCI analysis
    // (scripts/query-hci-events.sh). Fire-and-forget; see ./storage/event-recorder.ts.
    const eventRecorder = new EventRecorder({ db, now: options.now });
    // One sequence source for every event this process originates: the Python
    // bridge de-duplicates by `sequence` alone, so per-module counters collide
    // (and restart at 1). See ./protocol/sequence.ts.
    const eventSequencer = new EventSequencer();
    const nextSequence = (): number => eventSequencer.next();

    // Fixed-pattern decisions: rules first, Jev as a second opinion or the
    // decider depending on AGENT_RUNTIME_JEV_MODE (see ./decision/). The
    // client warms its connection in the background; until it is warm every
    // decision is simply the rule's.
    const jev = new JevClient({ apiKey: process.env["TYPESAFE_API_KEY"], model: runtimeConfig.jevModel });
    const recordDecision = (record: DecisionRecord): void => {
      eventRecorder.record({
        event_id: randomUUID(),
        sequence: nextSequence(),
        source: "system",
        type: "decision.made",
        timestamp: new Date().toISOString(),
        payload: { ...record },
      });
    };
    const decisionEngine = new DecisionEngine({
      client: jev,
      mode: runtimeConfig.jevMode,
      onRecord: recordDecision,
    });
    jev.start();
    rollbacks.push(async () => jev.stop());

    // Web search over every provider that has a key: DeepSeek, Brave, Tavily, GLM.
    // Jev refines the rule plan (how hard is the question, how fast does its
    // answer go stale) in parallel with the first provider call; each search is
    // logged to the events table as `search.made`.
    const searchRouter = new SearchRouter({
      providers: createSearchProviders(process.env),
      refine: (input) => decisionEngine.decide(searchPlanSpec, input, input.rule),
      onSearch: (trace) => {
        eventRecorder.record({
          event_id: randomUUID(),
          sequence: nextSequence(),
          source: "tool",
          type: "search.made",
          timestamp: new Date().toISOString(),
          payload: { ...trace },
        });
      },
    });
    searchRouter.start();
    rollbacks.push(async () => searchRouter.stop());
    console.log(`[search] providers: ${searchRouter.providerIds.join(", ") || "none"}`);
    console.log(`[jev] mode=${jev.enabled ? runtimeConfig.jevMode : "off"} (${jev.enabled ? `model ${runtimeConfig.jevModel}` : "no TYPESAFE_API_KEY"})`);

    const server = new RuntimeWebSocketServer({
      port: runtimeConfig.port,
      onEventObserved: (event) => eventRecorder.record(event),
      onInboundEvent: (event, connectionId) => {
        if (!acceptingInboundWork) {
          return;
        }
        return routeInboundEvent(event, connectionId);
      },
      // A session is one WebSocket connection: when it closes, the Scribe's
      // board and topic ledger reset so the next connection starts a fresh
      // session (the court stenographer does not carry one trial's notes
      // into the next). Assigned lazily because Scribe is constructed after
      // this server; see resetSessionForNewConnection below.
      onConnectionClose: () => resetSessionForNewConnection(),
    });
    rollbacks.push(() => server.close());
    // Documented expectation from websocket-server.ts's own module comment:
    // "the telemetry gauge callers are expected to register".
    metrics.registerQueueDepthGauge("websocket_outbound", () => server.totalQueueDepth);

    // 4. RoleManifestRegistry -- all 7 manifests.
    const roleRegistry = new RoleManifestRegistry();
    for (const manifest of ALL_ROLE_MANIFESTS) {
      roleRegistry.register(manifest);
    }

    // 5. CapabilityGateway + DiplomacyOfficer -- hoisted ahead of
    // PiRoleSessionManager (step 6) because the web tool definitions below
    // route through the gateway. Default classifier (DiplomacyOfficer's own
    // fail-safe: always ELEVATE the one genuinely ambiguous rule case) --
    // never wiring a real Pi classifier is explicitly sanctioned by
    // diplomacy-officer.ts's own doc comment for this stage. Elevation
    // persistence + broadcast is real (see ./tools/diplomacy-persistence.ts).
    const diplomacyOfficer = new DiplomacyOfficer();
    // Irreversible mail actions need the user's spoken yes in a later turn (see ./tools/mail/mail-confirmation.ts).
    const mailConfirmation = new MailConfirmationGate();
    const diplomacyPersistence = createDiplomacyPersistenceHooks({ db, broadcast: (event) => server.broadcast(event), nextSequence });
    const capabilityGateway = new CapabilityGateway({ officer: diplomacyOfficer, ...diplomacyPersistence });

    // 6. PiRoleSessionManager. Building the default provider does no I/O and
    // needs no credentials (see the module doc comment); only ensure()/
    // prompt() ever touches a real Pi backend, and this composition root
    // never calls either at startup. Web custom tools are registered via
    // customTools so the LLM can actually call web_search/web_fetch.
    const piSessionProvider =
      options.piSessionProvider ??
      createDefaultPiSessionProvider({
        thinkingLevel: runtimeConfig.thinkingLevel,
        customTools: [
          ...createWebToolDefinitions(new WebTools({ gateway: capabilityGateway, ...(searchRouter.providerIds.length > 0 ? { search: searchRouter } : {}) })),
          ...createMailToolDefinitions({ client: new AgentlyMailClient({ gateway: capabilityGateway }), gate: mailConfirmation }),
          ...createDeviceToolDefinitions(
            new DeviceTools({
              gateway: capabilityGateway,
              statusProvider: createMarcusDeviceStatusProvider({
                ports: { backend: Number(process.env["WEBRTC_PORT"]) || 7860, frontend: 1420 },
              }),
              serviceController: createMarcusServiceController({ repoRoot: join(import.meta.dirname, "..", "..") }),
              ownServiceNames: OWN_SERVICE_NAMES,
            }),
          ),
        ],
      });
    const sessionManager = new PiRoleSessionManager({ registry: roleRegistry, provider: piSessionProvider });
    rollbacks.push(() => sessionManager.close());

    // 7. TaskNest -- now routeInboundEvent can be given its real target.
    // GeneBank and RoleExperienceTracker are hoisted ahead of their step-10
    // Ecology siblings (both are dependency-free to construct, like GeneBank
    // already was) specifically so TaskNest's onTerminalTransition hook can
    // close the "task ends -> assimilate" gap named in README.md's roadmap
    // item 3 -- see ./tasks/task-assimilation.ts.
    const geneBank = new GeneBank();
    // Hoisted for the same reason as geneBank: assimilation reinforces/penalizes
    // the per-(task feature, role, device, network) path when a task ends.
    const pheromoneMap = new PheromoneMap();
    const roleExperienceTracker = new RoleExperienceTracker();
    const memoryCurator = new MemoryCurator();
    const taskNest = new TaskNest({
      db,
      now: options.now,
      onTerminalTransition: createTaskAssimilationHook({
        db,
        geneBank,
        experienceTracker: roleExperienceTracker,
        memoryCurator,
        pheromone: { map: pheromoneMap, context: { deviceId: runtimeConfig.deviceId, networkId: runtimeConfig.networkId } },
      }),
    });
    // routeInboundEvent is assigned after the routing/voice layer is built
    // (step 8 below) so TaskExecutor has all its dependencies. The forward
    // reference is safe: routeInboundEvent is only ever called once a client
    // connects, which cannot happen before server.start() at the very end.

    // 7. CapabilityGateway + DiplomacyOfficer. Default classifier
    // (DiplomacyOfficer's own fail-safe: always ELEVATE the one genuinely
    // ambiguous rule case) -- never wiring a real Pi classifier is explicitly
    // sanctioned by diplomacy-officer.ts's own doc comment for this stage.
    // 8. Routing/voice layer.
    const reflexRouter = new ReflexRouter();
    const trafficCommander = new TrafficCommander({
      ackGenerator: new AckGenerator(),
    });
    const voiceHerald = new VoiceHerald();

    // TaskExecutor: the orchestration loop that drives a task from
    // pending to terminal. Now that every dependency exists, wire it as
    // the real inbound-event handler for voice.transcript.final.
    // Scribe: the session topic-segmentation expert. Every inbound user
    // transcript is appended to its board; a periodic sweep detects topic
    // shifts and publishes a topic ledger to the InfoHub, broadcast as
    // session.topics.updated. TaskExecutor reads hub context for prompts.
    const infoHub = new InfoHub();
    const taskExecutor = new TaskExecutor({
      taskNest,
      reflexRouter,
      sessionManager,
      voiceHerald,
      trafficCommander,
      server,
      roleRegistry,
      db,
      hub: infoHub,
      onTerminal: () => pokeScribe(),
      eventLog: (event) => eventRecorder.record(event),
      confirmation: mailConfirmation,
      turnDecider: new TurnDecider({
        engine: decisionEngine,
        reflex: reflexRouter,
        ackMode: runtimeConfig.ackGateMode,
        onAckRecord: recordDecision,
      }),
      nextSequence,
    });

    const scribeBoard = new TranscriptBoard();
    const scribe = new Scribe({
      board: scribeBoard,
      sessionManager,
      hub: infoHub,
      onTopicsUpdated: (topics, reason) => {
        console.log(`[scribe] topics updated (${reason}): ${topics.map((t) => `${t.phrase}[${t.status}]`).join(", ")}`);
        const event: RealtimeEvent = {
          event_id: randomUUID(),
          sequence: nextSequence(),
          source: "swarm",
          type: "session.topics.updated",
          timestamp: new Date().toISOString(),
          payload: { topics, reason },
        };
        try { server.broadcast(event); } catch { /* server closed */ }
      },
      onError: (error) => console.log(`[scribe] error: ${error instanceof Error ? error.message : String(error)}`),
    });

    // Session boundary: one WebSocket connection == one session. When the
    // connection closes, wipe the Scribe board and topic ledger so a fresh
    // connection starts clean (see onConnectionClose above).
    resetSessionForNewConnection = (): void => {
      scribeBoard.reset();
      infoHub.setTopics([], () => new Date());
      console.log("[scribe] session reset (connection closed)");
    };

    // A completed turn pokes an immediate Scribe sweep (instead of waiting
    // for the 30s timer), so the topic ledger updates right after the
    // agent answers. sweep() is guarded against re-entry.
    pokeScribe = (): void => {
      void scribe.sweep(true).catch((error: unknown) => console.log(`[scribe] poke error: ${error instanceof Error ? error.message : String(error)}`));
    };

    const handleInboundEvent = taskExecutor.handleInboundEvent;
    routeInboundEvent = async (event: RealtimeEvent, connectionId: string) => {
      if (event.type === "voice.transcript.final") {
        const text = typeof event.payload.text === "string" ? event.payload.text : "";
        scribeBoard.append("user", text);
      }
      await handleInboundEvent(event, connectionId);
    };
    scribe.start();
    rollbacks.push(async () => {
      scribe.stop();
    });

    // 9. Economy.
    const apiBudget = new ApiBudgetLedger({
      dailyLimitUsd: runtimeConfig.apiBudgetDailyLimitUsd,
      voiceReserveUsd: runtimeConfig.apiBudgetVoiceReserveUsd,
    });
    const providerRouter = new ProviderRouter();

    // 10. Ecology. geneBank was already constructed at step 6 (see its own
    // comment there).
    const population = new PopulationRegistry();
    const queen = new Queen();
    const roleIncubator = new RoleIncubator();

    // 11. RpcChamber -- constructing it never spawns a process; only
    // spawn() does, and nothing at startup calls it. capacity is driven by
    // PopulationRegistry.isolationCap (the single source of truth for the
    // isolation ceiling) rather than RpcChamber's own default, so the two
    // can never drift apart -- see README.md's roadmap item on unifying
    // them.
    const rpcChamber = new RpcChamber({ capacity: population.isolationCap });
    rollbacks.push(() => rpcChamber.close());

    const inspector = new Inspector();

    // Recovery: reload whatever SQLite still holds durable from a prior
    // crash/restart before this instance ever accepts a connection.
    const recoveredTasks = options.autoRecoverPending === false ? [] : await taskNest.recoverPending();

    await server.start();

    let closed = false;
    async function close(): Promise<void> {
      if (closed) {
        return;
      }
      closed = true;

      // 1. Stop accepting new inbound work: no more realtime events are
      // routed into the Task Nest, and the periodic metrics sampler (which
      // itself issues a request to the DB Worker on every tick) stops
      // before anything below starts tearing down.
      acceptingInboundWork = false;
      metrics.stop();
      jev.stop();
      searchRouter.stop();

      // 2. Close the WebSocket server: no more inbound frames, no more
      // queued outbound delivery.
      await server.close();

      // 3. Close the SessionManager and RpcChamber: dispose every resident
      // Pi Session and terminate any isolated-role child process.
      await Promise.all([sessionManager.close(), rpcChamber.close()]);

      // 4. Close the DB Worker last -- everything above may still need to
      // read or write through `db` while it unwinds.
      await db.close();
    }

    return {
      config: runtimeConfig,
      db,
      metrics,
      server,
      roleRegistry,
      sessionManager,
      taskNest,
      taskExecutor,
      capabilityGateway,
      diplomacyOfficer,
      reflexRouter,
      trafficCommander,
      voiceHerald,
      apiBudget,
      providerRouter,
      population,
      queen,
      geneBank,
      roleIncubator,
      pheromoneMap,
      rpcChamber,
      inspector,
      memoryCurator,
      recoveredTasks,
      close,
    };
  } catch (error) {
    await rollback();
    throw error;
  }
}

// ---------------------------------------------------------------------------
// Subprocess entry point: `node dist/index.js`. Reads config from
// environment variables only (see ./config.ts) -- no CLI args. Prints one
// stable, grep-able line on success so an external health-check (the
// companion Python-side task's launcher) can detect it, and shuts down
// gracefully on SIGINT/SIGTERM.
// ---------------------------------------------------------------------------

function isMainModule(): boolean {
  const entry = process.argv[1];
  return entry !== undefined && import.meta.url === pathToFileURL(entry).href;
}

async function main(): Promise<void> {
  const runtime = await createAgentRuntime();
  const address = runtime.server.address;
  console.log(`[agent-runtime] listening on ${address?.host ?? "127.0.0.1"}:${address?.port ?? "unknown"}`);

  let shuttingDown = false;
  const shutdown = (signal: NodeJS.Signals): void => {
    if (shuttingDown) {
      return;
    }
    shuttingDown = true;
    console.log(`[agent-runtime] received ${signal}, shutting down`);
    runtime
      .close()
      .then(() => {
        console.log("[agent-runtime] shutdown complete");
        process.exit(0);
      })
      .catch((error: unknown) => {
        console.error("[agent-runtime] error during shutdown", error);
        process.exit(1);
      });
  };

  process.on("SIGINT", () => shutdown("SIGINT"));
  process.on("SIGTERM", () => shutdown("SIGTERM"));
}

if (isMainModule()) {
  main().catch((error: unknown) => {
    console.error("[agent-runtime] fatal error during startup", error);
    process.exit(1);
  });
}
