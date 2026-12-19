/**
 * No subscription linked: a read-only errand waits for the night model, or is
 * refused. In this lab that is a STATE and a SENTENCE. No model is run, no
 * queue row is written and nothing is fetched: how well the night model does
 * this job is unmeasured, and must be measured in its own lab cell before it
 * is promised to anyone.
 *
 * The night window is already full, so night errands are capped (one a night)
 * and are the first thing dropped.
 *
 * LAB ONLY.
 */
import { approvalStillHolds } from './manifest.ts';
import { transition, type ErrandTicket, type Household } from './ticket.ts';

export const NIGHT_ERRAND_CAP = 1;

/** Which errands are waiting for which night. In the lab, a plain map. */
export type NightBook = Map<string, string[]>;

export const NIGHT_SENTENCE = 'I can do that overnight; it will be on the panel in the morning.';
export const NIGHT_FULL_SENTENCE =
  'I can only take one errand a night without a subscription, and tonight\'s is taken. Ask me again tomorrow.';

export function queueForNight(
  ticket: ErrandTicket,
  household: Household,
  book: NightBook,
  night: string,
): { ok: boolean; sentence: string } {
  if (ticket.lane !== 'errand:night') {
    return { ok: false, sentence: 'This errand is not a night errand.' };
  }
  if (ticket.state !== 'awaiting_approval' || !approvalStillHolds(ticket, household)) {
    return { ok: false, sentence: 'I need a yes to what I would look up before I can put this in tonight\'s list.' };
  }
  const waiting = book.get(night) ?? [];
  if (waiting.length >= NIGHT_ERRAND_CAP) {
    transition(ticket, 'cancelled',
      `refused: no subscription is linked and the night lane already holds ${NIGHT_ERRAND_CAP} errand for ${night}`);
    return { ok: false, sentence: NIGHT_FULL_SENTENCE };
  }
  book.set(night, [...waiting, ticket.id]);
  transition(ticket, 'waiting_external',
    `no subscription is linked: waiting for the night model on ${night} (nothing has been sent or looked up)`);
  return { ok: true, sentence: NIGHT_SENTENCE };
}
