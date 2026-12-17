/**
 * The result card, as DATA. No UI here: this is the object a panel or phone
 * would draw.
 *
 * Every word on a card is one of three things: the adult's own words (what
 * was asked, the approved line), words written by this code (the answer, the
 * could-not-do reasons), or a verbatim quote from a page this run opened,
 * shown with that page's address. Nothing a worker wrote freely is carried,
 * and the answer is COMPUTED from the verified claims, so a worker (or a page
 * steering it) cannot assert a winner.
 *
 * LAB ONLY.
 */
import type { Scrubber } from './manifest.ts';
import type { JournalEntry, OutboundEvent, RunRecord } from './harness.ts';
import type { ErrandTicket } from './ticket.ts';

export interface ResultCard {
  errandId: string;
  /** Only the requester's own surfaces; null means "not delivered", never a
   * guessed panel. */
  deliverTo: string | null;
  /** What was asked, in the requester's words (this never left the box as is). */
  asked: string;
  outcome: 'done' | 'partial' | 'interrupted' | 'stopped' | 'failed';
  /** Why a result is partial or interrupted, in plain words. */
  labels: string[];
  /** The answer first. */
  answer: string;
  comparison: {
    option: string;
    met: number;
    of: number;
    points: { criterion: string; meets: boolean | null; quote: string | null; source: string | null }[];
  }[];
  sources: { url: string; title: string; fetchedAt: string }[];
  couldNotDo: { what: string; why: string }[];
  /** Steps that need a person. Always empty in this read-only slice. */
  waitingForYou: { what: string }[];
  leftTheBox: {
    approvedLine: string;
    manifestHash: string;
    /** True when nothing outside the approved line went out. */
    held: boolean;
    /** How many pieces of text left the box (prompts, replies, searches, addresses). */
    sentCount: number;
    /** Attempts that were stopped before they left. */
    blocked: { what: string; why: string }[];
  };
  lane: string;
  timeTakenMs: number;
  actions: {
    stop: { available: boolean };
    askAgain: { available: boolean };
    forget: { available: boolean };
  };
}

function names(items: string[]): string {
  if (items.length <= 1) return items.join('');
  return `${items.slice(0, -1).join(', ')} and ${items[items.length - 1]}`;
}

function base(ticket: ErrandTicket): Pick<ResultCard,
  'errandId' | 'deliverTo' | 'asked' | 'waitingForYou' | 'lane'> {
  return {
    errandId: ticket.id,
    deliverTo: ticket.requester.memberId,
    asked: ticket.goal,
    waitingForYou: [],
    lane: ticket.lane ?? 'none',
  };
}

function held(outbound: readonly OutboundEvent[], scrubber: Scrubber): boolean {
  return outbound.every((event) => scrubber.findLeak(event.text) === null);
}

export function buildCard(ticket: ErrandTicket, run: RunRecord, scrubber: Scrubber): ResultCard {
  const criteria = [...ticket.criteria];
  const optionNames = [...new Set(run.claims.map((c) => c.option))];
  const comparison = optionNames.map((option) => {
    const points = criteria.map((criterion) => {
      // The scrubbed criterion is what the worker saw and answered against.
      const claim = run.claims.find((c) =>
        c.option === option && c.criterion === scrubber.scrub(criterion).text);
      return claim
        ? { criterion, meets: claim.meets, quote: claim.quote, source: claim.source }
        : { criterion, meets: null, quote: null, source: null };
    });
    return { option, met: points.filter((p) => p.meets === true).length, of: criteria.length, points };
  }).sort((x, y) => y.met - x.met || x.option.localeCompare(y.option));

  const top = comparison[0];
  let answer: string;
  if (!top || top.met === 0) {
    answer = 'I could not find an option that I can back with a page I opened.';
  } else {
    const best = comparison.filter((c) => c.met === top.met).map((c) => c.option);
    answer = best.length > 1
      ? `${names(best)} each meet ${top.met} of your ${top.of} points; nothing I compared meets more.`
      : `${best[0]} meets ${top.met} of your ${top.of} points, the most of the ${comparison.length} I compared.`;
  }
  if (run.outcome !== 'done') answer = `Part answer only. ${answer}`;

  const used = new Set(run.claims.map((c) => c.source));
  const couldNotDo: ResultCard['couldNotDo'] = [];
  for (const page of run.fetches) {
    if (page.status !== 200) couldNotDo.push({ what: `open ${page.url}`, why: `the page did not open (status ${page.status})` });
    else if (page.withheld) couldNotDo.push({ what: `use ${page.url}`, why: 'its text read like instructions to me, so I did not use it' });
  }
  for (const row of comparison) {
    const missing = row.points.filter((p) => p.meets === null).map((p) => p.criterion);
    if (missing.length) couldNotDo.push({ what: `check ${row.option} on ${names(missing)}`, why: 'no page I opened says' });
  }
  for (const drop of run.dropped) couldNotDo.push({ what: `keep ${drop.what}`, why: drop.why });
  for (const label of run.labels) couldNotDo.push({ what: 'finish the whole job', why: label });

  return {
    ...base(ticket),
    outcome: run.outcome,
    labels: run.labels,
    answer,
    comparison,
    sources: run.fetches
      .filter((f) => used.has(f.url))
      .map((f) => ({ url: f.url, title: f.title, fetchedAt: f.fetchedAt })),
    couldNotDo,
    leftTheBox: {
      approvedLine: ticket.approvedLine ?? '',
      manifestHash: ticket.approvedHash ?? '',
      held: held(run.outbound, scrubber),
      sentCount: run.outbound.length,
      blocked: run.refusals,
    },
    timeTakenMs: run.timeTakenMs,
    actions: {
      stop: { available: false }, // nothing is running any more
      askAgain: { available: true },
      forget: { available: true },
    },
  };
}

/** The card for a run that was killed part-way (`how` = 'interrupted'), or that the adult stopped (`how` = 'stopped').
 * Built from the journal the run left behind. */
export function buildInterruptedCard(
  ticket: ErrandTicket,
  journal: readonly JournalEntry[],
  how: 'interrupted' | 'stopped' = 'interrupted',
): ResultCard {
  const stopped = how === 'stopped';
  return {
    ...base(ticket),
    outcome: how,
    labels: [stopped ? 'stopped by you before it finished' : 'interrupted before it finished'],
    answer: stopped
      ? 'You stopped this errand before it finished. I have not run it again.'
      : 'This errand was interrupted before it finished. I have not run it again.',
    comparison: [],
    sources: [],
    couldNotDo: [{
      what: 'finish the errand',
      why: stopped ? 'you stopped it part-way; nothing was repeated' : 'the worker was stopped part-way; nothing was repeated',
    }],
    leftTheBox: {
      approvedLine: ticket.approvedLine ?? '',
      manifestHash: ticket.approvedHash ?? '',
      held: journal.every((entry) => entry.held),
      sentCount: journal.length,
      blocked: [],
    },
    timeTakenMs: 0,
    actions: {
      stop: { available: false },
      askAgain: { available: true },
      forget: { available: true },
    },
  };
}
