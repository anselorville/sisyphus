import { describe, expect, it } from "vitest";
import { parseHardwareDevicesResponse } from "./useHardwareDevices";

describe("parseHardwareDevicesResponse", () => {
  it("extracts connected ESP32 hardware terminals, Serve mode recommendation, and pinned TTS ledger", () => {
    const parsed = parseHardwareDevicesResponse({
      serve_mode_recommended: true,
      devices: [
        {
          session_id: "dev-1234",
          idle_s: 3.2,
          audio_in_bytes: 64000,
          audio_out_bytes: 256000,
          meta: {
            device_id: "e8:3d:c1:f1:c2:04",
            board: "esp32-s3-n16r8-kit",
            ip: "192.168.1.174",
            fw: "v0.1.0",
            ota_url: "http://192.168.1.174",
          },
        },
      ],
      session_ledger: {
        idle_timeout_s: 600,
        active: [
          {
            session_id: "conv-abcd",
            endpoint_key: "device:e8:3d:c1:f1:c2:04",
            turn_count: 3,
            tts: {
              provider: "minimax",
              model: "speech-2.8-turbo",
              voice: "male-qn-badao-jingpin",
            },
          },
        ],
      },
    });

    expect(parsed.serveModeRecommended).toBe(true);
    expect(parsed.devices).toHaveLength(1);
    expect(parsed.devices[0]?.meta.ip).toBe("192.168.1.174");
    expect(parsed.sessionLedger?.active[0]?.tts.provider).toBe("minimax");
    expect(parsed.sessionLedger?.active[0]?.tts.model).toBe("speech-2.8-turbo");
    expect(parsed.sessionLedger?.active[0]?.tts.voice).toBe("male-qn-badao-jingpin");
  });

  it("falls back cleanly on empty or malformed payloads", () => {
    const parsed = parseHardwareDevicesResponse(null);
    expect(parsed.serveModeRecommended).toBe(false);
    expect(parsed.devices).toEqual([]);
    expect(parsed.sessionLedger).toBeNull();
  });
});
