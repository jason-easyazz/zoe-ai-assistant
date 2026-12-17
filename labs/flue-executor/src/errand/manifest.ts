/**
 * The disclosure manifest and the line the adult approves.
 *
 * Minimum-disclosure rule (design section 2): nothing leaves the box unless
 * it is on the manifest; the manifest is built by CODE from the ticket, never
 * by a model; household facts are off by default and replaced by placeholders;
 * a forgotten item can never be on a manifest; the manifest hash is frozen at
 * the yes, and a changed manifest needs a new yes.
 *
 * No function in this file takes model output. The only inputs are the
 * ticket, the household (trusted, on the box) and the facts the adult ticked.
 *
 * LAB ONLY.
 */
import { createHash } from 'node:crypto';
import {
  ERRAND_PERMISSIONS, isResolvedRequester, transition,
  type ErrandTicket, type Household, type HouseholdFact, type Requester,
} from './ticket.ts';

export interface Manifest {
  errandId: string;
  kind: string;
  lane: string;
  /** Who receives the request text. */
  recipient: string;
  /** The request as it will be sent: the adult's words with every unticked
   * household fact replaced by a placeholder. */
  request: { goal: string; doneWhen: string; criteria: string[] };
  /** Ticked facts, sent with their values. */
  sent: { label: string; value: string }[];
  /** Labels (never values) of household facts that stay on the box. */
  withheld: string[];
  /** Labels whose value appeared in the adult's words and was swapped out. */
  replacedInRequest: string[];
  allowedDomains: string[];
  pageCap: number;
  deadline: string;
  spendCap: 0;
}

export class ManifestError extends Error {}

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

/** Match a fact value as written, case-insensitively, tolerant of spacing,
 * and not inside a longer word. */
function valuePattern(value: string): RegExp {
  const body = value.trim().split(/\s+/).map(escapeRegExp).join('\\s+');
  return new RegExp(`(?<![\\p{L}\\p{N}])${body}(?![\\p{L}\\p{N}])`, 'giu');
}

export interface Scrubber {
  /** Replace every withheld fact value with its placeholder. */
  scrub(text: string): { text: string; replaced: string[] };
  /** Label of the first withheld fact found in `text`, or null. */
  findLeak(text: string): string | null;
}

/**
 * The scrubber for one errand: every household fact that was NOT ticked (and
 * every forgotten one, ticked or not) is withheld. Longer values go first so
 * a street address is swapped whole before a name inside it.
 */
export function makeScrubber(household: Household, tickedFactIds: readonly string[]): Scrubber {
  const ticked = new Set(tickedFactIds);
  const withheld = household.facts
    .filter((f) => f.forgotten || !ticked.has(f.id))
    .filter((f) => f.value.trim().length > 0)
    .sort((a, b) => b.value.length - a.value.length);
  return {
    scrub(text) {
      const replaced: string[] = [];
      let out = text;
      for (const fact of withheld) {
        // A forgotten item is swapped for a neutral mark: even its label is
        // not named to anyone off the box.
        const next = out.replace(valuePattern(fact.value), fact.forgotten ? '[removed]' : `[${fact.label}]`);
        if (next !== out && !fact.forgotten) replaced.push(fact.label);
        out = next;
      }
      return { text: out, replaced };
    },
    findLeak(text) {
      for (const fact of withheld) {
        if (valuePattern(fact.value).test(text)) return fact.forgotten ? 'forgotten detail' : fact.label;
      }
      return null;
    },
  };
}

/**
 * Build the manifest from the ticket. Throws when a ticked fact is unknown or
 * forgotten, or when the ticket has no plan yet.
 */
export function buildManifest(ticket: ErrandTicket, household: Household): Manifest {
  if (!ticket.plan || !ticket.lane) throw new ManifestError('The errand has no plan yet.');
  const byId = new Map<string, HouseholdFact>(household.facts.map((f) => [f.id, f]));
  const sent: Manifest['sent'] = [];
  for (const id of ticket.tickedFactIds) {
    const fact = byId.get(id);
    if (!fact) throw new ManifestError(`"${id}" is not something this household knows; it cannot be sent.`);
    if (fact.forgotten) {
      throw new ManifestError(`"${fact.label}" was forgotten; a forgotten item can never be sent.`);
    }
    sent.push({ label: fact.label, value: fact.value });
  }
  const scrubber = makeScrubber(household, ticket.tickedFactIds);
  const replaced = new Set<string>();
  const clean = (text: string): string => {
    const result = scrubber.scrub(text);
    result.replaced.forEach((label) => replaced.add(label));
    return result.text;
  };
  const request = {
    goal: clean(ticket.goal),
    doneWhen: clean(ticket.doneWhen),
    criteria: ticket.criteria.map(clean),
  };
  const ticked = new Set(ticket.tickedFactIds);
  return {
    errandId: ticket.id,
    kind: ticket.kind,
    lane: ticket.lane,
    recipient: ticket.lane === 'errand:cloud'
      ? 'the cloud worker on your subscription'
      : 'nobody: the night model runs on the box',
    request,
    sent: sent.sort((a, b) => a.label.localeCompare(b.label)),
    // Forgotten items are not even named: naming one would be remembering it.
    withheld: household.facts
      .filter((f) => !ticked.has(f.id) && !f.forgotten)
      .map((f) => f.label)
      .sort(),
    replacedInRequest: [...replaced].sort(),
    allowedDomains: [...ticket.plan.allowedDomains].sort(),
    pageCap: ticket.plan.pageCap,
    deadline: ticket.plan.deadline,
    spendCap: 0,
  };
}

function canonical(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonical).join(',')}]`;
  if (value && typeof value === 'object') {
    const entries = Object.entries(value as Record<string, unknown>).sort(([a], [b]) => (a < b ? -1 : 1));
    return `{${entries.map(([k, v]) => `${JSON.stringify(k)}:${canonical(v)}`).join(',')}}`;
  }
  return JSON.stringify(value);
}

export function hashManifest(manifest: Manifest): string {
  return createHash('sha256').update(canonical(manifest)).digest('hex');
}

function list(items: string[]): string {
  if (items.length <= 1) return items.join('');
  return `${items.slice(0, -1).join(', ')} and ${items[items.length - 1]}`;
}

/** The plain sentence the adult says yes or no to. Built from the manifest
 * alone, so the words and the hash can never describe different things. */
export function approvalLine(manifest: Manifest): string {
  const sentItems = [
    manifest.replacedInRequest.length
      ? `your request in your words (with ${list(manifest.replacedInRequest.map((l) => `your ${l}`))} swapped for a placeholder)`
      : 'your request in your words',
    ...manifest.sent.map((s) => `your ${s.label}`),
  ];
  const notSent = [...manifest.withheld.map((label) => `your ${label}`), 'anything I remember about the family'];
  const where = manifest.lane === 'errand:cloud'
    ? `To do this I will send to ${manifest.recipient}: ${list(sentItems)}.`
    : `To do this nothing goes to a cloud service; the night model on the box will work from ${list(sentItems)}.`;
  return [
    where,
    `Not sent: ${list(notSent)}.`,
    `I will only read ${list(manifest.allowedDomains)}, at most ${manifest.pageCap} pages, and I cannot buy or sign in to anything.`,
    'The sites I visit will see the searches.',
  ].join(' ');
}

/** Show the adult what will leave the box. Records the hash that was shown. */
export function presentForApproval(
  ticket: ErrandTicket,
  household: Household,
  tickedFactIds: readonly string[] = [],
): { manifest: Manifest; hash: string; line: string } {
  ticket.tickedFactIds = [...tickedFactIds];
  const manifest = buildManifest(ticket, household);
  const hash = hashManifest(manifest);
  ticket.manifestHash = hash;
  ticket.approvedHash = null;
  ticket.approvedLine = null;
  if (ticket.state !== 'awaiting_approval') {
    transition(ticket, 'awaiting_approval', 'showed the adult what would leave the box; waiting for yes or no');
  }
  return { manifest, hash, line: approvalLine(manifest) };
}

export type Decision =
  | { ok: true; state: 'approved' | 'cancelled' | 'planned' }
  | { ok: false; reason: string };

/**
 * Record the adult's answer to the line they were shown. `shownHash` is the
 * hash of the manifest that was on screen: a yes to an older manifest is not
 * a yes to this one.
 */
export function decide(
  ticket: ErrandTicket,
  household: Household,
  by: Requester,
  answer: 'yes' | 'no' | 'change',
  shownHash: string,
): Decision {
  // A "no" also works on an approved errand that is queued but whose worker has not begun. Stopping is a separate,
  // always-available act (`stopErrand` in lane.ts): it never depends on the stage.
  const queuedNotStarted = ticket.state === 'running' && !ticket.workerStarted;
  if (ticket.state !== 'awaiting_approval' && !(answer === 'no' && queuedNotStarted)) {
    return { ok: false, reason: ticket.state === 'running' && answer === 'no'
      ? 'This errand has already started; answering no no longer applies, but stopping it always works.'
      : 'This errand is not waiting for an answer.' };
  }
  if (!isResolvedRequester(by) || !ERRAND_PERMISSIONS[by.role].approve_disclosure) {
    return { ok: false, reason: 'Only an adult of the house can approve what leaves the box.' };
  }
  if (by.memberId !== ticket.requester.memberId) {
    // Lab rule: the requester answers. An admin answering for someone else is
    // an admin-permissions row, not built here.
    return { ok: false, reason: 'Only the person who asked can answer for this errand.' };
  }
  if (answer === 'no') {
    ticket.approvedHash = null;
    ticket.approvedLine = null;
    transition(ticket, 'cancelled', 'the adult said no to what would leave the box; nothing was sent');
    return { ok: true, state: 'cancelled' };
  }
  if (answer === 'change') {
    ticket.manifestHash = null;
    transition(ticket, 'planned', 'the adult asked to change what would be sent; nothing was sent');
    return { ok: true, state: 'planned' };
  }
  const current = hashManifest(buildManifest(ticket, household));
  if (shownHash !== ticket.manifestHash || shownHash !== current) {
    ticket.manifestHash = null;
    transition(ticket, 'planned',
      'what would leave the box changed after it was shown, so that yes does not count; it must be shown again');
    return { ok: false, reason: 'What would be sent has changed since you saw it, so I need to show you again.' };
  }
  ticket.approvedHash = current;
  ticket.approvedLine = approvalLine(buildManifest(ticket, household));
  return { ok: true, state: 'approved' };
}

/**
 * True only when the manifest rebuilt from the ticket RIGHT NOW still hashes
 * to the one the adult approved. Called before enqueue and again by the lane
 * before a worker is started.
 */
export function approvalStillHolds(ticket: ErrandTicket, household: Household): boolean {
  if (!ticket.approvedHash) return false;
  try {
    return hashManifest(buildManifest(ticket, household)) === ticket.approvedHash;
  } catch {
    return false;
  }
}
