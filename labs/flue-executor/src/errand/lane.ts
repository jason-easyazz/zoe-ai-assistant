/**
 * The errand lane: the errand worker profile's runner on the EXISTING
 * executor. There is no second queue and no second executor here.
 *
 * Reused as is: `claimNextTask` (the atomic single-lane claim), the
 * reason-mandatory `reportTransition`, `failOrRequeue` (which now asks the
 * task's profile whether a second run is allowed), the reaper loop (which
 * now asks the task's runner about its own running rows) and the executor's
 * runtime-budget parser (`maxRuntimeMs`, the same `context.max_runtime`
 * field the engineering lane stamps).
 *
 * Added: `enqueueErrand` (an INSERT into the same `agent_task_queue`), the
 * runner (`spawn`), and this kind's dead-run rule (`reapRunning`): a run
 * whose owner is gone becomes an "interrupted" card and is NEVER run again.
 *
 * In this lab the run is in-process and the worker and the web are fakes
 * handed in by the test. The production worker would be an Omnigent session
 * started with this same profile; that adapter is not built (see ERRANDS.md).
 *
 * LAB ONLY.
 */
import { appendFileSync, existsSync, mkdtempSync, readFileSync, statSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import type pg from 'pg';
import { LAB_AGENT_ID, type ExecutorConfig } from '../config.ts';
import { maxRuntimeMs } from '../omnigent.ts';
import { ERRAND_PROFILE, registerRunner, type KindRunner } from '../profiles.ts';
import { reportTransition, type TaskRow } from '../queue.ts';
import { failOrRequeue } from '../spawn.ts';
import { buildCard, buildInterruptedCard, type ResultCard } from './card.ts';
import { RunKilled, RunStopped, journalEntry, runErrand, type ErrandWorker, type JournalEntry, type OutboundEvent } from './harness.ts';
import { approvalStillHolds, buildManifest, makeScrubber } from './manifest.ts';
import { isResolvedRequester, transition, type ErrandTicket, type Household, type Requester } from './ticket.ts';
import type { ReadOnlyWeb } from './web.ts';

/** Errands queue BEHIND engineering work in the one lane (engineering rows
 * default to priority 0). */
export const ERRAND_PRIORITY = -10;
/** No errand runs longer than this, whatever its plan says. */
export const ERRAND_MAX_WALL_CLOCK_MS = 30 * 60_000;

interface ErrandContext {
  kind?: string;
  lane?: string;
  max_runtime?: string;
  scratch_dir?: string;
  errand?: ErrandTicket;
}

/**
 * Put an approved errand on the executor's queue. Refuses (and writes
 * nothing) unless the adult's yes still matches what would leave the box.
 */
export async function enqueueErrand(
  pool: pg.Pool,
  cfg: ExecutorConfig,
  ticket: ErrandTicket,
  household: Household,
): Promise<{ ok: true; taskId: string } | { ok: false; reason: string }> {
  if (ticket.state !== 'awaiting_approval' || !ticket.approvedHash) {
    return { ok: false, reason: 'No adult has said yes to what would leave the box, so nothing was queued.' };
  }
  if (!approvalStillHolds(ticket, household)) {
    ticket.approvedHash = null;
    ticket.approvedLine = null;
    ticket.manifestHash = null;
    transition(ticket, 'planned',
      'what would leave the box changed after the yes, so the yes no longer counts; it must be shown again');
    return { ok: false, reason: 'What would be sent has changed since the yes, so I need a new yes.' };
  }
  if (ticket.lane !== 'errand:cloud' || !ticket.plan) {
    return { ok: false, reason: 'Only a cloud-lane errand goes on this queue; a night errand waits for the night model.' };
  }
  const context = {
    kind: 'errand',
    lane: ticket.lane,
    max_runtime: ticket.plan.deadline,
    errand: { ...ticket, attempt: 1 },
  };
  // Reserve the ticket BEFORE the first await: a second enqueue of the same ticket then finds it "running" at the check above and
  // inserts nothing. If the insert fails the reservation is taken back, so the ticket can be queued again.
  const before = { attempt: ticket.attempt, reason: ticket.reason, historyLength: ticket.history.length };
  ticket.attempt = 1;
  transition(ticket, 'running', 'approved by the adult; waiting its turn in the single lane, behind engineering work');
  try {
    const res = await pool.query(
      `INSERT INTO agent_task_queue (agent_id, runtime_id, status, priority, context, work_dir, max_attempts)
       VALUES ($1, $2, 'queued', $3, $4::jsonb, NULL, 1)
       RETURNING id`,
      [LAB_AGENT_ID, cfg.runtimeId, ERRAND_PRIORITY, JSON.stringify(context)],
    );
    return { ok: true, taskId: String(res.rows[0].id) };
  } catch (err) {
    ticket.history.length = before.historyLength;
    ticket.state = 'awaiting_approval';
    ticket.reason = before.reason;
    ticket.attempt = before.attempt;
    throw err;
  }
}

/** True when `dir` is inside a git checkout or worktree: some ancestor holds
 * a `.git` FILE (a worktree's pointer) or a `.git` directory with a HEAD. An
 * empty directory that merely happens to be called `.git` is not a checkout. */
export function insideCheckout(dir: string): boolean {
  for (let at = dir; ; at = dirname(at)) {
    const dotGit = join(at, '.git');
    if (existsSync(dotGit) && (!statSync(dotGit).isDirectory() || existsSync(join(dotGit, 'HEAD')))) return true;
    if (dirname(at) === at) return false;
  }
}

function readJournal(scratch: string): JournalEntry[] {
  try {
    return readFileSync(join(scratch, 'journal.jsonl'), 'utf8')
      .split('\n').filter(Boolean).map((line) => JSON.parse(line) as JournalEntry);
  } catch {
    return [];
  }
}

/** Where a row's result card is (the ticket's "result pointer"), or null. */
export function resultPointerOf(row: { context: unknown }): string | null {
  const scratch = ((row.context ?? {}) as ErrandContext).scratch_dir;
  return scratch ? join(scratch, 'card.json') : null;
}

export function readCard(pointer: string): ResultCard {
  return JSON.parse(readFileSync(pointer, 'utf8')) as ResultCard;
}

export interface ErrandLaneDeps {
  worker: ErrandWorker;
  web: ReadOnlyWeb;
  /** The household as trusted code knows it. Fact VALUES come from here at
   * run time; they are never copied onto the queue row. */
  household: Household;
  scratchRoot?: string;
  now?: () => Date;
  /** The live ticket for an errand id, as the ticket's owner holds it right now. REQUIRED: the row carries only a
   * snapshot taken at enqueue, so a "no" said after that is seen here, not there. No live ticket = no start. */
  liveTicket: (errandId: string) => ErrandTicket | undefined;
  /** Tests only: sees each outbound event's full text as it happens. The journal on disk never holds the text. */
  observe?: (taskId: string, event: OutboundEvent) => void;
}

export interface ErrandLane {
  runner: KindRunner;
  /** Make this lane the executor's runner for the errand profile. */
  register(): void;
  /** Resolves when the run for `taskId` has reported (or was killed). */
  settled(taskId: string): Promise<void>;
  /** Simulate the executor process dying mid-run: every in-flight run stops
   * where it is and reports NOTHING, exactly as a killed process would. */
  kill(): void;
  /** Per-errand stop, at any stage. Ends this errand's live run (the worker is told to stop, nothing more is sent, a
   * "stopped" card is written). Returns what it found: 'running' (a live run was ended), 'finished' (it had already
   * reported), or 'not_running' (nothing of this errand's is live here). It never refuses and never throws. */
  stop(errandId: string): 'running' | 'finished' | 'not_running';
}

export type StopResult =
  | { ok: true; stage: 'before_start' | 'running' | 'finished'; state: ErrandTicket['state'] }
  | { ok: false; reason: string };

/**
 * Stop one errand, whatever stage it is at. The ONLY refusal is identity (the person who asked stops it); there is no
 * stage that refuses: not started (it never begins), running (the live run is ended), finished (a harmless no-op that
 * says so). A second stop is also a no-op.
 */
export function stopErrand(ticket: ErrandTicket, by: Requester, lane: Pick<ErrandLane, 'stop'>): StopResult {
  if (!isResolvedRequester(by) || by.memberId === null || by.memberId !== ticket.requester.memberId) {
    return { ok: false, reason: 'Only the person who asked can stop this errand.' };
  }
  const seen = lane.stop(ticket.id);
  if (seen === 'finished') return { ok: true, stage: 'finished', state: ticket.state };
  if (ticket.state === 'done' || ticket.state === 'failed' || ticket.state === 'cancelled') {
    return { ok: true, stage: ticket.workerStarted ? 'finished' : 'before_start', state: ticket.state };
  }
  const stage = seen === 'running' || ticket.workerStarted ? 'running' : 'before_start';
  ticket.approvedHash = null;
  ticket.approvedLine = null;
  transition(ticket, 'cancelled', stage === 'running'
    ? 'the adult stopped the errand while it was running; the worker was told to stop'
    : 'the adult stopped the errand before it started; nothing was sent');
  return { ok: true, stage, state: ticket.state };
}

export function createErrandLane(deps: ErrandLaneDeps): ErrandLane {
  // Runs THIS executor process started and still owns. A running errand row
  // that is not in here has no live owner: its executor is gone.
  const owned = new Set<string>();
  const runs = new Map<string, Promise<void>>();
  const killSwitch = new AbortController();
  // One stop switch per errand id, made before the first await after the start check, so a stop can never fall in a gap.
  const stops = new Map<string, AbortController>();
  const finished = new Set<string>();

  const runner: KindRunner = {
    async spawn(pool, cfg, task) {
      const ctx = (task.context ?? {}) as ErrandContext;
      const ticket = ctx.errand;
      const refuse = (reason: string): Promise<boolean> =>
        reportTransition(pool, cfg.runtimeId, task, 'failed', reason);
      if (task.work_dir) {
        await refuse('an errand never gets a checkout, but this row carries a work_dir; refusing to start');
        return;
      }
      if (ERRAND_PROFILE.mounts.length > 0) {
        await refuse('the errand worker profile lists a mount; an errand worker gets none; refusing to start');
        return;
      }
      if (ctx.lane !== 'errand:cloud') {
        await refuse(`lane "${ctx.lane}" does not run here; a night errand waits for the night model`);
        return;
      }
      if (!ticket?.plan || !approvalStillHolds(ticket, deps.household)) {
        await refuse('what would leave the box no longer matches what the adult approved; ' +
          'nothing was sent and a new yes is needed');
        return;
      }
      // An approval hash alone is not a go: a yes that was later withdrawn must not start. The LIVE ticket decides, not
      // the snapshot on the row; the snapshot is checked too, for a row that was forced onto the queue. Fail closed: no
      // way to read the live ticket, no live ticket, or one that no longer carries the SAME yes = withdrawn, never the
      // snapshot. The reasons are fixed words and a state name: nothing the requester said is stored.
      const live = typeof deps.liveTicket === 'function' ? deps.liveTicket(ticket.id) : undefined;
      if (!live) {
        await refuse('withdrawn: there is no live ticket for this errand, so its yes cannot be confirmed; nothing was sent');
        return;
      }
      for (const seen of [ticket, live]) {
        if (seen.state !== 'awaiting_approval' && seen.state !== 'running') {
          await refuse(`withdrawn: the errand is "${seen.state}", not waiting on an adult's yes; nothing was sent`);
          return;
        }
      }
      if (live.approvedHash !== ticket.approvedHash || !approvalStillHolds(live, deps.household)) {
        await refuse('withdrawn: the live ticket no longer carries the yes this row was queued with; nothing was sent');
        return;
      }
      live.workerStarted = true;   // no await since the check above: from here a stop ends the live run, not the queue row
      const stopSwitch = new AbortController();
      stops.set(ticket.id, stopSwitch);
      const scratch = mkdtempSync(join(deps.scratchRoot ?? tmpdir(), 'zoe-errand-'));
      if (insideCheckout(scratch)) {
        stops.delete(ticket.id);
        await refuse(`scratch directory ${scratch} sits inside a git checkout; an errand worker never sees the repo`);
        return;
      }
      const startedOk = await reportTransition(pool, cfg.runtimeId, task, 'running',
        `errand worker started in scratch directory ${scratch}: no repo, no memory, read-only web on the approved sites`,
        { workerPid: process.pid, contextMerge: { scratch_dir: scratch } });
      if (!startedOk) { stops.delete(ticket.id); return; }
      owned.add(task.id);
      const running: TaskRow = { ...task, status: 'running', context: { ...ctx, scratch_dir: scratch } };
      const pointer = join(scratch, 'card.json');
      // The live ticket follows the queue row to its end, so a caller holding the ticket sees the terminal state and where the
      // card is (and a later stop sees a finished errand, not a running one). Skipped if a stop already ended it.
      const settleLive = (to: 'done' | 'failed', reason: string): void => {
        if (live.state !== 'running') return;
        live.resultPointer = pointer;
        transition(live, to, reason);
      };
      const scrubber = makeScrubber(deps.household, ticket.tickedFactIds);
      const budgets = {
        // The executor's own runtime budget: the row's max_runtime, else the
        // lane's worker timeout, and never past the errand ceiling.
        wallClockMs: Math.min(maxRuntimeMs(ctx.max_runtime) ?? cfg.workerTimeoutMs, ERRAND_MAX_WALL_CLOCK_MS),
        pageCap: ticket.plan.pageCap,
        subRunCap: ticket.plan.subRunCap,
      };
      runs.set(task.id, (async () => {
        try {
          const run = await runErrand({
            manifest: buildManifest(ticket, deps.household),
            profile: ERRAND_PROFILE,
            worker: deps.worker,
            web: deps.web,
            scrubber,
            budgets,
            signal: killSwitch.signal,
            stopSignal: stopSwitch.signal,
            now: deps.now,
            // Shape and digest only: an event's text carries the requester's own words and the scratch directory stays.
            journal: (event) => {
              deps.observe?.(task.id, event);
              appendFileSync(join(scratch, 'journal.jsonl'),
                `${JSON.stringify(journalEntry(event, scrubber.findLeak(event.text) === null))}\n`);
            },
          });
          const card = buildCard(ticket, run, scrubber);
          writeFileSync(pointer, JSON.stringify(card, null, 2));
          if (run.outcome === 'failed') {
            settleLive('failed', 'the errand produced nothing that could be checked; the card says what was and was not done');
            await failOrRequeue(pool, cfg, running,
              `errand produced nothing that could be checked (${run.labels.join('; ') || 'no sourced claim'}); card at ${pointer}`);
          } else {
            settleLive('done', `the errand finished (${run.outcome}); the card has the sourced answer`);
            await reportTransition(pool, cfg.runtimeId, running, 'completed',
              `errand ${run.outcome}: structured result checked by code ` +
                `(${run.claims.length} sourced claims kept, ${run.dropped.length} dropped); card at ${pointer}`,
              { result: { ok: true, outcome: run.outcome, result_pointer: pointer, summary: card.answer } });
          }
        } catch (err) {
          if (err instanceof RunKilled) return; // a killed process reports nothing
          if (err instanceof RunStopped) {
            writeFileSync(pointer, JSON.stringify(buildInterruptedCard(ticket, readJournal(scratch), 'stopped'), null, 2));
            if (live.state === 'running') live.resultPointer = pointer;
            await reportTransition(pool, cfg.runtimeId, running, 'failed',
              `stopped by the adult; nothing more was sent and it was not run again; card at ${pointer}`);
            return;
          }
          settleLive('failed', 'the errand harness stopped with an error; nothing more was sent');
          await failOrRequeue(pool, cfg, running, `errand harness stopped with an error (${err instanceof Error ? err.name : 'non-error'}); the details are not recorded`);
        } finally {
          owned.delete(task.id);
          stops.delete(ticket.id);
          if (!killSwitch.signal.aborted) finished.add(ticket.id); // a killed process finished nothing
        }
      })());
    },

    async reapRunning(pool, cfg, row) {
      if (owned.has(row.id)) return 0;
      const ctx = (row.context ?? {}) as ErrandContext;
      let where = 'no card could be written';
      const pointer = resultPointerOf(row);
      if (ctx.errand && pointer && ctx.scratch_dir && existsSync(ctx.scratch_dir)) {
        const card = buildInterruptedCard(ctx.errand, readJournal(ctx.scratch_dir));
        writeFileSync(pointer, JSON.stringify(card, null, 2));
        where = `interrupted card at ${pointer}`;
      }
      const liveTicket = ctx.errand && typeof deps.liveTicket === 'function' ? deps.liveTicket(ctx.errand.id) : undefined;
      if (liveTicket && liveTicket.state === 'running') {
        if (where !== 'no card could be written') liveTicket.resultPointer = pointer;
        transition(liveTicket, 'failed', 'interrupted: the errand worker\'s run was lost part-way; it is never run a second time');
      }
      // failOrRequeue asks the errand profile, which says: never a second run.
      await failOrRequeue(pool, cfg, row,
        `interrupted: the errand worker's run was lost part-way (the executor stopped or was killed). ` +
          `An errand is never run a second time; ${where}`);
      return 1;
    },
  };

  return {
    runner,
    register: () => registerRunner('errand', runner),
    settled: (taskId) => runs.get(taskId) ?? Promise.resolve(),
    stop: (errandId) => {
      const sw = stops.get(errandId);
      if (sw) { sw.abort(); return 'running'; }
      return finished.has(errandId) ? 'finished' : 'not_running';
    },
    kill: () => {
      killSwitch.abort();
      owned.clear();
    },
  };
}
