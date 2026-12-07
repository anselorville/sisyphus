/**
 * Progress Narrator (进度叙述者, S2 in duplex-voice-architecture.md §5 ⑦).
 *
 * Replaces static filler phrases ("还在查，快了") with factual, non-repeating
 * spoken progress derived from real tool metadata and Ticker ETA signals.
 * Never invents progress; returns `null` when there is no new information to
 * report.
 */

import type { TickerDecision } from "./ticker.js";

export interface ProgressContext {
  readonly toolName?: string;
  readonly targetLabel?: string;
  readonly completedToolsCount?: number;
  readonly decision: TickerDecision;
}

const TOOL_LABELS: Readonly<Record<string, string>> = {
  web_search: "联网搜索",
  web_fetch: "读取网页内容",
  mail_list: "查收件箱",
  mail_search: "搜索邮件",
  mail_read: "读取邮件",
  mail_send: "发送邮件",
  device_status: "检查服务状态",
};

function labelForTool(toolName: string | undefined): string {
  if (!toolName) return "处理";
  return TOOL_LABELS[toolName] ?? "处理";
}

export class ProgressNarrator {
  private readonly spokenKeys = new Set<string>();

  reset(): void {
    this.spokenKeys.clear();
  }

  /**
   * Build a factual spoken progress update for `ctx`, or `null` if the same
   * factual state was already spoken (zero-repetition invariant).
   */
  narrate(ctx: ProgressContext): string | null {
    const { decision, toolName, targetLabel, completedToolsCount } = ctx;
    if (!decision.shouldSpeak || !decision.reason) {
      return null;
    }

    const tool = toolName ?? decision.activeToolName;
    const actionLabel = targetLabel?.trim() || labelForTool(tool);

    if (decision.reason === "tool_p90_slow") {
      const key = `slow:${tool ?? "task"}`;
      if (this.spokenKeys.has(key)) return null;
      this.spokenKeys.add(key);
      return `正在${actionLabel}，这次比平时慢一点，再等几秒。`;
    }

    if (decision.reason === "tool_p50_progress") {
      const key = `p50:${tool ?? "task"}:${actionLabel}`;
      if (this.spokenKeys.has(key)) return null;
      this.spokenKeys.add(key);
      if (completedToolsCount && completedToolsCount > 0) {
        return `已经查到 ${completedToolsCount} 步结果，还在继续${actionLabel}。`;
      }
      return `正在${actionLabel}，马上就好。`;
    }

    // periodic_progress: only speak if elapsed crossed into a new 10s bucket or
    // completed tools count increased.
    const bucket = Math.floor(decision.elapsedMs / 10_000);
    const key = `periodic:${tool ?? "task"}:${completedToolsCount ?? 0}:${bucket}`;
    if (this.spokenKeys.has(key)) return null;
    this.spokenKeys.add(key);

    if (completedToolsCount && completedToolsCount > 0) {
      return `已经完成了 ${completedToolsCount} 步，还在整理最后的结果。`;
    }
    return `还在${actionLabel}，有结果我马上告诉你。`;
  }
}
