/**
 * The errand ticket: one household errand as a ticket type on the executor.
 *
 * First slice, one kind only: "research a purchase" (compare up to five
 * options against stated criteria, read-only, with sources).
 *
 * The ticket is plain data. Before the adult says yes it lives only here;
 * after the yes it rides the SAME queue as engineering work, as an
 * `agent_task_queue` row whose context carries `kind: 'errand'`, its own lane
 * value and this ticket (see lane.ts `enqueueErrand`).
 *
 * LAB ONLY. The household, its members and its facts are a simulation handed
 * in by the caller; nothing here reads memory, the people graph or any live
 * store.
 */
import { randomUUID } from 'node:crypto';
import { requireReason } from '../queue.ts';
import { checkPublicUrl } from './web.ts';

export type Role = 'adult' | 'child' | 'guest' | 'unknown';

export interface Member {
  id: string;
  role: Exclude<Role, 'unknown'>;
}

/** One thing the household knows about itself. `forgotten` items are barred
 * from every manifest, ticked or not. */
export interface HouseholdFact {
  id: string;
  /** How the fact is named to the adult, e.g. "suburb". Never the value. */
  label: string;
  value: string;
  forgotten?: boolean;
}

export interface Household {
  members: readonly Member[];
  facts: readonly HouseholdFact[];
}

/**
 * Who may do what with errands, per role.
 *
 * A SIMPLE TABLE FOR THE LAB. This is exactly where the admin-set permissions
 * model plugs in (profile x area "errands" x action, per device): replace the
 * lookup in `mayCreate` / `mayApprove` with a call into that model. The roles
 * and the defaults (adults all; children, guests and unknown voices none)
 * come from the design; an admin may later widen read-only research per
 * profile, but the refusal-with-a-reason shape stays.
 */
export const ERRAND_PERMISSIONS: Readonly<Record<Role, {
  create_read_only: boolean;
  approve_disclosure: boolean;
  see_results: boolean;
}>> = Object.freeze({
  adult: { create_read_only: true, approve_disclosure: true, see_results: true },
  child: { create_read_only: false, approve_disclosure: false, see_results: false },
  guest: { create_read_only: false, approve_disclosure: false, see_results: false },
  unknown: { create_read_only: false, approve_disclosure: false, see_results: false },
});

const REFUSAL: Readonly<Record<Role, string>> = Object.freeze({
  adult: '',
  child: 'Errands are for the adults of the house, so I have not started this one. Ask a grown-up to ask me.',
  guest: 'Errands are for the people who live here, so I have not started this one.',
  unknown: 'I could not tell who was asking, so I have not started this errand.',
});

/** A requester as resolved by trusted code. */
export interface Requester {
  memberId: string | null;
  role: Role;
}

// Every Requester that `resolveRequester` produced. `createErrand` and
// `decide` accept only these objects, so a requester can never arrive as a
// model argument or a hand-built literal: it has to come from the resolver.
const resolved = new WeakSet<Requester>();

/**
 * Resolve who is asking from the identity signal the trusted voice / sign-in
 * code produced (a verified member id, or nothing). An id that is not a member
 * of this household resolves to `unknown`, never to a guessed role.
 */
export function resolveRequester(
  household: Household,
  signal: { verifiedMemberId?: string | null },
): Requester {
  const member = household.members.find((m) => m.id === signal.verifiedMemberId);
  const requester: Requester = Object.freeze(
    member ? { memberId: member.id, role: member.role } : { memberId: null, role: 'unknown' as const },
  );
  resolved.add(requester);
  return requester;
}

export function isResolvedRequester(value: unknown): value is Requester {
  return typeof value === 'object' && value !== null && resolved.has(value as Requester);
}

export const ERRAND_KINDS = Object.freeze(['research_purchase'] as const);
export type ErrandKind = (typeof ERRAND_KINDS)[number];

export type ErrandState =
  | 'draft' | 'planned' | 'awaiting_approval' | 'running' | 'waiting_external'
  | 'needs_owner' | 'done' | 'failed' | 'cancelled';

const NEXT: Readonly<Record<ErrandState, readonly ErrandState[]>> = Object.freeze({
  draft: ['planned', 'cancelled'],
  planned: ['awaiting_approval', 'cancelled', 'failed'],
  awaiting_approval: ['running', 'waiting_external', 'planned', 'cancelled'],
  running: ['done', 'failed', 'needs_owner', 'cancelled', 'awaiting_approval'],
  waiting_external: ['running', 'cancelled', 'failed'],
  needs_owner: ['running', 'cancelled', 'failed'],
  done: [],
  failed: [],
  cancelled: [],
});

/** `errand:cloud` = the buyer's own subscription worker. `errand:night` = the
 * local night model (no subscription). Neither is an engineering lane value. */
export type ErrandLane = 'errand:cloud' | 'errand:night';

export interface ApprovedPlan {
  /** Read-only verbs only in this slice. */
  verbs: readonly ('search' | 'read')[];
  /** Hostnames the worker may read. Nothing else is fetched. */
  allowedDomains: readonly string[];
  pageCap: number;
  subRunCap: number;
  /** Wall-clock budget in the executor's own `max_runtime` form ("20m"). */
  deadline: string;
  /** Always zero in this slice: no tool exists that can spend. */
  spendCap: 0;
}

export interface ErrandTicket {
  id: string;
  kind: ErrandKind;
  requester: Requester;
  /** The requester's own words. Never shown to a worker unscrubbed. */
  goal: string;
  doneWhen: string;
  criteria: readonly string[];
  plan: ApprovedPlan | null;
  /** Ids of the household facts the adult ticked for THIS errand. */
  tickedFactIds: readonly string[];
  /** Hash of the manifest last shown to the adult; null until one is shown. */
  manifestHash: string | null;
  /** The hash frozen at the yes; null until approved. */
  approvedHash: string | null;
  /** The plain sentence the adult approved, kept for the result card. */
  approvedLine: string | null;
  lane: ErrandLane | null;
  state: ErrandState;
  /** The reason for the current state. Every transition must give one. */
  reason: string;
  history: { from: ErrandState; to: ErrandState; reason: string }[];
  /** Where the result card is, once there is one. */
  resultPointer: string | null;
  /** Kernel approval record ids. Empty in the lab: the kernel approval record
   * is not landed, and is a prerequisite for anything beyond read-only. */
  approvals: readonly string[];
  attempt: number;
  /** True once the lane has begun this errand's worker. Until then a queued errand can still be cancelled. */
  workerStarted: boolean;
}

export function transition(ticket: ErrandTicket, to: ErrandState, reason: string): void {
  requireReason(reason);
  if (!NEXT[ticket.state].includes(to)) {
    throw new Error(`errand ${ticket.id}: no move from "${ticket.state}" to "${to}"`);
  }
  ticket.history.push({ from: ticket.state, to, reason });
  ticket.state = to;
  ticket.reason = reason;
}

export const MAX_CRITERIA = 8;
export const MAX_PAGE_CAP = 20;
export const MAX_SUB_RUNS = 4;
export const MAX_OPTIONS = 5;

export type CreateOutcome =
  | { ok: true; ticket: ErrandTicket }
  | { ok: false; reason: string };

/**
 * Turn a request into a draft ticket, or refuse with a reason the house can
 * be told. The requester must be one `resolveRequester` produced.
 */
export function createErrand(
  requester: Requester,
  request: { kind: string; goal: string; doneWhen: string; criteria: readonly string[] },
): CreateOutcome {
  if (!isResolvedRequester(requester)) {
    return { ok: false, reason: 'The requester was not resolved by trusted code, so no errand was created.' };
  }
  if (!ERRAND_PERMISSIONS[requester.role].create_read_only) {
    return { ok: false, reason: REFUSAL[requester.role] };
  }
  if (!(ERRAND_KINDS as readonly string[]).includes(request.kind)) {
    return { ok: false, reason: `I cannot run that kind of errand yet ("${request.kind}").` };
  }
  const criteria = request.criteria.map((c) => c.trim()).filter(Boolean);
  if (!request.goal.trim() || !request.doneWhen.trim() || criteria.length === 0) {
    return { ok: false, reason: 'I need what to look for, what counts as done, and at least one thing to compare on.' };
  }
  if (criteria.length > MAX_CRITERIA) {
    return { ok: false, reason: `That is more than ${MAX_CRITERIA} things to compare on; please pick the ones that matter most.` };
  }
  return {
    ok: true,
    ticket: {
      id: randomUUID(),
      kind: request.kind as ErrandKind,
      requester,
      goal: request.goal.trim(),
      doneWhen: request.doneWhen.trim(),
      criteria,
      plan: null,
      tickedFactIds: [],
      manifestHash: null,
      approvedHash: null,
      approvedLine: null,
      lane: null,
      state: 'draft',
      reason: 'created from an adult\'s request',
      history: [],
      resultPointer: null,
      approvals: [],
      attempt: 0,
      workerStarted: false,
    },
  };
}

const HOSTNAME_RE = /^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$/;

/**
 * Attach the plan and choose the lane. With no subscription linked the errand
 * goes to the night lane (see night.ts); it is never sent to a cloud worker.
 */
export function planErrand(
  ticket: ErrandTicket,
  plan: Omit<ApprovedPlan, 'spendCap' | 'verbs'> & { spendCap?: number; verbs?: readonly string[] },
  opts: { subscriptionLinked: boolean },
): void {
  // Only a draft is planned for the first time; a "planned" ticket (sent back by a "change" or a stale yes) is
  // re-planned in place. Any other state refuses BEFORE the plan is touched.
  if (ticket.state !== 'draft' && ticket.state !== 'planned') {
    throw new Error(`errand ${ticket.id}: no move from "${ticket.state}" to "planned"`);
  }
  const verbs = plan.verbs ?? ['search', 'read'];
  if (verbs.some((v) => v !== 'search' && v !== 'read')) {
    throw new Error('This slice is read-only: the only verbs are search and read.');
  }
  if ((plan.spendCap ?? 0) !== 0) {
    throw new Error('This slice cannot spend: the spend cap is zero.');
  }
  if (plan.allowedDomains.length === 0 ||
      plan.allowedDomains.some((d) => !HOSTNAME_RE.test(d) || !checkPublicUrl(`https://${d}/`).ok)) {
    throw new Error('The plan needs at least one allowed site, each a plain public hostname.');
  }
  if (!Number.isInteger(plan.pageCap) || plan.pageCap < 1 || plan.pageCap > MAX_PAGE_CAP) {
    throw new Error(`The page cap must be between 1 and ${MAX_PAGE_CAP}.`);
  }
  if (!Number.isInteger(plan.subRunCap) || plan.subRunCap < 1 || plan.subRunCap > MAX_SUB_RUNS) {
    throw new Error(`The sub-run cap must be between 1 and ${MAX_SUB_RUNS}.`);
  }
  if (!/^\d+\s*[smh]$/i.test(plan.deadline.trim())) {
    throw new Error('The deadline must look like "20m", "45s" or "1h".');
  }
  ticket.plan = Object.freeze({
    verbs: Object.freeze(verbs as ('search' | 'read')[]),
    allowedDomains: Object.freeze([...plan.allowedDomains]),
    pageCap: plan.pageCap,
    subRunCap: plan.subRunCap,
    deadline: plan.deadline.trim(),
    spendCap: 0 as const,
  });
  ticket.lane = opts.subscriptionLinked ? 'errand:cloud' : 'errand:night';
  const reason = opts.subscriptionLinked
    ? 'plan attached: read-only, named sites, page cap, deadline, nothing to spend'
    : 'plan attached; no subscription is linked, so this can only run on the night model';
  if (ticket.state === 'planned') {
    // A new plan is a new manifest: nothing shown or approved before it may carry over.
    ticket.manifestHash = null;
    ticket.approvedHash = null;
    ticket.approvedLine = null;
    ticket.history.push({ from: 'planned', to: 'planned', reason });
    ticket.reason = reason;
    return;
  }
  transition(ticket, 'planned', reason);
}
