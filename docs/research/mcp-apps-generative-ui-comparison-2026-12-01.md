---
type: record
title: "MCP Apps, CopilotKit and space-agent versus Zoe's cards (2026-12-01)"
description: "A follow-up to the A2UI deep dive: MCP Apps, a pattern guide and an agent that writes its own interface, compared with Zoe's card catalog, with a lab trial."
tags: [generative-ui, mcp-apps, cards, research]
timestamp: 2026-12-01T00:00:00Z
---

# MCP Apps, CopilotKit's generative-UI guide, and space-agent versus Zoe's cards - 2026-12-01

Follow-up to `a2ui-deep-dive-2026-12-01.md` (same frame: Zoe's closed card catalog, grammar-constrained JSON, vanilla kiosk page, code binds private data). Read-only; page text treated as data; nothing sent out except plain fetches; nothing installed, no sign-ins. "READ" = the fetch tool returned the page (the tool summarises long pages, so details are second-hand). "ONLY MENTIONED" = seen in a search result or named inside another page.

## Short verdicts

- **MCP Apps** is a stable official MCP extension (spec dated 2026-01-26). A tool points at a ready-made HTML page written by the tool's author; the host shows it in a sandboxed iframe. The model never writes the UI; it only chooses the tool. Good for developer- or skill-supplied screens, not for model-composed cards.
- **CopilotKit generative-ui** is a guide with links, not a library. It names the patterns and which protocol fits each. Nothing there to install; its value is the vocabulary.
- **space-agent** is an agent that rewrites its own browser workspace by running JavaScript the model writes. That is the exact thing Zoe forbids. Skip.

## 1. MCP Apps

**Status and version.** Extension id `io.modelcontextprotocol/ui`; spec "Stable, 2026-01-26" with a draft in development (READ, ext-apps repo page and raw spec file). It is "SEP-1865". Licence Apache-2.0. SDK packages are at 2.x; the repo says the wire protocol did not change between 1.x and 2.x. Release tags (READ, GitHub API): 2.0.1 on 24 Sep 2026, 2.0.4 on 27 Oct, 2.1.0 on 10 Nov 2026. So: stable protocol, steady but not frantic SDK cadence. The repo page showed 131 open issues and 116 open pull requests (a busy project).

**Who supports it (hosts).** The MCP docs page (READ) lists Claude (web and desktop), VS Code GitHub Copilot, Microsoft 365 Copilot, Goose, Postman, MCPJam, Archestra. The January announcement (READ) also names ChatGPT as rolling out. The repo README adds Alpic Playground and mcp-use Inspector. The community client matrix (READ) has more rows (Cursor, Claude Code, Kiro Crew, Glean, OpenCode and others) but the tick marks were stripped from what the fetch returned, so I cannot say which of those truly support Apps. The matrix itself says it is community-maintained. MCP Inspector is marked "Partial".

**How a server supplies UI.** A tool's description carries `_meta.ui.resourceUri` pointing to a `ui://` resource. The host fetches it with `resources/read`. Content type is `text/html;profile=mcp-app` (the only type in the first version), HTML text or base64. It is normally one bundled page of HTML, CSS and JavaScript. There are no templates in the spec; the author writes the page. Starter examples exist for React, Vue, Svelte, Preact, Solid and **plain vanilla JavaScript** (READ, docs page). The helper `App` class is optional: the docs say you can speak the postMessage protocol directly with no framework.

**How the UI talks back.** JSON-RPC over `postMessage`. Host to page: `ui/notifications/tool-input`, `tool-result`, `tool-cancelled`, `host-context-changed`, `ui/resource-teardown`. Page to host: `ui/initialize`, `tools/call`, `resources/read`, `ui/open-link`, `ui/message` (adds a chat message), `ui/update-model-context`, `ui/request-display-mode` (inline, fullscreen, picture-in-picture), `size-changed`, logging, `ping`. Tool visibility: each tool is "model", "app" or both; the host must refuse app calls to tools not marked "app", and hide app-only tools from the model. (READ, spec summary.)

**Security model (as written in the spec).**
- Web hosts MUST put the page in a sandbox-proxy iframe on a different origin, with `allow-scripts` and `allow-same-origin` on the proxy; the inner page gets a CSP the host builds.
- The page declares what it needs: `csp.connectDomains` (fetch/WebSocket), `resourceDomains` (images, scripts, styles, fonts, media), `frameDomains`, `baseUriDomains`, plus `permissions` (camera, microphone, geolocation, clipboard write). Host MUST NOT allow undeclared domains. The default when nothing is declared: no network, scripts and styles only from the page itself, images only inline.
- The host MAY block or ask the user before the page's tool calls; SHOULD review or hash HTML, keep allow/block lists, warn when external domains are asked for, mark the sandbox boundary visibly, and limit CPU and memory.
- The model does not see the page's HTML. It sees the tool's text result; the page can add context for later turns through `ui/update-model-context`.
- A spec inconsistency: the default CSP text says `connect-src 'none'`, an example in the security section says `'self'`. A host builder has to choose the stricter.
- Note the trust statement in the docs: hosts "can safely render third-party apps without trusting the server author completely". That is a claim, and only as good as the host's CSP, proxy and review. I did not read the SECURITY.md (the fetch returned 503).

**What a host must build** (READ): a resource fetcher; a cross-origin sandbox proxy page; the CSP builder; the initialise handshake and the ordered notifications; a message validator and logger; a tool-call gate using the visibility rules; size and display-mode handling; teardown. Shortcuts exist: the SDK's App Bridge module and `basic-host` example, and `@mcp-ui/client` (React components, ONLY MENTIONED as the recommended host kit; the repo page says its packages are compliant with the Apps spec).

**MCP-UI** (READ, repo page, Apache-2.0, ~5.3k stars): the older project that Apps grew out of. Its server packages (TypeScript, Ruby, Python) now implement the Apps standard. Older content types (inline raw HTML, an external URL, a remote-DOM script) are legacy; remote-DOM is on its roadmap and its maturity is unclear. Treat as the host-side toolkit, React-flavoured.

**Google's June 2026 post on A2UI and MCP Apps** (READ, dated 17 June 2026): three layerings. (a) An MCP server returns A2UI JSON (a media type `application/a2ui+json`) so the host draws it natively, no iframe. (b) A custom A2UI component wraps an MCP App iframe for stateful modules. (c) An MCP App bundles its own A2UI renderer, for hosts that only offer an iframe. Their guidance: use A2UI for native-looking, catalog-bound UI; use MCP Apps for bespoke, state-heavy screens. They describe iframes as a performance and encapsulation worry. This is a vendor post, so the framing favours A2UI.

## 2. CopilotKit generative-ui

READ (repo page and GitHub API). A **guide with demos, not a library**: a README, images and a PDF. It says the work has been folded into CopilotKit's main repository, which is where issues belong. Created 8 Jan 2026, last push 20 Mar 2026 (so quiet for over eight months), ~900 stars, 41 commits. **No licence is declared** (the API's licence field is null), so do not copy text or code from it. Runnable code lives in other repos it links (an "OpenGenerativeUI" repo, a diagramming-app example, a showcases folder); I did not open those.

Patterns it describes, and the protocol it maps each to:
- **Controlled** (developer builds components, the agent picks when to show them): AG-UI, via a front-end tool registration.
- **Declarative** (agent returns a structured UI description the frontend renders): A2UI and an "Open-JSON-UI" format (its own sample is marked illustrative).
- **Open-ended** (agent returns a whole UI surface, such as an iframe from an MCP server): MCP Apps.
- **Open Generative UI** (a fourth variant: the agent writes HTML or SVG and the frontend shows it in a sandboxed iframe): linked repo, not read.

Reusable: the three-way split as vocabulary, nothing else. It matches what Zoe already has (controlled = hand-built cards plus tool-picked screens; declarative = the composed card catalog).

## 3. space-agent

READ: repo page, README, GitHub API, releases page (partly); the web search added only low-authority blog text. MIT licence. Created 27 Mar 2026, last push 8 Jun 2026 (API), ~1.4k stars, 60 open issues (API). The releases page showed versions 0.57 to 0.66 between 19 and 30 April 2026, about one a day, so very fast and still pre-1.0. (That page may be a cached older copy since the API shows a later push.)

What it is: from the Agent Zero team; "an agent that re-shapes the Space". The agent runs **inside the browser frontend** (desktop Electron app, or a Node server started with `node space serve`), and can build pages, tools and widgets into the running workspace. The README says the agent can put "plain text and plain JavaScript" in its messages when it needs to act; secondary sources say that JavaScript runs in the page immediately. The README describes **no sandbox**. New abilities are stored as `SKILL.md` text files the agent writes. User and group changes are kept in a version-control history so they can be rolled back; there is an admin mode and per-user layers. Not stated anywhere I read: which models it needs, whether a local model works (a blog mentions in-browser local inference needing WebGPU; unverified), where API keys are kept, and any hardening. Security posture from the README alone: model-written code with the page's own privileges, rollback as the safety net.

Fit for a small local model: the "no tool-call JSON, write code in the message" style is the opposite of grammar-constrained output, and needs a stronger code-writing model. Not suited. Possible idea to borrow: version-controlled, rollback-able user changes (Zoe's approved-skill flow already covers this need).

## 4. Comparison table

Sizes for Zoe and A2UI are from the earlier report (estimates). The MCP Apps "small model emits" cell is my reasoning, not a measurement.

| | Who authors the UI | Where it runs | What the small model emits (rough size) | Can model-written or third-party code run? | Fit: no-build vanilla kiosk page | Fit: private data bound by code | Effort to adopt | Maturity / churn |
|---|---|---|---|---|---|---|---|---|
| **Zoe cards** (hand-built + composed catalog) | Developer for built screens; model picks catalog parts | Page's own vanilla JS, estate tokens | Nested JSON under a grammar, about 110-145 tokens for a simple card | No. Text only, same-origin images, re-validated in page | Native (already there) | Weak today (literal values in tree); fixable with bound props | Already built; add binding later | Ours; no outside churn |
| **A2UI v1.0** | Model picks from a catalog the host defines | Host's native renderer | Flat component list, about 175-235 tokens (Express form smaller) | No code; only catalog parts | Poor: official web renderer needs a bundler; no vanilla one found | Good in principle (data model separate) but nothing enforces it | Medium-high | Protocol 1.0, libraries 0.x, weekly breaking changes |
| **MCP Apps** | Developer (the tool's author) writes the whole HTML page | Sandboxed iframe in the host | Almost nothing for the UI: the model only calls a tool with arguments (a small JSON) | Yes: third-party JavaScript runs, contained by iframe sandbox, CSP and host rules | Page side is fine (iframe, plain JS is allowed); host side needs a proxy origin, bridge, CSP builder | Good if the page gets data from tool results the server fetched; weak if the page is allowed network; the tool result also goes into the model's context unless kept in `structuredContent` | Medium for a desktop host (React kit exists); higher for the panel | Spec stable since Jan 2026; SDK 2.x, release every few weeks; broad host support |
| **CopilotKit patterns** | Not a format; names three styles | n/a | n/a | n/a | n/a | n/a | None (guide) | Quiet since March; no licence |
| **space-agent** | Model writes front-end code at run time | In the page, no sandbox described | Free-form JavaScript and text: large, not grammar-friendly | Yes: model-written code runs with page privileges | Would add a Node app, not a kiosk page | Poor: code and data share the page | High, and against the rules | Pre-1.0, very fast churn, young |

## 5. Where MCP Apps would genuinely help Zoe

Cards cannot do these; a developer-written page can:
- **A connector's own screen.** A third-party skill or connector ships its own settings page, sign-in status view, result viewer (a map, a chart, a media preview, a long form), shown inside Zoe's desktop UI. Zoe's catalog is deliberately closed and has no free-form drawing, no inputs, no tabs.
- **Rich, interactive viewers** (a floor-plan editor, a calendar month grid with drag, a document preview) that nobody wants to rebuild as catalog parts.
- **A standard way for skills to carry their own UI**, which fits Zoe's "a skill is a manifest per area" direction, and would let outside tools show up without Zoe writing a card per tool.
- **An escape hatch under control**: the closed catalog stays; an approved skill may ship an App screen for the cases the catalog cannot do. (The earlier report called the iframe the "escape hatch" Zoe deliberately lacks; this is how it could be added later, per skill, on the desktop only.)

Where it adds nothing: model-composed answers (steps, comparisons, short lists). Those are what cards are for. Also not needed for hand-built estate screens.

### What the panel (or desktop UI) must become to be an Apps host
1. A **sandbox proxy page on a different origin** from the main UI (a second port or host name on the same box) and an inner iframe it controls. The spec requires this for web hosts; a same-origin iframe is not compliant and weaker.
2. A **message bridge**: handshake, the ordered tool-input and tool-result messages, teardown, size changes, validation and logging of every message from the page.
3. A **CSP builder** that turns the page's declared domains into headers, defaulting to no network, and refusing anything undeclared. For Zoe I would go stricter than the spec: ignore all declared network domains and permissions, so the frame can reach nothing (the spec lets a host restrict further).
4. A **tool-call gate**: the page may call only tools marked app-visible, only on its own server, with household permission checks done by Zoe's code, not by the page. Prompts for anything that changes data.
5. **Resource policy**: review or pin the HTML (hash it at skill-approval time), limit memory and CPU, show a visible border and a "this screen is from X" label.
6. Touch-first needs the page itself to be touch-sized; the host cannot fix a third-party layout. A fixed frame height with no inner scrolling (like cards) would have to be enforced by sizing rules.

Existing building blocks: the SDK's App Bridge and basic-host (TypeScript, React-oriented) and `@mcp-ui/client` (React). The kiosk page has no build step; the desktop UI may be easier. Nothing here fits the panel without work; I did not check the desktop UI's stack.

### Risks
- **Third-party HTML on a household panel with children.** Contained, not trusted: content could be inappropriate, a phishing-style prompt ("enter your PIN"), or heavy. Mitigation: only approved skills' pages, hashed, never on the panel for child sessions unless the skill is marked suitable; no free text entry on the panel.
- **Network egress from the frame.** The default is no network, but a page that declares domains can ask for them; the spec only says hosts SHOULD warn. For a local-first house, policy should be: no declared domains honoured at all, data comes through the tool bridge only. Even then, third-party code could try side channels; the browser sandbox is the control, so keep Chromium patched.
- **The message channel is the real attack surface**: `ui/message` and `ui/update-model-context` let a page put text into the model's next turn. That is a prompt-injection path from third-party code into the brain. Zoe should refuse or sanitise both, or accept them only as clearly labelled untrusted text.
- **The spec's own inconsistency** (default connect rule differs between two sections) shows the hosts are still settling; hosts differ in strictness.
- **Offline behaviour**: a locally served `ui://` bundle works offline. Pages that declare CDN scripts or map tiles would not; policy above removes that.
- **Private data**: a tool's result goes to the page. If the same result also enters the model's context, private data passes through the model. Keep Zoe's pattern: code fetches, only a non-sensitive summary goes to the model, the full data goes only to the frame.
- **Voice brain budget**: nothing in Apps touches the model, so it does not add load to the voice brain. It adds browser work on the panel's Pi; not measured.

## 6. Alternatives or layers?

Layers, and the sources agree:
- **Transport**: AG-UI events (already used by the desktop chat stream) can carry tool-call and state events. The ext-apps specification says nothing about AG-UI; CopilotKit's guide maps Apps to AG-UI middleware (ONLY from that guide's summary).
- **Model-composed UI**: Zoe's cards today; A2UI-shaped only if some outside tool needs it (decided in the earlier report).
- **Developer-authored app screens**: MCP Apps, desktop first, behind the skill-approval gate.
- **Hand-built screens**: unchanged, first in the order (built, then composed card, then text).
The model's job stays small in every layer: choose a screen or tool, and at most fill a catalog card.

## 7. Recommendations

| Item | Call | Why |
|---|---|---|
| Zoe's own cards | Keep; continue (binding and a surface id next) | Fits the kiosk, the small model, the privacy rules |
| A2UI | Borrow an idea only (as before) | No vanilla renderer; churn |
| MCP Apps | **Trial in a lab, desktop UI only, for approved skill screens.** Not on the panel yet | Real gap (third-party screens); stable spec; the host work is large and the panel risks are real |
| CopilotKit patterns | Borrow the vocabulary; skip as code | A guide; no licence; quiet |
| space-agent | Skip | Model-written code, no sandbox described, pre-1.0, needs stronger models |

**Cheapest experiment (about half a day, lab only, nothing live touched).** Run the SDK's `basic-host` example on a laptop or the lab box (not the voice-path box), and write one tiny vanilla-JS App page (a single static HTML file, no build) whose tool returns a fixed list. Then try to break it: have the page attempt `fetch` to an outside address, to the host's address, read the host's storage, call an undeclared tool, send a `ui/message`.
- **Pass:** the page renders and updates from tool results with no build step AND every one of the five attempts is blocked or visibly gated by the host (network refused, no host storage, tool refused, message needs approval or is dropped).
- **Fail:** any attempt succeeds under the default settings, or the vanilla page cannot work without a bundler. A fail closes the idea for the panel and leaves only a desktop-only, locked-down option.
A second step, only after a pass: render the same page on the actual panel Chromium and time the load (Pi memory and speed are unknown to me).

## 8. What I could not verify

- Which clients truly support Apps beyond the named list: the community matrix lost its tick marks in the fetch; ChatGPT's status comes from a January post (rolling out).
- The ext-apps SECURITY.md (503), and the spec's finer text (second-hand through the fetch tool's summary, including the two inconsistent CSP defaults).
- Whether `@mcp-ui/client` or the App Bridge can run without a bundler, and their sizes; whether the desktop UI's stack suits them.
- Any measurement: panel load, iframe cost on the Pi, how a small local model behaves choosing between tools that have UIs.
- Whether Apps and A2UI-over-MCP are used by any local-first household product; none found.
- CopilotKit's linked repos (OpenGenerativeUI, showcases); their licences and quality.
- space-agent: model support, key storage, sandbox, real security; README says nothing; only low-authority secondary text. The releases page may be an older copy than the API's last push (8 Jun 2026).
- The CopilotKit guide's stars and last-push date come from the GitHub API fetch; the README's own "consolidated into the monorepo" note I could not cross-check.

## Sources

READ unless marked.
- https://github.com/modelcontextprotocol/ext-apps (repo page)
- https://raw.githubusercontent.com/modelcontextprotocol/ext-apps/main/specification/2026-01-26/apps.mdx (spec, summarised by the fetch tool)
- https://api.github.com/repos/modelcontextprotocol/ext-apps/releases?per_page=5
- https://modelcontextprotocol.io/extensions/apps/overview
- https://modelcontextprotocol.io/extensions/client-matrix.md (tick marks missing)
- https://blog.modelcontextprotocol.io/posts/2026-01-26-mcp-apps/
- https://github.com/MCP-UI-Org/mcp-ui
- https://developers.googleblog.com/a2ui-and-mcp-apps/
- https://github.com/modelcontextprotocol/ext-apps/blob/main/SECURITY.md (503, not read)
- https://github.com/CopilotKit/generative-ui and https://api.github.com/repos/CopilotKit/generative-ui
- https://github.com/agent0ai/space-agent, https://raw.githubusercontent.com/agent0ai/space-agent/main/README.md, https://api.github.com/repos/agent0ai/space-agent, https://api.github.com/repos/agent0ai/space-agent/contents, https://github.com/agent0ai/space-agent/releases
- ONLY MENTIONED (search results): https://modelcontextprotocol.io/seps/1865-mcp-apps-interactive-user-interfaces-for-mcp , https://apps.extensions.modelcontextprotocol.io/api/documents/Overview.html , https://py.sdk.modelcontextprotocol.io/advanced/apps/ , https://learn.microsoft.com/microsoft-365/copilot/cowork/mcp-apps-support , https://github.com/modelcontextprotocol/ext-apps/issues/671 , https://deepwiki.com/agent0ai/space-agent , https://mintlify.wiki/agent0ai/space-agent/introduction , https://growwstacks.com/blog/space-agent-browser-based-ai/
