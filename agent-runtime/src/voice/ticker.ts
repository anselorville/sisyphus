/**
 * Ticker (计时官, S2 in duplex-voice-architecture.md §5 ①).
 *
 * Pure deterministic time/budget authority for one active task. Tracks
 * silence budgets across phases (waiting_first_speech, tool_running),
 * dynamic tool ETA from ToolLatencyAnalyzer, and transitional speech caps so
 * silence never feels broken and progress updates never become chatty.
 */

import { ToolLatencyAnalyzer } from "../telemetry/tool-latency-analyzer.js";

export type TickerReason = "tool_p50_progress" | "tool_p90_slow" | "periodic_progress";

export interface TickerDecision {
  readonly shouldSpeak: boolean;
  readonly reason?: TickerReason;
  readonly activeToolName?: string;
  readonly elapsedMs: number;
  readonly etaRemainingMs?: number;
  readonly slowerThanUsual: boolean;
  readonly pastSoftDeadline: boolean;
}

export interface TickerOptions {
  readonly latencyAnalyzer?: ToolLatencyAnalyzer;
  /** Earliest silence before first tool progress utterance. Default 3000 ms. */
  readonly toolFirstProgressMs?: number;
  /** Minimum gap between consecutive progress updates. Default 5000 ms. */
  readonly minProgressGapMs?: number;
  /** Hard cap on transitional utterances per task. Default 3. */
  readonly maxTransitionalUtterances?: number;
  /** Soft execution deadline after which partial results are encouraged. Default 8000 ms. */
  readonly softDeadlineMs?: number;
}

const DEFAULT_TOOL_FIRST_PROGRESS_MS = 3_000;
const DEFAULT_MIN_PROGRESS_GAP_MS = 5_000;
const DEFAULT_MAX_TRANSITIONAL_UTTERANCES = 3;
const DEFAULT_SOFT_DEADLINE_MS = 8_000;

interface ActiveToolRecord {
  readonly callId: string;
  readonly name: string;
  readonly startedAtMs: number;
}

export class Ticker {
  private readonly latencyAnalyzer: ToolLatencyAnalyzer;
  private readonly toolFirstProgressMs: number;
  private readonly minProgressGapMs: number;
  private readonly maxTransitionalUtterances: number;
  private readonly softDeadlineMs: number;

  private taskStartedAtMs: number | undefined;
  private lastAgentSpokeAtMs: number | undefined;
  private transitionalCount = 0;
  private spokeP90Slow = false;
  private readonly activeTools = new Map<string, ActiveToolRecord>();

  constructor(options: TickerOptions = {}) {
    this.latencyAnalyzer = options.latencyAnalyzer ?? new ToolLatencyAnalyzer();
    this.toolFirstProgressMs = options.toolFirstProgressMs ?? DEFAULT_TOOL_FIRST_PROGRESS_MS;
    this.minProgressGapMs = options.minProgressGapMs ?? DEFAULT_MIN_PROGRESS_GAP_MS;
    this.maxTransitionalUtterances = options.maxTransitionalUtterances ?? DEFAULT_MAX_TRANSITIONAL_UTTERANCES;
    this.softDeadlineMs = options.softDeadlineMs ?? DEFAULT_SOFT_DEADLINE_MS;
  }

  startTask(nowMs: number): void {
    this.taskStartedAtMs = nowMs;
    this.lastAgentSpokeAtMs = nowMs;
    this.transitionalCount = 0;
    this.spokeP90Slow = false;
    this.activeTools.clear();
  }

  noteAgentSpoke(nowMs: number, isTransitional = false): void {
    this.lastAgentSpokeAtMs = nowMs;
    if (isTransitional) {
      this.transitionalCount += 1;
    }
  }

  beginTool(callId: string, toolName: string, nowMs: number): void {
    this.activeTools.set(callId, { callId, name: toolName, startedAtMs: nowMs });
    this.spokeP90Slow = false;
  }

  endTool(callId: string, nowMs: number): number | undefined {
    const rec = this.activeTools.get(callId);
    if (!rec) return undefined;
    this.activeTools.delete(callId);
    const durationMs = Math.max(0, nowMs - rec.startedAtMs);
    this.latencyAnalyzer.record(rec.name, durationMs);
    return durationMs;
  }

  stop(): void {
    this.taskStartedAtMs = undefined;
    this.lastAgentSpokeAtMs = undefined;
    this.transitionalCount = 0;
    this.spokeP90Slow = false;
    this.activeTools.clear();
  }

  /** Longest-running currently active tool, if any. */
  primaryActiveTool(): ActiveToolRecord | undefined {
    let oldest: ActiveToolRecord | undefined;
    for (const rec of this.activeTools.values()) {
      if (!oldest || rec.startedAtMs < oldest.startedAtMs) {
        oldest = rec;
      }
    }
    return oldest;
  }

  /** Current ETA summary for Host status inquiries ("好了吗"/"还要多久"). */
  statusSummary(nowMs: number): {
    readonly elapsedMs: number;
    readonly activeToolName?: string;
    readonly etaRemainingMs?: number;
    readonly slowerThanUsual: boolean;
  } {
    const elapsedMs = this.taskStartedAtMs !== undefined ? Math.max(0, nowMs - this.taskStartedAtMs) : 0;
    const tool = this.primaryActiveTool();
    if (!tool) {
      return { elapsedMs, slowerThanUsual: elapsedMs > this.softDeadlineMs };
    }
    const toolElapsed = Math.max(0, nowMs - tool.startedAtMs);
    const stats = this.latencyAnalyzer.stats(tool.name);
    return {
      elapsedMs,
      activeToolName: tool.name,
      etaRemainingMs: this.latencyAnalyzer.estimateRemainingMs(tool.name, toolElapsed),
      slowerThanUsual: toolElapsed > stats.p90Ms,
    };
  }

  /** Pure-code silence budget evaluation (safe to call every 250 ms). */
  evaluate(nowMs: number): TickerDecision {
    const elapsedMs = this.taskStartedAtMs !== undefined ? Math.max(0, nowMs - this.taskStartedAtMs) : 0;
    const pastSoftDeadline = elapsedMs >= this.softDeadlineMs;
    const tool = this.primaryActiveTool();

    if (!tool || this.taskStartedAtMs === undefined) {
      return {
        shouldSpeak: false,
        elapsedMs,
        slowerThanUsual: false,
        pastSoftDeadline,
      };
    }

    const toolElapsed = Math.max(0, nowMs - tool.startedAtMs);
    const stats = this.latencyAnalyzer.stats(tool.name);
    const etaRemainingMs = this.latencyAnalyzer.estimateRemainingMs(tool.name, toolElapsed);
    const slowerThanUsual = toolElapsed > stats.p90Ms;
    const silenceMs = this.lastAgentSpokeAtMs !== undefined ? Math.max(0, nowMs - this.lastAgentSpokeAtMs) : toolElapsed;

    if (this.transitionalCount >= this.maxTransitionalUtterances) {
      return {
        shouldSpeak: false,
        activeToolName: tool.name,
        elapsedMs,
        etaRemainingMs,
        slowerThanUsual,
        pastSoftDeadline,
      };
    }

    const requiredSilence = this.transitionalCount === 0
      ? Math.max(this.toolFirstProgressMs, Math.min(stats.p50Ms, 4_000))
      : this.minProgressGapMs;

    if (silenceMs < requiredSilence) {
      return {
        shouldSpeak: false,
        activeToolName: tool.name,
        elapsedMs,
        etaRemainingMs,
        slowerThanUsual,
        pastSoftDeadline,
      };
    }

    if (slowerThanUsual && !this.spokeP90Slow) {
      this.spokeP90Slow = true;
      return {
        shouldSpeak: true,
        reason: "tool_p90_slow",
        activeToolName: tool.name,
        elapsedMs,
        etaRemainingMs,
        slowerThanUsual: true,
        pastSoftDeadline,
      };
    }

    return {
      shouldSpeak: true,
      reason: this.transitionalCount === 0 ? "tool_p50_progress" : "periodic_progress",
      activeToolName: tool.name,
      elapsedMs,
      etaRemainingMs,
      slowerThanUsual,
      pastSoftDeadline,
    };
  }
}
