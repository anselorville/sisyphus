import { TalkButton } from "../TalkButton";
import { AgentStatusStrip, type AgentActivityState } from "../AgentStatusStrip";
import { LiveCaption } from "../LiveCaption";
import { SessionDrawer } from "../SessionDrawer";
import { VoiceOrb, type VoiceOrbState } from "../VoiceOrb";
import type { TranscriptEntry } from "../TranscriptPanel";
import { ElevationDialog, type ElevationRequest } from "../ElevationDialog";
import type { ConnectionState } from "../../../hooks/useAgentConnection";
import type { AgentTask } from "../../../hooks/useAgentTasks";
import type { FoodBand } from "../../../hooks/useEcologyStatus";
import type { HardwareDeviceEntry, SessionLedgerSnapshot } from "../../../hooks/useHardwareDevices";
import type { ThemePreference } from "../../../hooks/useTheme";
import styles from "./AgentHomeScreen.module.css";

export interface AgentHomeScreenProps {
  connectionState: ConnectionState;
  /** Loudness driving the voice orb / talk button glow: user mic or agent speech. */
  micLevel: number;
  /** The agent's audio is playing; the orb glows in sage green. */
  agentSpeaking?: boolean;
  micOpen: boolean;
  onToggleMic: () => void;
  /** Explicit user interrupt (aligned with hardware /ws/device interrupt). */
  onInterrupt?: () => void;

  // Connection toggle (status strip)
  onConnect: () => void;
  onDisconnect: () => void;
  onOpenSettings?: () => void;

  // Theme toggle (light / dark / system)
  theme?: ThemePreference;
  onCycleTheme?: () => void;

  // Status strip
  activity: AgentActivityState;
  statusDetail?: string;

  // Tasks (Scribe-driven ledger, display-only)
  tasks: readonly AgentTask[];

  // Live subtitles (user STT in, agent speech out)
  transcriptEntries: readonly TranscriptEntry[];
  /** Interim text of the user's current turn, shown until the final arrives. */
  pendingUserText?: string;

  // Ecology / budget
  ecology: FoodBand;
  food: FoodBand;
  sidecarConnected: boolean;

  // Connected hardware terminals & timeline session ledger (Serve/Monitor mode)
  hardwareDevices?: readonly HardwareDeviceEntry[];
  serveModeRecommended?: boolean;
  sessionLedger?: SessionLedgerSnapshot | null;

  // Elevation
  elevationRequest: ElevationRequest | null;
  onElevationAllow: (requestId: string) => void;
  onElevationDeny: (requestId: string) => void;
}

function deriveOrbState(props: {
  connectionState: ConnectionState;
  activity: AgentActivityState;
  hasElevation: boolean;
}): VoiceOrbState {
  if (props.connectionState === "error") return "error";
  if (props.hasElevation) return "needs-you";
  if (props.connectionState === "connecting") return "connecting";
  if (props.connectionState !== "connected") return "offline";
  switch (props.activity) {
    case "speaking":
      return "speaking";
    case "listening":
      return "listening";
    case "thinking":
      return "thinking";
    case "working":
      return "working";
    case "hibernating":
      return "hibernating";
    default:
      return "ready";
  }
}

const THEME_LABELS: Readonly<Record<ThemePreference, string>> = {
  system: "自动主题",
  light: "浅色",
  dark: "深色",
};

/**
 * Voice-first primary screen (Phase 4 UX P1-P3):
 * Voice Orb centerpiece + LiveCaption conversational bubbles + collapsible
 * SessionDrawer (hardware Serve/Monitor, tasks, ecology) + Talk / Interrupt footer.
 */
export function AgentHomeScreen({
  connectionState,
  micLevel,
  agentSpeaking = false,
  onConnect,
  onDisconnect,
  onOpenSettings,
  theme = "system",
  onCycleTheme,
  micOpen,
  onToggleMic,
  onInterrupt,
  activity,
  statusDetail,
  tasks,
  transcriptEntries,
  pendingUserText,
  ecology,
  food,
  sidecarConnected,
  hardwareDevices = [],
  serveModeRecommended = false,
  sessionLedger = null,
  elevationRequest,
  onElevationAllow,
  onElevationDeny,
}: AgentHomeScreenProps) {
  const orbState = deriveOrbState({
    connectionState,
    activity,
    hasElevation: elevationRequest !== null,
  });
  const activeTaskCount = tasks.filter(
    (t) => t.status === "assigned" || t.status === "running" || t.status === "blocked",
  ).length;

  const handleOrbAction = () => {
    if (connectionState !== "connected") {
      onConnect();
      return;
    }
    if (agentSpeaking && onInterrupt) {
      onInterrupt();
      return;
    }
    onToggleMic();
  };

  return (
    <div className={styles.screen}>
      <div className={styles.topBar}>
        <div className={styles.statusSlot}>
          <AgentStatusStrip
            connectionState={connectionState}
            activity={activity}
            detail={statusDetail}
            ecologyBand={ecology}
            onConnect={onConnect}
            onDisconnect={onDisconnect}
            onOpenSettings={onOpenSettings}
          />
        </div>
        {onCycleTheme ? (
          <button
            type="button"
            className={styles.themeButton}
            onClick={onCycleTheme}
            title="切换浅色 / 深色 / 跟随系统主题"
          >
            {THEME_LABELS[theme]}
          </button>
        ) : null}
      </div>

      <main className={styles.content}>
        <VoiceOrb
          state={orbState}
          level={micLevel}
          activeTaskCount={activeTaskCount}
          detail={statusDetail}
          onPrimaryAction={handleOrbAction}
        />
        <LiveCaption entries={transcriptEntries} pendingUserText={pendingUserText} />
        <SessionDrawer
          tasks={tasks}
          ecology={ecology}
          food={food}
          sidecarConnected={sidecarConnected}
          hardwareDevices={hardwareDevices}
          serveModeRecommended={serveModeRecommended}
          sessionLedger={sessionLedger}
        />
      </main>

      <footer className={styles.footer}>
        <TalkButton
          connectionState={connectionState}
          level={micLevel}
          agentSpeaking={agentSpeaking}
          onConnect={onConnect}
          micOpen={micOpen}
          onToggleMic={onToggleMic}
        />
        {agentSpeaking && onInterrupt ? (
          <button
            type="button"
            className={styles.interruptButton}
            onClick={onInterrupt}
            aria-label="打断当前播报"
          >
            打断 (Esc)
          </button>
        ) : null}
      </footer>

      <ElevationDialog request={elevationRequest} onAllow={onElevationAllow} onDeny={onElevationDeny} />
    </div>
  );
}
