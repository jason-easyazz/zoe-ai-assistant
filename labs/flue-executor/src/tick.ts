/**
 * One executor tick: reap -> claim -> spawn. Split out of executor.ts so the
 * tick can be driven without the Postgres driver being installed (executor.ts
 * imports the lab DB bootstrap; this file imports only node builtins and local
 * modules). executor.ts re-exports everything here, so existing imports of
 * `tick` / `ExecutorState` from './executor.ts' are unchanged.
 *
 * LAB ONLY.
 */
import type pg from 'pg';
import type { ExecutorConfig } from './config.ts';
import { claimNextTask, reportTransition } from './queue.ts';
import { spawnWorker } from './spawn.ts';
import { spawnOmnigentWorker } from './omnigent.ts';
import { reapDeadWorkers } from './reaper.ts';
import { profileFor, registerRunner, runnerFor } from './profiles.ts';

// The engineering runners, registered under their profile names. Other kinds
// (the errand lane, src/errand/lane.ts) register their own runner; nothing in
// this file knows what an errand is.
registerRunner('engineering-omnigent', {
  spawn: (pool, cfg, task) => spawnOmnigentWorker(pool, cfg, task),
});
registerRunner('engineering-local', {
  spawn: async (pool, cfg, task, state) => {
    await spawnWorker(pool, cfg, task, state.trackedPids);
  },
});

export interface ExecutorState {
  /** pids of workers this process spawned and still owns. */
  trackedPids: Set<number>;
}

/**
 * One executor tick: reap zombies, then claim + spawn if the lane is free.
 *
 * WORKER ROUTING happens here, at spawn time, from the claimed task's context
 * (migration doc §3 unknown 3), through the per-kind worker profile
 * (profiles.ts): `context.lane === 'heavy'` routes to the Omnigent lane (§5
 * decision 2 — Omnigent is primary for heavy work), anything else runs the
 * local Flue worker. Omnigent down → heavy tasks fail loudly with a reason;
 * the local lane is untouched.
 */
export async function tick(
  pool: pg.Pool,
  cfg: ExecutorConfig,
  state: ExecutorState,
): Promise<{ reaped: number; claimed: string | null }> {
  const reaped = await reapDeadWorkers(pool, cfg, state.trackedPids);
  const task = await claimNextTask(pool, cfg.runtimeId,
    'single lane free; claimed highest-priority oldest queued task for this runtime');
  if (!task) return { reaped, claimed: null };
  // Real dispatches (a Phase-2 task carrying a real brief in context.body) all
  // go to the Omnigent lane regardless of the enqueue-side lane hint: the
  // local Flue worker is still the lab's SYNTHETIC proof worker, and routing a
  // real verify/scout there "completes" the phase with a proof file and no
  // actual work (observed live on ZOE-6106's verify). The local lane keeps
  // serving synthetic lab tasks until real local phase workers land.
  // That rule, and the per-kind split (context.kind), live in profileFor.
  const profile = profileFor(task.context);
  const runner = runnerFor(profile);
  if (!runner) {
    // Never fall through to another kind's worker: a task whose kind has no
    // runner here fails with a reason instead of running somewhere it should
    // not (an errand on an engineering lane would see the repo).
    await reportTransition(pool, cfg.runtimeId, task, 'failed',
      `no runner is registered for the "${profile.name}" worker profile in this executor — ` +
        'refusing to run the task on another kind\'s lane');
    return { reaped, claimed: task.id };
  }
  await runner.spawn(pool, cfg, task, state);
  return { reaped, claimed: task.id };
}
