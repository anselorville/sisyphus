import type { CSSProperties } from "react";
import styles from "./VoiceOrb.module.css";

export type VoiceOrbState =
  | "offline"
  | "connecting"
  | "ready"
  | "listening"
  | "thinking"
  | "speaking"
  | "working"
  | "needs-you"
  | "hibernating"
  | "error";

export interface VoiceOrbProps {
  readonly state: VoiceOrbState;
  /** Normalized audio loudness 0..1 driving subtle scale/glow reactivity. */
  readonly level: number;
  readonly activeTaskCount?: number;
  readonly detail?: string;
  readonly onPrimaryAction: () => void;
}

const PRIMARY_LABELS: Readonly<Record<VoiceOrbState, string>> = {
  offline: "点一下开始对话",
  connecting: "正在连接…",
  ready: "点按或按住空格说话",
  listening: "正在聆听，说完松开或再点发送",
  thinking: "正在思考…",
  speaking: "马库斯正在回答（点按或按 Esc 打断）",
  working: "后台任务处理中",
  "needs-you": "需要你的确认",
  hibernating: "省电模式，仍可正常对话",
  error: "语音连接异常，点按重试",
};

export function VoiceOrb({
  state,
  level,
  activeTaskCount = 0,
  detail,
  onPrimaryAction,
}: VoiceOrbProps) {
  const clamped = Math.max(0, Math.min(1, Number.isFinite(level) ? level : 0));
  const reactive = state === "listening" || state === "speaking";
  const orbStyle = {
    "--orb-level": reactive ? clamped.toFixed(3) : "0",
  } as CSSProperties;

  const primaryLabel =
    state === "working" && activeTaskCount > 0
      ? `正在处理 ${activeTaskCount} 件事`
      : PRIMARY_LABELS[state];

  return (
    <div className={styles.wrapper}>
      <button
        type="button"
        className={`${styles.orb} ${styles[state]}`}
        style={orbStyle}
        onClick={onPrimaryAction}
        aria-label={primaryLabel}
      >
        <span className={styles.halo} aria-hidden="true" />
        <span className={styles.ring} aria-hidden="true" />
        <span className={styles.core} aria-hidden="true" />
      </button>
      <div className={styles.caption}>
        <p className={styles.label}>{primaryLabel}</p>
        {detail ? <p className={styles.detail}>{detail}</p> : null}
      </div>
    </div>
  );
}
