import type {
  HardwareDeviceEntry,
  SessionLedgerSnapshot,
} from "../../../hooks/useHardwareDevices";
import styles from "./HardwareMonitorCard.module.css";

export interface HardwareMonitorCardProps {
  readonly devices: readonly HardwareDeviceEntry[];
  readonly serveModeRecommended: boolean;
  readonly sessionLedger: SessionLedgerSnapshot | null;
}

function formatKb(bytes: number): string {
  return `${Math.round(bytes / 1024)} KB`;
}

/**
 * Compact Serve/Monitor status strip shown when an ESP32 hardware terminal is
 * online or when a timeline conversation session has pinned its TTS voice.
 */
export function HardwareMonitorCard({
  devices,
  serveModeRecommended,
  sessionLedger,
}: HardwareMonitorCardProps) {
  const activeSessions = sessionLedger?.active ?? [];
  if (devices.length === 0 && activeSessions.length === 0) {
    return null;
  }

  return (
    <section className={styles.card} aria-label="Hardware Terminal Monitor">
      <div className={styles.header}>
        <span className={styles.title}>
          {serveModeRecommended ? "Serve / Monitor 模式" : "会话台账"}
        </span>
        <span className={serveModeRecommended ? styles.badgeOnline : styles.badgeNeutral}>
          {devices.length > 0 ? `${devices.length} 台硬件在线` : `${activeSessions.length} 个活跃会话`}
        </span>
      </div>

      {devices.map((dev) => (
        <div key={dev.session_id} className={styles.row}>
          <span className={styles.primary}>
            {dev.meta.board ?? "hardware"} · {dev.meta.ip ?? dev.session_id}
          </span>
          <span className={styles.meta}>
            {dev.meta.ota_url ? "OTA 就绪 · " : ""}
            收 {formatKb(dev.audio_in_bytes)} / 发 {formatKb(dev.audio_out_bytes)}
          </span>
        </div>
      ))}

      {activeSessions.map((sess) => {
        const ttsParts = [sess.tts.provider, sess.tts.model, sess.tts.voice].filter(Boolean);
        return (
          <div key={sess.session_id} className={styles.row}>
            <span className={styles.secondary}>
              {sess.session_id} · 第 {sess.turn_count} 轮
            </span>
            <span className={styles.meta}>
              {ttsParts.length > 0 ? `音色锁定: ${ttsParts.join(" / ")}` : "音色待锚定"}
            </span>
          </div>
        );
      })}
    </section>
  );
}
