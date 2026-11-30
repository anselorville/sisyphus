import { describe, expect, it } from "vitest";

import { config, parseModelRefValue, parseThinkingLevelValue } from "../src/config.js";

describe("parseModelRefValue", () => {
  it("splits '<provider>:<modelId>' on the first colon", () => {
    expect(parseModelRefValue("AGENT_RUNTIME_MODEL_FAST", "deepseek:deepseek-flash")).toEqual({
      provider: "deepseek",
      modelId: "deepseek-flash",
    });
  });

  it("keeps everything after the first colon as the modelId, even if it contains a slash", () => {
    expect(parseModelRefValue("AGENT_RUNTIME_MODEL_DEEP", "openrouter:deepseek/deepseek-v4-pro")).toEqual({
      provider: "openrouter",
      modelId: "deepseek/deepseek-v4-pro",
    });
  });

  it("rejects a value with no colon", () => {
    expect(() => parseModelRefValue("AGENT_RUNTIME_MODEL_FAST", "deepseek-flash")).toThrow(RangeError);
  });

  it("rejects a value with nothing before the colon", () => {
    expect(() => parseModelRefValue("AGENT_RUNTIME_MODEL_FAST", ":deepseek-flash")).toThrow(RangeError);
  });

  it("rejects a value with nothing after the colon", () => {
    expect(() => parseModelRefValue("AGENT_RUNTIME_MODEL_FAST", "deepseek:")).toThrow(RangeError);
  });
});

describe("parseThinkingLevelValue & default thinkingLevel", () => {
  it("defaults config.thinkingLevel to 'off' for low voice latency", () => {
    expect(config.thinkingLevel).toBe("off");
  });

  it("accepts valid thinking levels case-insensitively", () => {
    expect(parseThinkingLevelValue("AGENT_RUNTIME_THINKING_LEVEL", "OFF")).toBe("off");
    expect(parseThinkingLevelValue("AGENT_RUNTIME_THINKING_LEVEL", "low")).toBe("low");
  });

  it("rejects unrecognized thinking levels", () => {
    expect(() => parseThinkingLevelValue("AGENT_RUNTIME_THINKING_LEVEL", "ultra")).toThrow(RangeError);
  });
});
