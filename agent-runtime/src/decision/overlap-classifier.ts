/**
 * Overlap Classifier D2 (插话分类, S4 in duplex-voice-architecture.md §5 ④).
 *
 * When the user speaks while the assistant is talking, the media plane first
 * ducks playback volume (~30%) and pauses the next queued sentence. D2 then
 * classifies the overlap so backchannels ("嗯", "好的") resume smoothly while
 * explicit stops, corrections, additions, or new topics take the floor.
 */

import type { DecisionEngine, DecisionSpec } from "./decision-engine.js";
import type { JevQuestion, JevResponse } from "./jev-client.js";

export type OverlapKind = "backchannel" | "stop" | "correction" | "addition" | "new_topic" | "noise";

export type FloorAction = "resume" | "stop_only" | "steer" | "new_request";

export interface OverlapInput {
  readonly partialText: string;
  readonly speechDurationMs: number;
  readonly agentSpokenText?: string;
}

export interface OverlapResolution {
  readonly kind: OverlapKind;
  readonly floorAction: FloorAction;
}

const JEV_OVERLAP_THRESHOLD = 0.65;
const SHORT_UNTRANSCRIBED_MS = 300;

const EXPLICIT_STOP =
  /^(?:停|停下|停止|别说了|闭嘴|安静|不用了|行了|好了|打住|先停|退下|退下吧|stop|quiet|cancel)[啊呀吧呢哦嘛!！。.]*$/i;
const BACKCHANNEL =
  /^(?:嗯|嗯嗯|哦|哦哦|好|好的|对|对对|对的|明白|知道了|行|了解|是|是的|原来如此|uh-huh|yeah|ok|okay|got it)[啊呀呢吧哦嘛。.,，]*$/i;
const CORRECTION_HINT = /(?:不是|不对|错了|我说的是|应该是|换成|改成|不是那个|别查那个)/;
const ADDITION_HINT = /(?:还有|顺便|另外|再加上|以及|也帮我|再查一下|再看一下)/;

export function floorActionForOverlap(kind: OverlapKind): FloorAction {
  switch (kind) {
    case "backchannel":
    case "noise":
      return "resume";
    case "stop":
      return "stop_only";
    case "correction":
    case "addition":
      return "steer";
    case "new_topic":
      return "new_request";
  }
}

/** Deterministic fast-path overlap classification. */
export function classifyOverlapByRule(input: OverlapInput): OverlapKind {
  const text = input.partialText.trim();
  if (!text) {
    return input.speechDurationMs < SHORT_UNTRANSCRIBED_MS ? "backchannel" : "stop";
  }
  if (EXPLICIT_STOP.test(text)) {
    return "stop";
  }
  if (BACKCHANNEL.test(text)) {
    return "backchannel";
  }
  if (CORRECTION_HINT.test(text)) {
    return "correction";
  }
  if (ADDITION_HINT.test(text)) {
    return "addition";
  }
  if (text.length <= 1) {
    return "noise";
  }
  return "new_topic";
}

function buildOverlapRequest(input: OverlapInput): {
  state: unknown;
  questions: Readonly<Record<string, JevQuestion>>;
} {
  return {
    state: {
      user_overlap_text: input.partialText.trim(),
      speech_duration_ms: Math.round(input.speechDurationMs),
      ...(input.agentSpokenText?.trim() ? { agent_spoken_text: input.agentSpokenText.trim().slice(0, 120) } : {}),
    },
    questions: {
      overlap_kind: {
        type: "choice",
        instructions: "Classify the user's speech while the assistant was talking.",
        criteria: {
          backchannel: "Brief acknowledgement/listening cue ('嗯', '好的', '明白'); assistant should resume speaking.",
          stop: "User wants the assistant to stop talking immediately.",
          correction: "User is correcting a mistake in the current request or answer.",
          addition: "User is adding extra constraints or details to the current topic.",
          new_topic: "User is switching to a brand new question or request.",
          noise: "Background noise or accidental sound unrelated to the conversation.",
        },
      },
    },
  };
}

function interpretOverlap(
  response: JevResponse,
): { readonly value: OverlapKind; readonly confidence: number } | undefined {
  const choice = response.choices["overlap_kind"];
  if (!choice) return undefined;
  let bestName = "";
  let bestProb = -1;
  for (const [name, p] of Object.entries(choice.probabilities)) {
    if (p > bestProb) {
      bestName = name;
      bestProb = p;
    }
  }
  if (bestProb < JEV_OVERLAP_THRESHOLD) return undefined;
  const valid: readonly OverlapKind[] = ["backchannel", "stop", "correction", "addition", "new_topic", "noise"];
  return (valid as readonly string[]).includes(bestName)
    ? { value: bestName as OverlapKind, confidence: bestProb }
    : undefined;
}

export const OVERLAP_CLASSIFIER_SPEC: DecisionSpec<OverlapInput, OverlapKind> = {
  name: "overlap_classifier_d2",
  version: "1",
  budgetMs: 350,
  buildRequest: buildOverlapRequest,
  interpret: interpretOverlap,
  describe: (k) => k,
};

export class OverlapClassifierD2 {
  private readonly engine: DecisionEngine | undefined;

  constructor(engine?: DecisionEngine) {
    this.engine = engine;
  }

  async classify(input: OverlapInput): Promise<OverlapResolution> {
    const text = input.partialText.trim();
    // Explicit stop commands bypass Jev immediately (reflex-layer rule).
    if (text && EXPLICIT_STOP.test(text)) {
      return { kind: "stop", floorAction: "stop_only" };
    }
    const baseline = classifyOverlapByRule(input);
    const kind = this.engine && text
      ? await this.engine.decide(OVERLAP_CLASSIFIER_SPEC, input, baseline)
      : baseline;
    return {
      kind,
      floorAction: floorActionForOverlap(kind),
    };
  }
}
