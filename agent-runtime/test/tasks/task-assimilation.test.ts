import { describe, expect, it } from "vitest";

import { MemoryCurator } from "../../src/memory/memory-curator.js";
import type { DbCommand } from "../../src/storage/database.js";
import type { TaskAssimilationDb } from "../../src/tasks/task-assimilation.js";
import { createTaskAssimilationHook } from "../../src/tasks/task-assimilation.js";
import type { TaskRecord } from "../../src/tasks/task-nest.js";

function task(overrides: Partial<TaskRecord> = {}): TaskRecord {
  return {
    id: "task-1",
    goal: "send a report",
    interactionId: "interaction-1",
    status: "completed",
    roleId: "mail",
    parentTaskId: null,
    metadata: {},
    createdAt: "2026-01-01T00:00:00.000Z",
    updatedAt: "2026-01-01T00:00:00.000Z",
    ...overrides,
  };
}

class FakeDb implements TaskAssimilationDb {
  readonly calls: DbCommand[] = [];
  private readonly shouldThrow: boolean;

  constructor(shouldThrow = false) {
    this.shouldThrow = shouldThrow;
  }

  async request(command: DbCommand): Promise<never> {
    this.calls.push(command);
    if (this.shouldThrow) {
      throw new Error("simulated db failure");
    }
    return { recorded: true } as never;
  }
}

function fixedNow(iso: string): () => Date {
  return () => new Date(iso);
}

describe("createTaskAssimilationHook", () => {
  it("no-ops for a task with no assigned role -- nothing to assimilate", async () => {
    const db = new FakeDb();
    const hook = createTaskAssimilationHook({ db });

    await hook(task({ roleId: null }));

    expect(db.calls).toEqual([]);
  });

  it("skips a cancelled task entirely -- a user cancellation is never a fitness signal", async () => {
    const db = new FakeDb();
    const hook = createTaskAssimilationHook({ db });

    await hook(task({ status: "cancelled" }));

    expect(db.calls).toEqual([]);
  });

  it("assimilates a completed task with task_outcome=1, defaulting roleStatus to resident and pheromone to null", async () => {
    const db = new FakeDb();
    const hook = createTaskAssimilationHook({
      db,
      now: fixedNow("2026-01-01T00:10:00.000Z"),
    });

    await hook(task({ status: "completed", roleId: "mail" }));

    expect(db.calls).toEqual([
      {
        type: "task.assimilate",
        assimilation: {
          taskId: "task-1",
          finalStatus: "completed",
          roleId: "mail",
          roleName: "mail",
          roleStatus: "resident",
          roleFitness: [{ metric: "task_outcome", value: 1 }],
          pheromone: null,
          memory: null,
          updatedAt: "2026-01-01T00:10:00.000Z",
        },
      },
    ]);
  });

  it("assimilates a failed task with task_outcome=0", async () => {
    const db = new FakeDb();
    const hook = createTaskAssimilationHook({ db });

    await hook(task({ status: "failed", roleId: "mail" }));

    expect(db.calls[0]).toMatchObject({
      assimilation: {
        finalStatus: "failed",
        roleFitness: [{ metric: "task_outcome", value: 0 }],
      },
    });
  });

  it("persists a memory summary via MemoryCurator for successful tasks", async () => {
    const db = new FakeDb();
    const hook = createTaskAssimilationHook({
      db,
      memoryCurator: new MemoryCurator(),
      now: fixedNow("2026-01-01T00:10:00.000Z"),
    });

    await hook(task({ status: "completed", roleId: "web", goal: "check Shanghai weather tomorrow" }));

    expect(db.calls[0]).toMatchObject({
      assimilation: {
        memory: {
          id: "mem_task-1",
          key: "task_web",
        },
      },
    });
  });

  it("forwards roleStatus and pheromone from the optional onOutcome hook", async () => {
    const db = new FakeDb();
    const hook = createTaskAssimilationHook({
      db,
      onOutcome: () => ({
        roleStatus: "trial",
        pheromone: { signal: '["web.search","web","mac","wifi"]', strength: 1.2, decaysAt: null },
      }),
    });

    await hook(task({ status: "completed", roleId: "web" }));

    expect(db.calls[0]).toMatchObject({
      assimilation: {
        roleStatus: "trial",
        pheromone: { signal: '["web.search","web","mac","wifi"]', strength: 1.2, decaysAt: null },
      },
    });
  });

  it("still assimilates the task with defaults when onOutcome throws, reporting the error", async () => {
    const db = new FakeDb();
    const errors: Array<{ error: unknown; taskId: string }> = [];
    const hook = createTaskAssimilationHook({
      db,
      onOutcome: () => {
        throw new Error("swarm hook error");
      },
      onError: (error, taskId) => errors.push({ error, taskId }),
    });

    await hook(task({ status: "completed", roleId: "web" }));

    expect(errors).toHaveLength(1);
    expect(errors[0]?.taskId).toBe("task-1");
    expect(db.calls[0]).toMatchObject({
      assimilation: { finalStatus: "completed", roleStatus: "resident", pheromone: null },
    });
  });

  it("swallows a persistence failure and reports it via onError instead of throwing", async () => {
    const db = new FakeDb(true);
    const errors: Array<{ error: unknown; taskId: string }> = [];
    const hook = createTaskAssimilationHook({
      db,
      onError: (error, taskId) => errors.push({ error, taskId }),
    });

    await expect(hook(task())).resolves.toBeUndefined();
    expect(errors).toHaveLength(1);
    expect(errors[0]?.taskId).toBe("task-1");
  });
});
