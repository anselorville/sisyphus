/**
 * Floor Manager (话权仲裁, S5 in duplex-voice-architecture.md §5 ②).
 *
 * Single arbitrator of the outbound voice floor:
 *   1. Strict priority order: elevation > final > host_reply > progress > receipt.
 *   2. Candidate expiry (TTL) so stale "still checking" updates never speak
 *      after a real result has already arrived.
 *   3. Multi-task transition phrasing ("另外，刚才的……") when results from
 *      distinct tasks arrive back-to-back.
 *   4. Reflex-layer floor state (normal | ducked | stopped) for S4 overlap
 *      handling.
 */

export type FloorCandidateKind = "elevation" | "final" | "host_reply" | "progress" | "receipt";

export type FloorPlayState = "normal" | "ducked" | "stopped";

export interface FloorCandidate {
  readonly taskId: string;
  readonly kind: FloorCandidateKind;
  readonly text: string;
  readonly createdAtMs: number;
  readonly expiresAtMs?: number;
  readonly taskTopic?: string;
}

const KIND_PRIORITY: Readonly<Record<FloorCandidateKind, number>> = {
  elevation: 500,
  final: 400,
  host_reply: 300,
  progress: 200,
  receipt: 100,
};

export class FloorManager {
  private readonly queue: FloorCandidate[] = [];
  private state: FloorPlayState = "normal";
  private lastSpokenTaskId: string | undefined;

  get playState(): FloorPlayState {
    return this.state;
  }

  get pendingCount(): number {
    return this.queue.length;
  }

  /** Submit a speech candidate for arbitration. */
  submit(candidate: FloorCandidate): void {
    if (!candidate.text.trim()) return;

    // A final answer for a task obsoletes any pending receipt/progress for that task.
    if (candidate.kind === "final") {
      for (let i = this.queue.length - 1; i >= 0; i--) {
        const item = this.queue[i]!;
        if (item.taskId === candidate.taskId && (item.kind === "receipt" || item.kind === "progress")) {
          this.queue.splice(i, 1);
        }
      }
    }

    // Only keep the latest progress candidate for the same task.
    if (candidate.kind === "progress") {
      const idx = this.queue.findIndex((item) => item.taskId === candidate.taskId && item.kind === "progress");
      if (idx !== -1) {
        this.queue[idx] = candidate;
        return;
      }
    }

    this.queue.push(candidate);
  }

  /** Reflex layer (0 ms): lower playback volume & hold next candidate while D2 classifies overlap. */
  duck(): void {
    this.state = "ducked";
  }

  /** Overlap was backchannel/noise: restore full playback volume and resume. */
  resume(): void {
    this.state = "normal";
  }

  /** Hard stop/barge-in: clear transient receipts/progress and halt playback. */
  stop(): void {
    this.state = "stopped";
    for (let i = this.queue.length - 1; i >= 0; i--) {
      const kind = this.queue[i]!.kind;
      if (kind === "receipt" || kind === "progress") {
        this.queue.splice(i, 1);
      }
    }
  }

  /** Reset floor state when a fresh user turn begins. */
  resetForNewTurn(): void {
    this.state = "normal";
  }

  /**
   * Select and pop the single highest-priority non-expired candidate.
   * Returns `null` if the floor is ducked/stopped or no valid candidate exists.
   */
  next(nowMs: number): FloorCandidate | null {
    if (this.state !== "normal") {
      return null;
    }

    // Evict expired candidates first.
    for (let i = this.queue.length - 1; i >= 0; i--) {
      const exp = this.queue[i]!.expiresAtMs;
      if (exp !== undefined && nowMs > exp) {
        this.queue.splice(i, 1);
      }
    }

    if (this.queue.length === 0) {
      return null;
    }

    let bestIdx = 0;
    let bestScore = KIND_PRIORITY[this.queue[0]!.kind];
    for (let i = 1; i < this.queue.length; i++) {
      const score = KIND_PRIORITY[this.queue[i]!.kind];
      if (score > bestScore) {
        bestScore = score;
        bestIdx = i;
      }
    }

    const chosen = this.queue.splice(bestIdx, 1)[0]!;
    const needsTransition =
      chosen.kind === "final" &&
      this.lastSpokenTaskId !== undefined &&
      this.lastSpokenTaskId !== chosen.taskId &&
      Boolean(chosen.taskTopic?.trim());

    this.lastSpokenTaskId = chosen.taskId;
    if (needsTransition) {
      return {
        ...chosen,
        text: `另外，刚才问的${chosen.taskTopic!.trim()}：${chosen.text}`,
      };
    }
    return chosen;
  }
}
