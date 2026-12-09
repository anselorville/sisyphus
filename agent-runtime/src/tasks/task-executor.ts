/**
 * Task Executor: the orchestration loop that drives a voice-initiated task
 * from pending → assigned → running → completed/failed/cancelled. Closes
 * the "no execution loop" gap (../README.md "已知缺口").
 *
 * T4 方案 B: accumulates ManagedRoleSession update text internally and
 * constructs the task.completed summary itself — does NOT modify
 * PiEventAdapter or VoiceHerald. Awaits agent_end (mapped by PiEventAdapter
 * to task.completed) before marking the task complete.
 */

import { randomUUID } from "node:crypto";

import type { RealtimeEvent, RealtimeEventType } from "../protocol/events.js";
import type { RoleManifestRegistry } from "../roles/registry.js";
import type { PiRoleSessionManager } from "../roles/session-manager.js";
import type { RoleSessionUpdate } from "../roles/types.js";
import type { ReflexRouter, RouteState } from "../routing/reflex-router.js";
import type { TaskAssimilationDb } from "./task-assimilation.js";
import type { RuntimeWebSocketServer } from "../transport/websocket-server.js";
import type { TaskNest } from "./task-nest.js";
import type { TrafficCommander } from "../voice/traffic-commander.js";
import type { SpeechDirective, VoiceHerald } from "../voice/voice-herald.js";
import type { InfoHub } from "../hub/info-hub.js";
import type { CapabilityGateway } from "../tools/capability-gateway.js";
import { EventSequencer } from "../protocol/sequence.js";
import { DecisionEngine } from "../decision/decision-engine.js";
import { JevClient } from "../decision/jev-client.js";
import { TurnDecider, type AnswerKind, type RecentExchange, type RoleMenuItem } from "../decision/turn-decision.js";
import { LongTaskFillerScheduler } from "../voice/long-task-filler-scheduler.js";
import { ToolAckGenerator } from "../voice/tool-ack-generator.js";
import { planAck, type AckNeed } from "../voice/ack-gate.js";
import { ConversationHost } from "../voice/conversation-host.js";
import { ProgressNarrator } from "../voice/progress-narrator.js";
import { Ticker } from "../voice/ticker.js";
import { ToolLatencyAnalyzer } from "../telemetry/tool-latency-analyzer.js";
import { TurnTrace } from "../telemetry/turn-trace.js";

const DEFAULT_ACK_GRACE_MS = 700;
const DEFAULT_GENERAL_ROLE_ID = "general";
const DEFAULT_FILLER_START_MS = 5_000;
const DEFAULT_FILLER_INTERVAL_MS = 10_000;
const MAX_RECENT_TURNS = 6;
const MAX_RECENT_CONTEXT_CHARS = 1200;
const SINGLE_CHAR_FOLLOW_UP_WINDOW_MS = 45_000;
const SINGLE_CHAR_FOLLOW_UP_REPLIES = new Set(["好", "行", "要", "对", "是", "不", "别"]);

interface RecentTurn {
  readonly roleId: string;
  readonly userText: string;
  readonly assistantText: string;
  readonly endedAtMs: number;
  readonly askedFollowUp: boolean;
}

function assistantAskedFollowUp(text: string): boolean {
  const trimmed = text.trim();
  if (!trimmed) return false;
  if (/[？?]$/.test(trimmed)) return true;
  return /(吗|要不要|需要吗|可以吗|行吗|好吗)[。！!]?$/.test(trimmed);
}

interface ActiveTaskInfo {
  readonly taskId: string;
  readonly roleId: string;
  readonly interactionId: string;
  /** Dialogue key (`conversation_session_id` when present, else `interactionId`) scoping short-term turns. */
  readonly dialogueKey: string;
  /** The request being worked on, so the decision layer can tell a correction from a new request. */
  readonly goal: string;
  /** How soon the turn can be answered, per the ack gate; decides whether and how the receipt ack is spoken. */
  readonly ack: AckNeed;
  readonly trace: TurnTrace;
  cancelled: boolean;
}

interface QueuedTurn {
  readonly text: string;
  readonly interactionId: string;
  readonly dialogueKey: string;
  readonly sourceEventId?: string;
  /** The turn's trace, started when the transcript first arrived, so queueing time shows up in it. */
  readonly trace: TurnTrace;
}

export interface TaskExecutorOptions {
  readonly taskNest: TaskNest;
  readonly reflexRouter: ReflexRouter;
  readonly sessionManager: PiRoleSessionManager;
  readonly voiceHerald: VoiceHerald;
  readonly trafficCommander: TrafficCommander;
  readonly server: RuntimeWebSocketServer;
  readonly roleRegistry: RoleManifestRegistry;
  readonly db?: TaskAssimilationDb;
  readonly hub?: InfoHub;
  /** Called after every terminal task event -- used to poke the Scribe so a completed turn immediately triggers a topic sweep instead of waiting for the 30s timer. */
  readonly onTerminal?: () => void;
  /** Called when a task completes with a spoken summary so Scribe's TranscriptBoard sees both sides of the conversation. */
  readonly onAssistantReply?: (summary: string, roleId: string) => void;
  /**
   * Record-only sink for events that are part of the HCI log but are not
   * broadcast to the media plane -- today the `tool.started/completed/failed`
   * lifecycle of every tool call. Receives a bounded summary (tool name, a
   * clipped args string, duration, result size), never raw tool results.
   */
  readonly eventLog?: (event: RealtimeEvent) => void;
  /**
   * A two-step action (mail send/reply/forward/trash) waiting on the user's
   * yes/no. While one is pending the decision layer is asked whether each
   * utterance answers it, the verdict is recorded here, and an answer is
   * routed back to the role that asked.
   */
  readonly confirmation?: {
    pendingQuestion(): { readonly summary: string; readonly roleId: string } | undefined;
    recordAnswer(kind: AnswerKind): void;
  };
  /** Gateway holding pending elevations; enables voice and UI elevation confirmation. */
  readonly capabilityGateway?: Pick<CapabilityGateway, "pendingElevations" | "approve" | "deny">;
  /**
   * Decides what each user turn means (see ../decision/turn-decision.ts).
   * Default: the deterministic ReflexRouter alone, which is what tests and a
   * deployment without a Jev key get.
   */
  readonly turnDecider?: TurnDecider;
  /** Assigns each emitted event's `sequence`. Default: this executor's own EventSequencer; production passes the process-wide one (see ../protocol/sequence.ts). */
  readonly nextSequence?: () => number;
  readonly ackGraceMs?: number;
  /** For a turn the ack gate says can be answered right away: the silence tolerated before a neutral "嗯，稍等". Default 2500 ms. */
  readonly immediateAckSafetyMs?: number;
  readonly toolAckGenerator?: ToolAckGenerator;
  readonly fillerStartMs?: number;
  readonly fillerIntervalMs?: number;
}

export class TaskExecutor {
  private readonly taskNest: TaskNest;
  private readonly sessionManager: PiRoleSessionManager;
  private readonly voiceHerald: VoiceHerald;
  private readonly trafficCommander: TrafficCommander;
  private readonly server: RuntimeWebSocketServer;
  private readonly roleRegistry: RoleManifestRegistry;
  private readonly db: TaskAssimilationDb | undefined;
  private readonly hub: InfoHub | undefined;
  private readonly eventLog: ((event: RealtimeEvent) => void) | undefined;
  private readonly confirmation: TaskExecutorOptions["confirmation"];
  private readonly capabilityGateway: TaskExecutorOptions["capabilityGateway"];
  private readonly turnDecider: TurnDecider;
  private readonly onTerminal: (() => void) | undefined;
  private readonly onAssistantReply: ((summary: string, roleId: string) => void) | undefined;
  private readonly ackGraceMs: number;
  private readonly immediateAckSafetyMs: number | undefined;
  private readonly toolAckGenerator: ToolAckGenerator;
  private readonly fillerStartMs: number;
  private readonly fillerIntervalMs: number;
  private readonly nextSequence: () => number;
  private readonly latencyAnalyzer = new ToolLatencyAnalyzer();
  private readonly ticker = new Ticker({ latencyAnalyzer: this.latencyAnalyzer });
  private readonly progressNarrator = new ProgressNarrator();
  private readonly conversationHost = new ConversationHost();
  private activeTask: ActiveTaskInfo | undefined;
  private activeFillerScheduler: LongTaskFillerScheduler | undefined;
  /**
   * Set by `voice.speech.cancel` (barge-in or an explicit device interrupt)
   * and cleared by the next final transcript: while set, nothing is spoken.
   * Cancelling playback is not enough on its own -- a running task keeps
   * producing the rest of its answer, and speaking that into the silence the
   * user just asked for is exactly the "它还在说" failure.
   */
  private speechSuppressed = false;
  /**
   * Per-session environment blocks (location, timezone, local time), sent by
   * the Python backend with each final transcript. Keyed by `interaction_id`
   * so an ESP32 terminal's environment never leaks into a desktop turn.
   */
  private readonly deviceContextByInteraction = new Map<string, string>();
  private readonly pendingQueue: QueuedTurn[] = [];
  /** Rolling short-term dialogue turns scoped per conversation_session_id (or interaction_id), shared across all roles in that session. */
  private readonly recentTurnsBySession = new Map<string, RecentTurn[]>();

  constructor(options: TaskExecutorOptions) {
    this.taskNest = options.taskNest;
    this.sessionManager = options.sessionManager;
    this.voiceHerald = options.voiceHerald;
    this.trafficCommander = options.trafficCommander;
    this.server = options.server;
    this.roleRegistry = options.roleRegistry;
    this.db = options.db;
    this.hub = options.hub;
    this.onTerminal = options.onTerminal;
    this.onAssistantReply = options.onAssistantReply;
    this.eventLog = options.eventLog;
    this.confirmation = options.confirmation;
    this.capabilityGateway = options.capabilityGateway;
    this.turnDecider = options.turnDecider ?? new TurnDecider({ engine: new DecisionEngine({ client: new JevClient(), mode: "off" }), reflex: options.reflexRouter });
    const ownSequencer = new EventSequencer();
    this.nextSequence = options.nextSequence ?? ((): number => ownSequencer.next());
    this.ackGraceMs = options.ackGraceMs ?? DEFAULT_ACK_GRACE_MS;
    this.immediateAckSafetyMs = options.immediateAckSafetyMs;
    this.toolAckGenerator = options.toolAckGenerator ?? new ToolAckGenerator();
    this.fillerStartMs = options.fillerStartMs ?? DEFAULT_FILLER_START_MS;
    this.fillerIntervalMs = options.fillerIntervalMs ?? DEFAULT_FILLER_INTERVAL_MS;
  }

  /** Clears the short-term rolling dialogue buffer when a new timeline conversation session begins. */
  resetConversationHistory(dialogueKey?: string): void {
    if (dialogueKey) {
      this.recentTurnsBySession.delete(dialogueKey);
    } else {
      this.recentTurnsBySession.clear();
    }
  }

  /** Inbound handler for RuntimeWebSocketServer's onInboundEvent seam. */
  handleInboundEvent = async (event: RealtimeEvent, connectionId: string): Promise<void> => {
    if (event.type === "voice.speech.cancel") {
      if (
        !this.activeTask ||
        !event.interaction_id ||
        this.activeTask.interactionId === event.interaction_id
      ) {
        this.activeFillerScheduler?.stop();
        // The user cut the current answer off. Stopping playback in the media
        // plane only silences what was already synthesized: this task keeps
        // streaming the rest of its answer, and without this latch every
        // remaining sentence would be spoken into the silence the user just
        // asked for. The next final transcript is the next turn, and re-enables
        // speech (see below).
        this.speechSuppressed = true;
      }
      return;
    }
    if (event.type === "diplomacy.elevation.response") {
      const requestId = typeof event.payload["request_id"] === "string" ? event.payload["request_id"].trim() : "";
      const allow = event.payload["allow"];
      if (requestId && typeof allow === "boolean") {
        await this.resolveElevation(requestId, allow, event.interaction_id ?? connectionId);
      }
      return;
    }
    if (event.type !== "voice.transcript.final") return;
    this.speechSuppressed = false;
    const interactionId = event.interaction_id ?? connectionId;
    const dialogueKey = readString(event.payload["conversation_session_id"]) ?? interactionId;
    const deviceContext = event.payload["context"];
    if (deviceContext !== null && typeof deviceContext === "object") {
      const prompt = (deviceContext as Record<string, unknown>)["prompt"];
      if (typeof prompt === "string" && prompt.trim() !== "") {
        this.deviceContextByInteraction.set(interactionId, prompt.trim());
      }
    }
    const raw = event.payload["text"];
    const text = typeof raw === "string" ? raw.trim() : "";
    // Filler fragments ("那", "嗯", "啊", or ASR punctuation like "好。") from
    // VAD splits at mid-speech pauses are not real requests: answering them
    // produces nonsense turns. Strip whitespace/punctuation before checking length,
    // while still allowing 1-character answers ("好。", "行") when an elevation
    // confirmation is pending or Marcus just asked a follow-up question.
    const spokenText = text.replace(/[\s\p{P}\p{S}]/gu, "");
    const hasPendingElevation = (this.capabilityGateway?.pendingElevations.length ?? 0) > 0;
    const sessionTurns = this.recentTurnsBySession.get(dialogueKey);
    const latestTurn = sessionTurns?.[sessionTurns.length - 1];
    const allowSingleCharFollowUp = Boolean(
      spokenText.length === 1 &&
      SINGLE_CHAR_FOLLOW_UP_REPLIES.has(spokenText) &&
      latestTurn &&
      latestTurn.askedFollowUp &&
      Date.now() - latestTurn.endedAtMs <= SINGLE_CHAR_FOLLOW_UP_WINDOW_MS,
    );
    if (!spokenText || (spokenText.length < 2 && !hasPendingElevation && !allowSingleCharFollowUp)) {
      console.log(`[task-executor] ignoring short/noise transcript "${text.slice(0, 40)}" (event ${event.event_id})`);
      try {
        this.server.broadcast(
          this.buildEvent("voice.turn.ignored", undefined, interactionId, {
            reason: "too_short",
            text,
          }),
        );
      } catch {
        /* server closed */
      }
      return;
    }
    console.log(`[task-executor] inbound transcript "${text.slice(0, 60)}" (event ${event.event_id})`);
    await this.onVoiceTranscript(
      text,
      interactionId,
      event.event_id,
      new TurnTrace({ transcriptAt: event.timestamp }),
      dialogueKey,
    );
  };

  /**
   * Routes a final transcript, cancels/steers, or creates + runs a task.
   * `trace` is the turn's timing record; a queued turn passes the one it
   * started with when it first arrived.
   */
  async onVoiceTranscript(
    text: string,
    interactionId: string,
    sourceEventId?: string,
    trace: TurnTrace = new TurnTrace(),
    dialogueKey: string = interactionId,
  ): Promise<string | undefined> {
    this.activeFillerScheduler?.stop();
    const pending = this.confirmation?.pendingQuestion();
    const recentContext = this.buildRecentExchange(dialogueKey, Date.now());
    const outcome = await this.turnDecider.decide(
      {
        transcript: text,
        active: this.activeTask
          ? { taskId: this.activeTask.taskId, roleId: this.activeTask.roleId, goal: this.activeTask.goal }
          : undefined,
        roles: this.roleMenu(),
        pending,
        recentContext,
      },
      this.buildRouteState(this.activeTask),
    );
    if (pending && outcome.answer !== undefined) {
      this.confirmation?.recordAnswer(outcome.answer);
    }
    const decision = outcome.route;
    trace.mark("decided");
    trace.set({ route: decision.kind, ack: outcome.ack ?? "unknown" });
    // The decision may have taken a moment; act on the task state as it is now.
    const active = this.activeTask;

    if (decision.kind === "cancel" || decision.kind === "stop_speech") {
      await this.handleCancel(interactionId);
      return;
    }
    if (decision.kind === "elevation_response") {
      const oldest = this.capabilityGateway?.pendingElevations[0];
      if (oldest) {
        await this.resolveElevation(oldest.requestId, Boolean(decision.approved), interactionId);
      }
      return;
    }
    if (decision.kind === "steer" && active) {
      void this.sessionManager.steer(active.roleId, active.taskId, text).catch(() => {});
      return;
    }
    if (decision.kind === "follow_up" && active) {
      void this.sessionManager.followUp(active.roleId, active.taskId, text).catch(() => {});
      return;
    }

    // S5 Conversation Host: answer status/ETA inquiries ("好了吗", "还要多久"),
    // local time/date queries, or quick greetings immediately on the
    // conversation track while the execution-track task keeps running.
    if (active && (decision.kind === "general_worker" || decision.kind === "capability_match")) {
      const summary = this.ticker.statusSummary(Date.now());
      const hostReply = this.conversationHost.tryAnswerWhileBusy(text, {
        taskId: active.taskId,
        roleId: active.roleId,
        goal: active.goal,
        elapsedMs: summary.elapsedMs,
        activeToolName: summary.activeToolName,
        etaRemainingMs: summary.etaRemainingMs,
        slowerThanUsual: summary.slowerThanUsual,
      });
      if (hostReply) {
        const directive = this.voiceHerald.acceptLocalSpeech(hostReply.text, "progress", active.taskId);
        if (directive) {
          this.deliverSpeech(directive, active.taskId, interactionId, trace, { replaceable: false });
          this.ticker.noteAgentSpoke(Date.now(), false);
        }
        trace.set({ route: `host_${hostReply.kind}` });
        trace.mark("ended");
        this.recordTrace(trace, active.taskId, interactionId);
        return active.taskId;
      }
    }

    // A fresh instruction while a task is already running: the Pi session
    // can only process one message at a time, so queue this transcript and
    // process it after the active task reaches a terminal state.
    if (active) {
      console.log(`[task-executor] task ${active.taskId} busy, queuing "${text.slice(0, 40)}" (queue=${this.pendingQueue.length + 1})`);
      trace.mark("queued");
      this.pendingQueue.push({ text, interactionId, dialogueKey, sourceEventId, trace });
      return;
    }

    const roleId = decision.roleId ?? DEFAULT_GENERAL_ROLE_ID;
    console.log(`[task-executor] route=${decision.kind} role=${roleId} creating task...`);
    const task = await this.taskNest.create({
      goal: text,
      interactionId,
      // taskFeature feeds the pheromone map at assimilation: the matched
      // capability when routing found one, else the route kind itself.
      metadata: { taskFeature: decision.matchedCapability ?? decision.kind, ...(sourceEventId ? { sourceEventId } : {}) },
    });
    console.log(`[task-executor] created task ${task.id}, assigning...`);
    this.server.broadcast(this.buildEvent("task.created", task.id, interactionId, { goal: task.goal }));
    await this.taskNest.assign(task.id, roleId);
    console.log(`[task-executor] assigned task ${task.id}`);
    this.server.broadcast(this.buildEvent("task.assigned", task.id, interactionId, { role_id: roleId }));

    trace.set({ role: roleId });
    trace.mark("task_started");
    this.startTask(task.id, roleId, interactionId, dialogueKey, text, outcome.ack ?? "unknown", trace);
    return task.id;
  }

  /** The specialists a spoken request can be sent to right now: registered roles that describe themselves. */
  private roleMenu(): RoleMenuItem[] {
    return this.roleRegistry
      .list()
      .filter((manifest) => manifest.routingHint !== undefined)
      .map((manifest) => ({ roleId: manifest.id, hint: manifest.routingHint as string }));
  }

  private buildRouteState(active: ActiveTaskInfo | undefined): RouteState {
    const oldestElevation = this.capabilityGateway?.pendingElevations[0];
    return {
      activeTask: active ? { taskId: active.taskId, roleId: active.roleId } : undefined,
      pendingElevation: oldestElevation
        ? { requestId: oldestElevation.requestId, taskId: oldestElevation.envelope.taskId }
        : undefined,
      capabilityProviders: this.roleRegistry.list().map((manifest) => ({
        roleId: manifest.id,
        capabilities: manifest.capabilities,
      })),
    };
  }

  private async resolveElevation(requestId: string, allow: boolean, interactionId: string): Promise<void> {
    if (!this.capabilityGateway) return;
    const pending = this.capabilityGateway.pendingElevations.find((item) => item.requestId === requestId);
    if (!pending) return;

    this.speechSuppressed = false;
    const taskId = pending.envelope.taskId;
    if (allow) {
      await this.capabilityGateway.approve(requestId, pending.target);
      this.deliverSpeech({ text: "好的，已允许。", kind: "elevation", taskId }, taskId, interactionId);
      return;
    }

    const denied = await this.capabilityGateway.deny(requestId);
    if (denied) {
      this.deliverSpeech({ text: "好的，已取消该操作。", kind: "elevation", taskId }, taskId, interactionId);
    }
  }

  private startTask(
    taskId: string,
    roleId: string,
    interactionId: string,
    dialogueKey: string,
    text: string,
    ack: AckNeed,
    trace: TurnTrace,
  ): void {
    const taskInfo: ActiveTaskInfo = { taskId, roleId, interactionId, dialogueKey, goal: text, ack, trace, cancelled: false };
    this.activeTask = taskInfo;
    console.log(`[task-executor] START task ${taskId} role=${roleId} goal="${text.slice(0, 50)}"`);

    // Fire-and-forget: don't block the WebSocket ack on the LLM round-trip.
    void this.runTask(taskInfo, text).catch((error: unknown) => {
      if (!taskInfo.cancelled) {
        const reason = error instanceof Error ? error.message : String(error);
        void this.taskNest.transition(taskInfo.taskId, "failed").catch(() => {});
        this.emitTerminal("task.failed", taskInfo.taskId, taskInfo.interactionId, { reason });
      }
      if (this.activeTask === taskInfo) this.activeTask = undefined;
      this.drainQueue();
    });
  }

  /**
   * Starts the next queued transcript once the active task is terminal. It
   * goes through the same decision path as a fresh one: what the utterance
   * means may have changed now that the task it arrived during is over, and
   * the turn needs its ack-gate reading and lifecycle events like any other.
   */
  private drainQueue(): void {
    if (this.activeTask) return;
    const next = this.pendingQueue.shift();
    if (!next) return;
    console.log(`[task-executor] DRAIN queue -> "${next.text.slice(0, 40)}" (remaining=${this.pendingQueue.length})`);
    void this.onVoiceTranscript(next.text, next.interactionId, next.sourceEventId, next.trace, next.dialogueKey).then(
      (taskId) => {
        // The turn started no task (e.g. it now reads as "stop"): nothing will
        // reach a terminal state to drain the rest, so move on to the next one.
        if (taskId === undefined) this.drainQueue();
      },
      (error: unknown) => {
        const reason = error instanceof Error ? error.message : String(error);
        console.warn(`[task-executor] queued turn "${next.text.slice(0, 40)}" failed to start: ${reason}`);
        this.drainQueue();
      },
    );
  }

  /** Drives running → terminal. Subscribes before prompt so no event is missed. */
  private async runTask(taskInfo: ActiveTaskInfo, text: string): Promise<void> {
    const { taskId, roleId, interactionId, trace } = taskInfo;
    let outcome: "completed" | "failed" | "cancelled" = "failed";

    let ackTimer: ReturnType<typeof setTimeout> | undefined;
    let unsubscribe: (() => void) | undefined;
    let receiptDelivered = false;
    let accumulatedText = "";
    let deliveredProgressText = "";
    let completedToolsCount = 0;
    this.ticker.startTask(Date.now());
    this.progressNarrator.reset();
    const fillerScheduler = new LongTaskFillerScheduler({
      startDelayMs: this.fillerStartMs,
      intervalMs: this.fillerIntervalMs,
      onSpeak: (fillerText) => {
        const nowMs = Date.now();
        const tickDecision = this.ticker.evaluate(nowMs);
        const narrated = this.progressNarrator.narrate({
          decision: tickDecision,
          completedToolsCount,
        });
        const spokenText = narrated ?? fillerText;
        const directive = this.voiceHerald.acceptLocalSpeech(spokenText, "progress", taskId);
        if (directive) {
          this.deliverSpeech(directive, taskId, interactionId, trace);
          this.ticker.noteAgentSpoke(nowMs, true);
        }
      },
    });
    this.activeFillerScheduler = fillerScheduler;

    // Resolves when PiEventAdapter maps agent_end → task.completed.
    let resolveEnded!: () => void;
    const endPromise = new Promise<void>((resolve) => { resolveEnded = resolve; });
    try {
      await this.taskNest.transition(taskId, "running");

      const finalTranscriptAtMs = Date.now();
      const ackPlan = planAck(taskInfo.ack, roleId, { graceMs: this.ackGraceMs, immediateSafetyMs: this.immediateAckSafetyMs });
      // Node can fire a timer up to a millisecond before the same delay has passed on
      // Date.now(), and the Traffic Commander's grace check reads that clock. A timer that
      // fires early waits out the rest instead of letting the check drop this turn's ack.
      const armAckTimer = (delayMs: number): void => {
        ackTimer = setTimeout(() => {
          ackTimer = undefined;
          if (receiptDelivered || taskInfo.cancelled) return;
          const remainingMs = finalTranscriptAtMs + ackPlan.delayMs - Date.now();
          if (remainingMs > 0) {
            armAckTimer(remainingMs);
            return;
          }
          const directive = this.trafficCommander.evaluate(
            { taskId, running: true, finalTranscriptAtMs, transcript: text, ackAction: ackPlan.action },
            Date.now(),
          );
          if (directive) {
            receiptDelivered = true;
            this.deliverSpeech(directive, taskId, interactionId, trace);
          }
        }, delayMs);
      };
      armAckTimer(ackPlan.delayMs);

      const manifest = this.roleRegistry.get(roleId);
      if (!manifest) throw new Error(`TaskExecutor: unknown role "${roleId}"`);

      const session = await this.sessionManager.ensure(manifest);
      const toolStartedAtMs = new Map<string, number>();
      unsubscribe = session.subscribe((update: RoleSessionUpdate) => {
        if (update.taskId !== undefined && update.taskId !== taskId) return;

        if (update.type === "tool.started" || update.type === "tool.completed" || update.type === "tool.failed") {
          this.logToolEvent(update, taskId, interactionId, toolStartedAtMs);
          const toolName = readString(update.payload["tool_name"]) ?? "tool";
          const toolCallId = readString(update.payload["tool_call_id"]) ?? toolName;
          if (update.type === "tool.started") trace.toolStarted(toolCallId, toolName);
          else trace.toolEnded(toolCallId, update.type === "tool.completed");
        }

        // Accumulate text delta for summary construction. Progress text is
        // already speech-normalized (newlines collapsed) by PiEventAdapter.
        if (update.type === "task.progress" && typeof update.payload["text"] === "string") {
          accumulatedText += update.payload["text"] as string;
          trace.markOnce("first_text");
        }

        if (update.type === "tool.started") {
          const toolName = readString(update.payload["tool_name"]) ?? "tool";
          const toolCallId = readString(update.payload["tool_call_id"]) ?? toolName;
          this.ticker.beginTool(toolCallId, toolName, Date.now());
          fillerScheduler.begin(toolCallId);
          if (!receiptDelivered) {
            receiptDelivered = true;
            if (ackTimer !== undefined) {
              clearTimeout(ackTimer);
              ackTimer = undefined;
            }
            const directive = this.voiceHerald.acceptLocalSpeech(
              this.toolAckGenerator.build(toolName),
              "receipt",
              taskId,
            );
            if (directive) {
              this.deliverSpeech(directive, taskId, interactionId, trace);
              this.ticker.noteAgentSpoke(Date.now(), false);
            }
          }
          return;
        }

        if (update.type === "tool.completed" || update.type === "tool.failed") {
          const toolCallId = readString(update.payload["tool_call_id"]) ?? readString(update.payload["tool_name"]) ?? "tool";
          this.ticker.endTool(toolCallId, Date.now());
          completedToolsCount += 1;
          fillerScheduler.end(toolCallId);
          return;
        }

        // agent_end (mapped by PiEventAdapter to task.completed) signals the LLM is done.
        // Don't herald it raw — the executor constructs the summary itself.
        if (update.type === "task.completed") {
          fillerScheduler.stop();
          resolveEnded();
          return;
        }

        // All other events go through VoiceHerald for content-safe speech.
        // Receipt acks are deliberately NOT spoken here: the Traffic
        // Commander's 700ms timer owns the ack, so it can build a
        // context-aware one from the user's transcript ("好的，帮你查上海的
        // 天气") instead of the canned "好的，我在处理。".
        if (update.type === "task.assigned") {
          return;
        }
        const event = this.buildEvent(update.type, taskId, interactionId, update.payload);
        const directive = this.voiceHerald.accept(event);
        if (directive) {
          // Any real speech (progress/final/...) means the agent has
          // started answering -- suppress the pending ack timer.
          if (directive.kind === "receipt" || directive.kind === "progress" || directive.kind === "final") {
            receiptDelivered = true;
          }
          if (directive.kind === "progress" && update.type === "task.progress") {
            fillerScheduler.touch();
          }
          const delivered = this.deliverSpeech(
            directive,
            taskId,
            interactionId,
            trace,
            directive.kind === "progress" && update.type === "task.progress"
              ? { replaceable: false }
              : undefined,
          );
          if (delivered && directive.kind === "progress" && update.type === "task.progress") {
            deliveredProgressText += directive.text;
          }
        } else if (update.type === "task.progress" && typeof update.payload["text"] === "string") {
          const t = update.payload["text"] as string;
          console.log(`[task-executor] HERALD-REJECT progress "${t.slice(0, 60)}" (len=${t.length}, newlines=${(t.match(/\n/g) ?? []).length})`);
        }
      });

      const injectedText = await this.buildPromptWithMemories(text, interactionId, taskInfo.dialogueKey);
      trace.mark("prompt_sent");
      await this.sessionManager.prompt(roleId, taskId, injectedText);
      if (taskInfo.cancelled) return;

      // Wait for the LLM to signal completion (agent_end).
      await endPromise;
      if (taskInfo.cancelled) return;

      const summary = accumulatedText.trim();
      if (summary.length > 0) {
        this.recordRecentTurn(taskInfo.dialogueKey, roleId, text, summary);
        try {
          this.onAssistantReply?.(summary, roleId);
        } catch {
          /* best-effort Scribe feed */
        }
      }
      const payload: Record<string, unknown> = summary.length > 0 ? { summary } : {};
      await this.taskNest.transition(taskId, "completed");
      outcome = "completed";
      this.emitTerminal("task.completed", taskId, interactionId, payload, deliveredProgressText, trace);
    } catch (error) {
      if (taskInfo.cancelled) return;
      const reason = error instanceof Error ? error.message : String(error);
      // Transition may fail if already terminal — swallow.
      try { await this.taskNest.transition(taskId, "failed"); } catch { /* ok */ }
      this.emitTerminal("task.failed", taskId, interactionId, { reason }, undefined, trace);
    } finally {
      if (ackTimer) clearTimeout(ackTimer);
      this.ticker.stop();
      trace.mark("ended");
      trace.set({ outcome: taskInfo.cancelled ? "cancelled" : outcome });
      this.recordTrace(trace, taskId, interactionId);
      fillerScheduler.stop();
      if (this.activeFillerScheduler === fillerScheduler) this.activeFillerScheduler = undefined;
      this.trafficCommander.forget(taskId);
      unsubscribe?.();
      if (this.activeTask === taskInfo) this.activeTask = undefined;
      this.drainQueue();
    }
  }

  /** Aborts the active task and transitions it to cancelled. */
  private async handleCancel(interactionId: string): Promise<void> {
    const taskInfo = this.activeTask;
    if (!taskInfo) {
      try {
        this.server.broadcast(
          this.buildEvent("voice.turn.ignored", undefined, interactionId, {
            reason: "idle_cancel",
          }),
        );
      } catch {
        /* server closed */
      }
      return;
    }

    this.activeFillerScheduler?.stop();
    taskInfo.cancelled = true;
    try { await this.sessionManager.abort(taskInfo.roleId, taskInfo.taskId); } catch { /* ok */ }
    try { await this.taskNest.transition(taskInfo.taskId, "cancelled"); } catch { /* ok */ }

    this.emitTerminal("task.cancelled", taskInfo.taskId, interactionId, {});
  }

  /**
   * Broadcasts a terminal event and passes it through VoiceHerald for speech.
   * When `deliveredProgressText` is provided and the herald's directive text is
   * contained in it, the speech is skipped: that utterance was already
   * streamed out as progress (sentence-aware flush), and speaking the same
   * text again as a "final" summary would duplicate it on TTS.
   */
  private emitTerminal(
    type: RealtimeEventType,
    taskId: string,
    interactionId: string,
    payload: Record<string, unknown>,
    deliveredProgressText?: string,
    trace?: TurnTrace,
  ): void {
    const event = this.buildEvent(type, taskId, interactionId, payload);
    const directive = this.voiceHerald.accept(event);
    const skip = Boolean(
      directive &&
      deliveredProgressText &&
      directive.text.trim() !== "" &&
      deliveredProgressText.includes(directive.text.trim()),
    );
    const suppressUnrepeatedCompletion = Boolean(
      type === "task.completed" &&
      deliveredProgressText?.trim() !== "" &&
      directive?.kind === "final" &&
      !skip,
    );
    console.log(`[task-executor] emitTerminal ${type} directive=${directive?.kind ?? "none"} skipSpeech=${skip} already=${deliveredProgressText?.length ?? 0}chars`);
    if (directive && !skip && !suppressUnrepeatedCompletion) {
      this.deliverSpeech(directive, taskId, interactionId, trace);
    }
    try { this.server.broadcast(event); } catch { /* server closed */ }
    this.onTerminal?.();
  }

  /** Records a bounded summary of a tool lifecycle update into the HCI event log (never broadcast). */
  private logToolEvent(
    update: RoleSessionUpdate,
    taskId: string,
    interactionId: string,
    startedAtMs: Map<string, number>,
  ): void {
    if (!this.eventLog) return;
    const toolName = readString(update.payload["tool_name"]) ?? "tool";
    const toolCallId = readString(update.payload["tool_call_id"]) ?? toolName;
    const payload: Record<string, unknown> = { tool_call_id: toolCallId, tool_name: toolName };
    if (update.type === "tool.started") {
      startedAtMs.set(toolCallId, Date.now());
      payload["args"] = clipForLog(update.payload["args"]);
    } else {
      const startedAt = startedAtMs.get(toolCallId);
      startedAtMs.delete(toolCallId);
      if (startedAt !== undefined) payload["duration_ms"] = Date.now() - startedAt;
      if (update.type === "tool.failed") {
        payload["error"] = clipForLog(update.payload["result"]);
      } else {
        payload["result_chars"] = stringifyForLog(update.payload["result"]).length;
      }
    }
    try {
      this.eventLog(this.buildEvent(update.type, taskId, interactionId, payload));
    } catch {
      // The HCI log is best-effort; it must never disturb task execution.
    }
  }

  /** Records the turn's timing into the HCI event log as `turn.trace` (never broadcast). */
  private recordTrace(trace: TurnTrace, taskId: string, interactionId: string): void {
    if (!this.eventLog) return;
    try {
      this.eventLog(this.buildEvent("turn.trace", taskId, interactionId, trace.toPayload()));
    } catch {
      // The HCI log is best-effort; it must never disturb task execution.
    }
  }

  private deliverSpeech(
    directive: SpeechDirective,
    taskId: string,
    interactionId: string,
    trace?: TurnTrace,
    options?: { replaceable?: boolean },
  ): boolean {
    if (this.speechSuppressed) {
      console.log(`[task-executor] SPEECH-SUPPRESSED kind=${directive.kind} "${directive.text.slice(0, 60)}"`);
      return false;
    }
    console.log(`[task-executor] SPEECH kind=${directive.kind} "${directive.text.slice(0, 60)}"`);
    trace?.speech(directive.kind);
    const event = this.buildEvent("voice.speech.enqueue", taskId, interactionId, {
      text: directive.text,
      kind: directive.kind,
      ...(options?.replaceable !== undefined ? { replaceable: options.replaceable } : {}),
    });
    try {
      this.server.broadcast(event);
      return true;
    } catch {
      return false;
    }
  }

  private buildEvent(
    type: RealtimeEventType,
    taskId: string | undefined,
    interactionId: string,
    payload: Record<string, unknown>,
  ): RealtimeEvent {
    return {
      event_id: randomUUID(),
      sequence: this.nextSequence(),
      interaction_id: interactionId,
      ...(taskId !== undefined ? { task_id: taskId } : {}),
      source: "swarm",
      type,
      timestamp: new Date().toISOString(),
      payload,
    };
  }

  private recordRecentTurn(dialogueKey: string, roleId: string, userText: string, assistantText: string): void {
    const existing = this.recentTurnsBySession.get(dialogueKey) ?? [];
    existing.push({
      roleId,
      userText: userText.trim(),
      assistantText: assistantText.trim(),
      endedAtMs: Date.now(),
      askedFollowUp: assistantAskedFollowUp(assistantText),
    });
    this.recentTurnsBySession.set(
      dialogueKey,
      existing.length > MAX_RECENT_TURNS ? existing.slice(-MAX_RECENT_TURNS) : existing,
    );
  }

  private buildRecentExchange(dialogueKey: string, nowMs: number): RecentExchange | undefined {
    const turns = this.recentTurnsBySession.get(dialogueKey);
    const last = turns?.[turns.length - 1];
    if (!last) return undefined;
    return {
      lastRoleId: last.roleId,
      lastUser: last.userText,
      lastAssistant: last.assistantText,
      askedFollowUp: last.askedFollowUp,
      ageMs: Math.max(0, nowMs - last.endedAtMs),
    };
  }

  private formatRecentTurnsBlock(dialogueKey: string): string | undefined {
    const turns = this.recentTurnsBySession.get(dialogueKey);
    if (!turns || turns.length === 0) return undefined;
    const lines: string[] = [];
    let totalChars = 0;
    for (let i = turns.length - 1; i >= 0; i -= 1) {
      const turn = turns[i];
      if (!turn) continue;
      const chunk = `用户：${turn.userText}\n马库斯（${turn.roleId}）：${turn.assistantText}`;
      if (lines.length > 0 && totalChars + chunk.length > MAX_RECENT_CONTEXT_CHARS) {
        break;
      }
      lines.unshift(chunk);
      totalChars += chunk.length;
    }
    if (lines.length === 0) return undefined;
    return `[近期对话（同一会话上下文，供跨角色衔接）]\n${lines.join("\n")}`;
  }

  private async buildPromptWithMemories(text: string, interactionId: string, dialogueKey: string): Promise<string> {
    const context: string[] = [];
    const deviceContextBlock = this.deviceContextByInteraction.get(interactionId);
    if (deviceContextBlock) {
      context.push(deviceContextBlock);
    }
    const recentBlock = this.formatRecentTurnsBlock(dialogueKey);
    if (recentBlock) {
      context.push(recentBlock);
    }
    if (this.hub) {
      const topicContext = this.hub.buildTopicContext();
      if (topicContext) {
        context.push(topicContext);
      }
    }
    if (this.db) {
      try {
        const { results } = await this.db.request({ type: "memory.search", query: text, limit: 5 });
        if (results.length > 0) {
          const memories = results.map((r) => `- ${r.value}`).join("\n");
          context.push(`[Remembered context]\n${memories}`);
        }
      } catch {
        // memory is best-effort
      }
    }
    if (context.length === 0) return text;
    return `${context.join("\n\n")}\n\n${text}`;
  }
}

function readString(value: unknown): string | undefined {
  return typeof value === "string" && value.trim() !== "" ? value : undefined;
}

const TOOL_LOG_TEXT_LIMIT = 300;

function stringifyForLog(value: unknown): string {
  if (value === undefined) return "";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value) ?? "";
  } catch {
    return String(value);
  }
}

/** Bounds tool args / error text so the HCI log never stores whole fetched pages. */
function clipForLog(value: unknown): string {
  const text = stringifyForLog(value);
  return text.length > TOOL_LOG_TEXT_LIMIT ? `${text.slice(0, TOOL_LOG_TEXT_LIMIT)}…` : text;
}
