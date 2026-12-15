import { describe, expect, it } from "vitest";
import { isTauriDesktop } from "./useAppConfig";

describe("useAppConfig helpers", () => {
  it("reports false for isTauriDesktop in standard jsdom/browser environment", () => {
    expect(isTauriDesktop()).toBe(false);
  });
});
