import { TalkButton } from "../TalkButton";
import { AgentStatusStrip, type AgentActivityState } from "../AgentStatusStrip";
import { TaskNestPanel } from "../TaskNestPanel";
import { TranscriptPanel, type TranscriptEntry } from "../TranscriptPanel";
import { EcologyPanel } from "../EcologyPanel";
import { HardwareMonitorCard } from "../HardwareMonitorCard";
import { ElevationDialog, type ElevationRequest } from "../ElevationDialog";
import type { ConnectionState } from "../../../hooks/useAgentConnection";
import type { AgentTask } from "../../../hooks/useAgentTasks";
import type { FoodBand } from "../../../hooks/useEcologyStatus";
import type { HardwareDeviceEntry, SessionLedgerSnapshot } from "../../../hooks/useHardwareDevices";
import styles from "./AgentHomeScreen.module.css";

export interface AgentHomeScreenProps {
  // Talk control (mirrors TalkButton's own prop needs -- see that
  // component, reused here unmodified).
  connectionState: ConnectionState;
  /** Loudness driving the talk button's glow: the user's mic, or the agent's voice while it speaks. */
  micLevel: number;
  /** The agent's audio is playing; the talk button glows in the agent's color. */
  agentSpeaking?: boolean;
  micOpen: boolean;
  onToggleMic: () => void;
  /** Explicit user interrupt (aligned with hardware /ws/device interrupt). */
  onInterrupt?: () => void;

  // Connection toggle (status strip) -- independent of the mic.
  onConnect: () => void;
  onDisconnect: () => void;
  onOpenSettings?: () => void;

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

/**
 * The app's actual first/default screen: a real voice-assistant home, not a
 * marketing/landing page. Composes the always-visible status strip, the
 * scrollable task/ecology detail area, the main talk control (fixed in its
 * own footer region so list scrolling or status-text length never resizes
 * or moves it), and the elevation dialog overlay when one is pending.
 *
 * Entirely presentational/prop-driven -- every value here is already
 * derived (activity state, task list, ecology bands) rather than raw
 * realtime events, so Storybook fixtures can drive every state directly
 * without needing a live connection or transport.
 */
export function AgentHomeScreen({
  connectionState,
  micLevel,
  agentSpeaking = false,
  onConnect,
  onDisconnect,
  onOpenSettings,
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
  return (
    <div className={styles.screen}>
      <AgentStatusStrip
        connectionState={connectionState}
        activity={activity}
        detail={statusDetail}
        ecologyBand={ecology}
        onConnect={onConnect}
        onDisconnect={onDisconnect}
        onOpenSettings={onOpenSettings}
      />

      <main className={styles.content}>
        <TaskNestPanel tasks={tasks} />
        <TranscriptPanel entries={transcriptEntries} pendingUserText={pendingUserText} />
        <HardwareMonitorCard
          devices={hardwareDevices}
          serveModeRecommended={serveModeRecommended}
          sessionLedger={sessionLedger}
        />
        <EcologyPanel ecology={ecology} food={food} sidecarConnected={sidecarConnected} />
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
        {agentSpeaking && onInterrupt && (
          <button
            type="button"
            className={styles.interruptButton}
            onClick={onInterrupt}
            aria-label="打断当前播报"
          >
            打断
          </button>
        )}
      </footer>

      <ElevationDialog request={elevationRequest} onAllow={onElevationAllow} onDeny={onElevationDeny} />
    </div>
  );
}
