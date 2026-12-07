/**
 * Conversation Host (主持人, S5 in duplex-voice-architecture.md §5 ⑥).
 *
 * Handles lightweight conversation-track utterances while an execution-track
 * task is busy in the background — without cancelling or queueing behind the
 * active worker:
 *   1. Status / ETA inquiries ("好了吗", "还要多久", "你在干嘛") — answered
 *      purely in code from live task state + Ticker ETA (< 5 ms).
 *   2. Instant self-contained side queries ("现在几点", "今天几号", greetings)
 *      — answered immediately on the conversation track while the execution
 *      task keeps running undisturbed.
 */

export interface HostActiveTaskContext {
  readonly taskId: string;
  readonly roleId: string;
  readonly goal: string;
  readonly elapsedMs: number;
  readonly activeToolName?: string;
  readonly etaRemainingMs?: number;
  readonly slowerThanUsual: boolean;
}

export interface HostReply {
  readonly kind: "status" | "time" | "small_talk";
  readonly text: string;
}

const STATUS_INQUIRY =
  /^(?:好了吗|好没好|查好了吗|弄好了吗|还要多久|还需(?:要)?多久|多长时间|怎么这么慢|进展怎么样|进度怎么样|你在干嘛|你在做什么|在查吗|还没好吗)[啊呀呢吧哦嘛?？。.\s]*$/;
const TIME_INQUIRY = /^(?:现在几点(?:了)?|几点(?:了)?|当前时间|现在什么时间)[啊呀呢吧哦嘛?？。.\s]*$/;
const DATE_INQUIRY = /^(?:今天几号|今天星期几|今天周几|今天是什么日子|今天日期)[啊呀呢吧哦嘛?？。.\s]*$/;
const BUSY_GREETING = /^(?:在吗|你在吗|马库斯|喂)[啊呀呢吧哦嘛?？。.\s]*$/;

const WEEKDAYS = ["日", "一", "二", "三", "四", "五", "六"] as const;

function formatShortGoal(goal: string): string {
  const clean = goal.trim().replace(/[？?。！!]+$/, "");
  if (clean.length <= 12) return clean;
  return `${clean.slice(0, 12)}那件事`;
}

export class ConversationHost {
  private readonly now: () => Date;

  constructor(now?: () => Date) {
    this.now = now ?? (() => new Date());
  }

  /**
   * Attempt to answer `transcript` directly on the conversation track while
   * `activeTask` runs in the background. Returns `null` when the utterance
   * needs normal execution-track routing.
   */
  tryAnswerWhileBusy(transcript: string, activeTask: HostActiveTaskContext): HostReply | null {
    const text = transcript.trim();
    if (!text) return null;

    if (STATUS_INQUIRY.test(text)) {
      const goal = formatShortGoal(activeTask.goal);
      const secs = Math.max(1, Math.round(activeTask.elapsedMs / 1_000));
      if (activeTask.slowerThanUsual) {
        return {
          kind: "status",
          text: `还在处理${goal}，已经用了 ${secs} 秒，这次比平时稍慢，有结果我马上说。`,
        };
      }
      if (activeTask.etaRemainingMs !== undefined && activeTask.etaRemainingMs > 0) {
        const etaSecs = Math.max(1, Math.ceil(activeTask.etaRemainingMs / 1_000));
        return {
          kind: "status",
          text: `还在处理${goal}，预计再等 ${etaSecs} 秒左右。`,
        };
      }
      return {
        kind: "status",
        text: `还在处理${goal}，马上就好。`,
      };
    }

    if (TIME_INQUIRY.test(text)) {
      const d = this.now();
      const hh = d.getHours();
      const mm = d.getMinutes();
      const mmStr = mm === 0 ? "整" : `${mm}分`;
      return {
        kind: "time",
        text: `现在是${hh}点${mmStr}，刚才那件事我还在继续处理。`,
      };
    }

    if (DATE_INQUIRY.test(text)) {
      const d = this.now();
      return {
        kind: "time",
        text: `今天是${d.getMonth() + 1}月${d.getDate()}日，星期${WEEKDAYS[d.getDay()]}，刚才那件事还在处理中。`,
      };
    }

    if (BUSY_GREETING.test(text)) {
      return {
        kind: "small_talk",
        text: "在的，我还在帮你处理刚才的事。",
      };
    }

    return null;
  }
}
