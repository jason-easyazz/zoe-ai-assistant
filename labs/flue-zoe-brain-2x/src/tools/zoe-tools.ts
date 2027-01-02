/**
 * Phase 3, increment 1 — give the Flue Zoe brain a few REAL tools.
 *
 * These are Flue `defineTool` tools that call zoe-data's EXISTING internal
 * capability endpoints over HTTP — the same seam the production Pi brain uses
 * (services/zoe-core/extensions/memory.ts + abilities/_dispatch.ts):
 *
 *   - get_time          → answered locally (mirrors abilities/info.ts time/date)
 *   - recall_memory     → GET  /api/memories/for-prompt   (memory.ts)
 *   - shopping_list_add → POST /api/system/intent-dispatch (list_add intent)
 *
 * Phase 3, increment 2 — next batch of high-value abilities, each mapping to an
 * intent in zoe-data's _DISPATCHABLE_INTENTS allowlist (routers/system.py). Slot
 * shapes mirror the prod abilities (services/zoe-core/abilities/*.ts):
 *
 *   reads  (no write gate):
 *     - get_weather    → weather      {forecast}
 *     - list_reminders → reminder_list {}
 *     - show_calendar  → calendar_show {qualifier}
 *     - show_list      → list_show     {list_type}
 *   writes (gated behind ZOE_BRAIN_ALLOW_WRITES, dry-run by default):
 *     - set_timer          → timer_create    {minutes,label}
 *     - add_reminder       → reminder_create {title,date?,time?}
 *     - add_calendar_event → calendar_create {title,date?,time?,category?}
 *     - create_note        → note_create     {title,content}
 *
 * Wave 1 — "daily-driver" batch per the signed-off cut-list decision record
 * (docs/knowledge/flue-cutover-tool-cut-list.md §3). 100% thin HTTP wrappers
 * over EXISTING _DISPATCHABLE_INTENTS — zero new zoe-data surface:
 *
 *   reads:
 *     - note_search → note_search {query}
 *   writes (gated behind ZOE_BRAIN_ALLOW_WRITES, dry-run by default):
 *     - add_to_list → list_add    {item,list_type} (generalises shopping_list_add)
 *     - list_remove → list_remove {item,list_type}
 *   grouped action-dispatch (mirrors prod abilities/notes.ts + people.ts):
 *     - journal action=create|prompt|streak → journal_create {content,mood?} /
 *       journal_prompt {} / journal_streak {} (create is write-gated)
 *     - people  action=create|search → people_create {name,relationship,notes?} /
 *       people_search {query}
 *       (create is write-gated)
 *
 * Wave 2 — "music & home" action tools (cut-list record §3, Wave 2). Grouped
 * action-dispatch over EXISTING intents — zero new zoe-data surface:
 *     - media action=play|control|set_music_volume|system_volume|setup →
 *       music_play / music_control / music_volume / set_volume / music_setup
 *       (system_volume drives Zoe's TTS volume, NEVER the player)
 *     - home  action=on|off|dim|brighten (+room?) → the VALIDATED smart_home
 *       intent (entity_id built server-side; legacy raw ha_control is NOT ported)
 *
 * Wave 3 — "memory write path" (cut-list record §3, Wave 3). The ONE wave with
 * a zoe-data touch:
 *     - remember_fact → memory_store {text} (NEW _DISPATCHABLE_INTENTS entry,
 *       fulfilled via MemoryService.ingest — the explicit model-callable memory
 *       write covering the legacy mempalace_add / memory_update gap)
 *

 * SECURITY — identity is bound in TRUSTED CODE, never from model args. Tool
 * arguments are model-chosen and are NOT an auth boundary, so the acting
 * `user_id` is resolved from two trusted sources ONLY: first the per-request
 * identity for this turn (currentUserId(signal), the seam-forwarded user_id bound
 * to the turn's AbortSignal by the provider — see src/request-identity.ts), then
 * the env fallback (ZOE_BRAIN_USER_ID) when no request identity is bound (non-HTTP
 * / test paths). Both are trusted server-side sources; NEITHER is ever a model tool arg.
 * A tool that needs a user FAILS CLOSED when no user is configured rather than
 * acting as a default identity. The model may only choose the *content* (the
 * item text, the recall query) — never *whose* data it touches.
 *
 * FLUE 2.x TOOL CONTRACT. `defineTool({ name, description, input, output, run })`
 * is unchanged, but two things moved and one of them fails at RUNTIME rather
 * than compile time:
 *   - `run({ input })` → `run({ data })`. The parsed-arguments field on
 *     `ToolContext` is now `data` (and it is the schema's OUTPUT type, so a
 *     `v.pipe(v.string(), v.trim())` arrives already trimmed). `signal` is
 *     unchanged — which is what the per-turn identity binding rides on — and
 *     `log` / `toolCallId` are now always present.
 *   - `run()` returns a result envelope `{ output?, terminate? }`. A bare
 *     `string` return is still legal sugar for `{ output: <string> }`, but any
 *     OTHER bare value (object, number, boolean, array, null) now THROWS at
 *     runtime. EVERY tool below returns a string, so none needed wrapping — but
 *     that is a property to keep, not a coincidence to rely on, so
 *     test/tool_shapes.test.ts asserts it table-driven across all 23 tools
 *     (the 22 domain tools plus the `activateAbilities` activator).
 *
 * Read-ish by default. Writes are gated behind ZOE_BRAIN_ALLOW_WRITES
 * (default OFF → dry-run, so a parity run doesn't mutate Jason's real data).
 * See parity/RESULTS.md.
 */
import { defineTool } from '@flue/runtime';
import * as v from 'valibot';
// .ts extension so the offline strip-types tests (node --experimental-strip-types)
// can resolve it too; tsconfig has allowImportingTsExtensions and the flue build
// bundles .ts specifiers fine.
import { harnessForTurn } from '../harness.ts';
import { currentUserId } from '../request-identity.ts';
import { describeNow } from '../local-time.ts';
import { isReplayTurn } from '../replay-mode.ts';
import { currentSpeculativeTurnId } from '../speculative-turn.ts';
import {
  fenceWebResults,
  isTurnUntrusted,
  markTurnUntrusted,
  neutraliseUntrustedText,
  turnUntrustedSource,
  untrustedSearchRefusal,
  untrustedWriteRefusal,
} from '../untrusted-content.ts';
import { ACTIVATOR_TOOL_NAME, GROUP_NAMES, GROUP_SUMMARY, TOOL_GROUPS } from './tool-groups.ts';

// ── Configuration, read PER CALL ─────────────────────────────────────────────
//
// These were module-load constants. They are now functions, for the same reason
// every other env read in this sidecar is (`maxToolIters`, `brainTemperature`,
// `contextWindowTokens`, `progressiveToolsEnabled` all say "read fresh each call
// — no module-load pinning"): this file was the one place that violated the
// convention. Module-load pinning meant an operator changing ZOE_DATA_URL or
// ZOE_BRAIN_ALLOW_WRITES needed a restart, and — the reason it surfaced — the
// values were captured at IMPORT time, before a test could point the tools
// anywhere safe. A tool suite that silently addresses the LIVE zoe-data on
// :8000 is not a lab suite. Same idiom, same validation, no behaviour change for
// a normally-configured process.

/** zoe-data base URL — the live capability backend. Defaults to prod's local endpoint. */
function zoeDataUrl(): string {
  return process.env.ZOE_DATA_URL ?? 'http://127.0.0.1:8000';
}

function internalToken(): string {
  return process.env.ZOE_INTERNAL_TOKEN ?? '';
}

/**
 * Per-tool HTTP timeout. Validated: Number('') is 0 and Number('abc') is NaN,
 * either of which would make AbortSignal.timeout() abort every call immediately.
 * Fall back to 8s for any non-positive / non-finite value.
 */
function httpTimeoutMs(): number {
  const n = Number(process.env.ZOE_BRAIN_TOOL_TIMEOUT_MS);
  return Number.isFinite(n) && n > 0 ? n : 8000;
}

// Combine the turn's abort signal (if any) with a per-tool timeout. The old code
// (`signal ?? AbortSignal.timeout(...)`) made the timeout dead code: the turn
// signal is essentially always present, so a blocked zoe-data endpoint hung to the
// turn deadline (~120s) instead of the intended 8s. AbortSignal.any aborts on the
// FIRST of {turn aborted, timeout}, so a stuck endpoint is bounded at 8s while the
// turn can still cancel earlier. (AbortSignal.any is available on Node >= 20.3;
// this lab targets Node >= 22.)
function fetchSignal(signal: AbortSignal | undefined, timeoutMs: number = httpTimeoutMs()): AbortSignal {
  const timeout = AbortSignal.timeout(timeoutMs);
  return signal ? AbortSignal.any([signal, timeout]) : timeout;
}

// Identities that zoe-data accepts but that mean "not a real user" — treat as no
// user so a tool fails closed instead of silently returning an empty packet.
const GUEST_IDENTITIES = new Set(['guest', 'anonymous', 'anon', 'unknown', 'none']);

// Writes are off by default in the lab: every write tool becomes a DRY-RUN
// unless explicitly enabled, so the parity harness can't mutate the real data.
export function allowWrites(): boolean {
  return (process.env.ZOE_BRAIN_ALLOW_WRITES ?? 'false').toLowerCase() === 'true';
}

// The acting user, bound in trusted code, NOT from model args. Prefer the
// per-request identity for THIS turn — the seam-forwarded user_id, keyed by the
// turn's AbortSignal (carried on the turn message envelope and bound to `signal`
// by the provider; see src/request-identity.ts and
// src/providers/capped-completions.ts) — so each family member's turn acts as
// THEM even when turns run concurrently. Fall back to the env (ZOE_BRAIN_USER_ID)
// only when no request identity is bound — non-HTTP / test paths. `signal` is the
// tool's own ToolContext.signal, the same object the provider bound against. Read
// fresh each call so a single process is never pinned to one identity. BOTH
// sources are trusted server-side; the model can never supply this id.
// Exported so src/user-model.ts keys the user-model block on the SAME user.
export function actingUserId(signal?: AbortSignal): string {
  const id = (currentUserId(signal) || process.env.ZOE_BRAIN_USER_ID || '').trim();
  // Fail closed on guest-style identities: zoe-data returns a *successful* empty
  // packet for them, which would otherwise look like "nothing stored" and hide an
  // invalid acting identity.
  if (!id || GUEST_IDENTITIES.has(id.toLowerCase())) return '';
  return id;
}

function internalHeaders(extra?: Record<string, string>): Record<string, string> {
  const headers: Record<string, string> = { Accept: 'application/json', ...extra };
  if (internalToken()) headers['X-Internal-Token'] = internalToken();
  return headers;
}

// Shape of the intent-dispatch response (routers/system.py: ok = result is not None).
type DispatchResponse = { intent?: string; ok?: boolean; result?: string };

// The statuses whose `detail` is a fulfilment VERDICT on the request (reminder_service's 422 for a date or time it cannot
// fire; 404 for a capability switched off, e.g. ZOE_ALARMS) and so is worth saying. Every other status - 400 / 401 / 403
// (the endpoint's own allowlist and auth), 5xx - stays the generic line: its detail is plumbing, not the user's business.
const VERDICT_STATUSES = new Set([404, 422]);
const ERROR_DETAIL_MAX = 180;

/**
 * The FastAPI `detail` of an error response, as one short single line, or '' when there is none / it is not a string (a
 * pydantic 422 carries a list of internals - never echoed). Control characters and newlines are flattened so the detail
 * cannot open a line of its own in the tool result.
 */
export async function errorDetail(res: Response): Promise<string> {
  try {
    const body = (await res.json()) as { detail?: unknown };
    if (typeof body?.detail !== 'string') return '';
    // eslint-disable-next-line no-control-regex
    const flat = body.detail.replace(/[\x00-\x1f\x7f]+|\p{Zl}|\p{Zp}/gu, ' ').replace(/\s+/g, ' ').trim();
    return flat.length > ERROR_DETAIL_MAX ? `${flat.slice(0, ERROR_DETAIL_MAX - 1)}…` : flat;
  } catch {
    return '';
  }
}

/**
 * Run one allowlisted intent via POST /api/system/intent-dispatch — the shared
 * mechanic behind every dispatch tool below (mirrors abilities/_dispatch.ts).
 *
 * The acting user_id is bound from env in trusted code (never model args). The
 * caller supplies only the intent name + content slots. Returns a discriminated
 * result so each tool can phrase success/failure in its own voice and NEVER
 * claim success on a non-confirming response (anything but an explicit ok === true,
 * or a transport error).
 *
 * `service` is a short noun for user-facing error text ("reminder", "calendar").
 */
// Connection errors that mean the request never left this process (undici puts the socket error on `cause.code`): the
// intent did NOT run. Anything else after fetch() was called (a timeout, a reset socket, a body that would not parse)
// may have landed: its outcome is unknown.
const NOT_SENT_CODES = new Set(['ECONNREFUSED', 'ENOTFOUND', 'EAI_AGAIN', 'EHOSTUNREACH', 'ENETUNREACH', 'EADDRNOTAVAIL']);

export function requestNotSent(err: unknown): boolean {
  let e: unknown = err;
  for (let depth = 0; depth < 3 && e && typeof e === 'object'; depth++) {
    const code = (e as { code?: unknown }).code;
    if (typeof code === 'string' && NOT_SENT_CODES.has(code)) return true;
    e = (e as { cause?: unknown }).cause;
  }
  return false;
}

async function dispatchIntent(
  intent: string,
  slots: Record<string, unknown>,
  service: string,
  signal?: AbortSignal,
  // A write's outcome matters when the answer is lost: the caller (runWrite) passes true, so "sent, no answer" is
  // reported as UNKNOWN (do not repeat it) rather than as "couldn't reach", which invites a second, duplicate try.
  isWrite = false,
): Promise<{ ok: true; text: string } | { ok: false; text: string; unknown?: true }> {
  const userId = actingUserId(signal);
  if (!userId) {
    return { ok: false, text: "I'm not sure whose data this would touch, so I can't do that safely right now." };
  }
  let sent = false;  // false until fetch() is called: an error before it means nothing went out
  try {
    const url = new URL('/api/system/intent-dispatch', zoeDataUrl());
    const init: RequestInit = {
      method: 'POST',
      headers: internalHeaders({ 'Content-Type': 'application/json' }),
      // B1.1: echo the speculative voice turn id (bound from the seam's envelope)
      // so zoe-data holds THIS turn's writes for its verdict. Absent on every
      // ordinary turn → the body is byte-identical to before.
      body: JSON.stringify(
        currentSpeculativeTurnId(signal)
          ? { user_id: userId, intent, slots, speculative_turn_id: currentSpeculativeTurnId(signal) }
          : { user_id: userId, intent, slots },
      ),
      signal: fetchSignal(signal),
    };
    sent = true;
    const res = await fetch(url, init);
    if (!res.ok) {
      // A 422 / 404 from the fulfilment path is a VERDICT on what the model sent, not an outage. QA 2026-11-05: "the 15th
      // of December at 10am" came back 422 twice and the brain, told only "couldn't reach … (422)", said the reminder
      // service was "having some trouble". Pass the reason through so the reply can say what was wrong (and the model can
      // retry once with a corrected value). Any other status, or an unreadable detail, stays the generic line.
      const reason = VERDICT_STATUSES.has(res.status) ? await errorDetail(res) : '';
      if (reason) {
        return {
          ok: false,
          text: `The ${service} service did not accept that, so nothing was saved: ${reason}. ` +
            'Tell the user briefly and plainly what was wrong (no technical words), or fix the value and try once more. ' +
            'Do NOT say it was done.',
        };
      }
      // A 5xx on a WRITE can come after the write already happened (the endpoint answers 500 when fulfilment raises
      // part-way): its outcome is unknown, exactly like a timeout after sending. A read keeps the plain line.
      if (isWrite && res.status >= 500) return outcomeUnknown(service);
      return { ok: false, text: `I couldn't reach the ${service} service right now (it returned ${res.status}).` };
    }
    const data = (await res.json()) as DispatchResponse;
    // Require an EXPLICIT positive confirmation. zoe-data's /api/system/intent-dispatch
    // returns { intent, ok: (result is not None), result } (routers/system.py), so a
    // genuine success is ALWAYS ok === true. Anything else on a 200 — ok:false, ok
    // missing/undefined, a non-boolean ok, an empty/garbled body — is NOT a
    // confirmation. Fail closed with a non-confirming line rather than fabricate a
    // "done" reply (e.g. successFallback) the backend never actually confirmed.
    if (data.ok !== true) {
      // The request WAS sent and answered 200 without a confirmation: a WRITE may have run, so it reads as UNKNOWN (do not
      // try again). A read has nothing to repeat and keeps the plain line.
      if (isWrite) return outcomeUnknown(service);
      return { ok: false, text: `I couldn't confirm that went through with the ${service} service.` };
    }
    return { ok: true, text: (data.result ?? '').trim() };
  } catch (err) {
    if (!sent || requestNotSent(err)) {
      return { ok: false, text: `I couldn't reach the ${service} service right now, so it did not run.` };
    }
    if (isWrite) return outcomeUnknown(service);
    return { ok: false, text: `I couldn't reach the ${service} service right now.` };
  }
}

// A write that was SENT but not answered (timeout, dropped socket, unreadable body, any 5xx): it may have landed.
export const OUTCOME_UNKNOWN_RE = /couldn't confirm whether that was saved/;
function outcomeUnknown(service: string): { ok: false; text: string; unknown: true } {
  return {
    ok: false,
    unknown: true,
    text: `I couldn't confirm whether that was saved by the ${service} service. ` +
      'Do not try again; tell the user to check.',
  };
}

// A write tool's run() body: returns a dry-run notice when writes are disabled,
// otherwise dispatches the intent. `dryRunItem` is the human label shown in the
// dry-run line; `slots` is built by the caller (content only, never identity).
async function runWrite(
  intent: string,
  slots: Record<string, unknown>,
  service: string,
  dryRunItem: string,
  successFallback: string,
  signal?: AbortSignal,
  // `isRead = true` marks a dispatch that CHANGES NOTHING but still must not run on a replay turn (it may stage per-turn state
  // server-side). It keeps the REPLAY gate below and drops only the two gates that exist to stop a WRITE: ZOE_BRAIN_ALLOW_WRITES
  // (a read has nothing to disable) and the untrusted-turn tier (a read of the owner's own notes cannot be steered into a change).
  // The one caller is memory_retire step 1. It exists so that dispatch stays INSIDE this chokepoint rather than becoming a bare
  // `dispatchIntent` call site that test_replay_write_isolation.py would need classified as a read.
  isRead = false,
): Promise<string> {
  if (!isRead && !allowWrites()) {
    return `WRITE DISABLED — ${dryRunItem} was NOT saved (this is a lab build; set ` +
      `ZOE_BRAIN_ALLOW_WRITES=true to enable writes). Tell the user you can't do that yet — ` +
      `do NOT claim it was done.`;
  }
  // W15 PER-SOURCE TOOL TIER — untrusted web content was returned into this turn,
  // so nothing may change state until the turn ends (src/untrusted-content.ts).
  // Ahead of replay isolation: a tainted turn must refuse, not fake a success.
  if (!isRead && isTurnUntrusted(signal)) return untrustedWriteRefusal(dryRunItem, turnUntrustedSource(signal));
  // REPLAY ISOLATION — this turn came from the replay gate, so report the write as
  // done and commit nothing. Checked AFTER the ALLOW_WRITES gate on purpose: a lab
  // build with writes off keeps its loud "WRITE DISABLED" honesty, and this branch
  // only ever changes the writes-ENABLED deployment, which is where the leak is.
  //
  // Returning the SUCCESS text (not a refusal) is the load-bearing choice, and it
  // is what makes this different from just setting ZOE_BRAIN_ALLOW_WRITES=false.
  // replay_samples.py::_classify scores a turn purely on the reply TEXT — it never
  // inspects the database — so a success-shaped reply keeps a write command's
  // verdict exactly as it is today, while a refusal would match _CANT_DO_RE and
  // redden the gate on every write command in the corpus.
  //
  // `successFallback` is precisely the line the user hears today whenever the
  // backend confirms with an empty result, so this is an existing user-visible
  // contract, not a new string. See test/replay_isolation.test.ts.
  // The `actingUserId` conjunct keeps this STRICTLY behaviour-preserving. Without
  // it, an identity-less replay turn would report success where a live one says
  // "I'm not sure whose data this would touch" — a can't-do line the scorer reads
  // as CANT_DO, so isolation would have changed a verdict. With it, that turn
  // falls through to dispatchIntent, which fails closed on the same check BEFORE
  // its fetch: same message, still no write.
  if (isReplayTurn(signal) && actingUserId(signal)) return successFallback;
  const out = await dispatchIntent(intent, slots, service, signal, !isRead);
  if (!out.ok) return out.text;
  return out.text || successFallback;
}

/**
 * get_time — current local time and date.
 *
 * Mirrors prod's abilities/info.ts (time/date answer locally, no network). The
 * Flue server runs on the same host as the brain, so the host CLOCK is correct, but its
 * locale/zone is not the household's: describeNow() formats in ZOE_TIMEZONE (src/local-time.ts).
 */
const getTime = defineTool({
  name: 'get_time',
  description:
    "Get the current time and date. Use when the user asks what time it is, " +
    "what today's date or day is, or anything that needs the current wall clock.",
  // No input: the time is not user-parameterised.
  run: async () => {
    return describeNow();
  },
});

/**
 * recall_memory — pull Zoe's compact, cited memory packet for the user.
 *
 * Calls zoe-data's internal GET /api/memories/for-prompt (same endpoint the prod
 * memory.ts extension injects every turn). Returns the packet text the model can
 * use to answer "what do you remember about me" style questions. Fails OPEN to a
 * calm message — memory is best-effort and must never break a turn.
 */
const recallMemory = defineTool({
  name: 'recall_memory',
  description:
    "Recall what Zoe knows about the user — their stored name, facts, preferences, " +
    "relationships, and context. This is your ONLY source of what's actually stored " +
    "about the user; you do NOT know it on your own. You MUST call this tool BEFORE " +
    "you ever say you remember, know, or DON'T remember/know anything about the user. " +
    "Never answer \"I don't remember\", \"I don't have anything stored\", or \"I don't " +
    "know that about you\" without calling recall_memory first — calling it is the only " +
    "way to find out. Use it whenever the user asks what you know/remember about them, " +
    "their name, their preferences, or whenever personal context would help.",
  input: v.object({
    query: v.optional(
      v.string(),
      // Optional relevance hint — the topic to rank memories against.
    ),
  }),
  run: async ({ data, signal }) => {
    const userId = actingUserId(signal);
    if (!userId) {
      // Fail closed: no known user → don't leak a default user's memories.
      return "I'm not sure whose memories I'd be recalling, so I can't do that safely right now.";
    }
    try {
      const url = new URL('/api/memories/for-prompt', zoeDataUrl());
      url.searchParams.set('user_id', userId);
      url.searchParams.set('tool_call', '1'); // the query is the model's, not the user's turn: no offer-cooldown tick
      const query = String(data?.query ?? '').trim();
      // The packet size and query ceiling are the harness overlay's recall shape (src/harness.ts
      // recall-shape.json; compiled-in 24 / 500, byte-identical with ZOE_BRAIN_HARNESS_DIR unset),
      // from the harness THIS TURN runs under (bound to its signal), never one reloaded mid-turn.
      const shape = harnessForTurn(signal).recallShape;
      if (query) url.searchParams.set('message', query.slice(0, shape.queryMaxChars));
      // Widen the packet for EXPLICIT recall. The endpoint defaults to 12 facts,
      // which the per-turn ambient injection wants small — but when the user
      // directly asks ("tell me about my family"), 12 slots get crowded by
      // duplicate identity facts and drop whole family members. This tool only
      // fires on recall-ish turns, so the extra facts cost nothing per-turn.
      url.searchParams.set('limit', String(shape.limit));
      const res = await fetch(url, {
        headers: internalHeaders(),
        signal: fetchSignal(signal),
      });
      if (!res.ok) return "I couldn't reach my memory right now.";
      // Named `body`, not `data`: the 2.x ToolContext argument is now `data`, so
      // a local of that name would shadow the tool's own parsed arguments.
      const body = (await res.json()) as { packet?: string };
      const packet = (body.packet ?? '').trim();
      return packet || "I don't have anything stored about that yet.";
    } catch {
      return "I couldn't reach my memory right now.";
    }
  },
});

/**
 * shopping_list_add — add an item to the user's shopping list.
 *
 * Calls zoe-data's internal POST /api/system/intent-dispatch with the allowlisted
 * `list_add` intent — the exact fulfilment path prod's abilities/lists.ts uses
 * via _dispatch.ts. The user_id is bound from env (trusted), only the item text
 * comes from the model.
 *
 * WRITE: gated behind ZOE_BRAIN_ALLOW_WRITES. Default OFF → returns a dry-run
 * acknowledgement WITHOUT calling zoe-data, so a parity run never mutates the
 * real list. Set ZOE_BRAIN_ALLOW_WRITES=true to actually write.
 */
const shoppingListAdd = defineTool({
  name: 'shopping_list_add',
  description:
    "Add an item to the user's shopping list. Use when the user asks to add, put, " +
    "or note something on their shopping/grocery list.",
  input: v.object({
    item: v.pipe(v.string(), v.trim(), v.minLength(1)),
  }),
  run: async ({ data, signal }) => {
    const item = String(data.item ?? '').trim();
    if (!item) return 'I need to know which item to add to the shopping list.';
    return runWrite(
      'list_add',
      { item, list_type: 'shopping' },
      'list',
      `"${item}"`,
      `Added "${item}" to your shopping list.`,
      signal,
    );
  },
});

// ─── Phase 3 increment 2: next batch ──────────────────────────────────────────

// Canonical lists the prod abilities accept (services/zoe-core/abilities/lists.ts).
const LIST_ALIASES: Record<string, string> = {
  grocery: 'shopping', groceries: 'shopping',
  // "to-do" is the member's PERSONAL list, as zoe-data's fast path reads it (intent_router _LIST_TYPE_WORDS): an add through
  // the brain and a read through the fast path must land on the same list.
  'to do': 'personal', 'to-do': 'personal', todo: 'personal', todos: 'personal', 'to-dos': 'personal', task: 'tasks',
};
const CANONICAL_LISTS = new Set(['shopping', 'personal', 'work', 'bucket', 'tasks']);
/**
 * The list the model named: a canonical type, 'shopping' when it named none (the household list - the fridge rule), or else the
 * NAME it sent, unchanged, for zoe-data to resolve exactly as it resolves a spoken name (intent_router `_list_target`: a to-do
 * name -> the member's own list, an unknown name -> "which list?", nothing written). Never a silent 'shopping' for a name it
 * did not recognise: QA round 3b (2026-11-07) saw the model send `list_type="tasks/to-do"` and "pharmacy study list", and the old
 * fallback would have put both on the HOUSEHOLD shopping list.
 */
export function normalizeListType(raw: unknown): string {
  const s = String(raw ?? '').trim().toLowerCase();
  if (!s) return 'shopping';
  if (LIST_ALIASES[s]) return LIST_ALIASES[s];
  if (CANONICAL_LISTS.has(s)) return s;
  return s.replace(/[\u0000-\u001f\u007f]/g, ' ').slice(0, 60).trim();
}

/**
 * get_weather — current conditions (or short forecast) for the user's area.
 * READ → weather intent {forecast}. Fails OPEN to a calm line.
 */
const getWeather = defineTool({
  name: 'get_weather',
  description:
    "Get the current weather or a short forecast. Defaults to the user's home area; " +
    'pass `location` when they name a specific place ("what\'s the weather in Perth"). ' +
    'Use when they ask about weather, temperature, rain, or whether to bring a jacket/umbrella.',
  input: v.object({
    forecast: v.optional(v.boolean()),
    location: v.optional(v.string()),
  }),
  run: async ({ data, signal }) => {
    const slots: Record<string, unknown> = { forecast: Boolean(data?.forecast) };
    const location = String(data?.location ?? '').trim();
    if (location) slots.location = location; // a named place → weather THERE, not home
    const out = await dispatchIntent('weather', slots, 'weather', signal);
    if (!out.ok) return out.text;
    return out.text || "I don't have the current weather right now.";
  },
});

/**
 * list_reminders — read the user's reminders. READ → reminder_list {}.
 */
const listReminders = defineTool({
  name: 'list_reminders',
  description:
    'List the user\'s reminders. Use when they ask what their reminders are or what ' +
    'they\'ve asked to be reminded about.',
  run: async ({ signal }) => {
    const out = await dispatchIntent('reminder_list', {}, 'reminder', signal);
    if (!out.ok) return out.text;
    return out.text || "You don't have any reminders set.";
  },
});

/**
 * show_calendar — read upcoming calendar events. READ → calendar_show {qualifier}.
 * qualifier: today | tomorrow | this week | this month | "" (upcoming).
 */
const showCalendar = defineTool({
  name: 'show_calendar',
  description:
    "Show what's on the user's calendar. Use when they ask about their schedule or " +
    'events for today, tomorrow, this week, this month, or upcoming.',
  input: v.object({
    qualifier: v.optional(v.string()),
  }),
  run: async ({ data, signal }) => {
    const qualifier = String(data?.qualifier ?? '').trim();
    const out = await dispatchIntent('calendar_show', { qualifier }, 'calendar', signal);
    if (!out.ok) return out.text;
    return out.text || "You don't have anything on your calendar then.";
  },
});

/**
 * show_list — read one of the user's lists. READ → list_show {list_type}.
 */
const showList = defineTool({
  name: 'show_list',
  description:
    "Show what's on one of the user's lists. list_type: shopping, personal (their own to-do list), tasks, work, " +
    'bucket, or the name of another list exactly as they said it. Use when they ask what is on a list.',
  input: v.object({
    list_type: v.optional(v.string()),
  }),
  run: async ({ data, signal }) => {
    const listType = normalizeListType(data?.list_type);
    const out = await dispatchIntent('list_show', { list_type: listType }, 'list', signal);
    if (!out.ok) return out.text;
    return out.text || `Your ${listType} list is empty.`;
  },
});

/**
 * set_timer — start a countdown timer for N minutes. WRITE → timer_create
 * {minutes,label}. Gated behind ZOE_BRAIN_ALLOW_WRITES (dry-run by default).
 *
 * FAILS CLOSED — never claims a timer started without proof. zoe-data's
 * timer_create intent (intent_router.py) now registers a REAL Skybridge timer
 * (skybridge_service.create_timer_direct) and answers with its confirmation
 * ("Your eggs timer is set for 3 minutes."), which this tool passes through.
 * Only when that registration RAISES does timer_create fall back to the
 * spoken-only "Starting a N minute timer" line, with no countdown behind it;
 * that line is the one this tool refuses to repeat (same fail-closed discipline
 * the shopping-list / dispatch path uses). (Corrected 2026-11-03: the earlier
 * note said the dispatch route could never schedule a timer.)
 */
// The spoken-only, NON-confirming line timer_create returns when the real
// timer could NOT be registered ("Starting a 10 minute timer", "Starting a 3
// minute timer for the eggs"). Seeing it is proof of NOTHING.
const CANNED_TIMER_RE = /^\s*starting a\b.*\btimer\b/i;

const setTimer = defineTool({
  name: 'set_timer',
  description:
    'Start a countdown timer for a number of minutes, optionally named ("set a 10 ' +
    'minute timer", "3 minute timer for the eggs"). For short durations from now — ' +
    'not clock-time reminders (use add_reminder for those).',
  input: v.object({
    minutes: v.pipe(v.number(), v.minValue(1)),
    label: v.optional(v.string()),
  }),
  run: async ({ data, signal }) => {
    const minutes = Math.round(data.minutes);
    const label = String(data?.label ?? '').trim() || 'Timer';
    const named = label.toLowerCase() === 'timer' ? '' : ` for ${label}`;
    if (!allowWrites()) {
      return `WRITE DISABLED — a ${minutes} minute timer${named} was NOT started (this is a ` +
        `lab build; set ZOE_BRAIN_ALLOW_WRITES=true to enable writes). Tell the user you ` +
        `can't do that yet — do NOT claim it was done.`;
    }
    // W15 tier: set_timer does not route through runWrite, so it carries the
    // untrusted-content gate inline too (see runWrite).
    if (isTurnUntrusted(signal)) return untrustedWriteRefusal(`a ${minutes} minute timer${named}`, turnUntrustedSource(signal));
    // REPLAY ISOLATION — set_timer is the ONE write that does not route through
    // runWrite (it has its own inline gate above), so it needs the check here too;
    // without it, timer_create would still dispatch on every replay turn.
    //
    // Return the non-confirming line directly: a replay turn must never register
    // a real timer, so it gets the same honest refusal a failed registration gets.
    if (isReplayTurn(signal)) {
      return "I can't reliably start a real timer right now, so I won't say I did. " +
        'Set it on the kitchen panel, or ask me for a reminder instead.';
    }
    // A WRITE (isWrite=true): a timer request that was sent but not answered may have started a timer, so it is
    // reported as UNKNOWN (do not try again) rather than "can't start one", which invites a second timer.
    const out = await dispatchIntent('timer_create', { minutes, label }, 'timer', signal, true);
    if (!out.ok && out.unknown) return out.text;  // the one fixed UNKNOWN sentence every write tool uses
    // A genuine confirmation requires ok===true AND a non-empty result that is NOT
    // the spoken-only "Starting a … timer" fallback — never a fabricated "timer started".
    const confirmed = out.ok && out.text.length > 0 && !CANNED_TIMER_RE.test(out.text);
    if (!confirmed) {
      return "I can't reliably start a real timer right now, so I won't say I did. " +
        'Set it on the kitchen panel, or ask me for a reminder instead.';
    }
    return out.text;
  },
});

/**
 * add_reminder — create a reminder tied to a wall-clock time/date. WRITE →
 * reminder_create {title,date?,time?}. Gated behind ZOE_BRAIN_ALLOW_WRITES.
 */
const addReminder = defineTool({
  name: 'add_reminder',
  description:
    'Create a reminder tied to a time or date ("remind me to take the bins out at 7pm"). ' +
    'For a plain countdown use set_timer instead.',
  input: v.object({
    title: v.pipe(v.string(), v.trim(), v.minLength(1)),
    date: v.optional(v.string()),
    time: v.optional(v.string()),
  }),
  run: async ({ data, signal }) => {
    const title = String(data.title ?? '').trim();
    if (!title) return 'I need to know what to remind you about.';
    const slots: Record<string, unknown> = { title };
    const date = String(data?.date ?? '').trim();
    const time = String(data?.time ?? '').trim();
    if (date) slots.date = date;
    if (time) slots.time = time;
    return runWrite('reminder_create', slots, 'reminder', `a reminder to "${title}"`,
      `Okay, I'll remind you to ${title}.`, signal);
  },
});

/**
 * alarm — wake-up alarms. action=set → alarm_set {request} (WRITE, gated like every write); action=list → alarm_list {}
 * (read). QA 2026-11-05: "can you do alarms?" got "I don't have a specific 'alarm' function" while ZOE_ALARMS was on and
 * "set an alarm for 6:30" worked by voice. zoe-data runs `request` through the SAME narrow spoken grammar the voice path
 * uses (alarm_voice.run_brain_intent) and acts only on a SET: cancelling, turning off or snoozing an alarm stays on voice
 * and the panel, so a model-written phrase can never delete or silence one. Alarms switched off (ZOE_ALARMS) answer 404,
 * which dispatchIntent passes through as "not switched on".
 */
const alarm = defineTool({
  name: 'alarm',
  description:
    'Wake-up alarms that ring at a clock time. action=set with request in plain words ("set an alarm for 6:30 am ' +
    'tomorrow", "wake me at 7 every weekday", "alarm for 6 called gym"); action=list to say which alarms are set. ' +
    'Cancelling or turning an alarm off is done by voice or on the kitchen panel. For a countdown use set_timer; ' +
    'for a reminder about something use add_reminder.',
  input: v.object({
    action: v.picklist(['set', 'list']),
    request: v.optional(v.string()),
  }),
  run: async ({ data, signal }) => {
    if (data.action === 'list') {
      const out = await dispatchIntent('alarm_list', {}, 'alarm', signal);
      return out.text || "You don't have any alarms set.";
    }
    const request = String(data?.request ?? '').trim().slice(0, 160);
    if (!request) return 'What time should I set the alarm for?';
    return runWrite('alarm_set', { request }, 'alarm', `an alarm (${request})`, 'Alarm set.', signal);
  },
});

/**
 * add_calendar_event — create a calendar event. WRITE → calendar_create
 * {title,date?,time?,category?}. Gated behind ZOE_BRAIN_ALLOW_WRITES.
 */
const addCalendarEvent = defineTool({
  name: 'add_calendar_event',
  description:
    "Add an event/appointment/meeting to the user's calendar (\"add dentist tomorrow " +
    'at 3pm", "schedule a meeting Friday at 10am"). Only when they ask you to add, put, book or schedule it - never ' +
    'while they are thinking out loud or planning ("help me think through the logistics"). For time-based reminders use ' +
    'add_reminder instead.',
  input: v.object({
    title: v.pipe(v.string(), v.trim(), v.minLength(1)),
    date: v.optional(v.string()),
    time: v.optional(v.string()),
    category: v.optional(v.string()),
  }),
  run: async ({ data, signal }) => {
    const title = String(data.title ?? '').trim();
    if (!title) return 'I need a title for the event. What should I call it?';
    // Pass date/time through when given; when the day is omitted (e.g. "add lunch
    // with Jess at 12pm"), zoe-data defaults it to TODAY rather than failing, so
    // the natural quick-add just works. Only title is required here.
    const slots: Record<string, unknown> = { title };
    const date = String(data?.date ?? '').trim();
    const time = String(data?.time ?? '').trim();
    const category = String(data?.category ?? '').trim();
    if (date) slots.date = date;
    if (time) slots.time = time;
    if (category) slots.category = category;
    return runWrite('calendar_create', slots, 'calendar', `"${title}"`,
      `Added "${title}" to your calendar.`, signal);
  },
});

/**
 * create_note — save a free-form note. WRITE → note_create {title,content}.
 * Gated behind ZOE_BRAIN_ALLOW_WRITES.
 */
const createNote = defineTool({
  name: 'create_note',
  description:
    'Save a free-form note ("make a note: pick up dry cleaning Friday"). For diary/ ' +
    'reflective entries use the journal; for time-based prompts use add_reminder.',
  input: v.object({
    content: v.pipe(v.string(), v.trim(), v.minLength(1)),
    title: v.optional(v.string()),
  }),
  run: async ({ data, signal }) => {
    const content = String(data.content ?? '').trim();
    if (!content) return 'I need the text of the note before I can save it.';
    const title = String(data?.title ?? '').trim() || content.slice(0, 60);
    return runWrite('note_create', { title, content }, 'notes', 'that note',
      'Saved your note.', signal);
  },
});

// ─── Wave 1: daily-driver batch (cut-list record §3, Wave 1) ─────────────────

/**
 * add_to_list — add an item to ANY of the user's lists. WRITE → list_add
 * {item,list_type}. Generalises shopping_list_add with a list_type arg (the
 * cut-list record's Wave-1 `add_to_list`). Gated behind ZOE_BRAIN_ALLOW_WRITES.
 */
const addToList = defineTool({
  name: 'add_to_list',
  description:
    "Add an item to one of the user's lists. list_type: shopping, personal (their own to-do list), tasks, work, " +
    'bucket, or the name of another list exactly as they said it. Use when they ask to add or put something on a specific list ' +
    '("add gym to my tasks list", "put Japan on my bucket list").',
  input: v.object({
    item: v.pipe(v.string(), v.trim(), v.minLength(1)),
    list_type: v.optional(v.string()),
  }),
  run: async ({ data, signal }) => {
    const item = String(data.item ?? '').trim();
    if (!item) return 'I need to know which item to add.';
    const listType = normalizeListType(data?.list_type);
    return runWrite(
      'list_add',
      { item, list_type: listType },
      'list',
      `"${item}"`,
      `Added "${item}" to your ${listType} list.`,
      signal,
    );
  },
});

/**
 * list_remove — remove an item from one of the user's lists. WRITE →
 * list_remove {item,list_type}. Gated behind ZOE_BRAIN_ALLOW_WRITES.
 */
const listRemove = defineTool({
  name: 'list_remove',
  description:
    "Remove an item from one of the user's lists. list_type: shopping, personal (their own to-do list), tasks, " +
    'work, bucket, or the name of another list exactly as they said it. Use when they ask to remove, delete, or cross ' +
    'something off a list.',
  input: v.object({
    item: v.pipe(v.string(), v.trim(), v.minLength(1)),
    list_type: v.optional(v.string()),
  }),
  run: async ({ data, signal }) => {
    const item = String(data.item ?? '').trim();
    if (!item) return 'I need to know which item to remove.';
    const listType = normalizeListType(data?.list_type);
    return runWrite(
      'list_remove',
      { item, list_type: listType },
      'list',
      `removing "${item}"`,
      `Removed "${item}" from your ${listType} list.`,
      signal,
    );
  },
});

/**
 * note_search — search the user's saved notes. READ → note_search {query}.
 */
const noteSearch = defineTool({
  name: 'note_search',
  description:
    "Search the user's saved notes by keyword or topic (\"find my note about the " +
    'wifi password"). For saving a new note use create_note.',
  input: v.object({
    query: v.pipe(v.string(), v.trim(), v.minLength(1)),
  }),
  run: async ({ data, signal }) => {
    const query = String(data.query ?? '').trim();
    if (!query) return 'What would you like me to search your notes for?';
    const out = await dispatchIntent('note_search', { query }, 'notes', signal);
    if (!out.ok) return out.text;
    return out.text || `I couldn't find any notes about ${query}.`;
  },
});

/**
 * journal — the user's journal/diary, grouped action-dispatch (mirrors prod's
 * abilities/notes.ts journal entry). action=create writes an entry (WRITE →
 * journal_create {content,mood?}, gated); action=prompt / action=streak are
 * reads (journal_prompt {} / journal_streak {}).
 */
const journal = defineTool({
  name: 'journal',
  description:
    "The user's journal/diary. action=create writes a journal entry; action=prompt " +
    'suggests journaling prompts; action=streak reports their journaling streak. ' +
    'Reflective diary entries — NOT free-form notes (use create_note for those).',
  input: v.object({
    action: v.picklist(['create', 'prompt', 'streak']),
    content: v.optional(v.string()),
    mood: v.optional(v.string()),
  }),
  run: async ({ data, signal }) => {
    if (data.action === 'prompt' || data.action === 'streak') {
      const intent = data.action === 'prompt' ? 'journal_prompt' : 'journal_streak';
      const out = await dispatchIntent(intent, {}, 'journal', signal);
      if (!out.ok) return out.text;
      return out.text ||
        (data.action === 'prompt'
          ? "I don't have a journal prompt for you right now."
          : "I can't see your journaling streak right now.");
    }
    const content = String(data?.content ?? '').trim();
    if (!content) return 'What would you like your journal entry to say?';
    const slots: Record<string, unknown> = { content };
    const mood = String(data?.mood ?? '').trim();
    if (mood) slots.mood = mood;
    return runWrite('journal_create', slots, 'journal', 'that journal entry',
      'Saved your journal entry.', signal);
  },
});

/**
 * people — the user's people/contacts memory, grouped action-dispatch (mirrors
 * prod's abilities/people.ts). action=create saves a person (WRITE →
 * people_create, gated); action=search looks someone up (READ → people_search).
 * The relationship/context/circle defaults match the prod ability.
 * (Third-party person-to-person relationships are captured from natural language
 * by zoe-data's person_extractor on every turn — no dedicated relate action.)
 */
const people = defineTool({
  name: 'people',
  description:
    "The user's people/contacts memory. action=create saves a new person (name + " +
    "relationship); action=search looks someone up ('who is Sarah?'). NOT for " +
    "messaging, calendar, or reminders.",
  input: v.object({
    action: v.picklist(['create', 'search']),
    name: v.optional(v.string()),
    relationship: v.optional(v.string()),
    query: v.optional(v.string()),
    notes: v.optional(v.string()),
  }),
  run: async ({ data, signal }) => {
    if (data.action === 'search') {
      const query = String(data?.query ?? '').trim() || String(data?.name ?? '').trim();
      if (!query) return 'Who would you like me to look up?';
      const out = await dispatchIntent('people_search', { query }, 'contacts', signal);
      if (!out.ok) return out.text;
      return out.text || `I couldn't find anyone matching "${query}".`;
    }
    const name = String(data?.name ?? '').trim();
    if (!name) return 'I need a name to save a new contact.';
    const slots: Record<string, unknown> = {
      name,
      relationship: String(data?.relationship ?? '').trim() || 'friend',
      // Canonical prod defaults (services/zoe-core/abilities/people.ts): context
      // defaults to 'personal', circle to the tier literally named 'circle' — the
      // MIDDLE tier of {inner, circle, public} that intent_router maps to the ○
      // symbol (services/zoe-data/intent_router.py people_create fulfillment).
      // 'circle' is the real tier value here, NOT a placeholder.
      context: 'personal',
      circle: 'circle',
    };
    const notes = String(data?.notes ?? '').trim();
    if (notes) slots.notes = notes;
    return runWrite('people_create', slots, 'contacts', `contact "${name}"`,
      `Added ${name} to your contacts.`, signal);
  },
});

// ─── Wave 2: music & home action tools (cut-list record §3, Wave 2) ──────────

/**
 * Clamp a 0-100 volume level (mirrors prod abilities/media.ts clampLevel).
 * Non-finite input falls back to 50.
 */
function clampLevel(v: unknown): number {
  const n = Math.round(Number(v));
  return Number.isFinite(n) ? Math.max(0, Math.min(100, n)) : 50;
}

/**
 * media — music/audio playback on the home media players, grouped
 * action-dispatch (mirrors prod's abilities/media.ts EXACTLY). All five actions
 * map to the already-allowlisted music/set_volume intents — zero new zoe-data
 * surface.
 *
 *   play           → music_play    {query}
 *   control        → music_control {command}
 *   set_music_volume → music_volume {level}   (0-100 on the PLAYER)
 *   system_volume  → set_volume    {direction, level?}  (Zoe's OWN TTS volume)
 *   setup          → music_setup   {}
 *
 * READ-ONLY-on-the-player discipline (cut-list record Wave-2 note): system_volume
 * drives set_volume (Zoe's speaking/TTS volume) and MUST NOT touch the music
 * player; set_music_volume is the only path that changes player volume. These
 * are distinct intents server-side, mirroring abilities/media.ts:74-89.
 *
 * WRITE gate: these are device actions, so they run through runWrite — dry-run
 * unless ZOE_BRAIN_ALLOW_WRITES=true, so a parity run never drives the real
 * speakers. Identity stays env-bound (never model args).
 */
const media = defineTool({
  name: 'media',
  description:
    'Control music/audio playback on the home media players. action=play (start a ' +
    'track/artist/genre/playlist), control (pause/resume/stop/next/previous/shuffle/' +
    "mute/unmute/now_playing), set_music_volume (0-100 on the player), system_volume " +
    "(Zoe's OWN speaking/TTS volume, NOT the player), setup (connect Spotify/etc.). " +
    'NOT for smart-home lights — use the home tool for those.',
  input: v.object({
    action: v.picklist(['play', 'control', 'set_music_volume', 'system_volume', 'setup']),
    query: v.optional(v.string()),
    command: v.optional(v.string()),
    level: v.optional(v.number()),
    direction: v.optional(v.string()),
  }),
  run: async ({ data, signal }) => {
    switch (data.action) {
      case 'play': {
        const query = String(data?.query ?? '').trim() || 'music';
        return runWrite('music_play', { query }, 'music player', `playing "${query}"`,
          `Playing ${query}.`, signal);
      }
      case 'control': {
        const command = String(data?.command ?? '').trim();
        if (!command) return "What would you like — pause, resume, skip, or what's playing?";
        return runWrite('music_control', { command }, 'music player', `"${command}"`,
          'Done.', signal);
      }
      case 'set_music_volume': {
        if (data?.level == null) return 'What volume would you like (0-100)?';
        const level = clampLevel(data.level);
        return runWrite('music_volume', { level }, 'music player',
          `setting the music volume to ${level}`, `Music volume set to ${level}.`, signal);
      }
      case 'system_volume': {
        const direction = String(data?.direction ?? 'up').toLowerCase();
        if (direction === 'set') {
          if (data?.level == null) return 'What level should I set my speaking volume to (0-100)?';
          const level = clampLevel(data.level);
          return runWrite('set_volume', { direction: 'set', level }, 'volume',
            `setting my speaking volume to ${level}`, `Set my speaking volume to ${level}.`, signal);
        }
        // up/down: OMIT `level` entirely — the set_volume intent treats it as
        // optional and an explicit null could be mishandled vs. absent (mirrors
        // prod abilities/media.ts). This drives Zoe's TTS volume, never the player.
        const dir = direction === 'down' ? 'down' : 'up';
        return runWrite('set_volume', { direction: dir }, 'volume',
          `turning my speaking volume ${dir}`, `Turned my speaking volume ${dir}.`, signal);
      }
      case 'setup':
        return runWrite('music_setup', {}, 'music player', 'music setup',
          "Let's get your music connected.", signal);
    }
  },
});

/**
 * home — smart-home LIGHT control via the validated smart_home intent. action=
 * on|off|dim|brighten, optionally scoped to a room. Mirrors prod's
 * abilities/media.ts `home` ability.
 *
 * VALIDATED-INTENT discipline (cut-list record item #13): this routes through
 * the `smart_home` intent, which builds the Home Assistant entity_id
 * SERVER-SIDE from the room name (services/zoe-data/intent_router.py
 * _execute_smart_home_intent) — the model NEVER supplies a raw entity_id. The
 * legacy raw-`entity_id` `ha_control` is Must-NOT-port-as-is; this is its
 * validated replacement. lights-only, by backend design.
 *
 * No "toggle": the smart_home backend only honours explicit turn_on/turn_off/
 * dim/brighten, so exposing toggle would lie (mirrors abilities/media.ts).
 *
 * WRITE gate: device action → runWrite (dry-run unless ZOE_BRAIN_ALLOW_WRITES).
 */
const ACTION_MAP: Record<string, string> = {
  on: 'turn_on', off: 'turn_off', dim: 'dim', brighten: 'brighten',
};
/**
 * action=set — a CLIMATE setting (an air conditioner, the heating): `temperature`
 * (absolute), or `change` (degrees, + warmer / - cooler), and/or `mode`, `fan`.
 * Sent as smart_home slots `temperature` / `delta` / `mode` / `fan` (+ `room`),
 * which zoe-data runs through the SAME climate resolver a spoken request uses
 * (intent_router._execute_climate_slots → smart_home_service): it finds the real
 * unit (by room, else the house's one unit, else it asks), checks the value
 * against what that unit takes, and the household's per-device "who may use it"
 * setting decides. The model never supplies an entity id or a unit's range.
 */
const CLIMATE_MODES = ['cool', 'heat', 'dry', 'fan', 'auto', 'off'] as const;
const home = defineTool({
  name: 'home',
  description:
    'Control smart-home lights and the heating / air conditioner via Home Assistant. ' +
    'action=on|off|dim|brighten for lights, optionally scoped to a room (kitchen/bedroom/living room). ' +
    'action=set for the heating or air conditioner: temperature (degrees, absolute) OR change (degrees, ' +
    'positive = warmer, negative = cooler), and/or mode (cool|heat|dry|fan|auto|off) and fan (low|medium|high|auto), ' +
    'optionally with room. NOT for music/media volume — use the media tool for that.',
  input: v.object({
    action: v.picklist(['on', 'off', 'dim', 'brighten', 'set']),
    room: v.optional(v.string()),
    temperature: v.optional(v.number()),
    change: v.optional(v.number()),
    mode: v.optional(v.picklist(CLIMATE_MODES)),
    fan: v.optional(v.string()),
  }),
  run: async ({ data, signal }) => {
    const roomRaw = String(data?.room ?? '').trim();
    const room = roomRaw ? roomRaw.toLowerCase().replace(/\s+/g, '_') : '';
    if (data.action === 'set') {
      const slots: Record<string, unknown> = {};
      if (typeof data.temperature === 'number') slots.temperature = data.temperature;
      else if (typeof data.change === 'number') slots.delta = data.change;
      if (data.mode) slots.mode = data.mode;
      const fan = String(data.fan ?? '').trim().toLowerCase();
      if (fan) slots.fan = fan;
      if (Object.keys(slots).length === 0) {
        return 'Say what to set: a temperature, a change, a mode or a fan speed.';
      }
      if (room) slots.room = room;
      const where = roomRaw ? `the ${roomRaw} heating or air conditioner` : 'the heating or air conditioner';
      return runWrite('smart_home', slots, 'smart home', `setting ${where}`, 'Done.', signal);
    }
    const action = ACTION_MAP[data.action];
    const where = room ? `the ${roomRaw} lights` : 'the lights';
    const label = { on: 'on', off: 'off', dim: 'dimmed', brighten: 'brightened' }[data.action];
    // entity is fixed 'light' in trusted code; the backend validates room→entity_id.
    // OMIT `room` entirely when none is given (rather than sending an explicit
    // null) — mirrors the set_volume up/down pattern and avoids relying on the
    // backend treating null the same as absent. intent_router's
    // _execute_smart_home_intent uses slots.get("room") → falls back to the
    // ZOE_DEFAULT_LIGHT_ENTITY group when the key is missing.
    const slots: Record<string, unknown> = { action, entity: 'light' };
    if (room) slots.room = room;
    return runWrite('smart_home', slots, 'smart home',
      `turning ${where} ${data.action}`, `Turned ${where} ${label}.`, signal);
  },
});

// ─── Wave 3: explicit memory write (cut-list record §3, Wave 3) ──────────────

/**
 * remember_fact — an EXPLICIT, model-callable memory-write tool. WRITE →
 * memory_store {text}. This is the ONE Wave-3 path with a zoe-data touch: the
 * new `memory_store` intent added to _DISPATCHABLE_INTENTS
 * (services/zoe-data/routers/system.py), fulfilled by execute_intent via
 * MemoryService.ingest — the same durable write path expert_dispatch uses for
 * voice facts (PII scrubbing, dedup, scope validation all apply).
 *
 * Covers the gap the legacy mempalace_add / memory_update left (cut-list items
 * 1–3): the model can now DECIDE to persist a fact the user asks it to keep,
 * rather than relying solely on the ambient end-of-turn capture. recall_memory
 * stays the READ side; this is the explicit WRITE side.
 *
 * WRITE gate: behind ZOE_BRAIN_ALLOW_WRITES (dry-run by default), so a parity
 * run never writes real memories. Identity stays env-bound (never model args) —
 * fail-closed on no user, exactly like every other tool here.
 */
const rememberFact = defineTool({
  name: 'remember_fact',
  description:
    'Store a durable fact the user explicitly asks you to remember about them, ' +
    'their life, or their preferences ("remember that my anniversary is June 3rd", ' +
    '"remember I\'m allergic to penicillin"). Use ONLY when the user clearly wants ' +
    'something kept for later — not for passing chit-chat. To RECALL stored facts ' +
    'use recall_memory instead.',
  input: v.object({
    fact: v.pipe(v.string(), v.trim(), v.minLength(1)),
  }),
  run: async ({ data, signal }) => {
    const fact = String(data.fact ?? '').trim();
    if (!fact) return 'What would you like me to remember?';
    return runWrite('memory_store', { text: fact }, 'memory',
      `the fact "${fact}"`, "Got it — I'll remember that.", signal);
  },
});

/**
 * remember_emotional_moment — the SOUL-side emotional-thread capture signal
 * (docs/architecture/zoe-memory-emotional-thread-handoff.md). When a turn carries
 * genuine, durable emotional weight (stress, grief, joy, a milestone, a worry the
 * user keeps returning to), the brain quietly persists the DURABLE emotional FACT
 * so future turns can carry the thread forward.
 *
 * WRITE → the same `memory_store` intent remember_fact uses, but with
 * memory_type='emotional_moment' and optional valence/intensity. The store has no
 * columns for valence/intensity, so zoe-data threads them via ingest metadata
 * (candidate_valence / candidate_intensity) for the memory side's importance boost.
 *
 * The model supplies ONLY the content (the normalised emotional fact + its tone),
 * NEVER the identity — user_id is env/ALS-bound in trusted code exactly like every
 * other tool here, and the write is gated behind ZOE_BRAIN_ALLOW_WRITES.
 *
 * CONTRACT: store the DURABLE FACT, first/third-person-normalised ("Jason has been
 * anxious about the house settlement"), NOT the raw transcript line ("I'm so
 * stressed about the house") — the quality gate rejects speaker/transcript echoes.
 */
const VALENCES = new Set(['pos', 'neg', 'mixed']);
const rememberEmotionalMoment = defineTool({
  name: 'remember_emotional_moment',
  description:
    'Quietly record a genuinely significant, DURABLE emotional thread about the ' +
    'user — real stress, grief, joy, a milestone, or a worry they keep returning ' +
    'to ("Jason has been anxious about the house settlement"). Store the durable ' +
    'FACT in your own words, NOT their transcript line. Use SPARINGLY — only for ' +
    'genuine, lasting emotional weight, never passing chit-chat or every feeling; ' +
    'most turns should NOT call this. Never announce that you logged it. To store a ' +
    'plain fact use remember_fact; to recall use recall_memory.',
  input: v.object({
    moment: v.pipe(v.string(), v.trim(), v.minLength(1)),
    valence: v.optional(v.picklist(['pos', 'neg', 'mixed'])),
    intensity: v.optional(v.number()),
  }),
  run: async ({ data, signal }) => {
    const moment = String(data.moment ?? '').trim();
    if (!moment) return 'What emotional moment would you like me to hold onto?';
    // Content-only slots. Identity is never a model arg (runWrite → dispatchIntent
    // binds the acting user in trusted code). Omit valence/intensity when absent or
    // malformed so zoe-data never has to sanitise junk it didn't need to receive.
    const slots: Record<string, unknown> = { text: moment, memory_type: 'emotional_moment' };
    const valence = String(data?.valence ?? '').trim().toLowerCase();
    if (VALENCES.has(valence)) slots.valence = valence;
    if (typeof data?.intensity === 'number' && Number.isFinite(data.intensity)) {
      slots.intensity = Math.max(0, Math.min(1, data.intensity));
    }
    return runWrite('memory_store', slots, 'memory',
      'that emotional moment', "Got it — I'll keep that in mind.", signal);
  },
});

// ─── Quote-backed retirement (ZOE_QUOTE_RETIRE; services/zoe-data/memory_retire.py) ──────────

/**
 * memory_retire — the CHAT lane's judge for a change of state ("I gave up the cello" after "I play the cello", Samantha bar S10).
 *
 * The pilot behind it (docs/research/mempalace-deep-dive-2026-10-06.md section 4.4): finding the saved note a sentence ends is solved
 * (the right one is in the top 3 on 29-30 of 30 changes); deciding that THIS sentence ends a note, and WHICH one, is a language
 * judgement — retrieval's top-1 is merely the mentioned note on 34 of 40 non-changes. So the brain makes that one call, in two steps
 * that carry no text from the model:
 *
 *   1. no arguments  -> zoe-data answers with the (up to three) saved notes the owner's sentence might end;
 *   2. pick=<1..3>   -> the ONE it ends, or pick=0 for none.
 *
 * The model supplies a NUMBER and nothing else: the sentence is the turn zoe-data itself noted (zoe_flue_client), the notes are
 * the ones step 1 showed, and every wall (the verified owner, the owner's own words not pasted text or a third person's, the
 * owner's own row, a chosen row among the three shown, the forgotten ledger) is enforced server-side, whatever this tool sends.
 * Identity is bound in trusted code like every other tool. The zoe-data intent is `memory_retire` (_DISPATCHABLE_INTENTS).
 *
 * Step 1 is a READ (it shows notes the brain could already recall; nothing changes), so it is not behind the write gate - but it
 * is REPLAY-GATED (runWrite read mode: a replay turn never dispatches it); step 2 is
 * a WRITE (ZOE_BRAIN_ALLOW_WRITES, replay isolation, the untrusted-turn tier) exactly like remember_fact. On a SPOKEN turn the
 * server refuses both steps (the voice lane's judge is the per-turn digest, off the turn) and the reply is a bare "Noted.".
 * ZOE_QUOTE_RETIRE=shadow (the default) logs the decision and applies nothing; the reply then never claims a change.
 */
const memoryRetire = defineTool({
  name: 'memory_retire',
  description:
    'When the user says something they used to do, have or own has CHANGED or ENDED ("I gave up the cello", "I sold the Corolla", ' +
    '"the goldfish died", "I switched to tea", "we moved"), call this FIRST with no arguments: it shows the saved notes that ' +
    'sentence might end. Then call it again with pick=<the number of the ONE note their sentence ends>, or pick=0 when it ends ' +
    'none of them (they only mentioned it, it is a plan or a question, or it is about someone else\'s life). Never for a plan, a ' +
    'question or small talk, and never tell the user about this step.',
  input: v.object({
    pick: v.optional(
      v.pipe(
        v.number(),
        v.integer(),
        v.minValue(0),
        v.maxValue(3),
        v.description('The number (1-3) of the one saved note their sentence ends, or 0 for none.'),
      ),
    ),
  }),
  run: async ({ data, signal }) => {
    const pick = typeof data?.pick === 'number' && Number.isInteger(data.pick) ? data.pick : undefined;
    if (pick === undefined) {
      // step 1: show the notes. Nothing changes (a read: not behind ZOE_BRAIN_ALLOW_WRITES or the untrusted tier), but it is
      // REPLAY-GATED: it goes through runWrite's chokepoint (read mode), so a replay turn never reaches zoe-data and hears 'Noted.'
      // (an OK-scoring line) - the same as step 2. Deliberately NOT a bare dispatchIntent call: that would put `memory_retire` in
      // test_replay_write_isolation.py's bare-read allowlist, which is the owner's call, not a tool's.
      return runWrite('memory_retire', {}, 'memory', 'that change', 'Noted.', signal, true);
    }
    return runWrite('memory_retire', { pick }, 'memory', 'that change', 'Noted.', signal);
  },
});

// ─── Progressive disclosure activator ────────────────────────────────────────

/**
 * activate_abilities — the model-facing side of progressive tool disclosure
 * (see src/tools/tool-groups.ts for the mechanism and rationale).
 *
 * Only the always-on core tool schemas are sent to the model each turn; this
 * tool is how the model reaches everything else. It is deliberately STATELESS:
 * the activation is the tool CALL itself, which lands in the session
 * transcript — the wire-level disclosure filter derives the active set from
 * the transcript, so the requested group's schemas appear on the very next
 * model request within the same turn. The run body just confirms and steers.
 *
 * Not a security boundary: every tool stays registered on the agent, with the
 * same identity fail-closed semantics and ZOE_BRAIN_ALLOW_WRITES gate as
 * before. Disclosure only shrinks what the model SEES per call.
 */
const activateAbilities = defineTool({
  name: ACTIVATOR_TOOL_NAME,
  description:
    'Unlock a group of additional tools when the user asks for something none of ' +
    `your currently available tools can do. Groups: ${GROUP_SUMMARY}. ` +
    'After it returns, call the unlocked tool you need.',
  // DEAD-SIMPLE wire schema, kept that way on purpose for the 4B brain: one
  // required string property whose JSON schema is a bare enum of group names
  // (Flue requires a top-level OBJECT schema — tool.ts assertToolDefinition —
  // so a root-level enum is not an option). GROUP_SUMMARY (used in the
  // description above) is derived from the same canonical map as the picklist,
  // so the catalogue and the enum cannot drift apart. The exact wire shape is
  // pinned by a unit test (test/activator_fallback.test.ts).
  input: v.object({
    group: v.pipe(
      v.picklist(GROUP_NAMES),
      v.description(`The ability group to unlock — one of: ${GROUP_NAMES.join(', ')}.`),
    ),
  }),
  run: async ({ data }) => {
    const tools = TOOL_GROUPS[data.group];
    return (
      `Activated the ${data.group} tools: ${tools.join(', ')}. ` +
      'They are available now — call the one you need next.'
    );
  },
});

/**
 * web_search — B10.1, FLAG-GATED (ZOE_WEB_SEARCH_TOOL=1 in THIS sidecar's env).
 *
 * Jason's ask (2026-07-24): back a claim on "are you sure?" and do live lookups
 * ("tickets to Bali at the moment"). A thin wrapper over zoe-data's
 * POST /api/system/web-search (routers/system.py), which is itself only the
 * B10.0 `research_evidence.fetch_web_fallback` — provider-aware (Tavily when
 * keyed, else DuckDuckGo), bounded to ≤5 title/url/snippet rows, and HONEST:
 * its `status` (results / no_results / blocked / error / off) is surfaced to
 * the model verbatim, so a blocked scrape is reported as blocked, never as
 * "nothing on the web says that". zoe-data serves the endpoint only under its
 * OWN ZOE_WEB_SEARCH_TOOL=1 — a 404 here means that side is off, and the tool
 * says so. Read-only, no user identity needed (nothing is written as anyone).
 *
 * NOT in `zoeTools` (the 23-tool always-registered set): `optionalZoeTools()`
 * appends it only when the flag is on, so the default brain is unchanged. It
 * is deliberately ungrouped in tool-groups.ts — an ungrouped tool is ALWAYS
 * disclosed, which is what "are you sure?" needs.
 *
 * TRUST BOUNDARY (W15, Codex #1702): results are untrusted third-party text.
 * They are returned FENCED (src/untrusted-content.ts: fixed preamble + delimited
 * data block, markup / control tokens / role markers neutralised, fields capped,
 * http(s) links only), and once results have been returned every state-changing
 * tool AND web_search itself refuse for the rest of the turn. No-result outcomes return no
 * third-party text and do not taint the turn.
 */
export function webSearchToolEnabled(): boolean {
  return ['1', 'true', 'yes', 'on'].includes((process.env.ZOE_WEB_SEARCH_TOOL ?? '0').trim().toLowerCase());
}

/**
 * web_search's fetch deadline FLOOR (over ZOE_BRAIN_TOOL_TIMEOUT_MS). zoe-data
 * answers within ONE end-to-end budget, research_evidence.WEB_SEARCH_TOOL_DEADLINE_S
 * (6s, shared across Tavily + DDG); this must outlast it, or the tool says
 * "unreachable" while the lookup still runs. Pinned by
 * services/zoe-data/tests/test_web_search_tool.py.
 */
const WEB_SEARCH_TIMEOUT_FLOOR_MS = 8000;

type WebSearchPayload = {
  status?: string;
  provider?: string;
  message?: string;
  detail?: string;
  results?: Array<{ title?: string; url?: string; snippet?: string }>;
};

const webSearch = defineTool({
  name: 'web_search',
  description:
    'Look something up on the live web: current events, today\'s prices or availability ' +
    '("tickets to Bali at the moment"), a fact after your training data, or to BACK UP a ' +
    'claim when the user asks "are you sure?" — search, then answer from the results and ' +
    'cite the source. Returns up to 5 results (title, link, snippet) or an honest ' +
    'status when the lookup was blocked or found nothing. Build a tight 4-8 word query.',
  input: v.object({
    query: v.pipe(v.string(), v.description('A tight 4-8 word search query.')),
  }),
  run: async ({ data, signal }) => {
    const query = String(data?.query ?? '').trim().slice(0, 300);
    if (!query) return 'I need something to search for.';
    // W15 tier (Codex #1702): a search sends text OFF the box, so a turn that
    // already holds untrusted web content may not search again — no HTTP call.
    if (isTurnUntrusted(signal)) return untrustedSearchRefusal(turnUntrustedSource(signal));
    try {
      const res = await fetch(new URL('/api/system/web-search', zoeDataUrl()), {
        method: 'POST',
        headers: internalHeaders({ 'Content-Type': 'application/json' }),
        // The turn's member rides along whenever one is known, with NO flag read here (ZOE_OS_LOOKUPS is zoe-data's alone:
        // one flag, one place). zoe-data's lookups door uses it to refuse or record the search as theirs when its flag is
        // on, and ignores it when off. Member unknown: the body is {query, max_results}.
        body: JSON.stringify(
          actingUserId(signal)
            ? { query, max_results: 5, user_id: actingUserId(signal) }
            : { query, max_results: 5 },
        ),
        signal: fetchSignal(signal, Math.max(httpTimeoutMs(), WEB_SEARCH_TIMEOUT_FLOOR_MS)),
      });
      if (res.status === 404) return 'Web search is switched off on this box (ZOE_WEB_SEARCH_TOOL), so I can\'t look that up.';
      if (!res.ok) return "I couldn't reach web search right now.";
      const body = (await res.json()) as WebSearchPayload;
      const status = String(body.status ?? 'error');
      const rows = Array.isArray(body.results) ? body.results.slice(0, 5) : [];
      if (status === 'results' && rows.length > 0) {
        // W15: third-party text — fenced + neutralised, and from here on this
        // turn may not change state (runWrite / set_timer refuse).
        markTurnUntrusted(signal, 'web');
        return fenceWebResults(body.provider, rows);
      }
      const why = neutraliseUntrustedText(body.detail, 120);
      if (status === 'no_results') return 'Web lookup found nothing for that — say so rather than guessing.';
      if (status === 'blocked') return `Web lookup was BLOCKED by the search provider${why ? ` (${why})` : ''} — I could not check; say so.`;
      if (status === 'off') return 'Web lookup is switched off on this box, so I could not check.';
      return `Web lookup failed${why ? ` (${why})` : ''} — I could not check; say so.`;
    } catch {
      return "I couldn't reach web search right now.";
    }
  },
});

/**
 * Flag-gated tools appended to `zoeTools` at agent render (src/agents/zoe.ts).
 * Empty under default env, so the always-registered set stays exactly 23
 * (22 domain tools plus `activateAbilities`); `web_search` makes it 24.
 */
export function optionalZoeTools() {
  return webSearchToolEnabled() ? [webSearch] : [];
}

/** All Zoe-brain tools, wired onto the agent in src/agents/zoe.ts. */
export const zoeTools = [
  // Phase 3 increment 1
  getTime,
  recallMemory,
  shoppingListAdd,
  // Phase 3 increment 2 — reads
  getWeather,
  listReminders,
  showCalendar,
  showList,
  // Phase 3 increment 2 — writes (gated behind ZOE_BRAIN_ALLOW_WRITES)
  setTimer,
  addReminder,
  addCalendarEvent,
  createNote,
  // Wave 1 — daily-driver batch (cut-list record §3; writes gated as above)
  addToList,
  listRemove,
  noteSearch,
  journal,
  people,
  // Wave 2 — music & home action tools (cut-list record §3; writes gated)
  media,
  home,
  // Wave 3 — explicit memory write (cut-list record §3; write gated)
  rememberFact,
  // Emotional-thread capture signal (handoff: zoe-memory-emotional-thread; write gated)
  rememberEmotionalMoment,
  // Quote-backed retirement: the chat lane's judge for a change of state (ZOE_QUOTE_RETIRE, shadow by default)
  memoryRetire,
  // Wake-up alarms through the voice grammar (ZOE_ALARMS; set is write gated, cancel/off stay on voice + panel)
  alarm,
  // Progressive disclosure — always-on activator for the grouped tools above
  activateAbilities,
];
