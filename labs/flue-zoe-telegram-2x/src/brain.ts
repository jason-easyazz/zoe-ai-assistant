/**
 * Bridge to Zoe's REAL brain — zoe-data's /api/chat. This is the same pipeline
 * voice + touch use: intent/semantic routing, her experts/tools (time, weather,
 * lists, calendar, timers), memory, and her real persona. We send the user's
 * text + a stable per-chat session id and relay the reply.
 *
 * This is why Telegram-Zoe is the REAL Zoe and not a generic Gemma chatbot: the
 * intelligence lives in zoe-data, and this channel just calls it.
 *
 * ACCOUNT LINKING: a Telegram sender is mapped to their real Zoe user via
 * /api/system/resolve-telegram/<telegram_id> (they store their numeric id in
 * their Zoe profile). Once resolved, we forward that user_id to /api/chat over
 * zoe-data's TRUSTED internal path (X-Zoe-User-Id + X-Internal-Token), so the
 * turn runs as the real user (with their memory) instead of as guest.
 *
 * FLUE 2.x DELTA: NONE. This module is `fetch` + `node:fs` only and touches no
 * Flue API, so it ports across the 2.x boundary unchanged apart from where the
 * epoch file is anchored (below). That is itself the finding: the four zoe-data
 * wire contracts this channel depends on are runtime-independent, which is why
 * the Telegram surface is a far cheaper cutover than the brain sidecar's.
 *
 * PRODUCTION since the 2026-08-09 cutover (auto-deployed).
 */

// zoe-data base URL. ZOE_DATA_URL is the documented name; ZOE_BRAIN_URL is kept
// as a back-compat alias for the earlier config. Default is correct on the Jetson.
const DATA_URL = (process.env.ZOE_DATA_URL ?? process.env.ZOE_BRAIN_URL ?? 'http://127.0.0.1:8000').replace(
  /\/$/,
  '',
);

// Shared secret for zoe-data's internal endpoints (resolver + trusted /api/chat
// user override). On loopback zoe-data also accepts no token, but sending it is
// harmless and lets the bot run off-box if ever needed.
const INTERNAL_TOKEN = process.env.ZOE_INTERNAL_TOKEN ?? '';

function internalHeaders(): Record<string, string> {
  const h: Record<string, string> = { 'Content-Type': 'application/json' };
  if (INTERNAL_TOKEN) h['X-Internal-Token'] = INTERNAL_TOKEN;
  return h;
}

// ─── Session epochs (/new) ───────────────────────────────────────────────────
// A long-lived per-chat session can get poisoned: once Zoe wrongly denies
// knowing something, the denial sits in the session context and the model
// echoes it on every retry, outvoting the (correct) memory packet — observed
// live 2026-07-12 ("I don't have any information about a Caitlin" ×3 while the
// facts sat in the store). `/new` bumps a persisted epoch so the chat gets a
// FRESH zoe-data + sidecar session; stored memories and old chat rows are
// untouched. File-backed JSON (tiny, one entry per chat) so it survives restarts.
//
// THIS FILE IS OURS, NOT FLUE'S — and that distinction is load-bearing at
// cutover. Flue's own conversation store (src/db.ts) cannot cross the 1.x→2.x
// schema boundary in either direction; this epoch map is plain JSON we wrote, so
// it copies over verbatim and users keep their `/new` history. See README.md.
import { mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describeError } from './redact.ts';

// Anchor the default at the PACKAGE ROOT (the parent of the built `dist/`),
// not the process cwd. Under the systemd unit (WorkingDirectory=<package>) this
// is byte-identical to the 1.x `./data/session_epochs.json`; run by hand from
// anywhere else it now resolves to the same file instead of silently starting a
// second, empty epoch map beside wherever you happened to be. Same class of bug
// as the brain port's `dist/data/...` finding.
const PACKAGE_DATA_DIR = join(dirname(fileURLToPath(import.meta.url)), '..', 'data');

// Read at CALL time (not module load) so tests can point it at a temp file.
function epochsPath(): string {
  return process.env.SESSION_EPOCHS_PATH ?? join(PACKAGE_DATA_DIR, 'session_epochs.json');
}

// Last-known-good epoch map (keyed by path so tests with different paths don't
// bleed). A transient read failure (truncated/locked/corrupt file) must NOT
// silently revert everyone to their legacy — possibly poisoned — session id;
// fall back to what this process last successfully read or wrote instead.
const _epochCache = new Map<string, Record<string, number>>();

function readEpochs(): Record<string, number> {
  const path = epochsPath();
  try {
    const parsed: unknown = JSON.parse(readFileSync(path, 'utf8'));
    const epochs = parsed && typeof parsed === 'object' ? (parsed as Record<string, number>) : {};
    _epochCache.set(path, epochs);
    return epochs;
  } catch (err: unknown) {
    const missing = (err as NodeJS.ErrnoException)?.code === 'ENOENT';
    const cached = _epochCache.get(path);
    if (cached) {
      if (!missing) console.error(`readEpochs: read failed, using last-known-good: ${describeError(err)}`);
      return cached;
    }
    if (!missing) console.error(`readEpochs: epoch file unreadable and no cache — treating as epoch 0: ${describeError(err)}`);
    return {}; // genuinely missing (fresh install) → epoch 0 for everyone
  }
}

/** Start a fresh conversation session for this chat (memories untouched). */
export function bumpSession(chatId: number): void {
  const path = epochsPath();
  const epochs = { ...readEpochs() };
  epochs[String(chatId)] = (epochs[String(chatId)] ?? 0) + 1;
  mkdirSync(dirname(path), { recursive: true });
  // Atomic: write a temp file then rename, so a kill mid-write can't leave a
  // truncated file (which would otherwise read as corrupt → legacy sessions).
  const tmp = `${path}.tmp.${process.pid}`;
  writeFileSync(tmp, JSON.stringify(epochs));
  renameSync(tmp, path);
  _epochCache.set(path, epochs);
}

/** Stable zoe-data session id per Telegram chat, so memory/context carries over.
 *  Epoch 0 keeps the legacy id (existing chats keep their context until they /new).
 *
 *  NAMESPACED DURING A PARALLEL TRIAL. A private chat with the same user has the
 *  SAME chatId in both bots, so an untrialled -2x run against the normal zoe-data
 *  produces the SAME `telegram-<chatId>` session id as the live 1.x bot. zoe-data
 *  keys its in-memory context and its persisted `chat_messages` by that id, so
 *  every trial prompt and reply would be written into the user's PRODUCTION
 *  conversation and would steer subsequent live turns (cross-review, #1639).
 *  That is worse than the deep-link hijack from the same round: it is not a
 *  setting to re-register, it is real messages in real history.
 *
 *  ZOE_TELEGRAM_TRIAL=1 prefixes the id, so trial turns land in their own
 *  throwaway sessions and production history is untouched. Cutover leaves the
 *  flag unset and keeps the legacy ids, which is what carries context across. */
export function sessionFor(chatId: number): string {
  const epoch = readEpochs()[String(chatId)] ?? 0;
  const base = epoch === 0 ? `telegram-${chatId}` : `telegram-${chatId}-e${epoch}`;
  return process.env.ZOE_TELEGRAM_TRIAL === '1' ? `trial2x-${base}` : base;
}

/**
 * Resolve a verified Telegram user id to a Zoe user_id via zoe-data's internal
 * resolver. Returns the user_id string if the sender has linked their account,
 * or null if not linked (they must set their telegram_id in Zoe settings).
 */
// Every call into zoe-data carries a deadline: a stalled zoe-data used to hang that chat's handler
// forever (no signal on any fetch, 2026-11-02). The turn gets the long one; a slow brain turn is
// tens of seconds, never minutes.
const DATA_TIMEOUT_MS = 15_000;
const TURN_TIMEOUT_MS = 180_000;
const MEDIA_TIMEOUT_MS = 90_000;

export async function resolveTelegramUser(telegramId: number): Promise<string | null> {
  const res = await fetch(`${DATA_URL}/api/system/resolve-telegram/${telegramId}`, {
    method: 'GET',
    headers: internalHeaders(),
    signal: AbortSignal.timeout(DATA_TIMEOUT_MS),
  });
  if (!res.ok) {
    throw new Error(`resolve-telegram ${res.status} ${await res.text().catch(() => '')}`);
  }
  const data = (await res.json()) as { user_id?: string | null };
  return data.user_id ?? null;
}

/**
 * Redeem a self-service link token: the user tapped/scanned a deep link from Zoe
 * settings and sent us `/start <token>`. We forward the token + the VERIFIED
 * sender id to zoe-data, which links that Telegram account to the Zoe user the
 * token was minted for. Returns the linked Zoe user_id, or null if the token was
 * invalid/expired.
 */
export async function consumeLinkToken(
  token: string,
  telegramId: number,
  telegramUsername?: string,
): Promise<string | null> {
  const res = await fetch(`${DATA_URL}/api/system/telegram/consume-link-token`, {
    method: 'POST',
    headers: internalHeaders(),
    body: JSON.stringify({
      token,
      telegram_id: String(telegramId),
      telegram_username: telegramUsername ?? null,
    }),
    signal: AbortSignal.timeout(DATA_TIMEOUT_MS),
  });
  if (res.status === 400) return null; // invalid / expired token
  if (!res.ok) throw new Error(`consume-link-token ${res.status} ${await res.text().catch(() => '')}`);
  const data = (await res.json()) as { user_id?: string | null };
  return data.user_id ?? null;
}

/**
 * Tell zoe-data our @username at startup so the settings UI can build
 * `https://t.me/<bot>?start=<token>` deep links. Best-effort — logs and swallows
 * failures so a transient zoe-data hiccup never blocks the bot from polling.
 */
/**
 * Tell zoe-data our @username so Settings can build Telegram deep links.
 *
 * SUPPRESSED DURING A PARALLEL TRIAL. `telegram_link.set_bot_username` in
 * zoe-data holds ONE in-memory username, and `build_deep_link` uses it for every
 * Settings QR / deep link. So a -2x trial pointed at the normal zoe-data would
 * silently repoint PRODUCTION deep links at the temporary trial bot — and leave
 * them there after the trial stops, until the live bot or zoe-data restarts
 * (cross-review, #1639). A pathfinder must not be able to break the thing it is
 * running beside.
 *
 * `ZOE_TELEGRAM_TRIAL=1` makes this a no-op. Everything else about the trial
 * still exercises the real path; only the global side effect is withheld.
 */
export async function registerBotUsername(username: string): Promise<void> {
  if (process.env.ZOE_TELEGRAM_TRIAL === '1') {
    console.log(
      `ZOE_TELEGRAM_TRIAL=1 — NOT registering @${username} with zoe-data; ` +
        'production deep links keep pointing at the live bot.',
    );
    return;
  }
  try {
    const res = await fetch(`${DATA_URL}/api/system/telegram/register-bot`, {
      method: 'POST',
      headers: internalHeaders(),
      body: JSON.stringify({ username }),
      signal: AbortSignal.timeout(DATA_TIMEOUT_MS),
    });
    if (!res.ok) console.warn(`register-bot ${res.status} ${await res.text().catch(() => '')}`);
  } catch (e) {
    console.warn(`register-bot failed (non-fatal): ${describeError(e)}`);
  }
}

/**
 * Ask Zoe's brain AS a resolved Zoe user and return her reply text.
 *
 * The user_id is forwarded via zoe-data's trusted internal path (X-Zoe-User-Id +
 * X-Internal-Token). zoe-data only honours the override for internal callers
 * (loopback / valid token); a public request that sets the header is ignored, so
 * this cannot be used to impersonate a user from outside.
 */
/** What the person sees when zoe-data refuses a turn because this chat's previous one is still running. */
export const SESSION_BUSY_REPLY = "I'm still working on your last message. Send this one again once I've answered.";

export async function askZoeAs(text: string, sessionId: string, userId: string, eraseToken?: string): Promise<string> {
  const headers = internalHeaders();
  // TRUSTED forwarded identity: run the turn as this real Zoe user.
  headers['X-Zoe-User-Id'] = userId;

  const res = await fetch(`${DATA_URL}/api/chat/?stream=false`, {
    method: 'POST',
    headers,
    // channel:'telegram' tags the turn so fast_tiers can apply the telegram profile. ``erase_token`` (a voice note only): the
    // forget epoch zoe-data read BEFORE it transcribed the note, so an erase that landed since makes the turn's logs refuse.
    body: JSON.stringify({
      message: text,
      session_id: sessionId,
      channel: 'telegram',
      ...(eraseToken ? { erase_token: eraseToken } : {}),
    }),
    signal: AbortSignal.timeout(TURN_TIMEOUT_MS),
  });
  if (!res.ok) throw new Error(`brain ${res.status} ${await res.text().catch(() => '')}`);
  const data = (await res.json()) as { response?: string; error?: string; code?: string };
  // zoe-data's busy-session refusal is a 200 with `error` + code `session_busy`: our earlier turn on this chat is
  // still running. Never relay that text as Zoe's answer; say so plainly (no queue: the person sends it again).
  if (data.response === undefined && data.code === 'session_busy') return SESSION_BUSY_REPLY;
  return data.response ?? data.error ?? "Sorry, I didn't get a reply.";
}

// ─── Voice notes (flag-dark; zoe-data `telegram_media` router, ZOE_TELEGRAM_MEDIA) ──
// Two more internal contracts, same trust path as the four above. Neither is
// /api/voice/* — those broadcast to every panel and capture into the panel
// corpus; these do neither (see services/zoe-data/routers/telegram_media.py).

/**
 * OGG/Opus bytes → transcript via zoe-data's Moonshine (decode happens there).
 * '' = no speech. Throws on transport / structured errors so the caller can
 * answer generically; the error text never carries audio or a URL.
 */
export interface Transcript {
  text: string;
  /** zoe-data's forget epoch from BEFORE the note was transcribed; sent back with the chat turn (opaque). */
  eraseToken?: string;
}

export async function transcribeTelegramAudio(audio: Uint8Array): Promise<Transcript> {
  const headers = internalHeaders();
  headers['Content-Type'] = 'audio/ogg';
  const res = await fetch(`${DATA_URL}/api/system/telegram/transcribe`, {
    method: 'POST',
    headers,
    body: audio,
    signal: AbortSignal.timeout(MEDIA_TIMEOUT_MS),
  });
  const data = (await res.json().catch(() => ({}))) as { ok?: boolean; text?: string; error?: string; erase_token?: unknown };
  if (!res.ok || !data.ok) throw new Error(`telegram transcribe ${res.status} ${data.error ?? ''}`.trim());
  return { text: data.text ?? '', ...(typeof data.erase_token === 'string' ? { eraseToken: data.erase_token } : {}) };
}

/**
 * Reply text → OGG/Opus voice-note bytes via zoe-data's Kokoro + libopus.
 * null when voice is unavailable (Kokoro down, ffmpeg missing, router off) —
 * the caller falls back to text, so a voice outage never silences Zoe.
 */
export async function synthesizeTelegramVoice(text: string): Promise<Uint8Array | null> {
  const res = await fetch(`${DATA_URL}/api/system/telegram/synthesize`, {
    method: 'POST',
    headers: internalHeaders(),
    body: JSON.stringify({ text }),
    signal: AbortSignal.timeout(MEDIA_TIMEOUT_MS),
  });
  if (!res.ok) {
    console.warn(`telegram synthesize ${res.status} — replying in text instead`);
    return null;
  }
  const bytes = new Uint8Array(await res.arrayBuffer());
  return bytes.byteLength > 0 ? bytes : null;
}
