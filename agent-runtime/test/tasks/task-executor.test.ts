/**
 * TaskExecutor tests: verify the full orchestration loop
 * (voice.transcript.final -> ReflexRouter -> prompt -> VoiceHerald ->
 * WebSocket -> taskNest.transition) against three fake PiSessionProvider
 * modes (echo, throw, delay) matching the task's QA scenarios.
 */

import type { AgentSessionEvent } from "@earendil-works/pi-coding-agent";
import { randomUUID } from "node:crypto";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { DatabaseClient } from "../../src/storage/database.js";
import { TaskNest } from "../../src/tasks/task-nest.js";
import { TaskExecutor } from "../../src/tasks/task-executor.js";
import { RoleManifestRegistry } from "../../src/roles/registry.js";
import { PiRoleSessionManager } from "../../src/roles/session-manager.js";
import { GENERAL_ROLE_MANIFEST, WEB_ROLE_MANIFEST } from "../../src/roles/manifests.js";
import type { PiSession, PiSessionProvider } from "../../src/roles/types.js";
import { ReflexRouter } from "../../src/routing/reflex-router.js";
import { CapabilityGateway, ElevationRequiredError } from "../../src/tools/capability-gateway.js";
import { TrafficCommander } from "../../src/voice/traffic-commander.js";
import { VoiceHerald } from "../../src/voice/voice-herald.js";
import type { RealtimeEvent, RealtimeEventType } from "../../src/protocol/events.js";
import type { RuntimeWebSocketServer } from "../../src/transport/websocket-server.js";

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function textDeltaEvent(delta: string): AgentSessionEvent {
  return {
    type: "message_update",
    message: { role: "assistant", content: [] },
    assistantMessageEvent: { type: "text_delta", contentIndex: 0, delta, partial: { role: "assistant", content: [] } },
  } as unknown as AgentSessionEvent;
}

function agentStartEvent(): AgentSessionEvent {
  return { type: "agent_start" } as unknown as AgentSessionEvent;
}

function agentEndEvent(): AgentSessionEvent {
  return { type: "agent_end", willRetry: false } as unknown as AgentSessionEvent;
}

function toolStartEvent(toolName: string): AgentSessionEvent {
  return {
    type: "tool_execution_start",
    toolCallId: "tool-call-1",
    toolName,
    args: {},
  } as unknown as AgentSessionEvent;
}

function toolEndEvent(toolName: string): AgentSessionEvent {
  return {
    type: "tool_execution_end",
    toolCallId: "tool-call-1",
    toolName,
    result: "done",
    isError: false,
  } as unknown as AgentSessionEvent;
}

abstract class TestPiSession implements PiSession {
  protected readonly listeners = new Set<(event: AgentSessionEvent) => void>();
  readonly messages: readonly unknown[] = [];
  abstract prompt(text: string): Promise<void>;
  async steer(): Promise<void> {}
  async followUp(): Promise<void> {}
  async abort(): Promise<void> {}
  dispose(): void {
    this.listeners.clear();
  }
  subscribe(listener: (event: AgentSessionEvent) => void): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }
  protected emit(event: AgentSessionEvent): void {
    for (const listener of this.listeners) {
      listener(event);
    }
  }
}

class EchoPiSession extends TestPiSession {
  readonly promptedTexts: string[] = [];
  async prompt(text: string): Promise<void> {
    this.promptedTexts.push(text);
    this.emit(agentStartEvent());
    await delay(10);
    this.emit(textDeltaEvent("你好，我是Marcus语音助手。"));
    await delay(10);
    this.emit(agentEndEvent());
  }
}

class LongAnswerPiSession extends TestPiSession {
  async prompt(): Promise<void> {
    this.emit(agentStartEvent());
    await delay(10);
    this.emit(textDeltaEvent("飞书是一款企业协作平台，支持即时通讯、在线文档、日历、审批和音视频会议。".repeat(8)));
    this.emit(agentEndEvent());
  }
}

class RejectedProgressPiSession extends TestPiSession {
  async prompt(): Promise<void> {
    this.emit(agentStartEvent());
    await delay(10);
    const rejectedText = Array.from({ length: 5 }, () => `初步结论是${"这".repeat(40)}`).join("");
    this.emit(textDeltaEvent(rejectedText));
    this.emit(agentEndEvent());
  }
}

class ThrowPiSession extends TestPiSession {
  async prompt(): Promise<void> {
    this.emit(agentStartEvent());
    await delay(5);
    throw new Error("LLM provider returned 503");
  }
}

class DelayPiSession extends TestPiSession {
  private resolvePrompt: (() => void) | undefined;
  abortCalled = false;

  async prompt(text: string): Promise<void> {
    this.emit(agentStartEvent());
    return new Promise<void>((resolve) => {
      this.resolvePrompt = resolve;
    });
  }

  override async abort(): Promise<void> {
    this.abortCalled = true;
    this.resolvePrompt?.();
    this.resolvePrompt = undefined;
  }
}

/**
 * Streams one sentence, waits to be released, then streams a second one --
 * so a test can send `voice.speech.cancel` while the answer is still being
 * produced, the way a real user interrupts mid-reply.
 */
class GatedPiSession extends TestPiSession {
  readonly firstSentence = "第一句话已经说完了。";
  readonly secondSentence = "第二句话不该被说出来。";
  private release: (() => void) | undefined;
  private readonly firstSentenceEmitted: Promise<void>;
  private signalFirstSentence!: () => void;

  constructor() {
    super();
    this.firstSentenceEmitted = new Promise<void>((resolve) => {
      this.signalFirstSentence = resolve;
    });
  }

  async prompt(): Promise<void> {
    this.emit(agentStartEvent());
    await delay(10);
    this.emit(textDeltaEvent(this.firstSentence));
    this.signalFirstSentence();
    await new Promise<void>((resolve) => {
      this.release = resolve;
    });
    this.emit(textDeltaEvent(this.secondSentence));
    this.emit(agentEndEvent());
  }

  waitForFirstSentence(): Promise<void> {
    return this.firstSentenceEmitted;
  }

  finishAnswer(): void {
    this.release?.();
    this.release = undefined;
  }
}

class SlowToolPiSession extends TestPiSession {
  readonly promptedTexts: string[] = [];

  async prompt(text: string): Promise<void> {
    this.promptedTexts.push(text);
    this.emit(agentStartEvent());
    this.emit(toolStartEvent("web_search"));
    await delay(80);
    this.emit(toolEndEvent("web_search"));
    this.emit(textDeltaEvent("我找到了结果。"));
    this.emit(agentEndEvent());
  }
}

function makeProvider(session: TestPiSession): PiSessionProvider {
  return async (): Promise<PiSession> => session;
}

function makeMockServer(captured: RealtimeEvent[]): RuntimeWebSocketServer {
  return { broadcast: (e: RealtimeEvent) => captured.push(e) } as unknown as RuntimeWebSocketServer;
}

interface Harness {
  readonly db: DatabaseClient;
  readonly taskNest: TaskNest;
  readonly executor: TaskExecutor;
  readonly captured: RealtimeEvent[];
  readonly session: TestPiSession;
}

let tempDir: string;

beforeEach(async () => {
  tempDir = await mkdtemp(join(tmpdir(), "task-executor-test-"));
});

afterEach(async () => {
  await rm(tempDir, { recursive: true, force: true });
});

async function makeHarness(
  session: TestPiSession,
  ackGraceMs = 50,
  fillerStartMs = 5_000,
  fillerIntervalMs = 10_000,
  eventLog?: (event: RealtimeEvent) => void,
  capabilityGateway?: CapabilityGateway,
): Promise<Harness> {
  const db = await DatabaseClient.open(join(tempDir, `test-${randomUUID()}.sqlite3`));
  const registry = new RoleManifestRegistry();
  registry.register(GENERAL_ROLE_MANIFEST);
  registry.register(WEB_ROLE_MANIFEST);
  const sessionManager = new PiRoleSessionManager({
    registry,
    provider: makeProvider(session),
    flushIntervalMs: 2,
  });
  const taskNest = new TaskNest({ db });
  const reflexRouter = new ReflexRouter();
  const trafficCommander = new TrafficCommander({ ackGraceMs });
  const voiceHerald = new VoiceHerald();
  const captured: RealtimeEvent[] = [];
  const executor = new TaskExecutor({
    taskNest,
    reflexRouter,
    sessionManager,
    voiceHerald,
    trafficCommander,
    server: makeMockServer(captured),
    roleRegistry: registry,
    ackGraceMs,
    fillerStartMs,
    fillerIntervalMs,
    eventLog,
    capabilityGateway,
  });
  return { db, taskNest, executor, captured, session };
}

function speechTexts(captured: RealtimeEvent[]): string[] {
  return captured
    .filter((e) => e.type === "voice.speech.enqueue")
    .map((e) => e.payload["text"] as string);
}

function eventsOfType(captured: RealtimeEvent[], type: string): RealtimeEvent[] {
  return captured.filter((e) => e.type === type);
}

function inboundEvent(
  type: RealtimeEventType,
  payload: Record<string, unknown>,
  interactionId?: string,
): RealtimeEvent {
  return {
    event_id: randomUUID(),
    sequence: 1,
    ...(interactionId ? { interaction_id: interactionId } : {}),
    source: "pipecat",
    type,
    timestamp: new Date().toISOString(),
    payload,
  };
}

function taskIdFromTerminal(captured: RealtimeEvent[]): string | undefined {
  for (const type of ["task.completed", "task.failed", "task.cancelled"]) {
    const event = eventsOfType(captured, type)[0];
    if (event?.task_id) return event.task_id;
  }
  return undefined;
}

describe("Scenario: basic voice loop", () => {
  it("drives pending -> assigned -> running -> completed and produces a final speech directive", async () => {
    const echo = new EchoPiSession();
    const { db, taskNest, executor, captured } = await makeHarness(echo);

    await executor.onVoiceTranscript("你好", "conv-1", "evt-1");
    await delay(150); // fire-and-forget: wait for runTask to complete

    const taskId = taskIdFromTerminal(captured);
    expect(taskId).toBeDefined();
    const task = taskNest.get(taskId!);
    expect(task?.status).toBe("completed");
    expect(task?.roleId).toBe("general");
    expect(echo.promptedTexts).toEqual(["你好"]);

    expect(eventsOfType(captured, "task.created")[0]?.payload["goal"]).toBe("你好");
    expect(eventsOfType(captured, "task.assigned")[0]?.payload["role_id"]).toBe("general");

    const texts = speechTexts(captured);
    expect(texts).toContain("你好，我是Marcus语音助手。");

    const completed = eventsOfType(captured, "task.completed");
    expect(completed).toHaveLength(1);
    expect(completed[0]?.payload["summary"]).toBe("你好，我是Marcus语音助手。");

    await db.close();
  });

  it("does not speak generic completion after a long answer was already delivered", async () => {
    const longAnswer = new LongAnswerPiSession();
    const { db, executor, captured } = await makeHarness(longAnswer);

    await executor.onVoiceTranscript("你知道飞书吗？", "conv-long-answer", "evt-long-answer");
    await delay(150);

    const texts = speechTexts(captured);
    expect(texts.some((text) => text.includes("飞书是一款企业协作平台"))).toBe(true);
    expect(texts).not.toContain("已经完成了。");

    await db.close();
  });

  it("delivers terminal speech when all progress updates were rejected by VoiceHerald", async () => {
    const rejectedProgress = new RejectedProgressPiSession();
    const { db, executor, captured } = await makeHarness(rejectedProgress);

    await executor.onVoiceTranscript("帮我查一下明天上海的天气", "conv-rejected-progress", "evt-rejected-progress");
    await delay(150);

    expect(speechTexts(captured)).toContain("已经完成了。");

    await db.close();
  });

  it("routes a dynamic weather request to the Web role before starting its task", async () => {
    const echo = new EchoPiSession();
    const { db, taskNest, executor, captured } = await makeHarness(echo);

    await executor.onVoiceTranscript("帮我查一下明天上海的天气", "conv-weather", "evt-weather");
    await delay(150);

    const taskId = taskIdFromTerminal(captured);
    expect(taskNest.get(taskId ?? "")?.roleId).toBe("web");

    await db.close();
  });
});

describe("Scenario: user interrupts a running answer", () => {
  it("stops speaking the rest of the answer after voice.speech.cancel", async () => {
    const gated = new GatedPiSession();
    const { db, executor, captured } = await makeHarness(gated);

    await executor.onVoiceTranscript("介绍一下你自己", "conv-interrupt", "evt-interrupt");
    await gated.waitForFirstSentence();
    await delay(60);
    expect(speechTexts(captured).some((t) => t.includes("第一句话"))).toBe(true);

    // The user presses the talk button / starts speaking mid-answer.
    await executor.handleInboundEvent(inboundEvent("voice.speech.cancel", { reason: "barge_in" }), "conn-1");
    gated.finishAnswer();
    await delay(150);

    expect(speechTexts(captured).some((t) => t.includes("第二句话"))).toBe(false);
    // Cutting the speech must not cut the work: the task still finishes.
    expect(eventsOfType(captured, "task.completed")).toHaveLength(1);

    await db.close();
  });

  it("speaks again once the next turn's transcript arrives", async () => {
    const gated = new GatedPiSession();
    const { db, executor, captured } = await makeHarness(gated);

    await executor.onVoiceTranscript("介绍一下你自己", "conv-resume", "evt-resume");
    await gated.waitForFirstSentence();
    await delay(60);
    await executor.handleInboundEvent(inboundEvent("voice.speech.cancel", { reason: "barge_in" }), "conn-1");

    // The next turn begins: a final transcript re-enables speech. A one-word
    // utterance is used on purpose -- it is ignored as a request (too short)
    // but still marks the new turn.
    await executor.handleInboundEvent(inboundEvent("voice.transcript.final", { text: "嗯" }), "conn-1");

    gated.finishAnswer();
    await delay(150);

    expect(speechTexts(captured).some((t) => t.includes("第二句话"))).toBe(true);

    await db.close();
  });
});

describe("Scenario: LLM failure", () => {
  it("transitions to failed and produces an error speech directive", async () => {
    const throwSession = new ThrowPiSession();
    const { db, taskNest, executor, captured } = await makeHarness(throwSession);

    await executor.onVoiceTranscript("test", "conv-fail", "evt-fail");
    await delay(150);

    const taskId = taskIdFromTerminal(captured);
    expect(taskId).toBeDefined();
    expect(taskNest.get(taskId!)?.status).toBe("failed");

    expect(eventsOfType(captured, "task.failed")).toHaveLength(1);

    const texts = speechTexts(captured);
    expect(texts.some((t) => t.includes("503") || t.includes("失败"))).toBe(true);

    await db.close();
  });
});

describe("Scenario: task cancellation", () => {
  it("aborts the running task and transitions to cancelled when a stop phrase arrives", async () => {
    const delaySession = new DelayPiSession();
    const { db, taskNest, executor, captured } = await makeHarness(delaySession);

    await executor.onVoiceTranscript("test", "conv-cancel", "evt-1");
    await delay(30);

    await executor.onVoiceTranscript("停", "conv-cancel", "evt-2");
    await delay(30);

    expect(delaySession.abortCalled).toBe(true);

    const taskId = taskIdFromTerminal(captured);
    expect(taskId).toBeDefined();
    expect(taskNest.get(taskId!)?.status).toBe("cancelled");

    expect(eventsOfType(captured, "task.cancelled")).toHaveLength(1);

    await db.close();
  });
});

describe("TrafficCommander ack timing", () => {
  it("fires a receipt ack when the agent does not respond within ackGraceMs", async () => {
    const slowSession = new DelayPiSession();
    const { db, executor, captured } = await makeHarness(slowSession, 30);

    await executor.onVoiceTranscript("slow task", "conv-ack", "evt-1");
    await delay(80);

    expect(speechTexts(captured).some((t) => t.includes("看看"))).toBe(true);

    await executor.onVoiceTranscript("停", "conv-ack", "evt-2").catch(() => undefined);
    await delay(30);
    await db.close();
  });
});

describe("Three-level acknowledgement flow", () => {
  it("speaks the tool action immediately and suppresses the delayed generic receipt", async () => {
    const slowTool = new SlowToolPiSession();
    const { db, executor, captured } = await makeHarness(slowTool, 30, 5_000, 10_000);

    await executor.onVoiceTranscript("帮我查一下天气", "conv-tool-ack", "evt-tool-ack");
    await delay(100);

    const texts = speechTexts(captured);
    expect(texts.some((text) => /查|搜/.test(text))).toBe(true);
    expect(texts).not.toContain("好的，我在处理。");

    await delay(100);
    await db.close();
  });

  it("logs tool lifecycle events to the HCI event log without broadcasting them", async () => {
    const all: RealtimeEvent[] = [];
    const { db, executor, captured } = await makeHarness(new SlowToolPiSession(), 30, 5_000, 10_000, (e) => all.push(e));

    await executor.onVoiceTranscript("帮我查一下天气", "conv-tool-log", "evt-tool-log");
    await delay(150);
    const traces = all.filter((e) => e.type === "turn.trace");
    const logged = all.filter((e) => e.type.startsWith("tool."));

    expect(logged.map((e) => e.type)).toEqual(["tool.started", "tool.completed"]);
    expect(logged[0]?.payload).toMatchObject({ tool_call_id: "tool-call-1", tool_name: "web_search", args: "{}" });
    expect(logged[1]?.payload).toMatchObject({ tool_name: "web_search", result_chars: 4 });
    expect(typeof logged[1]?.payload["duration_ms"]).toBe("number");
    expect(logged[1]?.payload["duration_ms"] as number).toBeGreaterThanOrEqual(60);
    expect(logged.every((e) => e.task_id === logged[0]?.task_id && e.interaction_id === "conv-tool-log")).toBe(true);
    expect(captured.some((e) => e.type.startsWith("tool."))).toBe(false);

    // One turn.trace for the turn, recorded but never broadcast.
    expect(traces).toHaveLength(1);
    expect(captured.some((e) => e.type === "turn.trace")).toBe(false);
    const trace = traces[0]!.payload as { marks: Record<string, number>; tools: Array<Record<string, unknown>>; speech: Record<string, number> };
    expect(traces[0]!.payload).toMatchObject({ route: "capability_match", role: "web", outcome: "completed" });
    for (const mark of ["decided", "task_started", "prompt_sent", "first_speech", "ended"]) {
      expect(typeof trace.marks[mark]).toBe("number");
    }
    expect(trace.marks["decided"]!).toBeLessThanOrEqual(trace.marks["ended"]!);
    expect(trace.tools).toEqual([expect.objectContaining({ name: "web_search", ok: true })]);
    expect(trace.tools[0]!["duration_ms"] as number).toBeGreaterThanOrEqual(60);
    expect(typeof trace.speech["receipt"]).toBe("number");

    await db.close();
  });

  it("clips oversized tool args and failure text in the log", async () => {
    const logged: RealtimeEvent[] = [];
    class HugeFailingToolSession extends TestPiSession {
      async prompt(): Promise<void> {
        this.emit(agentStartEvent());
        this.emit({ type: "tool_execution_start", toolCallId: "c9", toolName: "web_fetch", args: { url: "x".repeat(5_000) } } as unknown as AgentSessionEvent);
        this.emit({ type: "tool_execution_end", toolCallId: "c9", toolName: "web_fetch", result: "boom".repeat(500), isError: true } as unknown as AgentSessionEvent);
        this.emit(agentEndEvent());
      }
    }
    const { db, executor } = await makeHarness(new HugeFailingToolSession(), 30, 5_000, 10_000, (e) => logged.push(e));

    await executor.onVoiceTranscript("帮我查一下天气", "conv-tool-clip", "evt-tool-clip");
    await delay(100);

    expect(logged.filter((e) => e.type.startsWith("tool.")).map((e) => e.type)).toEqual(["tool.started", "tool.failed"]);
    expect((logged[0]?.payload["args"] as string).length).toBeLessThanOrEqual(301);
    expect((logged[1]?.payload["error"] as string).length).toBeLessThanOrEqual(301);

    await db.close();
  });

  it("speaks a cancellable filler only while a tool remains idle", async () => {
    const slowTool = new SlowToolPiSession();
    const { db, executor, captured } = await makeHarness(slowTool, 200, 20, 20);

    await executor.onVoiceTranscript("帮我查一下天气", "conv-filler", "evt-filler");
    await delay(45);

    const fillerCount = speechTexts(captured).filter((text) => text.includes("还在") || text.includes("确认")).length;
    expect(fillerCount).toBeGreaterThan(0);

    await delay(80);
    const countAfterCompletion = speechTexts(captured).filter((text) => text.includes("还在") || text.includes("确认")).length;
    await delay(80);
    expect(speechTexts(captured).filter((text) => text.includes("还在") || text.includes("确认"))).toHaveLength(countAfterCompletion);

    await db.close();
  });
});

describe("Scenario: device environment context", () => {
  it("prepends the device block to the prompt but routes on the raw transcript", async () => {
    const session = new SlowToolPiSession();
    const { db, executor, captured } = await makeHarness(session);
    const block = "[环境]\n位置: 上海市（中国）\n时区: Asia/Shanghai\n现在: 2026-12-06 02:03 周日";

    await executor.handleInboundEvent(
      inboundEvent("voice.transcript.final", { text: "明天天气怎么样？", context: { prompt: block } }),
      "conn-device",
    );
    await delay(200);

    expect(session.promptedTexts).toHaveLength(1);
    expect(session.promptedTexts[0]).toContain("位置: 上海市");
    expect(session.promptedTexts[0]?.endsWith("明天天气怎么样？")).toBe(true);
    // The task record still shows what the user said, not the injected block.
    const created = eventsOfType(captured, "task.created")[0];
    expect(created?.payload["goal"]).toBe("明天天气怎么样？");

    await db.close();
  });
});

describe("Scenario: diplomacy elevation confirmation loop (B1)", () => {
  async function createPendingElevation(gateway: CapabilityGateway, targetSummary = "shutdown printer-01") {
    try {
      await gateway.execute(
        {
          taskId: "task-elev",
          roleId: "device",
          toolName: "device-tools.shutdown",
          targetSummary,
          reversible: false,
          affectedObjects: 1,
          externalAudience: 0,
          sensitiveData: false,
          threatensAvailability: true,
          operation: "shutdown",
        },
        async () => "ran",
      );
    } catch (error) {
      if (error instanceof ElevationRequiredError) {
        return error.request;
      }
      throw error;
    }
    throw new Error("expected ElevationRequiredError");
  }

  it("handles inbound diplomacy.elevation.response (allow & deny) via capabilityGateway", async () => {
    const resolved: Array<{ requestId: string; approved: boolean }> = [];
    const gateway = new CapabilityGateway({
      officer: { evaluate: async () => "ELEVATE" },
      onElevationResolved: (approval) => {
        resolved.push({ requestId: approval.requestId, approved: true });
      },
      onElevationDenied: (request) => {
        resolved.push({ requestId: request.requestId, approved: false });
      },
    });
    const session = new EchoPiSession();
    const { db, executor, captured } = await makeHarness(session, 50, 5_000, 10_000, undefined, gateway);

    const reqAllow = await createPendingElevation(gateway, "target-allow");
    await executor.handleInboundEvent(
      inboundEvent("diplomacy.elevation.response", { request_id: reqAllow.requestId, allow: true }, "conv-ui"),
      "conn-ui",
    );

    const reqDeny = await createPendingElevation(gateway, "target-deny");
    await executor.handleInboundEvent(
      inboundEvent("diplomacy.elevation.response", { request_id: reqDeny.requestId, allow: false }, "conv-ui"),
      "conn-ui",
    );

    expect(resolved).toEqual([
      { requestId: reqAllow.requestId, approved: true },
      { requestId: reqDeny.requestId, approved: false },
    ]);
    expect(eventsOfType(captured, "task.created")).toHaveLength(0);
    expect(speechTexts(captured)).toEqual(["好的，已允许。", "好的，已取消该操作。"]);

    await db.close();
  });

  it("resolves spoken approval/denial (including 1-char '好') without creating a task", async () => {
    const resolved: Array<{ requestId: string; approved: boolean }> = [];
    const gateway = new CapabilityGateway({
      officer: { evaluate: async () => "ELEVATE" },
      onElevationResolved: (approval) => {
        resolved.push({ requestId: approval.requestId, approved: true });
      },
      onElevationDenied: (request) => {
        resolved.push({ requestId: request.requestId, approved: false });
      },
    });
    const session = new EchoPiSession();
    const { db, executor, captured } = await makeHarness(session, 50, 5_000, 10_000, undefined, gateway);

    const reqVoiceApprove = await createPendingElevation(gateway, "target-voice-1");
    await executor.handleInboundEvent(
      inboundEvent("voice.transcript.final", { text: "好" }, "conv-voice"),
      "conn-voice",
    );

    const reqVoiceDeny = await createPendingElevation(gateway, "target-voice-2");
    await executor.handleInboundEvent(
      inboundEvent("voice.transcript.final", { text: "不要" }, "conv-voice"),
      "conn-voice",
    );

    expect(resolved).toEqual([
      { requestId: reqVoiceApprove.requestId, approved: true },
      { requestId: reqVoiceDeny.requestId, approved: false },
    ]);
    expect(gateway.pendingElevations).toHaveLength(0);
    expect(eventsOfType(captured, "task.created")).toHaveLength(0);
    expect(speechTexts(captured)).toEqual(["好的，已允许。", "好的，已取消该操作。"]);

    await db.close();
  });
});

describe("Scenario: multi-endpoint session isolation (Phase 2)", () => {
  it("scopes deviceContextBlock per interaction_id without leaking across endpoints", async () => {
    const session = new SlowToolPiSession();
    const { db, executor } = await makeHarness(session);

    await executor.handleInboundEvent(
      inboundEvent(
        "voice.transcript.final",
        { text: "设备端问天气", context: { prompt: "[环境]\n位置: 上海市" } },
        "dev-1",
      ),
      "conn-shared",
    );
    await delay(200);

    await executor.handleInboundEvent(
      inboundEvent("voice.transcript.final", { text: "桌面端问问题" }, "pc-1"),
      "conn-shared",
    );
    await delay(200);

    expect(session.promptedTexts).toHaveLength(2);
    expect(session.promptedTexts[0]).toContain("位置: 上海市");
    expect(session.promptedTexts[1]).not.toContain("位置: 上海市");
    expect(session.promptedTexts[1]).toBe("桌面端问问题");

    await db.close();
  });

  it("ignores voice.speech.cancel from a different interaction_id while active task speaks", async () => {
    const gated = new GatedPiSession();
    const { db, executor, captured } = await makeHarness(gated);

    await executor.handleInboundEvent(
      inboundEvent("voice.transcript.final", { text: "说两句话" }, "dev-1"),
      "conn-shared",
    );
    await gated.waitForFirstSentence();
    await delay(60);

    // Unrelated desktop endpoint cancels speech; dev-1's task must keep speaking.
    await executor.handleInboundEvent(
      inboundEvent("voice.speech.cancel", { reason: "barge_in" }, "pc-1"),
      "conn-shared",
    );
    gated.finishAnswer();
    await delay(150);

    const spoken = speechTexts(captured).join(" ");
    expect(spoken).toContain("第二句话不该被说出来");

    await db.close();
  });

  it("drops 1-char punctuation hallucinations like '好。' and '啊。' unless elevation is pending", async () => {
    const echo = new EchoPiSession();
    const { db, executor, captured } = await makeHarness(echo);

    await executor.handleInboundEvent(
      inboundEvent("voice.transcript.final", { text: "好。" }, "dev-1"),
      "conn-dev",
    );
    await executor.handleInboundEvent(
      inboundEvent("voice.transcript.final", { text: "啊。" }, "dev-1"),
      "conn-dev",
    );
    await delay(80);

    expect(eventsOfType(captured, "task.created")).toHaveLength(0);
    expect(echo.promptedTexts).toHaveLength(0);
    expect(eventsOfType(captured, "voice.turn.ignored")).toHaveLength(2);
    expect(eventsOfType(captured, "voice.turn.ignored")[0]?.interaction_id).toBe("dev-1");

    await db.close();
  });

  it("keeps follow-up '可以。' on web role, injects cross-role recent dialogue, and allows 1-char '好。' after a question", async () => {
    class QuestionAnswerSession extends TestPiSession {
      readonly promptedTexts: string[] = [];
      private readonly replies: string[];
      constructor(replies: string[]) {
        super();
        this.replies = replies;
      }
      async prompt(text: string): Promise<void> {
        this.promptedTexts.push(text);
        const reply = this.replies.shift() ?? "好的。";
        this.emit(agentStartEvent());
        await delay(5);
        this.emit(textDeltaEvent(reply));
        await delay(5);
        this.emit(agentEndEvent());
      }
    }

    const session = new QuestionAnswerSession([
      "上海明天阴天，气温6到10摄氏度。要我再说说后天吗？",
      "后天多云转晴，气温8到13摄氏度。需要看周末吗？",
      "周末也是晴天。",
      "刚才我们在聊上海这几天的天气。",
    ]);
    const waitUntil = async (pred: () => boolean, timeoutMs = 1500): Promise<void> => {
      const start = Date.now();
      while (!pred()) {
        if (Date.now() - start > timeoutMs) throw new Error("timed out waiting for condition");
        await delay(10);
      }
    };
    const { db, executor, captured } = await makeHarness(session);

    // Turn 1: weather -> web role, ends with follow-up question
    await executor.handleInboundEvent(
      inboundEvent(
        "voice.transcript.final",
        { text: "明天天气怎么样？", conversation_session_id: "conv-1" },
        "dev-1",
      ),
      "conn-dev",
    );
    await waitUntil(() => eventsOfType(captured, "task.completed").length >= 1);
    expect(eventsOfType(captured, "task.assigned")[0]?.payload["role_id"]).toBe("web");

    // Turn 2: "可以。" must stay on web role and carry turn 1 context (even across reconnect interaction_id!)
    await executor.handleInboundEvent(
      inboundEvent(
        "voice.transcript.final",
        { text: "可以。", conversation_session_id: "conv-1" },
        "dev-2",
      ),
      "conn-dev",
    );
    await waitUntil(() => eventsOfType(captured, "task.completed").length >= 2);
    expect(eventsOfType(captured, "task.assigned")[1]?.payload["role_id"]).toBe("web");
    expect(session.promptedTexts[1]).toContain("[近期对话");
    expect(session.promptedTexts[1]).toContain("明天天气怎么样？");
    expect(session.promptedTexts[1]).toContain("要我再说说后天吗？");

    // Turn 3: 1-char "好。" right after a question is accepted and routed to web
    await executor.handleInboundEvent(
      inboundEvent(
        "voice.transcript.final",
        { text: "好。", conversation_session_id: "conv-1" },
        "dev-2",
      ),
      "conn-dev",
    );
    await waitUntil(() => eventsOfType(captured, "task.completed").length >= 3);
    expect(eventsOfType(captured, "task.assigned")[2]?.payload["role_id"]).toBe("web");

    // Turn 4: 1-char filler "嗯。" is ignored and emits voice.turn.ignored so hardware exits thinking
    await executor.handleInboundEvent(
      inboundEvent(
        "voice.transcript.final",
        { text: "嗯。", conversation_session_id: "conv-1" },
        "dev-2",
      ),
      "conn-dev",
    );
    await delay(50);
    expect(eventsOfType(captured, "voice.turn.ignored")).toHaveLength(1);
    expect(eventsOfType(captured, "task.completed")).toHaveLength(3);

    // Turn 5: general question still receives recent web dialogue context
    await executor.handleInboundEvent(
      inboundEvent(
        "voice.transcript.final",
        { text: "我们刚才聊什么来着？", conversation_session_id: "conv-1" },
        "dev-2",
      ),
      "conn-dev",
    );
    await waitUntil(() => eventsOfType(captured, "task.completed").length >= 4);
    expect(eventsOfType(captured, "task.assigned")[3]?.payload["role_id"]).toBe("general");
    expect(session.promptedTexts[3]).toContain("后天多云转晴");

    // Timeline rotation clears recent turns
    executor.resetConversationHistory();
    await executor.handleInboundEvent(
      inboundEvent(
        "voice.transcript.final",
        { text: "你好马库斯", conversation_session_id: "conv-2" },
        "dev-2",
      ),
      "conn-dev",
    );
    await waitUntil(() => eventsOfType(captured, "task.completed").length >= 5);
    expect(session.promptedTexts[4]).not.toContain("[近期对话");

    await db.close();
  });
});
