import { useEffect, useState } from "react";

export interface HardwareDeviceMeta {
  readonly device_id?: string;
  readonly board?: string;
  readonly fw?: string;
  readonly ip?: string;
  readonly ssid?: string;
  readonly protocol_version?: string;
  readonly ota_url?: string;
  readonly turn_mode?: string;
}

export interface HardwareDeviceEntry {
  readonly session_id: string;
  readonly idle_s: number;
  readonly audio_in_bytes: number;
  readonly audio_out_bytes: number;
  readonly meta: HardwareDeviceMeta;
}

export interface TimelineSessionEntry {
  readonly session_id: string;
  readonly endpoint_key: string;
  readonly turn_count: number;
  readonly tts: {
    readonly provider: string | null;
    readonly model: string | null;
    readonly voice: string | null;
  };
}

export interface SessionLedgerSnapshot {
  readonly idle_timeout_s: number;
  readonly active: readonly TimelineSessionEntry[];
}

export interface HardwareDevicesSnapshot {
  readonly devices: readonly HardwareDeviceEntry[];
  readonly serveModeRecommended: boolean;
  readonly sessionLedger: SessionLedgerSnapshot | null;
}

const EMPTY_SNAPSHOT: HardwareDevicesSnapshot = {
  devices: [],
  serveModeRecommended: false,
  sessionLedger: null,
};

const POLL_INTERVAL_MS = 4_000;

export function parseHardwareDevicesResponse(raw: unknown): HardwareDevicesSnapshot {
  if (typeof raw !== "object" || raw === null) {
    return EMPTY_SNAPSHOT;
  }
  const obj = raw as Record<string, unknown>;
  const rawDevices = Array.isArray(obj.devices) ? obj.devices : [];
  const devices: HardwareDeviceEntry[] = rawDevices
    .filter((item): item is Record<string, unknown> => typeof item === "object" && item !== null)
    .map((item) => ({
      session_id: typeof item.session_id === "string" ? item.session_id : "unknown",
      idle_s: typeof item.idle_s === "number" ? item.idle_s : 0,
      audio_in_bytes: typeof item.audio_in_bytes === "number" ? item.audio_in_bytes : 0,
      audio_out_bytes: typeof item.audio_out_bytes === "number" ? item.audio_out_bytes : 0,
      meta:
        typeof item.meta === "object" && item.meta !== null
          ? (item.meta as HardwareDeviceMeta)
          : {},
    }));

  let sessionLedger: SessionLedgerSnapshot | null = null;
  if (typeof obj.session_ledger === "object" && obj.session_ledger !== null) {
    const ledger = obj.session_ledger as Record<string, unknown>;
    const activeRaw = Array.isArray(ledger.active) ? ledger.active : [];
    const active: TimelineSessionEntry[] = activeRaw
      .filter((item): item is Record<string, unknown> => typeof item === "object" && item !== null)
      .map((item) => {
        const ttsRaw =
          typeof item.tts === "object" && item.tts !== null
            ? (item.tts as Record<string, unknown>)
            : {};
        return {
          session_id: typeof item.session_id === "string" ? item.session_id : "",
          endpoint_key: typeof item.endpoint_key === "string" ? item.endpoint_key : "",
          turn_count: typeof item.turn_count === "number" ? item.turn_count : 0,
          tts: {
            provider: typeof ttsRaw.provider === "string" ? ttsRaw.provider : null,
            model: typeof ttsRaw.model === "string" ? ttsRaw.model : null,
            voice: typeof ttsRaw.voice === "string" ? ttsRaw.voice : null,
          },
        };
      });
    sessionLedger = {
      idle_timeout_s: typeof ledger.idle_timeout_s === "number" ? ledger.idle_timeout_s : 600,
      active,
    };
  }

  return {
    devices,
    serveModeRecommended: obj.serve_mode_recommended === true || devices.length > 0,
    sessionLedger,
  };
}

/**
 * Polls `GET /api/devices` so the desktop client knows when hardware terminals
 * are connected (recommending Serve/Monitor mode) and displays active timeline
 * sessions with their pinned TTS voice.
 */
export function useHardwareDevices(serverAddress: string, enabled = true): HardwareDevicesSnapshot {
  const [snapshot, setSnapshot] = useState<HardwareDevicesSnapshot>(EMPTY_SNAPSHOT);

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    let controller: AbortController | null = null;

    const poll = async () => {
      controller?.abort();
      controller = new AbortController();
      try {
        const base = serverAddress.replace(/\/+$/, "");
        const resp = await fetch(`${base}/api/devices`, { signal: controller.signal });
        if (!resp.ok) return;
        const json: unknown = await resp.json();
        if (!cancelled) {
          setSnapshot(parseHardwareDevicesResponse(json));
        }
      } catch {
        // Server offline or aborted; keep last known state cleanly.
      }
    };

    void poll();
    const timer = setInterval(() => void poll(), POLL_INTERVAL_MS);
    return () => {
      cancelled = true;
      clearInterval(timer);
      controller?.abort();
    };
  }, [serverAddress, enabled]);

  return snapshot;
}
