/**
 * Turn Judge D1 (回合判定, S3 in duplex-voice-architecture.md §5 ③).
 *
 * Classifies whether a paused user utterance is complete ("complete"),
 * clearly unfinished ("incomplete"), or ambiguous ("uncertain") so the
 * media plane can close complete turns faster while holding open pauses
 * after trailing conjunctions ("帮我查一下……", "就是那个……").
 */

import type { DecisionEngine, DecisionSpec } from "./decision-engine.js";
import type { JevQuestion, JevResponse } from "./jev-client.js";

export type TurnCompleteness = "complete" | "incomplete" | "uncertain";

export interface TurnJudgeInput {
  readonly partialText: string;
  readonly pauseMs: number;
  readonly speechDurationMs: number;
  readonly lastAgentPrompt?: string;
}

export interface TurnJudgeVerdict {
  readonly verdict: TurnCompleteness;
  /** Suggested extra hold time when verdict === "incomplete". */
  readonly maxExtraHoldMs: number;
}

const MAX_INCOMPLETE_HOLD_MS = 1_500;
const JEV_COMPLETE_THRESHOLD = 0.65;

const TERMINAL_PUNCTUATION = /[。！？!?]$/;
const TRAILING_INCOMPLETE =
  /(?:帮我|给我|请帮我|我想|我要|那个|就是|然后|但是|不过|而且|或者|如果|因为|所以|比如|比如说|查一下|看一下|问一下|说一下|搜一下|找一下|发给|发一封|告诉|关于|的|了|呢|吧|吗|啊)?(?:……|\.\.\.|，|,|、)$/;
const TRAILING_OPEN_CLAUSE =
  /(?:帮我|给我|请帮我|我想|我要|那个|就是|然后|但是|不过|而且|或者|如果|因为|所以|比如|比如说|帮我查一下|帮我看一下|帮我搜一下|帮我找一下|帮我发给|关于)$/;
const COMPLETE_SHORT_UTTERANCE =
  /^(?:你好|您好|谢谢|好的|好吧|行|是的|对|退下吧|不用了|算了|取消|停止|闭嘴|现在几点|今天几号|好了吗|还要多久|你在干嘛)[啊呀呢吧哦嘛]?$/;

/** Deterministic fast-path classifier (always available, 0 ms latency). */
export function classifyTurnByRule(input: TurnJudgeInput): TurnCompleteness {
  const text = input.partialText.trim();
  if (!text) return "uncertain";

  if (COMPLETE_SHORT_UTTERANCE.test(text)) {
    return "complete";
  }
  if (TRAILING_OPEN_CLAUSE.test(text) || TRAILING_INCOMPLETE.test(text)) {
    return "incomplete";
  }
  if (TERMINAL_PUNCTUATION.test(text) && text.length >= 2) {
    return "complete";
  }
  if (input.pauseMs >= 650 && text.length >= 4) {
    return "complete";
  }
  return "uncertain";
}

function buildTurnJudgeRequest(input: TurnJudgeInput): {
  state: unknown;
  questions: Readonly<Record<string, JevQuestion>>;
} {
  return {
    state: {
      partial_transcript: input.partialText.trim(),
      pause_ms: Math.round(input.pauseMs),
      speech_duration_ms: Math.round(input.speechDurationMs),
      ...(input.lastAgentPrompt?.trim() ? { last_agent_prompt: input.lastAgentPrompt.trim() } : {}),
    },
    questions: {
      turn_completeness: {
        type: "choice",
        instructions: "Determine whether the user has finished speaking their turn.",
        criteria: {
          complete: "The utterance is a complete request, question, or reply ready to answer now.",
          incomplete: "The user paused mid-thought (trailing conjunction, setup phrase, or unfinished clause) and is likely to continue.",
          uncertain: "Ambiguous; fall back to default silence timer.",
        },
      },
    },
  };
}

function interpretTurnJudge(
  response: JevResponse,
): { readonly value: TurnCompleteness; readonly confidence: number } | undefined {
  const choice = response.choices["turn_completeness"];
  if (!choice) return undefined;
  let bestName = "";
  let bestProb = -1;
  for (const [name, p] of Object.entries(choice.probabilities)) {
    if (p > bestProb) {
      bestName = name;
      bestProb = p;
    }
  }
  if (bestProb < JEV_COMPLETE_THRESHOLD) return undefined;
  if (bestName === "complete" || bestName === "incomplete" || bestName === "uncertain") {
    return { value: bestName, confidence: bestProb };
  }
  return undefined;
}

export const TURN_JUDGE_SPEC: DecisionSpec<TurnJudgeInput, TurnCompleteness> = {
  name: "turn_judge_d1",
  version: "1",
  budgetMs: 300,
  buildRequest: buildTurnJudgeRequest,
  interpret: interpretTurnJudge,
  describe: (v) => v,
};

export class TurnJudgeD1 {
  private readonly engine: DecisionEngine | undefined;

  constructor(engine?: DecisionEngine) {
    this.engine = engine;
  }

  async judge(input: TurnJudgeInput): Promise<TurnJudgeVerdict> {
    const baseline = classifyTurnByRule(input);
    const verdict = this.engine
      ? await this.engine.decide(TURN_JUDGE_SPEC, input, baseline)
      : baseline;
    return {
      verdict,
      maxExtraHoldMs: verdict === "incomplete" ? MAX_INCOMPLETE_HOLD_MS : 0,
    };
  }
}
