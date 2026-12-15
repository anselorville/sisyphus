import { useEffect, useMemo, useState } from "react";
import {
  ArrowLeft,
  Check,
  ChevronDown,
  Cloud,
  Copy,
  FlaskConical,
  HardDrive,
  KeyRound,
  RefreshCw,
  Server,
  Wifi,
} from "lucide-react";
import { Button } from "../../primitives/Button";
import { ServerAddressInput } from "../ServerAddressInput";
import { EngineStatusChip, type EngineMode } from "../EngineStatusChip";
import { LocalModelsControl } from "../LocalModelsControl";
import {
  invokeDesktopCommand,
  isTauriDesktop,
  useAppConfig,
  type SecretConfigItem,
} from "../../../hooks/useAppConfig";
import { useModelProviders } from "../../../hooks/useModelProviders";
import type { ConnectionState, ModelProviderMode } from "../../../hooks/useTranslatorConnection.types";
import styles from "./SettingsScreen.module.css";

const ENGINE_OPTIONS: { value: string; label: string }[] = [
  { value: "auto", label: "自动" },
  { value: "cloud", label: "云端" },
  { value: "omlx", label: "Mac oMLX" },
  { value: "offline", label: "离线" },
];

const TURN_MODE_OPTIONS: { value: string; label: string }[] = [
  { value: "auto", label: "自动语音检测 (VAD)" },
  { value: "manual", label: "按键说话 (PTT)" },
];

const PROFILE_OPTIONS: { value: string; label: string }[] = [
  { value: "zh-en-mixed", label: "中英混合（推荐）" },
  { value: "zh", label: "中文优先" },
  { value: "en", label: "英文优先" },
  { value: "balanced", label: "均衡模式" },
];

const SECRET_GROUPS: { key: string; title: string }[] = [
  { key: "llm", title: "大脑与大模型" },
  { key: "speech", title: "语音合成与识别（TTS / ASR）" },
  { key: "search", title: "联网检索" },
  { key: "hardware", title: "硬件接入与本地推理" },
];

const ENGINE_MODE_TABS: { key: ModelProviderMode; label: string; icon: typeof HardDrive }[] = [
  { key: "local", label: "本地模型", icon: HardDrive },
  { key: "cloud", label: "云端模型", icon: Cloud },
];

export interface SettingsScreenProps {
  serverAddress: string;
  onServerAddressChange: (value: string) => void;
  connectionState: ConnectionState;
  engineMode: EngineMode;
  onClose: () => void;
  onOpenModelLab: () => void;
  onOpenModelProvider: () => void;
}

export function SettingsScreen({
  serverAddress,
  onServerAddressChange,
  connectionState,
  engineMode,
  onClose,
  onOpenModelLab,
  onOpenModelProvider,
}: SettingsScreenProps) {
  const isLocked = connectionState === "connected" || connectionState === "connecting";
  const desktopApp = useMemo(() => isTauriDesktop(), []);

  const appConfig = useAppConfig(serverAddress, true);
  const {
    data: modelProvidersData,
    loadError: modelProvidersLoadError,
    update: updateModelProviders,
  } = useModelProviders(serverAddress);

  const [draftEngineMode, setDraftEngineMode] = useState<ModelProviderMode | null>(null);
  const [savingEngineMode, setSavingEngineMode] = useState(false);

  // Runtime draft fields backed by /api/config (.env)
  const [draftEngine, setDraftEngine] = useState<string>("auto");
  const [draftTurnMode, setDraftTurnMode] = useState<string>("auto");
  const [draftProfile, setDraftProfile] = useState<string>("zh-en-mixed");
  const [draftGatewayEnabled, setDraftGatewayEnabled] = useState<boolean>(true);
  const [draftOmlxUrl, setDraftOmlxUrl] = useState<string>("");

  // Secret input drafts: absent = untouched; "" = explicitly clear; non-empty = new secret
  const [secretDrafts, setSecretDrafts] = useState<Record<string, string>>({});
  const [clearedSecrets, setClearedSecrets] = useState<Record<string, boolean>>({});
  const [saveNotice, setSaveNotice] = useState<string | null>(null);
  const [copiedUrl, setCopiedUrl] = useState<string | null>(null);
  const [restartingStack, setRestartingStack] = useState(false);

  useEffect(() => {
    if (!modelProvidersData) return;
    setDraftEngineMode((prev) => prev ?? modelProvidersData.mode);
  }, [modelProvidersData]);

  useEffect(() => {
    const rt = appConfig.data?.runtime;
    if (!rt) return;
    setDraftEngine(rt.engine);
    setDraftTurnMode(rt.turn_mode);
    setDraftProfile(rt.model_routing_profile);
    setDraftGatewayEnabled(rt.model_gateway_enabled);
    setDraftOmlxUrl(rt.omlx_base_url);
  }, [appConfig.data]);

  const hasUnsavedEngineModeChange =
    modelProvidersData !== null && draftEngineMode !== null && draftEngineMode !== modelProvidersData.mode;

  const hasRuntimeChanges = useMemo(() => {
    const rt = appConfig.data?.runtime;
    if (!rt) return false;
    return (
      draftEngine !== rt.engine ||
      draftTurnMode !== rt.turn_mode ||
      draftProfile !== rt.model_routing_profile ||
      draftGatewayEnabled !== rt.model_gateway_enabled ||
      draftOmlxUrl.trim() !== rt.omlx_base_url.trim()
    );
  }, [appConfig.data, draftEngine, draftTurnMode, draftProfile, draftGatewayEnabled, draftOmlxUrl]);

  const hasSecretChanges = useMemo(() => {
    const typed = Object.values(secretDrafts).some((v) => v.trim().length > 0);
    const cleared = Object.values(clearedSecrets).some(Boolean);
    return typed || cleared;
  }, [secretDrafts, clearedSecrets]);

  const groupedSecrets = useMemo(() => {
    const all = appConfig.data?.secrets ?? [];
    return SECRET_GROUPS.map((g) => ({
      ...g,
      items: all.filter((item) => item.group === g.key),
    })).filter((g) => g.items.length > 0);
  }, [appConfig.data]);

  async function handleSaveEngineMode() {
    if (!hasUnsavedEngineModeChange || savingEngineMode || draftEngineMode === null) return;
    setSavingEngineMode(true);
    await updateModelProviders({ mode: draftEngineMode });
    setSavingEngineMode(false);
  }

  async function handleSaveConfig() {
    if (!hasRuntimeChanges && !hasSecretChanges) return;
    setSaveNotice(null);

    const secretsPayload: Record<string, string> = {};
    for (const [key, val] of Object.entries(secretDrafts)) {
      if (val.trim().length > 0) {
        secretsPayload[key] = val.trim();
      }
    }
    for (const [key, shouldClear] of Object.entries(clearedSecrets)) {
      if (shouldClear && !(key in secretsPayload)) {
        secretsPayload[key] = "";
      }
    }

    const res = await appConfig.save({
      runtime: hasRuntimeChanges
        ? {
            engine: draftEngine,
            turn_mode: draftTurnMode,
            model_routing_profile: draftProfile,
            model_gateway_enabled: draftGatewayEnabled,
            omlx_base_url: draftOmlxUrl.trim(),
          }
        : undefined,
      secrets: Object.keys(secretsPayload).length > 0 ? secretsPayload : undefined,
    });

    if (res) {
      setSecretDrafts({});
      setClearedSecrets({});
      const notes: string[] = ["配置已写入 .env 并生效"];
      if (res.gateway_reloaded) notes.push("Rust 语音网关已热重载");
      if (res.sidecar_restart_recommended) {
        notes.push(
          desktopApp
            ? "LLM/搜索密钥已更新，点击上方「重启本地服务」使大脑生效"
            : "LLM/搜索密钥已更新，重启 agent-runtime 后生效",
        );
      }
      setSaveNotice(notes.join(" · "));
    }
  }

  async function handleCopyUrl(url: string) {
    try {
      await navigator.clipboard.writeText(url);
      setCopiedUrl(url);
      window.setTimeout(() => setCopiedUrl((cur) => (cur === url ? null : cur)), 1800);
    } catch {
      // Clipboard unavailable
    }
  }

  async function handleRestartDesktopStack() {
    if (!desktopApp || restartingStack) return;
    setRestartingStack(true);
    setSaveNotice("正在重启本地 Sisyphus 服务栈（大脑 / 语音网关 / 媒体平面）...");
    try {
      const msg = await invokeDesktopCommand<string>("restart_backend_stack");
      setSaveNotice(msg || "本地服务已重启");
      window.setTimeout(() => void appConfig.refresh(), 1500);
    } catch (err) {
      setSaveNotice(`重启失败: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setRestartingStack(false);
    }
  }

  function renderSecretRow(item: SecretConfigItem) {
    const draft = secretDrafts[item.key] ?? "";
    const markedClear = Boolean(clearedSecrets[item.key]);
    return (
      <div key={item.key} className={styles.secretRow}>
        <div className={styles.secretHeader}>
          <div className={styles.secretMeta}>
            <span className={styles.secretLabel}>{item.label}</span>
            <span className={styles.secretHint}>{item.hint}</span>
          </div>
          <span
            className={
              markedClear
                ? styles.badgeWarn
                : item.configured
                  ? styles.badgeOk
                  : styles.badgeMuted
            }
          >
            {markedClear ? "待清除" : item.configured ? `已配置 ${item.masked}` : "未配置"}
          </span>
        </div>
        <div className={styles.secretControls}>
          <input
            type="password"
            autoComplete="off"
            spellCheck={false}
            className={styles.input}
            value={draft}
            placeholder={item.configured ? "输入新密钥以覆盖（留空保持不变）" : `输入 ${item.key}`}
            onChange={(e) => {
              const v = e.target.value;
              setSecretDrafts((prev) => ({ ...prev, [item.key]: v }));
              if (v.trim().length > 0 && markedClear) {
                setClearedSecrets((prev) => ({ ...prev, [item.key]: false }));
              }
            }}
          />
          {item.configured && (
            <button
              type="button"
              className={styles.clearBtn}
              onClick={() => {
                setClearedSecrets((prev) => ({ ...prev, [item.key]: !prev[item.key] }));
                setSecretDrafts((prev) => ({ ...prev, [item.key]: "" }));
              }}
            >
              {markedClear ? "撤销" : "清除"}
            </button>
          )}
        </div>
      </div>
    );
  }

  const services = appConfig.data?.services;
  const wsUrls = appConfig.data?.network.device_ws_urls ?? [];

  return (
    <div className={styles.screen} role="dialog" aria-label="Settings">
      <header className={styles.header}>
        <Button variant="ghost" onClick={onClose} aria-label="返回对话">
          <ArrowLeft size={18} />
        </Button>
        <h1 className={styles.title}>配置中心</h1>
        <div className={styles.headerActions}>
          <Button
            variant="ghost"
            onClick={() => void appConfig.refresh()}
            loading={appConfig.loading}
            aria-label="刷新状态"
          >
            <RefreshCw size={16} />
          </Button>
          {(hasRuntimeChanges || hasSecretChanges) && (
            <Button variant="primary" loading={appConfig.saving} onClick={() => void handleSaveConfig()}>
              保存配置
            </Button>
          )}
        </div>
      </header>

      <div className={styles.content}>
        {saveNotice && <div className={styles.noticeBanner}>{saveNotice}</div>}
        {appConfig.error && (
          <div className={styles.errorBanner}>配置服务暂不可达：{appConfig.error}</div>
        )}

        {/* 1. Service Health & Hardware Serve Pairing */}
        <section className={styles.group}>
          <div className={styles.groupHeaderRow}>
            <h2 className={styles.groupTitle}>
              <Wifi size={14} /> 服务状态与硬件接入（Serve）
            </h2>
            {desktopApp && (
              <Button
                variant="secondary"
                loading={restartingStack}
                onClick={() => void handleRestartDesktopStack()}
              >
                重启本地服务
              </Button>
            )}
          </div>

          <div className={styles.statusGrid}>
            <div className={styles.statusCard}>
              <span className={styles.statusName}>媒体平面</span>
              <span className={services?.backend.ok ? styles.badgeOk : styles.badgeWarn}>
                {services?.backend.ok ? `在线 :${services.backend.port}` : "离线"}
              </span>
            </div>
            <div className={styles.statusCard}>
              <span className={styles.statusName}>Rust 语音网关</span>
              <span className={services?.gateway.reachable ? styles.badgeOk : styles.badgeMuted}>
                {services?.gateway.reachable
                  ? `在线 · ${services.gateway.warm_minimax_slots} 预热槽`
                  : "未连接"}
              </span>
            </div>
            <div className={styles.statusCard}>
              <span className={styles.statusName}>大脑 Sidecar</span>
              <span className={services?.sidecar.connected ? styles.badgeOk : styles.badgeWarn}>
                {services?.sidecar.connected ? "已连接" : "未连接"}
              </span>
            </div>
          </div>

          <div className={styles.section}>
            <h3 className={styles.sectionTitle}>ESP32 硬件局域网接入地址</h3>
            <p className={styles.sectionHint}>
              硬件配网（SoftAP 或串口 `url` 命令）填入下方地址即可把本机作为语音 Serve 服务端。
              {appConfig.data?.network.device_token_configured
                ? " 当前已开启设备 Token 鉴权。"
                : " 当前未设 Token（局域网直连）。"}
            </p>
            {wsUrls.length > 0 ? (
              <div className={styles.urlList}>
                {wsUrls.map((url) => (
                  <div key={url} className={styles.urlRow}>
                    <code className={styles.urlCode}>{url}</code>
                    <button
                      type="button"
                      className={styles.copyBtn}
                      onClick={() => void handleCopyUrl(url)}
                    >
                      {copiedUrl === url ? <Check size={14} /> : <Copy size={14} />}
                      {copiedUrl === url ? "已复制" : "复制"}
                    </button>
                  </div>
                ))}
              </div>
            ) : (
              <p className={styles.sectionHint}>未检测到局域网 IP，请检查 Wi-Fi 连接。</p>
            )}
          </div>
        </section>

        {/* 2. API Keys Center */}
        <section className={styles.group}>
          <div className={styles.groupHeaderRow}>
            <h2 className={styles.groupTitle}>
              <KeyRound size={14} /> API 密钥中心（自动同步 `.env`）
            </h2>
            <Button
              variant="secondary"
              loading={appConfig.saving}
              disabled={!hasRuntimeChanges && !hasSecretChanges}
              onClick={() => void handleSaveConfig()}
            >
              保存全部修改
            </Button>
          </div>
          <p className={styles.sectionHint}>
            密钥仅保存在本机 <code>{appConfig.data?.env_path ?? ".env"}</code>，界面只显示脱敏摘要，语音类密钥保存后自动热重载 Rust 网关。
          </p>

          {groupedSecrets.map((group) => (
            <div key={group.key} className={styles.secretGroup}>
              <h3 className={styles.secretGroupTitle}>{group.title}</h3>
              <div className={styles.secretList}>{group.items.map(renderSecretRow)}</div>
            </div>
          ))}
        </section>

        {/* 3. Voice & Routing Mode + Model Provider / Lab */}
        <section className={styles.group}>
          <h2 className={styles.groupTitle}>对话与模型路由</h2>

          <div className={styles.fieldRow}>
            <label className={styles.fieldLabel} htmlFor="cfg-engine">
              推理引擎（ENGINE）
            </label>
            <select
              id="cfg-engine"
              className={styles.select}
              value={draftEngine}
              onChange={(e) => setDraftEngine(e.target.value)}
            >
              {ENGINE_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>

          <div className={styles.fieldRow}>
            <label className={styles.fieldLabel} htmlFor="cfg-turn-mode">
              桌面端收音方式（TURN_MODE）
            </label>
            <select
              id="cfg-turn-mode"
              className={styles.select}
              value={draftTurnMode}
              onChange={(e) => setDraftTurnMode(e.target.value)}
            >
              {TURN_MODE_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>

          <div className={styles.fieldRow}>
            <label className={styles.fieldLabel} htmlFor="cfg-profile">
              语音路由偏好（MODEL_ROUTING_PROFILE）
            </label>
            <select
              id="cfg-profile"
              className={styles.select}
              value={draftProfile}
              onChange={(e) => setDraftProfile(e.target.value)}
            >
              {PROFILE_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>

          <div className={styles.fieldRow}>
            <label className={styles.fieldLabel} htmlFor="cfg-gw-enabled">
              启用 Rust 低延迟语音网关
            </label>
            <input
              id="cfg-gw-enabled"
              type="checkbox"
              checked={draftGatewayEnabled}
              onChange={(e) => setDraftGatewayEnabled(e.target.checked)}
            />
          </div>

          {draftEngine === "omlx" && (
            <div className={styles.fieldCol}>
              <label className={styles.fieldLabel} htmlFor="cfg-omlx-url">
                oMLX 服务地址
              </label>
              <input
                id="cfg-omlx-url"
                type="text"
                className={styles.input}
                value={draftOmlxUrl}
                onChange={(e) => setDraftOmlxUrl(e.target.value)}
                placeholder="http://127.0.0.1:6789/v1"
              />
            </div>
          )}

          <div className={styles.inlineSaveRow}>
            <EngineStatusChip mode={engineMode} />
            <Button
              variant="secondary"
              loading={appConfig.saving}
              disabled={!hasRuntimeChanges && !hasSecretChanges}
              onClick={() => void handleSaveConfig()}
            >
              保存运行参数
            </Button>
          </div>

          {!modelProvidersLoadError && modelProvidersData && draftEngineMode !== null && (
            <div className={styles.section}>
              <div className={styles.engineModeRow}>
                <div className={styles.engineModeTabs} role="tablist" aria-label="云端或本地模型模式">
                  {ENGINE_MODE_TABS.map(({ key, label, icon: Icon }) => (
                    <button
                      key={key}
                      type="button"
                      role="tab"
                      aria-selected={draftEngineMode === key}
                      className={styles.engineModeTab}
                      data-active={draftEngineMode === key}
                      onClick={() => setDraftEngineMode(key)}
                    >
                      <Icon size={16} />
                      {label}
                    </button>
                  ))}
                </div>
                <Button
                  variant="secondary"
                  loading={savingEngineMode}
                  disabled={!hasUnsavedEngineModeChange}
                  onClick={handleSaveEngineMode}
                >
                  应用
                </Button>
              </div>
              {draftEngineMode === "local" && (
                <div className={styles.localModelsWrap}>
                  <LocalModelsControl serverAddress={serverAddress} />
                </div>
              )}
            </div>
          )}

          <div className={styles.quickNavRow}>
            <Button variant="secondary" icon={<Server size={16} />} onClick={onOpenModelProvider}>
              模型供应商与音色
            </Button>
            <Button variant="secondary" icon={<FlaskConical size={16} />} onClick={onOpenModelLab}>
              模型调优实验室
            </Button>
          </div>
        </section>

        {/* 4. Developer options */}
        <details className={styles.devSection}>
          <summary className={styles.devSummary}>
            <ChevronDown size={16} className={styles.devChevron} />
            高级与开发者选项
          </summary>
          <div className={styles.devContent}>
            <ServerAddressInput value={serverAddress} onChange={onServerAddressChange} disabled={isLocked} />
          </div>
        </details>
      </div>
    </div>
  );
}
