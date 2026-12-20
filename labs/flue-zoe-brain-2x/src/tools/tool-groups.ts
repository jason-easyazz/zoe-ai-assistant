/**
 * Progressive tool disclosure for the Flue Zoe brain — the port of prod's
 * pattern (services/zoe-core/extensions/abilities.ts: always-on core +
 * relevance-matched tools per turn via `pi.setActiveTools`) onto the Flue
 * sidecar.
 *
 * WHY: all 11 tool schemas were sent on EVERY model call. On the 4B Gemma
 * brain that bloats the prompt (slower prefill in the 8k context) and hurts
 * tool-choice reliability. Prod solves it with progressive disclosure; this
 * module is the sidecar's equivalent.
 *
 * THE MECHANISM (and why it lives at the wire, not the agent): Flue
 * 1.0.0-beta.6 exposes NO per-turn tool switching — `AgentRuntimeConfig.tools`
 * is a static `ToolDefinition[]` and `ToolContext` is only `{input, signal}`
 * (verified in @flue/runtime dist types). pi-agent-core's
 * `AgentHarness.setActiveTools()` exists (pi 0.80.2
 * packages/agent/src/harness/agent-harness.ts) but Flue does not surface it.
 * The sidecar DOES own the wire: every model call goes through the registered
 * `zoe-capped-completions` api handler (src/providers/capped-completions.ts),
 * which sees the full pi-ai `Context {systemPrompt, messages, tools}`. So
 * disclosure filters `context.tools` there — the model only ever SEES the
 * active schemas, while ALL tools stay registered on the agent, so any tool
 * the model does call still executes normally (execution looks tools up in
 * the agent's own registry, not in the wire copy — same seam the iteration
 * cap already relies on).
 *
 * ACTIVE SET, derived STATELESSLY from the request itself (no shared mutable
 * state, so concurrent sessions can't leak into each other and a process
 * restart loses nothing):
 *   1. the always-on core (get_time, recall_memory, activate_abilities);
 *   2. groups keyword-matched against the session's USER messages (prod's
 *      `isRelevant` analogue — deterministic, no embedder). Session-sticky by
 *      default (see PROMPT-CACHE STABILITY below); `ZOE_BRAIN_STICKY_DISCLOSURE=
 *      false` restores the old last-user-message-only match, where a keyword
 *      group decays again on the next turn that lacks the keyword;
 *   3. groups the model explicitly unlocked via the `activate_abilities` tool
 *      anywhere in this session's transcript (the call lands in `messages`,
 *      so the very NEXT model request in the same turn already discloses the
 *      group — no state handoff needed);
 *   4. groups whose tools were already called in this session (sticky: a
 *      follow-up turn like "and tomorrow?" keeps get_weather visible without
 *      re-activation).
 * Trade-off (documented in README): the per-session set grows monotonically —
 * a long session that touches every domain converges back to all schemas.
 * Sessions are per-conversation, so in practice a typical turn carries 3
 * schemas instead of all 19.
 *
 * PROMPT-CACHE STABILITY (2026-09-27). Gemma's chat template renders the tool
 * declarations INSIDE the system turn — `<|turn>system\n{instructions}{<|tool>…
 * per tool}<turn|>` — i.e. after the ~2.2k-token instructions and BEFORE every
 * history message. llama-server's prompt cache reuses only a byte-identical
 * PREFIX, so any change to the disclosed tool block re-prefills the tool tail
 * AND the whole session history. Measured on the 2026-09-26 replay (one
 * session, `--parallel 1`): turns split into hits (`f_keep 1.000`, 11-20
 * tokens re-prefilled, ~200 ms) and misses (`f_keep 0.73-0.88`, 282-854 tokens,
 * 0.6-1.5 s before the first token), the divergence sitting ~75% in — right
 * after the instructions, at the tool block. Two causes, both fixed here:
 *   - last-message-only keyword matching made the block RETRACT on the next
 *     turn without the keyword (a miss on the keyword turn AND the turn after);
 *     session-sticky matching makes the block append-only for the session;
 *   - disclosed tools were emitted in REGISTRATION order, so a newly activated
 *     group was inserted mid-block; they are now emitted in ACTIVATION order
 *     (core + unknown first, then groups by first activation), so a new group
 *     APPENDS and the tools already disclosed stay in the cached prefix.
 * Model-visible effect: a group mentioned earlier in the session stays offered
 * on later turns (at most the schemas of groups the session has touched), and
 * the tool block's order follows the session rather than the registry.
 *
 * Unknown Zoe tool names (registered on the agent but absent from the grouping
 * map) are ALWAYS disclosed — adding a 12th Zoe tool without grouping it here
 * must not make it silently invisible. The ONE exception is the pi/Flue coding
 * built-ins (read/write/edit/bash/grep/glob/task), which the Flue harness
 * injects on every turn regardless of the sidecar's tool list: those are
 * unconditionally STRIPPED (see CODING_BUILTIN_TOOL_NAMES) — a family voice
 * assistant must never be handed bash/write/edit/task, and they bloat the 4B
 * context.
 *
 * Kill switch: ZOE_BRAIN_PROGRESSIVE_TOOLS=false restores the old
 * all-schemas-every-call behaviour (used for A/B latency comparison).
 *
 * Part of the live Zoe brain (flue-zoe-brain-2x.service, :3579).
 */
import type { Context, Message } from '@earendil-works/pi-ai';
import { hasEmotionalWeight } from './emotional-cues.ts';

/** The always-disclosed activator tool (defined in zoe-tools.ts). */
export const ACTIVATOR_TOOL_NAME = 'activate_abilities';

/**
 * pi/Flue coding-agent built-ins that the harness injects into EVERY model
 * turn regardless of the sidecar's own tool list.
 *
 * WHY THIS EXISTS: Flue's harness always assembles the framework's built-in
 * coding toolset alongside the agent's declared tools — verified in the
 * runtime dist, `createBuiltinToolGroups` → `createTools(env, …)` in
 * @flue/runtime (skill-package chunk: `createReadTool`/`createWriteTool`/
 * `createEditTool`/`createBashTool`/`createGrepTool`/`createGlobTool`, plus the
 * optional `createTaskTool`). `defineAgent` exposes NO option to suppress them,
 * so the sidecar cannot avoid registering them; they arrive on `context.tools`
 * on every wire call. That is a correctness AND safety defect for a family
 * VOICE assistant: it must never be handed `bash`/`write`/`edit`/`task`, and
 * the extra schemas bloat the ~8k context on the 4B brain. Production's brain
 * never sends these.
 *
 * These names are NOT in any Zoe ability group, so before this denylist the
 * "unknown tool names always survive" rule below waved them straight through.
 * We strip them unconditionally at the disclosure chokepoint (the one place
 * that already rewrites `context.tools` every call). The names are the exact
 * ones the framework registers (confirmed from the @flue/runtime source).
 *
 * NOTE: this denylist is intentionally the framework CODING built-ins only. It
 * must NOT list `activate_abilities` or any real Zoe tool — those are handled
 * by the disclosure logic and must keep flowing.
 */
export const CODING_BUILTIN_TOOL_NAMES: ReadonlySet<string> = new Set([
  'read',
  'write',
  'edit',
  'bash',
  'grep',
  'glob',
  'task',
]);

/** Always-on core: cheap, every-turn-relevant, plus the activator itself. */
export const CORE_TOOL_NAMES: readonly string[] = [
  'get_time',
  'recall_memory',
  ACTIVATOR_TOOL_NAME,
];

/**
 * Ability groups → the tool names they disclose. Mirrors the domain split of
 * the prod abilities (weather / lists / timers / reminders / calendar / notes).
 */
export const TOOL_GROUPS = {
  weather: ['get_weather'],
  lists: ['shopping_list_add', 'add_to_list', 'list_remove', 'show_list'],
  timers: ['set_timer'],
  alarms: ['alarm'],
  reminders: ['list_reminders', 'add_reminder'],
  calendar: ['show_calendar', 'add_calendar_event'],
  notes: ['create_note', 'note_search'],
  journal: ['journal'],
  people: ['people'],
  media: ['media'],
  home: ['home'],
  memory: ['remember_fact', 'remember_emotional_moment', 'memory_retire'],
} as const satisfies Record<string, readonly string[]>;

export type AbilityGroup = keyof typeof TOOL_GROUPS;

export const GROUP_NAMES = Object.keys(TOOL_GROUPS) as readonly AbilityGroup[];

/**
 * One-line human purpose per group, used to build the `activate_abilities`
 * tool description. Kept HERE, next to the canonical map, and typed as a
 * total Record so adding a group without a purpose line is a compile error —
 * the activator's description can never silently drift out of sync with the
 * groups its picklist accepts.
 */
export const GROUP_PURPOSES: Record<AbilityGroup, string> = {
  weather: 'current weather / forecast',
  lists: 'add to, remove from, or show shopping/task lists',
  timers: 'countdown timers',
  alarms: 'set or list wake-up alarms',
  reminders: 'list or create reminders',
  calendar: 'show or add events',
  notes: 'save or search notes',
  journal: 'diary entries, journaling prompts, streak',
  people: 'save or look up people/contacts',
  media: 'play/control music, set music or speaking volume',
  home: 'turn on/off, dim, or brighten the lights',
  memory: 'store a fact the user asks you to remember, or a durable emotional moment',
};

/**
 * The model-facing group catalogue — every group with its purpose line, derived
 * from the canonical map (never hand-maintained). Used in BOTH places the model
 * can learn its groups from: the `activate_abilities` tool description
 * (zoe-tools.ts) and the agent's system instructions (agents/zoe.ts). The E2E
 * finding behind the latter: a catalogue that lives only in a tool description
 * is invisible while the model is deciding whether to call any tool at all.
 */
export const GROUP_SUMMARY = GROUP_NAMES.map(
  (group) => `${group} (${GROUP_PURPOSES[group]})`,
).join(', ');

/**
 * Deterministic relevance triggers per group, matched (case-insensitively)
 * against the last user message — prod's keyword/example matching analogue.
 * Misses are fine: the activator tool is the model-driven fallback. Widened
 * for high-value INDIRECT phrasings (E2E: keyword-free prompts never reached
 * the activator, so pre-disclosure is the defence-in-depth layer): weather
 * gains washing/laundry/outside ("can I hang the washing out?"), calendar
 * gains "anything on <day>"-style asks and "am I free". A false positive
 * only discloses one extra schema; a false negative loses the whole ability.
 */
const GROUP_TRIGGERS: Record<AbilityGroup, RegExp> = {
  weather:
    /\b(weather|temperature|forecast|rain|raining|rainy|snow|sunny|wind|windy|umbrella|jacket|degrees|hot|cold|washing|laundry|outside)\b/i,
  lists: /\b(lists?|shopping|grocer(?:y|ies)|to-?dos?|tasks?)\b/i,
  timers: /\b(timers?|countdown)\b/i,
  alarms: /\balarms?\b|\bwake (?:me|us)\b/i,
  reminders: /\bremind(?:er|ers)?\b/i,
  calendar:
    // Direct nouns; "anything/what's on|for|planned|happening … <day-word>";
    // "am I free". The day-word requirement keeps "what's on my shopping
    // list?" from tripping calendar.
    /\b(calendar|schedule|appointments?|meetings?|events?|agenda)\b|\b(?:anything|something|nothing|plans|what(?:'s| is)?|what do (?:i|we) have)\s+(?:on|for|planned|happening|going on)\b[^.?!]*\b(?:today|tonight|tomorrow|weekend|week|(?:mon|tues?|wednes|thurs?|fri|satur|sun)day)\b|\bam i free\b/i,
  notes: /\bnotes?\b|\bjot\b|\bwrite (?:this|that|it) down\b/i,
  journal: /\b(?:journal(?:ing)?|diary)\b/i,
  people:
    // Direct contact-store phrasings and "who is <name>" lookups. Deliberately
    // NOT a bare \bpeople\b — "how many people live in Perth" is not a
    // contacts ask; a false positive only discloses one extra schema, but the
    // bare noun would trip on most small talk.
    /\bcontacts?\b|\bwho\s+is\b|\b(?:add|save|remember|link|relate)\b[^.?!]*\b(?:person|people|friend|colleague|contact)\b/i,
  // Playback verbs, transport controls, and volume phrasings (incl. "turn it
  // up/down", "louder/quieter"). "volume" alone trips media — set_music_volume
  // vs system_volume is the model's action choice, not disclosure's.
  media:
    /\b(play|put on)\b|\b(pause|resume|unpause|stop|skip|next|previous|shuffle|mute|unmute)\b|\bwhat(?:'s| is)(?: currently)? playing\b|\bvolume\b|\b(louder|quieter|turn it (?:up|down))\b|\b(?:spotify|music)\b/i,
  // Light control — the day-word-free "lights" noun with an on/off/dim/
  // brighten verb, or the "<verb> the lights" shape — and the heating / air
  // conditioner (its nouns, or warmer / cooler).
  home:
    /\blights?\b|\b(?:turn|switch|flip)\s+(?:on|off)\b|\b(?:dim|brighten)\b|\b(?:air[\s-]?con(?:ditioner|ditioning)?|heating|heat\s+pump|thermostat|warmer|cooler|hotter|colder)\b/i,
  // Explicit "remember (that) ...", "don't forget ...", "keep in mind ...",
  // "make a note that ..." style WRITE requests. Emotional-weight turns are NOT
  // matched here: they come from zoe-data's own cue data (src/tools/emotional-cues.ts
  // reads services/zoe-data/lexicons_data/emotional_cues.json, the words
  // memory_gate.is_emotional_turn uses), so remember_emotional_moment is disclosed on
  // exactly the turns the server treats as emotional (QA round 3b: a regex copy here
  // missed "had a fall", "keep worrying", "the embarrassment", "guilty"). The model
  // still decides SPARSELY whether to call it; a false positive only discloses one
  // extra schema. Recall stays the always-on core recall_memory.
  // ... PLUS a plain statement that something CHANGED or ENDED ("I gave up the cello", "I sold the Corolla", "the goldfish died", "I switched
  // to tea", "we moved"), so memory_retire (the chat lane's judge for a change of state, ZOE_QUOTE_RETIRE) is pre-disclosed on it. The cues are
  // the ending / replacing verbs only: a false positive costs one extra schema, and the server's own prefilter and walls decide what is retired.
  memory:
    /\bremember (?:that|this|i|my|to keep)\b|\b(?:gave|given)\s+(?:\w+\s+){0,2}?(?:up|away)\b|\b(?:stopped|quit|sold|cancel(?:l)?ed|dropped out|stepped down|got rid of|passed away|died|no longer|any ?more|switched to|moved (?:to|from|away))\b|\bdon'?t forget\b|\bkeep in mind\b|\bmake a mental note\b/i,
};

/** Reverse map: tool name → its group. */
const TOOL_TO_GROUP: ReadonlyMap<string, AbilityGroup> = new Map(
  (Object.entries(TOOL_GROUPS) as [AbilityGroup, readonly string[]][]).flatMap(
    ([group, names]) => names.map((name): [string, AbilityGroup] => [name, group]),
  ),
);

/** Every tool name the grouping map knows about (core + grouped). */
const KNOWN_TOOL_NAMES: ReadonlySet<string> = new Set([
  ...CORE_TOOL_NAMES,
  ...TOOL_TO_GROUP.keys(),
]);

/**
 * Progressive disclosure on/off (default ON). Read fresh each call — no
 * module-load pinning, same discipline as the iteration cap.
 */
export function progressiveToolsEnabled(): boolean {
  const raw = (process.env.ZOE_BRAIN_PROGRESSIVE_TOOLS ?? 'true').toLowerCase();
  return raw !== 'false' && raw !== '0';
}

/**
 * Session-sticky keyword disclosure on/off (default ON). `false`/`0` restores
 * the pre-2026-09-27 behaviour: keyword relevance reads ONLY the last user
 * message, so a keyword group decays on the next turn — at the cost of a
 * llama-server prompt-cache miss each time the tool block changes (see the
 * PROMPT-CACHE STABILITY note in the header). Read fresh each call.
 */
export function stickyDisclosureEnabled(): boolean {
  const raw = (process.env.ZOE_BRAIN_STICKY_DISCLOSURE ?? 'true').trim().toLowerCase();
  return raw !== 'false' && raw !== '0';
}

/**
 * The fixed voice tool set (`ZOE_BRAIN_VOICE_TOOLSET`, default OFF; brain prompt-cache work 2026-12-05).
 *
 * WHY. The tool block sits in the system turn, ahead of every history message, and the wake warm / prefix keeper render it for
 * a message that matches no group (core only, ~504 est. tokens). Measured 2026-11-17..12-04 on household voice turns: 6 first
 * turns unlocked a group the warm had not rendered (timers / lists / home ..., 592-1058 tokens, avg 0.57 s re-prefill) and 9
 * later turns grew the block mid-session (avg 1.07 s each). With this on, the groups most voice sessions reach are ALWAYS
 * disclosed, right after the core and in this fixed order, so the warm, the keeper and a first turn for any of them render the
 * SAME block; a rarer group still appends after them (the activation-order rule is unchanged).
 * Cost: a longer stable prefix (cached, so ~0 per turn; ~+1 s only on a truly cold prefill) and more schemas in front of the
 * 4B, which is why it is gated on the parity / tool-reliability harness before it is turned on.
 */
export const VOICE_FIXED_GROUPS: readonly AbilityGroup[] = ['timers', 'lists', 'reminders', 'home', 'media'];

export function voiceToolsetEnabled(): boolean {
  const raw = (process.env.ZOE_BRAIN_VOICE_TOOLSET ?? 'false').trim().toLowerCase();
  return raw === 'true' || raw === '1' || raw === 'on';
}

/** Plain text of one user message (string content or its text parts). */
function userText(msg: Message): string {
  if (typeof msg.content === 'string') return msg.content;
  return msg.content
    .filter((c): c is Extract<typeof c, { type: 'text' }> => c.type === 'text')
    .map((c) => c.text)
    .join('\n');
}

/**
 * Active groups in ACTIVATION ORDER — the order each group first became active
 * while reading the transcript front to back. Pure function of the message
 * list — no shared state. See the module header for the sources:
 *   2. keyword relevance on user messages (every user message when sticky;
 *      only the LAST one when `ZOE_BRAIN_STICKY_DISCLOSURE=false`);
 *   3 + 4. explicit `activate_abilities` calls and already-used grouped tools,
 *      from the transcript's assistant tool calls.
 * Guard string content the same way `userText` does, so a plain-text assistant
 * message can never be iterated character-by-character if the pi-ai message
 * type evolves.
 */
export function groupActivationOrder(messages: Message[]): AbilityGroup[] {
  const order: AbilityGroup[] = [];
  const seen = new Set<AbilityGroup>();
  const add = (group: AbilityGroup) => {
    if (seen.has(group)) return;
    seen.add(group);
    order.push(group);
  };
  if (voiceToolsetEnabled()) for (const group of VOICE_FIXED_GROUPS) add(group);
  const sticky = stickyDisclosureEnabled();
  let lastUserIndex = -1;
  for (let i = messages.length - 1; i >= 0; i--) {
    if (messages[i].role === 'user') {
      lastUserIndex = i;
      break;
    }
  }

  for (let i = 0; i < messages.length; i++) {
    const msg = messages[i];
    if (msg.role === 'user') {
      if (!sticky && i !== lastUserIndex) continue;
      const text = userText(msg);
      if (!text) continue;
      for (const group of GROUP_NAMES) {
        if (GROUP_TRIGGERS[group].test(text)) add(group);
        else if (group === 'memory' && hasEmotionalWeight(text)) add(group);
      }
      continue;
    }
    if (msg.role !== 'assistant') continue;
    if (typeof msg.content === 'string') continue;
    for (const part of msg.content) {
      if (part.type !== 'toolCall') continue;
      if (part.name === ACTIVATOR_TOOL_NAME) {
        const requested = String(
          (part.arguments as Record<string, unknown> | undefined)?.group ?? '',
        ).toLowerCase();
        if ((GROUP_NAMES as readonly string[]).includes(requested)) {
          add(requested as AbilityGroup);
        }
        continue;
      }
      const group = TOOL_TO_GROUP.get(part.name);
      if (group) add(group);
    }
  }

  return order;
}

/** Groups considered active for this request (see `groupActivationOrder`). */
export function activeGroups(messages: Message[]): Set<AbilityGroup> {
  return new Set(groupActivationOrder(messages));
}

/** Tool names disclosed to the model for this request. */
export function activeToolNames(messages: Message[]): Set<string> {
  const names = new Set<string>(CORE_TOOL_NAMES);
  for (const group of activeGroups(messages)) {
    for (const name of TOOL_GROUPS[group]) names.add(name);
  }
  return names;
}

/**
 * Filter `context.tools` down to the disclosed set (returns a shallow copy;
 * the original context — which the agent loop uses for tool EXECUTION — is
 * never mutated).
 *
 * `basis` is the message list the ACTIVE SET is derived from; it defaults to
 * `context.messages`. The caller (`applyPolicies`) passes the PRE-WINDOW
 * messages, which is load-bearing for two reasons:
 *   - CORRECTNESS: sources 3 and 4 above (explicit activations, sticky used
 *     groups) read the transcript. Deriving them from the WINDOWED list made a
 *     group silently retract once the tool call that activated it aged out of
 *     the prompt window, contradicting this module's documented "the per-session
 *     set grows monotonically" contract.
 *   - PROMPT STABILITY: a retracting group re-renders the tool block, and the
 *     tool block sits in the prompt prefix ahead of every message. A
 *     non-monotone active set therefore oscillated the prefix between rounds and
 *     cost a full llama-server re-prefill each time.
 * Deriving from the full basis makes the set monotone in the session, so the
 * rendered tool block only ever grows — a stable prefix by construction.
 *
 * Rules, in order:
 *   - pi/Flue coding built-ins (`CODING_BUILTIN_TOOL_NAMES`) are ALWAYS
 *     stripped — a family voice assistant must never be handed
 *     bash/write/edit/task, and they bloat the 4B context (see the denylist
 *     header for why the harness injects them unavoidably);
 *   - a disclosed grouped/core Zoe tool passes;
 *   - an UNKNOWN tool name (a real Zoe tool added without grouping it here)
 *     still survives — so adding a 12th Zoe tool without grouping it can't make
 *     it silently invisible. The coding-built-in strip takes precedence over
 *     this survive rule, so the two never conflict.
 */
export function discloseTools(context: Context, basis?: Message[]): Context {
  const tools = context.tools;
  if (!tools || tools.length === 0) return context;
  const order = groupActivationOrder(basis ?? context.messages);
  const rank = new Map<AbilityGroup, number>(order.map((group, i) => [group, i]));
  const active = new Set<string>(CORE_TOOL_NAMES);
  for (const group of order) for (const name of TOOL_GROUPS[group]) active.add(name);
  const filtered = tools.filter(
    (tool) =>
      !CODING_BUILTIN_TOOL_NAMES.has(tool.name) &&
      (active.has(tool.name) || !KNOWN_TOOL_NAMES.has(tool.name)),
  );
  // ACTIVATION ORDER (prompt-cache stability, see the header): core + unknown
  // tools first, then each group in the order it became active. The sort is
  // stable, so registration order is kept within a rank. A newly activated
  // group therefore APPENDS to the rendered tool block instead of being
  // inserted mid-block, and the tools already disclosed stay a cached prefix.
  const toolRank = (name: string): number => {
    const group = TOOL_TO_GROUP.get(name);
    return group === undefined ? -1 : (rank.get(group) ?? -1);
  };
  const disclosed = [...filtered].sort((a, b) => toolRank(a.name) - toolRank(b.name));
  if (disclosed.length === tools.length && disclosed.every((tool, i) => tool === tools[i])) {
    return context;
  }
  return { ...context, tools: disclosed };
}

/**
 * Strip ONLY the pi/Flue coding built-ins (`CODING_BUILTIN_TOOL_NAMES`) from
 * `context.tools`, leaving every Zoe tool untouched. This is the SAFETY floor:
 * it runs unconditionally, independent of the progressive-disclosure kill
 * switch, so `ZOE_BRAIN_PROGRESSIVE_TOOLS=false` can never re-expose
 * bash/write/edit/task to the voice brain. `discloseTools` already removes
 * these when disclosure is ON; this covers the disclosure-OFF path. Returns a
 * shallow copy only when something was actually removed (never mutates).
 */
export function stripCodingBuiltins(context: Context): Context {
  const tools = context.tools;
  if (!tools || tools.length === 0) return context;
  const kept = tools.filter((tool) => !CODING_BUILTIN_TOOL_NAMES.has(tool.name));
  if (kept.length === tools.length) return context;
  return { ...context, tools: kept };
}
