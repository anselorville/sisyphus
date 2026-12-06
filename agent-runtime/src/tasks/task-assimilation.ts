/**
 * Task Assimilation: the "task ends -> assimilate" assembly layer that persists
 * terminal task outcomes, role fitness, memory summaries, and optional swarm
 * ecology signals (via `onOutcome`) into SQLite once a task finishes.
 *
 * Persistence failures are swallowed and reported via onError rather than
 * propagating back through TaskNest.transition(): the task's own state
 * transition has already durably committed by the time this hook runs.
 */

import type { MemoryCurator, MemoryEvent } from "../memory/memory-curator.js";
import type { DbCommand, DbCommandResultMap } from "../storage/database.js";
import type { TaskRecord } from "./task-nest.js";

/** Minimal structural slice of ../storage/database.ts's DatabaseClient this module depends on. */
export interface TaskAssimilationDb {
  request<C extends DbCommand>(command: C): Promise<DbCommandResultMap[C["type"]]>;
}

/** Optional swarm-evolution extension returned by `onOutcome`. */
export interface TaskOutcomeAssimilation {
  readonly roleStatus?: string;
  readonly pheromone?: { readonly signal: string; readonly strength: number; readonly decaysAt: string | null } | null;
}

export interface TaskAssimilationOptions {
  readonly db: TaskAssimilationDb;
  readonly memoryCurator?: MemoryCurator;
  /**
   * Optional re-integration seam for archived swarm-ecology modules
   * (GeneBank / RoleExperienceTracker / PheromoneMap in archives/swarm-ecology/).
   * Errors thrown here are reported to `onError` without blocking DB persistence.
   */
  readonly onOutcome?: (
    task: TaskRecord,
    outcome: "success" | "failure",
    nowMs: number,
  ) => TaskOutcomeAssimilation | Promise<TaskOutcomeAssimilation>;
  readonly now?: () => Date;
  /** Called whenever assimilation fails -- diagnostics only, never re-thrown. */
  readonly onError?: (error: unknown, taskId: string) => void;
}

const RESIDENT_ROLE_STATUS = "resident";

/** Builds the TaskNestOptions.onTerminalTransition hook for task completion/failure. */
export function createTaskAssimilationHook(options: TaskAssimilationOptions): (task: TaskRecord) => Promise<void> {
  const now = options.now ?? ((): Date => new Date());
  const onError = options.onError ?? ((): void => {});

  return async (task: TaskRecord): Promise<void> => {
    if (task.roleId === null || task.status === "cancelled") {
      return;
    }
    const outcome = task.status === "completed" ? "success" : "failure";

    try {
      const nowMs = now().getTime();
      let roleStatus = RESIDENT_ROLE_STATUS;
      let pheromone: { signal: string; strength: number; decaysAt: string | null } | null = null;

      if (options.onOutcome) {
        try {
          const ext = await options.onOutcome(task, outcome, nowMs);
          if (typeof ext.roleStatus === "string" && ext.roleStatus.trim() !== "") {
            roleStatus = ext.roleStatus;
          }
          if (ext.pheromone !== undefined) {
            pheromone = ext.pheromone;
          }
        } catch (error) {
          onError(error, task.id);
        }
      }

      let memory: { id: string; key: string; value: string } | null = null;
      if (options.memoryCurator && outcome === "success") {
        const event: MemoryEvent = {
          kind: "task_result_summary",
          content: `Task completed: ${task.goal.slice(0, 200)}`,
        };
        const decision = await options.memoryCurator.consider(event);
        if (decision.persist && decision.compressedContent) {
          memory = {
            id: `mem_${task.id}`,
            key: `task_${task.roleId}`,
            value: decision.compressedContent,
          };
        }
      }

      await options.db.request({
        type: "task.assimilate",
        assimilation: {
          taskId: task.id,
          finalStatus: task.status,
          roleId: task.roleId,
          roleName: task.roleId,
          roleStatus,
          roleFitness: [{ metric: "task_outcome", value: outcome === "success" ? 1 : 0 }],
          pheromone,
          memory,
          updatedAt: now().toISOString(),
        },
      });
    } catch (error) {
      onError(error, task.id);
    }
  };
}
