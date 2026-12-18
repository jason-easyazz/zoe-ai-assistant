/**
 * The Phase-1 executor loop: reap -> claim -> spawn, once per tick.
 *
 * This is the piece the migration doc says is missing ("the claim -> spawn ->
 * report loop, not the agent roles"). It is deterministic code around Flue
 * workers: each claimed task spawns one `flue run phase-worker` process bound
 * to the task's work_dir (the worktree handoff — worktree creation stays with
 * Python's worktree_bootstrap, see FINDINGS.md unknown 1).
 *
 * Run standalone:  npm run executor            (loops until Ctrl-C)
 *                  npm run executor -- --ticks 5   (bounded, for tests)
 *
 * LAB ONLY — hand-started, never a unit, never CI.
 */
import { pathToFileURL } from 'node:url';
import { loadConfig } from './config.ts';
import { bootstrapLabDb, makePool } from './labdb.ts';
import { tick, type ExecutorState } from './tick.ts';

// The tick itself (and the engineering runner registrations) live in tick.ts.
export { tick, type ExecutorState } from './tick.ts';

async function main(): Promise<void> {
  const cfg = loadConfig();
  await bootstrapLabDb(cfg);
  const pool = makePool(cfg);
  const state: ExecutorState = { trackedPids: new Set() };
  const ticksArg = process.argv.indexOf('--ticks');
  const maxTicks = ticksArg >= 0 ? Number(process.argv[ticksArg + 1]) : Infinity;
  console.log(`[executor] runtime ${cfg.runtimeId} polling every ${cfg.pollMs}ms`);
  for (let i = 0; i < maxTicks; i++) {
    try {
      const { reaped, claimed } = await tick(pool, cfg, state);
      if (reaped || claimed) console.log(`[executor] tick: reaped=${reaped} claimed=${claimed ?? '-'}`);
    } catch (err) {
      // A transient DB/spawn error must not kill the loop — the stalled-
      // dispatch reaper heals any row the failed tick left behind.
      console.error('[executor] tick failed (will retry):', err);
    }
    await new Promise((r) => setTimeout(r, cfg.pollMs));
  }
  await pool.end();
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch((err) => {
    console.error('[executor] fatal:', err);
    process.exitCode = 1;
  });
}
