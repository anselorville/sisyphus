import { useState } from "react";
import type { AgentTask } from "../../../hooks/useAgentTasks";
import type { FoodBand } from "../../../hooks/useEcologyStatus";
import type { HardwareDeviceEntry, SessionLedgerSnapshot } from "../../../hooks/useHardwareDevices";
import { EcologyPanel } from "../EcologyPanel";
import { HardwareMonitorCard } from "../HardwareMonitorCard";
import { TaskNestPanel } from "../TaskNestPanel";
import styles from "./SessionDrawer.module.css";

export interface SessionDrawerProps {
  readonly tasks: readonly AgentTask[];
  readonly ecology: FoodBand;
  readonly food: FoodBand;
  readonly sidecarConnected: boolean;
  readonly hardwareDevices: readonly HardwareDeviceEntry[];
  readonly serveModeRecommended: boolean;
  readonly sessionLedger: SessionLedgerSnapshot | null;
}

/**
 * Collapsible secondary drawer keeping the primary Voice Orb stage uncluttered.
 * Surfaces a concise live summary bar (hardware Serve/Monitor status, pinned
 * TTS voice, active tasks) and expands on click to show full details.
 */
export function SessionDrawer({
  tasks,
  ecology,
  food,
  sidecarConnected,
  hardwareDevices,
  serveModeRecommended,
  sessionLedger,
}: SessionDrawerProps) {
  const [open, setOpen] = useState(false);

  const activeSession = sessionLedger?.active[0];
  const pinnedVoice = activeSession?.tts.voice
    ? `${activeSession.tts.provider ?? "tts"} · ${activeSession.tts.voice}`
    : null;

  const summaryParts: string[] = [];
  if (hardwareDevices.length > 0) {
    summaryParts.push(`硬件在线 (${hardwareDevices.length})`);
  }
  if (tasks.length > 0) {
    summaryParts.push(`话题/任务 ${tasks.length}`);
  }
  if (pinnedVoice) {
    summaryParts.push(pinnedVoice);
  }
  if (!sidecarConnected) {
    summaryParts.push("智能体未连接");
  }

  return (
    <div className={styles.drawer}>
      <button
        type="button"
        className={styles.toggle}
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
      >
        <span className={styles.summary}>
          <span className={serveModeRecommended ? styles.dotOnline : styles.dotNeutral} />
          {summaryParts.length > 0 ? summaryParts.join(" · ") : "会话与系统详情"}
        </span>
        <span className={styles.chevron}>{open ? "收起 ▾" : "展开 ▸"}</span>
      </button>

      {open ? (
        <div className={styles.body}>
          <HardwareMonitorCard
            devices={hardwareDevices}
            serveModeRecommended={serveModeRecommended}
            sessionLedger={sessionLedger}
          />
          <TaskNestPanel tasks={tasks} />
          <EcologyPanel ecology={ecology} food={food} sidecarConnected={sidecarConnected} />
        </div>
      ) : null}
    </div>
  );
}
