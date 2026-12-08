import { describe, expect, it } from "vitest";

import { ToolLatencyAnalyzer } from "../../src/telemetry/tool-latency-analyzer.js";
import { Ticker } from "../../src/voice/ticker.js";
import { ProgressNarrator } from "../../src/voice/progress-narrator.js";
import { TurnJudgeD1, classifyTurnByRule } from "../../src/decision/turn-judge.js";
import { OverlapClassifierD2, classifyOverlapByRule } from "../../src/decision/overlap-classifier.js";
import { ConversationHost } from "../../src/voice/conversation-host.js";
import { FloorManager } from "../../src/voice/floor-manager.js";
import { normalizeSpokenText } from "../../src/voice/voice-herald.js";

describe("Phase 3 S1-S2: ToolLatencyAnalyzer, Ticker & ProgressNarrator", () => {
  it("computes empirical p50/p90 and remaining ETA per tool", () => {
    const analyzer = new ToolLatencyAnalyzer(20);
    // Cold prior before any observations
    expect(analyzer.stats("web_search").sampleCount).toBe(0);
    expect(analyzer.stats("web_search").p50Ms).toBeGreaterThan(0);

    for (const ms of [1000, 1500, 2000, 2500, 3000, 4000, 5000, 6000, 7000, 8000]) {
      analyzer.record("web_search", ms);
    }
    const st = analyzer.stats("web_search");
    expect(st.sampleCount).toBe(10);
    expect(st.p50Ms).toBe(3000);
    expect(st.p90Ms).toBe(7000);
    expect(analyzer.estimateRemainingMs("web_search", 1000)).toBe(2000);
    expect(analyzer.estimateRemainingMs("web_search", 5000)).toBe(2000);
    expect(analyzer.estimateRemainingMs("web_search", 9000)).toBe(0);
  });

  it("drives non-repeating progress narration and flags p90 slowness", () => {
    const analyzer = new ToolLatencyAnalyzer();
    for (const ms of [2000, 2500, 3000, 3500, 4000]) analyzer.record("web_search", ms);

    const ticker = new Ticker({ latencyAnalyzer: analyzer, toolFirstProgressMs: 3000, minProgressGapMs: 5000 });
    const narrator = new ProgressNarrator();

    ticker.startTask(0);
    ticker.beginTool("call-1", "web_search", 0);

    // Before silence budget: silent
    expect(ticker.evaluate(2000).shouldSpeak).toBe(false);

    // At 3.1s: first p50 progress fires
    const d1 = ticker.evaluate(3100);
    expect(d1.shouldSpeak).toBe(true);
    expect(d1.reason).toBe("tool_p50_progress");
    const line1 = narrator.narrate({ decision: d1 });
    expect(line1).toContain("联网搜索");
    ticker.noteAgentSpoke(3100, true);

    // Repeating same decision produces null (zero repetition)
    expect(narrator.narrate({ decision: d1 })).toBeNull();

    // At 9s (> p90 4000ms and > minProgressGapMs 5000ms): slow notice fires once
    const d2 = ticker.evaluate(9000);
    expect(d2.shouldSpeak).toBe(true);
    expect(d2.reason).toBe("tool_p90_slow");
    const line2 = narrator.narrate({ decision: d2 });
    expect(line2).toContain("比平时慢");
  });
});

describe("Phase 3 S3: TurnJudgeD1", () => {
  it("distinguishes complete utterances from trailing unfinished clauses", async () => {
    expect(classifyTurnByRule({ partialText: "今天的天气怎么样？", pauseMs: 250, speechDurationMs: 1200 })).toBe("complete");
    expect(classifyTurnByRule({ partialText: "帮我查一下", pauseMs: 250, speechDurationMs: 900 })).toBe("incomplete");
    expect(classifyTurnByRule({ partialText: "就是那个……", pauseMs: 300, speechDurationMs: 800 })).toBe("incomplete");

    const judge = new TurnJudgeD1();
    const res = await judge.judge({ partialText: "我想", pauseMs: 250, speechDurationMs: 500 });
    expect(res.verdict).toBe("incomplete");
    expect(res.maxExtraHoldMs).toBe(1500);
  });
});

describe("Phase 3 S4: OverlapClassifierD2", () => {
  it("resumes on backchannel and stops on explicit commands or corrections", async () => {
    const clf = new OverlapClassifierD2();

    expect(await clf.classify({ partialText: "嗯", speechDurationMs: 200 })).toEqual({
      kind: "backchannel",
      floorAction: "resume",
    });
    expect(await clf.classify({ partialText: "好的", speechDurationMs: 250 })).toEqual({
      kind: "backchannel",
      floorAction: "resume",
    });
    expect(await clf.classify({ partialText: "别说了", speechDurationMs: 350 })).toEqual({
      kind: "stop",
      floorAction: "stop_only",
    });
    expect(await clf.classify({ partialText: "不对，我是问北京", speechDurationMs: 900 })).toEqual({
      kind: "correction",
      floorAction: "steer",
    });
    expect(await clf.classify({ partialText: "顺便看看明天的", speechDurationMs: 800 })).toEqual({
      kind: "addition",
      floorAction: "steer",
    });
    expect(classifyOverlapByRule({ partialText: "", speechDurationMs: 180 })).toBe("backchannel");
    expect(classifyOverlapByRule({ partialText: "", speechDurationMs: 600 })).toBe("stop");
  });
});

describe("Phase 3 S5: ConversationHost & FloorManager", () => {
  it("answers status/ETA and clock queries immediately while execution task runs", () => {
    const host = new ConversationHost(() => new Date(2026, 11, 7, 15, 10, 0));
    const active = {
      taskId: "t-1",
      roleId: "web",
      goal: "查上海明天天气",
      elapsedMs: 4200,
      activeToolName: "web_search",
      etaRemainingMs: 2200,
      slowerThanUsual: false,
    };

    const status = host.tryAnswerWhileBusy("好了吗", active);
    expect(status?.kind).toBe("status");
    expect(status?.text).toContain("查上海明天天气");
    expect(status?.text).toContain("3 秒");

    const clock = host.tryAnswerWhileBusy("现在几点了", active);
    expect(clock?.kind).toBe("time");
    expect(clock?.text).toContain("15点10分");

    // Non-host requests fall through to normal execution routing
    expect(host.tryAnswerWhileBusy("帮我发一封邮件给张三", active)).toBeNull();
  });

  it("arbitrates candidates by priority, expires stale progress, ducks/resumes, and adds transitions", () => {
    const floor = new FloorManager();
    floor.submit({ taskId: "t-1", kind: "receipt", text: "我查一下", createdAtMs: 0 });
    floor.submit({ taskId: "t-1", kind: "progress", text: "旧进度", createdAtMs: 100, expiresAtMs: 500 });
    floor.submit({ taskId: "t-1", kind: "final", text: "上海今天小雨。", createdAtMs: 200 });
    floor.submit({ taskId: "t-2", kind: "elevation", text: "是否允许发邮件？", createdAtMs: 250 });

    // Ducked floor pauses candidate emission
    floor.duck();
    expect(floor.next(300)).toBeNull();
    floor.resume();

    // Elevation beats final; final already pruned t-1 receipt/progress
    expect(floor.next(300)?.kind).toBe("elevation");

    // Next is t-1 final with transition cue because last spoken task was t-2
    floor.submit({ taskId: "t-3", kind: "final", text: "明天转晴。", createdAtMs: 310, taskTopic: "明天天气" });
    expect(floor.next(320)?.text).toBe("上海今天小雨。");
    expect(floor.next(330)?.text).toBe("另外，刚才问的明天天气：明天转晴。");
  });
});

describe("VoiceHerald spoken text normalization", () => {
  it("converts numeric ranges and temperature units into natural Chinese without mangling dates/IDs", () => {
    expect(normalizeSpokenText("上海今天小雨，气温 8–11℃，北风 2-3级。")).toBe(
      "上海今天小雨，气温 8到11摄氏度，北风 2到3级。",
    );
    expect(normalizeSpokenText("明天 -2~5°C，后天 -3℃。")).toBe("明天 零下2到5摄氏度，后天 零下3摄氏度。");
    expect(normalizeSpokenText("日期 2026-12-08，模型 speech-2.8-turbo。")).toBe(
      "日期 2026-12-08，模型 speech-2.8-turbo。",
    );
  });
});
