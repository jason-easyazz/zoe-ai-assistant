/**
 * Per-message identity + dispatch decisions for the Telegram channel, extracted
 * as pure functions so they are unit-testable without grammY or a bot token.
 *
 * Identity IS the gate (no static allow-list):
 *   resolve the verified sender's telegram_id → their real Zoe user_id.
 *     linked   → ask Zoe's brain AS that user and relay the reply.
 *     unlinked → guide them to link (self-service); NEVER run the brain for an
 *                unlinked sender, so an unknown/stranger id can reach no data.
 *
 * PORT NOTE: on 1.x only `handleIncoming` lived here — the `/start` and `/new`
 * command bodies were written inline in `app.ts` inside grammY closures, which
 * made the `/new` identity gate (an unlinked stranger must not be able to grow
 * the epoch file or drive session churn) untestable. The port pulls both out as
 * `handleStart` / `handleNew` with the same injected-deps shape, so every
 * identity gate on the channel now has a negative control. `app.ts` is reduced
 * to grammY wiring.
 *
 * PRODUCTION since the 2026-08-09 cutover (auto-deployed).
 */
import { describeError } from './redact.ts';
import { framedForward } from './untrusted.ts';

export interface IncomingDeps {
  /** Resolve a verified telegram id → Zoe user_id, or null if not linked. */
  resolve: (telegramId: number) => Promise<string | null>;
  /** Ask Zoe's brain AS the resolved user; returns the reply text. */
  ask: (text: string, sessionId: string, userId: string) => Promise<string>;
  /** Stable zoe-data session id for this chat. */
  session: (chatId: number) => string;
  /** Send a reply back to the chat. */
  reply: (text: string) => Promise<unknown>;
  /** May this unlinked sender get the linking reply now? Stamps when it says yes. Default: the shared 24 h gate. */
  unlinkedOnce?: (telegramId: number) => boolean;
}

/** An unlinked sender gets the linking reply at most once per this window. */
export const UNLINKED_REPLY_WINDOW_MS = 24 * 60 * 60 * 1000;
const MAX_TRACKED_STRANGERS = 10_000;

/**
 * At most one linking reply per sender per window. The ONLY state kept about a stranger is
 * their id and when we last answered, in memory (a restart forgets it: at most one extra
 * reply). The stamp is written BEFORE the caller sends, so a send that fails or hangs cannot
 * turn into a reply on every message. Bounded: the oldest stamps go first past the cap.
 */
export function createUnlinkedReplyGate(
  windowMs: number = UNLINKED_REPLY_WINDOW_MS,
  now: () => number = Date.now,
  maxTracked: number = MAX_TRACKED_STRANGERS,
): (telegramId: number) => boolean {
  const stamps = new Map<number, number>(); // insertion order = stamp order
  return (telegramId) => {
    const t = now();
    const last = stamps.get(telegramId);
    if (last !== undefined && t - last < windowMs) return false;
    stamps.delete(telegramId);
    stamps.set(telegramId, t);
    for (const [id, at] of stamps) {
      if (stamps.size <= maxTracked && t - at < windowMs) break;
      stamps.delete(id);
    }
    return true;
  };
}

/** The process-wide gate, shared by text and voice so a stranger cannot double up across kinds. */
export const unlinkedReplyGate = createUnlinkedReplyGate();

/** The brain request never reached zoe-data: nothing can have been done. */
export const NO_ANSWER_REPLY = 'Sorry, no answer came back from me that time. Please ask again.';
/** The request may have reached zoe-data: a write may have happened, and we cannot tell. */
export const UNCONFIRMED_REPLY =
  "Sorry, no answer came back, so I couldn't confirm whether anything was done. Please check before you ask again.";

/** True only when a brain-call failure PROVES the request never reached zoe-data (fetch's connect errors). */
export function brainNeverReached(err: unknown): boolean {
  const code = (err as { cause?: { code?: unknown } } | null)?.cause?.code;
  return typeof code === 'string' && ['ECONNREFUSED', 'ENOTFOUND', 'EAI_AGAIN', 'ENETUNREACH', 'EHOSTUNREACH'].includes(code);
}

/**
 * Run the brain turn; on an error or timeout return the ONE fixed sentence instead of
 * silence (the failure is still logged, without the text). `ok: false` = the sentence.
 */
export async function askOrExplain(ask: () => Promise<string>): Promise<{ ok: boolean; text: string }> {
  try {
    return { ok: true, text: await ask() };
  } catch (err) {
    console.error(`Zoe brain error: ${describeError(err)}`);
    return { ok: false, text: brainNeverReached(err) ? NO_ANSWER_REPLY : UNCONFIRMED_REPLY };
  }
}

/** Onboarding reply for an unlinked sender (id interpolated for manual linking). */
export function unlinkedMessage(telegramId: number): string {
  return (
    "You're not linked to a Zoe account yet. Open Zoe → Settings → Telegram and " +
    'scan the QR (or tap Connect), or send /start to begin. Prefer to type it? Your ' +
    `Telegram ID is ${telegramId}.`
  );
}

/**
 * Handle one text message. `telegramId` is the Telegram-verified sender id;
 * `chatId` the chat to reply into; `text` the message body.
 *
 * Identity is the gate: a linked sender runs the brain as their real Zoe user;
 * an unlinked sender is guided to link (at most once a day) and NEVER reaches the
 * brain (so an unknown id can access no data). A brain error gets one fixed
 * sentence, never silence and never a claim that something was or wasn't done. Linking requires a signed token minted in an
 * authenticated Zoe session, so "linked ⇒ allowed" needs no separate allow-list.
 */
export async function handleIncoming(
  telegramId: number,
  chatId: number,
  text: string,
  deps: IncomingDeps,
  opts: { forwarded?: boolean } = {},
): Promise<void> {
  const userId = await deps.resolve(telegramId);
  if (!userId) {
    if ((deps.unlinkedOnce ?? unlinkedReplyGate)(telegramId)) await deps.reply(unlinkedMessage(telegramId));
    return;
  }
  // A FORWARDED message is someone else's words: fenced as untrusted data, never the member's command (src/untrusted.ts).
  const asked = opts.forwarded ? framedForward(text) : text;
  const answer = await askOrExplain(() => deps.ask(asked, deps.session(chatId), userId));
  await deps.reply(answer.text);
}

/** Reply text for a `/start` with no/invalid/expired payload vs a successful link. */
export function startReply(linkedUserId: string | null, hadToken: boolean): string {
  if (linkedUserId) {
    return (
      `✅ Linked! This Telegram is now connected to your Zoe account. ` +
      `Say hi and I'll know it's you — your reminders, lists and memory come with you here.`
    );
  }
  if (hadToken) {
    return (
      'That link expired or was invalid. Open Zoe → Settings → Telegram, ' +
      'generate a fresh QR/link, and scan it again.'
    );
  }
  return (
    "Hi! I'm Zoe. To connect this Telegram to your Zoe account, open Zoe → " +
    'Settings → Telegram and scan the QR (or tap Connect Telegram).'
  );
}

export interface StartDeps {
  /** Redeem a signed link token for the VERIFIED sender id. */
  consume: (token: string, telegramId: number, username?: string) => Promise<string | null>;
  reply: (text: string) => Promise<unknown>;
}

/**
 * Handle `/start [token]`.
 *
 * Deliberately NOT identity-gated — a brand-new family member must be able to
 * onboard here. It is safe because redemption requires a valid signed token
 * minted in an authenticated Zoe session; an absent or bad token gets only a
 * generic reply and links nothing. An error is caught and answered generically
 * so a zoe-data hiccup never leaks a stack trace into a chat.
 */
export async function handleStart(
  telegramId: number,
  token: string,
  username: string | undefined,
  deps: StartDeps,
): Promise<void> {
  const trimmed = token.trim();
  try {
    const linkedUser = trimmed ? await deps.consume(trimmed, telegramId, username) : null;
    await deps.reply(startReply(linkedUser, Boolean(trimmed)));
  } catch (err) {
    console.error(`Telegram link error: ${describeError(err)}`);
    await deps.reply('Something went wrong linking your account. Please try again in a moment.');
  }
}

export interface NewSessionDeps {
  resolve: (telegramId: number) => Promise<string | null>;
  /** Rotate this chat's session epoch (memories untouched). */
  bump: (chatId: number) => void;
  reply: (text: string) => Promise<unknown>;
}

/**
 * Handle `/new` (and `/reset`): rotate the chat's session epoch so the next turn
 * gets a fresh zoe-data context, leaving memories and old chat rows alone.
 *
 * LINKED SENDERS ONLY — the same identity gate as a normal message. An unlinked
 * stranger must not be able to grow the epoch file or drive session churn, so
 * `bump` must not be reached before `resolve` returns a user. That is the
 * assertion test/handler.test.ts negative-controls.
 */
export async function handleNew(
  telegramId: number,
  chatId: number,
  deps: NewSessionDeps,
): Promise<void> {
  try {
    const zoeUser = await deps.resolve(telegramId);
    if (!zoeUser) {
      await deps.reply('Please link your Zoe account first (Zoe settings → Telegram).');
      return;
    }
    deps.bump(chatId);
    await deps.reply('Okay — fresh conversation. Your memories are untouched; ask me anything.');
  } catch (err) {
    console.error(`Telegram /new error: ${describeError(err)}`);
    await deps.reply('Something went wrong starting a fresh conversation. Please try again.');
  }
}
