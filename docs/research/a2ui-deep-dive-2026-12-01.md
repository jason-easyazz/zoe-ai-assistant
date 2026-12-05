---
type: record
title: "A2UI versus Zoe's card format, deep dive (2026-12-01)"
description: "Google's A2UI v1.0 against Zoe's closed card catalog: shape, size, safety, what to take (a stable card identity, in-place updates) and a small lab trial for compatibility."
tags: [generative-ui, a2ui, cards, research]
timestamp: 2026-12-01T00:00:00Z
---

# A2UI versus Zoe's card format - deep dive, 2026-12-01

Read-only on code. Web pages were treated as data. Nothing was sent to any outside service except plain page fetches and searches. Where a number is a vendor claim, it says so. "READ" means I fetched the page and its text reached me; "SEEN" means it only appeared in a search result or was summarised by the fetch tool.

## Verdict in four lines

- A2UI is at **v1.0, status "current"** (not a candidate any more). Earlier Zoe research called it "v1.0 candidate"; that is out of date.
- Its shape is very close to what Zoe already built: a closed catalog, flat component list, data model separate from layout, actions that return to the agent. The idea is the same. The surface details are not.
- The web renderer (`@a2ui/lit`) ships TypeScript source and needs a bundler; there is no single-file build for a plain static page. Option (iii) is therefore a poor fit for the kiosk today.
- **Recommendation: option (i), borrow ideas only, plus one cheap experiment (below) to find out whether an A2UI-shaped profile would cost the small model anything.** Revisit option (ii) only if a third-party tool or renderer we want to use appears.

---

## PART A - A2UI as of now

### Version and status
- `specification/versions.json` (READ, raw file): v1.0 = "current", v0.9.1 = "previous", v0.9 = "previous", v0.8 = "deprecated". The same file says it is the single source of truth for status.
- Spec page for v1.0 (READ, first 100k of 117k characters): "Current"; created 2025-11-20, last updated 2026-06-08; supersedes v0.9.1.
- Home page (READ) says v1.0. The releases page (READ, first page only) lists tooling releases of 17 and 23 November 2026 that already speak of "v1.0 surfaces"; it has no release labelled "1.0" itself. Package versions are still 0.x (the Lit renderer is 0.16.0, published 2026-11-23, per the npm registry JSON, READ). So: the **protocol** is 1.0 and current; the **libraries** are 0.x and still making breaking changes weekly.
- Repository is now `a2ui-project/a2ui`. The old `google/A2UI` address returned the same repository page (no redirect notice, same content).
- Licence: Apache-2.0 (repo page, READ; npm shows the same for the Lit package).

### Message set (v1.0, exact names, READ from the spec page)
Every message is a JSON object with `"version": "1.0"` and one key.

Agent to renderer:
- `createSurface` - `surfaceId`, `catalogId`, `sendDataModel` (default false), optional `components`, `dataModel`, `metadata`. Surface id and default catalog id are fixed after creation. A `theme` in it is invalid in 1.0.
- `updateComponents` - `surfaceId` plus a flat list of components (adjacency list: parents name children by id). A component with id `root` must exist.
- `updateDataModel` - `surfaceId`, `path` (JSON Pointer, default `/`), `value`; a `null` value removes the key.
- `deleteSurface` - `surfaceId`.
- `callRendererFunction` / `agentFunctionResponse` - new in 1.0: the agent can call a function that the renderer owns (if the catalog allows it) and get a result back.

Renderer to agent:
- `action` - `name`, `surfaceId`, `sourceComponentId`, `timestamp`, `context` (required), optional `userMessage`, `metadata`.
- `callAgentFunction`, `rendererFunctionResponse` (fields cut off or similar to the above).
- `error` - `code`, `surfaceId`, `path`, `message`. Codes named: `VALIDATION_FAILED`, `UNALLOWED_PARENT`, `UNALLOWED_CHILD`; also referenced: `INTEGRITY_ERROR`, `INVALID_FUNCTION_CALL`, `EXECUTION_ERROR`, `EXPRESSION_ERROR`.

I did not read the exact shape of an action definition on a Button in 1.0 (the quickstart page shows no payloads). My example below uses the older `event` wrapper and is marked as a guess.

### Catalogs: definition and locking
- A catalog (READ, concepts page) is a contract: `catalogId` (usually a URI), optional `instructions` text for the model, `components` (JSON Schemas tied to native widgets), `functions` (return type and argument schema), `$defs`. Rules in 1.0 (READ): flat components, `allowedParents`/`allowedChildren`, function `allowedCallers` (`rendererOnly` default, `agentOnly`, `rendererOrAgent`).
- Negotiation: the renderer advertises `supportedCatalogIds`; the agent picks one; if none match, the agent sends no UI. The surface's default catalog is fixed for the surface's life. In 1.0 a single surface may mix catalogs by tagging components with `@catalogId`.
- A schema file `catalog_definition.json` exists under `specification/v1_0/json` (listing READ, contents not read).
- Inline catalogs: not described on the pages I read.

### Data binding
Absolute `{"@path": "/pointer"}` (RFC 6901), relative pointers inside list templates, `{"@call": "fn", "args": {...}}`, string interpolation `${...}` in `formatString`, `@index`. Two-way: input components write into the data model locally; the data reaches the agent only through an `action` (or, if `sendDataModel` is true, attached to messages to the creating agent). I did not verify that the v1.0 doc says inputs never leave the device without an action; the earlier Zoe research said so from the 0.9.x/1.0 text.

### Inputs, actions, validation
- Buttons carry an action; input components can carry `@checks` (condition plus message), e.g. functions `required`, `regex`, `length`, `numeric`, `email`. Regex is restricted to an "A2UI regex dialect" and unsafe/complex patterns are rejected (READ, basic catalog guide).
- Functions flagged `requiresUserActivation` run only from a real user gesture; passive bindings cannot trigger them.

### Streaming and transport
In-order framed messages; named transport bindings for AG-UI, A2A and MCP, also SSE with JSON-RPC, WebSockets, plain REST (READ). The quickstart (READ) uses server-sent events with `updateComponents`, `updateDataModel` down and `action` up.

### What the model emits; compact formats; constrained decoding
- Baseline "Direct JSON": the model writes the full message JSON; streamable chunk by chunk. Google's post (READ) calls it slow and error-prone for LLMs on complex schemas.
- **A2UI Express** (READ, Google developers blog; grammar file READ via summary): a Python-like text format, one statement per line, variable names become component ids, positional arguments map to schema properties in order, `_` skips one. The SDK builds the prompt text and a compiler from the catalog schema so the format cannot name a component the catalog lacks. Python, TypeScript and Dart SDKs support it. Vendor claims: up to 3x lower latency and up to 3x fewer tokens than Direct JSON; chosen over two other candidate syntaxes in a 51-task evaluation on a cloud Flash model.
- Independent number (SEEN, a third-party analysis in a search result): median output 307 tokens Express versus 958 Direct JSON across 51 samples; the same source says the Express compiler works on a complete reply (no streaming) and fewer tokens did not always mean lower latency.
- Grammar for constrained decoding: `Express.g4` is an ANTLR grammar for parsing (READ summary). It is **not** a GBNF file for llama.cpp, and the blog does not discuss token-level constrained decoding (READ). The JSON message schemas are published as JSON Schema files, which llama.cpp can in principle turn into a grammar, but the schema uses `$ref` across files and `oneOf`-style message unions; I did not test this.
- Decision models (Jev, from the earlier Zoe dive): the blog says the SDKs do not yet have a decision-model format; it shows a controlled-layout example where a tiny model writes only the text. Hosted, so not usable here.

### Renderers and maturity
- Official (home page, READ): React, Lit, Angular, Flutter, SwiftUI, Jetpack Compose. Community: Lynx, Svelte, Vue, Compose Multiplatform, a Go terminal UI. No plain-DOM/vanilla renderer is listed.
- `@a2ui/lit` 0.16.0 (npm registry JSON, READ): depends on `lit`, `zod`, `@lit/context`, `signal-utils`, `@lit-labs/signals`, `@a2ui/web_core`; unpacked size about 1.3 MB; the unpkg listing (READ) shows `src/` (TypeScript) and no built `dist/` or single-file bundle. So it needs a bundler step; it cannot be dropped into a static page as one script. Size of a bundled build for the kiosk: not measured.
- Open issues (READ, first page of 308): several about the core library accepting 0.9-style keys in 1.0 payloads, missing validation of function results against return types, and `@accessibility`/`@checks` rules accepting unknown keys; one asking for a basic catalog drift fix. No issue about small models, constrained decoding or a vanilla renderer.

### Standard (basic) catalog, v1.0 (READ, implementation guide)
Text, Image, Icon, Video, AudioPlayer, Row, Column, List, Card, Tabs, Modal, Divider, Button, TextField, CheckBox, ChoicePicker, Slider, DateTimeInput. Functions: `formatString`, `required`, `regex`, `length`, `numeric`, `email`, `formatNumber`, `formatCurrency`, `formatDate`, `pluralize`, `openUrl`, `and`, `or`, `not`, plus `@index`. There is also a separate Material catalog (SEEN).

### Accessibility
The catalog guide has no accessibility section (READ). Image has a `description`; v1.0 messages can carry an `@accessibility` key on components (named in release notes and issues; its fields not read). Treat as thin and unverified.

### Security model
- No code, HTML or CSS from the agent: only components the renderer builds natively (READ).
- Media URLs (READ): only `http:`, `https:`, `data:` and relative paths; `//` paths rejected; other schemes become an empty placeholder.
- `openUrl`: http/https only, `noopener,noreferrer`, only from a real user interaction.
- Regex limits and a 4,096-character cap on tested values.
- Function-call allow-lists via `allowedCallers`; failures return `INVALID_FUNCTION_CALL`.
- Note for Zoe: the media rule allows remote http(s) images and `data:`; Zoe's catalog allows same-origin relative paths only. Zoe is stricter.

### Relation to AG-UI and MCP Apps
Layers, not rivals (SEEN in search results, vendor-written): A2UI is the payload (what to draw); AG-UI is a runtime event channel that can carry it; MCP Apps are server-supplied HTML in sandboxed iframes. Google's June 2026 post (SEEN) describes sending A2UI through MCP so the host draws it with its own design system, and the home page (READ) says A2UI can render inside MCP Apps and the reverse.

### Who uses it
Home page (READ) lists Alation, ByteDance (Lynx), Atlassian (Jira), Gemini (Gemini Notebook), Google Cloud. These are the project's own list; I did not verify any of them independently.

### The two tools you asked about
- `a2ui-editor.ag-ui.com` redirects (307) to `a2ui-composer.ag-ui.com` - "A2UI Composer", a CopilotKit-powered web tool to build widgets from a prompt or blank canvas; menus for Workbench, Gallery, catalogs, JSONL playback (READ, little detail). Not signed in.
- `go.copilotkit.ai/a2ui-playground` redirects (302) to `a2ui.open.bot` - a CopilotKit demo where a cloud Flash model writes A2UI from a prompt, rendered with CopilotKit's design system; you can also hand-write A2UI JSON (READ). The page contained a block of formatting rules aimed at an AI model; ignored as page text. Not signed in.
Both are hosted demos: useful for eyeballing the format, not for Zoe's private data.

---

## PART B - Zoe's side

### What exists on main
- `services/zoe-data/ui_catalog.py` is already "A2UI-aligned" by its own docstring and by the old plan lines (samantha-evolution-plan line ~836: "~14 A2UI-aligned primitives, grammar-constrained JSON-schema decoding", proven live 2026-07-03; beat-the-bar B7.1: "a fixed A2UI-style component catalog as the carrier for brain-built cards (never raw HTML from the 4B)").
- One catalog dict drives three things: the JSON Schema given to llama-server (`response_format.json_schema`, depth-unrolled to 4 levels, no recursion, because the grammar converter cannot do recursion), the server-side validator, and the prompt text.
- Components (19): containers Stack, Row, Grid; Text, Hero, Stat, Badge, ListRow, Steps, Step, Compare, Option, Progress, Glyph, Image, Divider, Spacer, ActionButton, MediaTile. Tree form is nested: `{"component": ..., props..., "children": [...]}`. Roots must be Stack, Row or Grid. Limits: 60 nodes, 4000 characters; props are enums for tone, gap, role, glyph (a fixed icon list), so the model picks words, not colours. Images must be same-origin relative paths; actions go through the existing `validate_component_action` envelope and are re-validated when fired.
- Earlier research (small-model-generative-ui and similar-projects, both READ): A2UI Express was judged unsuitable (savings measured on cloud tokenizers, lenient parsing, countdown example static); the 2026-11-29 note labelled A2UI "v1.0 candidate"; the carry-over ideas were data binding with a surface id, a "None" decline root, bounded primitives, tool-declared cards with no model call.

### PR #2758 (READ via gh, flag-dark, open)
- `ZOE_PANEL_COMPOSE` = off | local | model. Order decided in code: built screen first, composed card second, text last. A deterministic pre-check (`structure()`) looks for steps, times, choices with numbers, short lists, numbers with units; chit-chat, a pure question back, an unclear turn, and sensitive answers to unverified viewers stay text.
- `local` mode rearranges the answer's own words into the catalog (no model call). `model` mode posts only to a separate composer URL and refuses any server on the voice path (measured: composing on the voice brain evicts the conversation and holds the one slot 5-12 s).
- One new frame `panel_card {panel_id, turn, engine, tree}` on the panel's own channel after the spoken reply ends. `ui_compose.compose_card` gains `may_decline` (adds `{"component":"None"}` as a second legal root) and `base_url`.
- Page side, `js/touch-composed-card.js` (328 lines, vanilla): re-validates the whole tree (one bad node rejects the card), builds DOM with `textContent` only, takes colours from the estate's tokens, fixed 430 px height, no inner scroll, at most two buttons which only hand a phrase to the existing ask path. Bounds: 28 nodes, depth 4, 8 rows, 3 options, 4 stats, 2 buttons, 160 characters a field, 900 in all.
- Follow-ups it lists (not built): templated tier (skill declares card with bindings, filled in code), Table/Chart/Timeline/Countdown/Fields/Callout/DidRow primitives, **live cards (surface id = turn id, bound props, data-update frame)**, on-screen context for the next turn.
- Not done: no voice replay, not seen on the real panel, no model composer chosen.

---

## PART C - comparison and recommendation

### 1. Field-by-field mapping

| Topic | Zoe composed card (main + #2758) | A2UI v1.0 | Fit |
|---|---|---|---|
| Message envelope | One frame `panel_card` with a whole `tree` | `createSurface`, `updateComponents`, `updateDataModel`, `deleteSurface` (+ functions, errors) | Zoe sends the whole card at once; A2UI is a stream of small messages |
| Tree shape | Nested: children inside the node | Flat list, children named by id, one `root` | Different; convertible mechanically |
| Components | Stack/Row/Grid, Text, Hero, Stat, Badge, ListRow, Steps/Step, Compare/Option, Progress, Glyph, Image, Divider, Spacer, ActionButton, MediaTile | Row, Column, List, Card, Tabs, Modal, Text, Image, Icon, Video, AudioPlayer, Divider, Button, TextField, CheckBox, ChoicePicker, Slider, DateTimeInput | Overlap: layout, Text, Image, Divider, button, Icon~Glyph. Zoe-only: Hero, Stat, Badge, Steps, Compare, Progress, MediaTile (A2UI would need custom catalog entries). A2UI-only: inputs, Tabs, Modal, Video |
| Layout | Stack/Row/Grid with gap/align/columns; fixed 430 px card | Row/Column/List with justify/align/weight | Equivalent in spirit; no Grid in A2UI basic |
| Styling | Enums for tone, gap, role; page owns colours | Host owns styling; `theme` not allowed in createSurface 1.0 | Same principle |
| Data binding | None today: values are literal text in the tree (follow-up 3) | `@path` pointers into a data model; `formatString`; list templates | **Main gap.** Binding is what keeps household values out of the model |
| Actions | `ActionButton` with `{label, kind, query}`; query is a phrase handed to the ask path; re-validated by `validate_component_action` | `action` with `name`, `context`, returns `action` message to agent | Zoe's is simpler and goes through its own permission checks; A2UI's returns data |
| Confirmation | Risky changes never composed; confirmation planned through permission grid, not the model | No standard confirm; `requiresUserActivation` on functions | Zoe's rule is stronger |
| Refresh / live | None; card dies with the next turn | `updateDataModel` pushes a patch to a named surface; counters must be pushed by agent (no local timers) | A2UI has the surface-id idea Zoe wants |
| Validation | Server `validate_component_tree` plus page re-check; grammar-constrained; "None" decline root | JSON Schema per catalog; `error` codes back to the agent; input `@checks` | Zoe validates twice and never asks the model to repair |
| Permissions / privacy | Pre-check refuses private answers for unverified viewers; verified-voice gate; code decides | None in the protocol (catalog and host decide) | Zoe owns this; A2UI gives no help |
| Expiry | Dies with the turn / next answer; cancelled on next turn | No TTL concept in what I read | Zoe's is its own design |
| Escape from catalog | None; no HTML ever | MCP Apps iframe is the escape hatch | Zoe has deliberately none |
| Media URLs | Same-origin relative only | http, https, data, relative | Zoe stricter |

### 2. Three options

**(i) Stay on Zoe's format, borrow ideas.**
- Work: add a surface id and a data-model frame to the follow-up list (small: a `panel_card_data {turn, path, value}` frame, bound props `{"bind": "/x"}` in a few primitives, filled by code). Nothing to port.
- Tokens: smallest (see below). Constrained decoding: already works and is the live path.
- Format churn risk: none from A2UI. Kiosk: unchanged. Licence: not applicable (ideas, not code).
- Cost: no third-party tools; we maintain our own docs.

**(ii) Keep Zoe's renderer; make the card JSON A2UI-compatible (a profile).**
- Work: a two-way converter (nested to flat with generated ids; `children` to id lists; our `ActionButton` to `Button` + child `Text`; `Steps`/`Hero`/`Compare` become either custom catalog entries or compositions of Column/Text). Publish a Zoe catalog JSON (`catalogId`, `components`) with `allowedParents`. Write messages in the 1.0 envelope. The page keeps its own renderer, so it would need to read flat lists and a data model: a rewrite of the 328-line renderer's input side plus its 401-line test.
- Tokens: more than today (flat lists and ids), see numbers. If the model emitted our nested form and code converted it, the model cost stays flat and A2UI compatibility is "output only": cheap and safe, but then the compatibility is only on the wire to tools, which Zoe does not currently use.
- Constrained decoding: easy only if the grammar is generated from our own schema (unchanged approach). A flat id-referencing list cannot be grammar-checked for dangling ids; code would have to validate after.
- Churn risk: medium. v1.0 is current but library releases still break weekly, and v0.8 to v1.0 changed message and key names (`@path`, `@call`, `@catalogId`).
- Kiosk: nothing breaks; the page stays vanilla. Licence: Apache-2.0, fine.
- Benefit only if a tool or renderer we actually want consumes A2UI. None is needed today.

**(iii) Adopt an A2UI renderer on the panel.**
- Work: introduce a bundling step to produce a single script from `@a2ui/lit` (Lit, zod, signals, web_core: about 1.3 MB of source; bundled size not measured), a Zoe catalog implemented as Lit components for Hero/Stat/Steps/Compare, theme integration with the estate's tokens, accessibility work, and a rewrite of the card tests. Add an A2UI message pipeline on the server.
- Tokens: depends on format (below). Constrained decoding: only on the JSON form we generate a grammar for; Express needs a GBNF written by us.
- Churn: highest (0.x libraries). Kiosk: adds a build step to a project that deliberately has none, a framework runtime on a Raspberry Pi, and a Chromium version dependency for Lit. Licence: Apache-2.0.
- No gain over our current renderer for the panel's cards.

### Token estimates for the same simple card (hand-built, chars divided by 3 to 4; no real tokenizer run)
Card: kicker, three steps, one "set a timer" button.
- Zoe nested JSON: 433 characters, about 110 to 145 tokens.
- A2UI v1.0 JSON (createSurface + updateComponents, ids, Steps flattened to numbered Text lines because the basic catalog has no Steps): 709 characters, about 175 to 235 tokens (1.6x). Button action shape is a guess.
- A2UI Express (positional, one line each): 319 characters, about 80 to 105 tokens, and the format works without a grammar (the compiler checks afterwards). Positional argument order for each component I assumed, not read.
These match the vendor's claim direction (Express smaller than JSON) but show that Zoe's existing JSON is already near Express size because its props are short enums. The bigger win is in what the model must write: values. Binding keeps household values out of the model, which none of the three formats gives us until we add it.

### 3. Can a Gemma-4-E4B-class model emit valid A2UI under a grammar?
- Yes for JSON: Zoe already runs grammar-constrained JSON for a 19-component, depth-4 schema and it is "proven live" (docstring dated 2026-07-03). A grammar guarantees the shape, not that the card is right; the earlier research flagged that constrained output raises the wrong-but-valid share (a measured effect in a paper cited there). So correctness would still need the pre-check and the "None" root.
- What a grammar cannot enforce in A2UI: ids that must match (a child id that is never defined), a single `root`, parent/child rules. These need a code check after decoding. Our nested form avoids this by construction.
- Express under a grammar: possible but unproven. Needs a GBNF written from `Express.g4` (not shipped); Google reports no small local model result. The earlier note's "names a Gemma 4 model as its target" is the vendor claim only; I did not re-verify it.
- Not measured: whether E4B writes valid, sensible A2UI without a grammar; no one has published it that I could find.

Smallest useful A2UI profile for Zoe (if option (ii) is ever done): Column, Row, Text (caption/body plus a title variant added in our catalog), Icon, Divider, Button, Card, List with a template (for rows bound to data), and custom Zoe entries `Stat`, `Steps`, `Compare`/`Option`, `Progress`. Inputs, Tabs, Modal, Video, AudioPlayer: leave out (panel has no keyboard; the panel rule is phone for typed input). Functions: `formatString`, `formatNumber`, `pluralize` only; nothing that opens URLs.

### 4. Recommendation

**Option (i): stay on Zoe's own format; borrow the surface id and data-patch idea, and nothing else for now.** Reasons: the catalog, grammar, validators and renderer already exist and cover the panel's needs; A2UI's real extra (binding and live patch) can be added to our own format in a few small steps; its renderer cannot run on the kiosk without a build step; library churn is high; and Zoe's privacy, permission and expiry rules are not in A2UI at all. Option (ii) becomes worth it only if a tool we want requires A2UI on the wire.

Pin to the board: add to follow-up 3 of the compose doc a note that A2UI's `updateDataModel` (path plus value on a named surface) is the model to follow, with local timers for countdowns since A2UI's own version needs the agent to push every tick.

**Cheapest experiment (about an hour, no deploy, no live services touched, run under the voice-harness lock only if it hits the live brain; use the composer or lab server instead):**
1. Write a script that takes 20 stored answers that already have a composed card (steps, list, comparison, numbers, timer cases) and for each makes (a) our JSON via the existing schema and (b) an A2UI v1.0 flat list through a grammar generated from a small A2UI-style schema (the profile above).
2. Measure: output tokens, time to finish on the composer server, and a check script that parses the result (valid shape; every child id defined; one root; renders to the same visible text as the source answer).
3. **Pass line:** the A2UI-profile output is valid and faithful on at least 18 of 20 cases AND uses no more than 1.3x the output tokens of ours. **Fail line:** below 18 of 20 valid, or more than 1.3x tokens. A pass would only make option (ii) cheap to keep as an option, it would not by itself justify doing it. A fail closes the question for now.

### What I could not verify
- Whether v1.0 is "final" in a formal sense: the site says "current", package versions are 0.x, and the releases page does not announce a 1.0 release.
- Exact v1.0 Button action shape, the `@accessibility` fields, the `callAgentFunction` fields, the tail of the spec page after 100k characters (read only through summary of the end), and the contents of the schema JSON files.
- Whether the v1.0 text says input values never leave the device except via an action (relied on earlier Zoe research).
- A bundled size or kiosk performance for the Lit renderer; no vanilla/no-build web renderer was found on any page I read, but I did not search the community renderers list in depth (Svelte, Vue and others exist).
- The independent Express token counts (one third-party source, one search snippet); the Gemma-4-target claim; any small-model results.
- Token counts in Part C are hand estimates from character counts, not a tokenizer run; the A2UI and Express samples are my constructions.
- Whether the 20 stored answers for the experiment exist in a usable form (I did not look in the data store).

### Sources (R = read, S = seen only)
- https://github.com/a2ui-project/a2ui (R, README summary; repo page)
- https://github.com/google/A2UI (R, shows same repository)
- https://a2ui.org (R)
- https://a2ui.org/quickstart (R)
- https://a2ui.org/specification/v1.0-a2ui/ (R, first 100k of 117k characters; tail summary of the last part)
- https://raw.githubusercontent.com/a2ui-project/a2ui/main/specification/versions.json (R)
- https://github.com/a2ui-project/a2ui/tree/main/specification (R, directory listing: inference_formats/express, proposals, scripts, v0_8, v0_9, v0_9_1, v1_0)
- https://github.com/a2ui-project/a2ui/tree/main/specification/v1_0 and .../v1_0/json (R, file listings only)
- https://raw.githubusercontent.com/a2ui-project/a2ui/main/specification/v1_0/json/sample.json (R)
- https://raw.githubusercontent.com/a2ui-project/a2ui/main/specification/inference_formats/express/Express.g4 (R, outline)
- https://a2ui.org/specification/v1.0-basic-catalog-implementation-guide/ (R)
- https://a2ui.org/concepts/catalogs/ (R)
- https://developers.googleblog.com/fast-reliable-a2ui/ (R)
- https://github.com/a2ui-project/a2ui/releases (R, first page)
- https://github.com/a2ui-project/a2ui/issues (R, first page of 308)
- https://registry.npmjs.org/@a2ui/lit (R) and https://app.unpkg.com/@a2ui/lit@0.16.0 (R, listing)
- https://a2ui-composer.ag-ui.com/ (R, via redirect from a2ui-editor.ag-ui.com) and https://a2ui.open.bot/ (R, via redirect from go.copilotkit.ai/a2ui-playground)
- https://www.nxcode.io/resources/news/a2ui-express-decision-model-ui-latency-2026 (S, search result only)
- https://developers.googleblog.com/a2ui-and-mcp-apps/ , https://a2ui.org/introduction/agent-ui-ecosystem/ , https://docs.ag-ui.com/concepts/generative-ui-specs.md (S, search results only)
- Zoe side (R): small-model-generative-ui-2026-11-29.md, jev-generative-ui-deep-dive-2026-11-29.md, similar-projects-2026-11-28.md (this worktree); docs/architecture/samantha-evolution-plan.md (line ~836) and beat-the-bar-2026-program.md (B7.1); services/zoe-data/ui_catalog.py on main; PR #2758 (body, file list, diff including docs/knowledge/panel-composed-cards.md, ui_catalog.py and ui_compose.py hunks; touch-composed-card.js read only through the doc's description).
