import { useCallback, useEffect, useState } from "react";

export interface SecretConfigItem {
  readonly key: string;
  readonly label: string;
  readonly group: "llm" | "speech" | "search" | "hardware" | string;
  readonly hint: string;
  readonly configured: boolean;
  readonly masked: string;
  readonly affects_sidecar: boolean;
  readonly affects_gateway: boolean;
}

export interface AppConfigSnapshot {
  readonly env_path: string;
  readonly env_exists: boolean;
  readonly runtime: {
    readonly engine: string;
    readonly resolved_engine: string;
    readonly env_engine_override: boolean;
    readonly turn_mode: "auto" | "manual" | string;
    readonly model_routing_profile: string;
    readonly model_gateway_enabled: boolean;
    readonly model_gateway_url: string;
    readonly webrtc_port: number;
    readonly omlx_base_url: string;
  };
  readonly secrets: readonly SecretConfigItem[];
  readonly network: {
    readonly lan_ips: readonly string[];
    readonly device_ws_urls: readonly string[];
    readonly server_urls: readonly string[];
    readonly device_token_configured: boolean;
  };
  readonly services: {
    readonly backend: { readonly ok: boolean; readonly port: number };
    readonly gateway: {
      readonly enabled: boolean;
      readonly reachable: boolean;
      readonly url: string;
      readonly warm_minimax_slots: number;
    };
    readonly sidecar: {
      readonly configured: boolean;
      readonly connected: boolean;
      readonly url: string;
    };
  };
  readonly gateway_reloaded?: boolean;
  readonly sidecar_restart_recommended?: boolean;
}

export interface AppConfigUpdatePayload {
  runtime?: Partial<{
    engine: string;
    turn_mode: string;
    model_routing_profile: string;
    model_gateway_enabled: boolean;
    omlx_base_url: string;
  }>;
  secrets?: Record<string, string | null>;
}

export function isTauriDesktop(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}

export async function invokeDesktopCommand<T = unknown>(
  command: string,
  args?: Record<string, unknown>,
): Promise<T> {
  const mod = await import("@tauri-apps/api/core");
  return mod.invoke<T>(command, args);
}

export function useAppConfig(serverAddress: string, active = true) {
  const [data, setData] = useState<AppConfigSnapshot | null>(null);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const baseUrl = serverAddress.replace(/\/+$/, "");

  const refresh = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const resp = await fetch(`${baseUrl}/api/config`);
      if (!resp.ok) {
        throw new Error(`HTTP ${resp.status}`);
      }
      const json = (await resp.json()) as AppConfigSnapshot;
      setData(json);
    } catch (err) {
      setError(err instanceof Error ? err.message : "无法读取配置");
    } finally {
      setLoading(false);
    }
  }, [baseUrl]);

  useEffect(() => {
    if (!active) return;
    void refresh();
  }, [active, refresh]);

  const save = useCallback(
    async (payload: AppConfigUpdatePayload): Promise<AppConfigSnapshot | null> => {
      setSaving(true);
      setError(null);
      try {
        const resp = await fetch(`${baseUrl}/api/config`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        if (!resp.ok) {
          const text = await resp.text();
          throw new Error(text || `HTTP ${resp.status}`);
        }
        const json = (await resp.json()) as AppConfigSnapshot;
        setData(json);
        return json;
      } catch (err) {
        setError(err instanceof Error ? err.message : "保存失败");
        return null;
      } finally {
        setSaving(false);
      }
    },
    [baseUrl],
  );

  return { data, loading, saving, error, refresh, save };
}
