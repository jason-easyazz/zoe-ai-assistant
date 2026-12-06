/**
 * Per-kind worker profiles: the ONE place the shared executor code asks "what
 * kind of task is this, and what is its worker allowed to be?".
 *
 * The executor was built for one kind of work (an engineering phase in a git
 * worktree). The queue, the claim, the reason-mandatory transitions, the
 * reaper and the runtime budget are not specific to code, so a second kind (a
 * household errand) reuses all of them. What differs per kind is small and
 * lives here as DATA plus two hooks:
 *
 *   - which runner starts the worker (`spawn`),
 *   - what the worker gets: work directory shape, mounts, tool list,
 *   - how completion is recognised (done-token vs a structured result),
 *   - what happens to a dead or failed run (requeue vs never run twice).
 *
 * `executor.tick`, `spawn.failOrRequeue` and `reaper.reapDeadWorkers` consult
 * this module instead of hard-coding the engineering answers. The engineering
 * profiles describe today's behaviour exactly; nothing about that lane moves.
 *
 * This module imports no runner (types only), so every other module can import
 * it without a cycle. Runners register themselves with `registerRunner`.
 *
 * LAB ONLY.
 */
import type pg from 'pg';
import type { ExecutorConfig } from './config.ts';
import type { TaskRow } from './queue.ts';

export type ProfileName = 'engineering-omnigent' | 'engineering-local' | 'errand';

export interface KindProfile {
  name: ProfileName;
  /** The task kind this profile serves (`context.kind`; absent = engineering). */
  kind: 'engineering' | 'errand';
  /** `worktree`: a git checkout prepared by the dispatcher. `scratch`: an
   * empty throwaway directory the runner creates; never a checkout. */
  workDir: 'worktree' | 'scratch';
  /** Host paths the worker may see. Declarative for the engineering lanes
   * (their container config owns the real mounts); ENFORCED for errands, whose
   * runner refuses to start with anything listed here. */
  mounts: readonly string[];
  /** Tool names the worker may call. Declarative for engineering; ENFORCED for
   * errands (the harness dispatches by name against this list). */
  tools: readonly string[];
  /** `done-token`: the nonce token in the session items (engineering).
   * `structured-result`: a result object checked by code (errands). */
  completion: 'done-token' | 'structured-result';
  /** Whether a failed or dead run goes back on the queue while attempts
   * remain. False = never a second run (an unattended errand must not repeat
   * anything that may already have had an effect). */
  requeueOnFailure: boolean;
}

const ENGINEERING_OMNIGENT: KindProfile = Object.freeze({
  name: 'engineering-omnigent',
  kind: 'engineering',
  workDir: 'worktree',
  mounts: Object.freeze(['/workspace (live checkout, read-only)', '~/.worktrees (read-write)']),
  tools: Object.freeze(['shell', 'git', 'gh', 'serena', 'codebase-memory']),
  completion: 'done-token',
  requeueOnFailure: true,
});

const ENGINEERING_LOCAL: KindProfile = Object.freeze({
  name: 'engineering-local',
  kind: 'engineering',
  workDir: 'worktree',
  mounts: Object.freeze(['task work_dir (read-write)']),
  tools: Object.freeze([]),
  completion: 'done-token',
  requeueOnFailure: true,
});

/** The errand worker: a scratch directory, no mounts, two read-only web tools,
 * one local note-taking tool and a counted helper run. No repo, no code-intel, no memory, no people. */
export const ERRAND_PROFILE: KindProfile = Object.freeze({
  name: 'errand',
  kind: 'errand',
  workDir: 'scratch',
  mounts: Object.freeze([]),
  tools: Object.freeze(['web_search', 'web_fetch', 'record_finding', 'sub_run']),
  completion: 'structured-result',
  requeueOnFailure: false,
});

/**
 * Resolve the profile from a task's context. `kind` is checked FIRST: an
 * errand row must never fall through to an engineering lane (whose worker has
 * the repo mounted), whatever else its context happens to carry.
 *
 * The engineering rules are the ones `tick` has always applied:
 * `context.lane === 'heavy'` or a real brief in `context.body` -> Omnigent;
 * everything else -> the local synthetic worker.
 */
export function profileFor(context: unknown): KindProfile {
  const ctx = (context ?? {}) as { kind?: unknown; lane?: unknown; body?: unknown };
  if (ctx.kind === 'errand') return ERRAND_PROFILE;
  if (ctx.lane === 'heavy' || ctx.body) return ENGINEERING_OMNIGENT;
  return ENGINEERING_LOCAL;
}

/** Executor-owned live-worker state handed to runners (see executor.ts). */
export interface RunnerState {
  trackedPids: Set<number>;
}

export interface KindRunner {
  /** Start the worker for a claimed (dispatched) task. Must report every
   * outcome through the reason-mandatory queue transitions. */
  spawn(pool: pg.Pool, cfg: ExecutorConfig, task: TaskRow, state: RunnerState): Promise<void>;
  /** Optional: this kind's own answer to "a running row of mine has no live
   * owner". Returns 1 when it reaped the row, 0 when it left it alone. When
   * absent the reaper's generic dead-pid rule applies. */
  reapRunning?(pool: pg.Pool, cfg: ExecutorConfig, row: TaskRow): Promise<number>;
}

const runners = new Map<ProfileName, KindRunner>();

export function registerRunner(name: ProfileName, runner: KindRunner): void {
  runners.set(name, runner);
}

export function unregisterRunner(name: ProfileName): void {
  runners.delete(name);
}

export function runnerFor(profile: KindProfile): KindRunner | undefined {
  return runners.get(profile.name);
}
