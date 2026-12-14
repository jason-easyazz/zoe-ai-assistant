---
type: record
title: "oh-my-openagent: what Zoe's engineering fleet can learn (2026-12-01)"
description: "Ideas from a multi-agent coding harness for the agents that build Zoe: fixed tool lists, done-means-evidence, turn caps; why it is not adopted."
tags: [agents, guard-rails, research]
timestamp: 2026-12-01T00:00:00Z
---

# oh-my-openagent: what Zoe's engineering fleet can learn (2026-12-01)

Method: web pages only, plus a read of the repo's AGENTS.md. Fetched text is paraphrased. The summaries came back through a page-reading tool, so details are second-hand and some pages were only partly shown.

## Sources
READ: the GitHub repo front page; its AGENTS.md on the dev branch; its README (raw); the licence file; the releases page (first 100k of 126k characters); the issues page (one snapshot); docs/reference/features.md; the "ultrawork manifesto" page; one third-party critical review (glukhov.org / dev.to).
Only mentioned (search snippets, not opened): Anthropic's actual terms; articles about Anthropic blocking subscription logins in third-party tools; the OpenCode legal-request commit; the issue and fix numbers for the cost incident (#2571, #2590) come only from the review; the 69% vs 73% benchmark is cited by the review, not checked.
The repo's docs directory (design, guide, reference, troubleshooting, manifesto) was listed but mostly not read.

## PART A: the project

What it is. A multi-agent harness. It began as a plugin for OpenCode (npm name oh-my-opencode, repo now oh-my-openagent). As of the latest pages it is also a standalone command, `omo` (npm package omo-ai), built on "senpi", the project's fork of the pi agent. A sibling package targets the Codex CLI. The repo says it is mid-refactor into a multi-harness layout, so structure is unstable.

Who and how big. Author account code-yeongyu. About 71k stars, 5.9k forks, about 40k commits on dev, roughly 2k issues. Releases are every one to three days (5.1.79 on 19 Nov through 5.1.90 on 30 Nov, three on the last day). Fast-moving and heavily used, but the front page is mostly marketing and the company-user and testimonial claims are unverified.

Licence. SUL-1.0, a custom source-use licence. Free for personal and non-commercial use, or internal business use. Providing it as a product or service to outside parties is outside the grant. Redistribution only free and non-commercial. Not an OSI open-source licence. Zoe is a household project, so internal use fits, but copying code into a shared or public product is a risk. Ideas are free to take; code is not.

Agents (from AGENTS.md and the features page; model names are the project's defaults and change often).
- Orchestration set: Sisyphus (main orchestrator), Hephaestus (deep worker), Prometheus (planner; a hook limits it to editing Markdown only), Atlas (executes a plan, runs parallel waves, tracks failures), Sisyphus-Junior (light worker for delegated "category" tasks).
- Specialists: Oracle (hard reasoning, escalation), Librarian and Explore (read-only research and code search; cheap fast models; cannot write or delegate), Multimodal-Looker (vision), Metis (finds ambiguity before planning), Momus (checks a plan is complete before execution).
- Newer pages rename the last two as "plan-consultant" (a Claude-family model) and "plan-reviewer" (an OpenAI-family model, one-shot, plan-gated). So the plan critic is deliberately a different model family from the plan writer. This is the clearest cross-family review pattern in the project.
- Categories route work by kind (visual, deep reasoning, quick, writing, general low/high) to a model plus effort level, each with an ordered fallback chain; some have deliberately no fallback. Category workers cannot re-delegate.

Planning and verification flow. Interview, then ambiguity check, then a YAML work plan with dependencies, then a completeness review, then Atlas runs it in parallel waves with background research agents, verifying with tests and language-server diagnostics, with a todo-continuation hook preventing early "done". Escalate to the oracle or the human only if truly needed. The keyword `ultrawork`/`ulw` switches this on: read the codebase first, plan, verify each step, check on the real surface, stop when finished. "mass ulw" fans out a graph of agents. Ultragoal and UltraQA are credited as ideas borrowed from a similar Codex project; mechanics not given. "Boulder" is the work-state tracker (a file plus CLI subcommand) that lets a plan survive session ends. A "Goal" feature replaced the older ralph-loop. Team Mode (off by default) adds parallel members each in its own git worktree, with a mailbox and task list.

Hooks (about 54 on by default, in tiers).
- Session: lifecycle, goal, proactive model fallback, preemptive compaction, first-prompt watchdog that catches stalled sub-sessions.
- Tool guard: blocks writing to an existing file that was not read first; rules injection from a rules directory by glob; team tool gating.
- Transform: keyword detection (ultrawork, search, analyze, team), status injection.
- Continuation: output truncation, comment checker (flags AI-filler comments), JSON-error recovery, hash-tagged reads.
- Others named on the features page: todo continuation enforcer, directory AGENTS.md injector (collects AGENTS.md from the file's folder up to the root), three compaction hooks (preserve critical context, preserve todo state, compact early), Claude context-limit recovery. Runtime (reactive) fallback and proactive fallback run independently.

Tools. Grep, glob, session list/read/search, background output/cancel, delegation task tool, skill loader, skill-embedded MCP servers (per session, with OAuth), eight LSP operations via a built-in LSP server, ast-grep structural search via a skill, a "hashline" edit tool (reads are tagged with line hashes; an edit is rejected if the hash is stale), interactive shell sessions, browser skill. Up to about 38 conditional tools. Three-tier MCP config: built in, project .mcp.json, skill-embedded.

Cost and routing. Per-provider and per-model concurrency limits with a FIFO queue for background agents. Cheap models for exploration and quick work. Release 5.1.88 delays starting the task host until the first delegation, saving about 220 MB per session; an attempt to cut tool-definition overhead by deferred loading was reported as in progress.

Memory. Kibitzer: markdown files in a git repo, read by a cheap side model that warns the main agent before it repeats a known mistake. Directory AGENTS.md injection. Checkpoint records for resume. Compaction hooks.

Safety posture. Anti-pattern list in its own AGENTS.md: no type-system bypasses, no deleting failing tests or weakening assertions to get green, no admin merges, no writing without reading, no committing outside the workflow; every change must pass a per-harness QA skill with evidence kept locally. Its own PR rule is merge commits, not squash (opposite of Zoe). Telemetry: bug reports can upload logs, redacted config, session transcript, and identity lines (email, name, device or account IDs) that skip the redactor. Release 5.1.90 notes a hotfix involving a linked Claude sign-in reading the owner's macOS Keychain login (read-only). The `/login` command signs in to Claude, ChatGPT, Kimi and GLM subscriptions.

Terms-of-service. Search results (not primary) say Anthropic, from January to April 2026, blocked subscription (Pro/Max) logins used through third-party harnesses and pushed those users to pay-as-you-go, that OpenCode removed its Claude subscription login after legal demands in March, and that one plugin README warns tools like this one are known to trigger bans. I did not read Anthropic's terms. Treat using a Claude subscription through omo as a likely terms violation and ban risk until proven otherwise. Zoe's flat-rate subscription is the thing at stake.

What users report goes wrong (one review plus the project's own issues).
- A reported March 2026 incident: a sub-agent ran 809 consecutive turns over about 3.5 hours in a verification loop, about $438 in an afternoon. Causes: no per-sub-agent step limit; a delegated task silently routed to a different vendor's model by category; and the displayed cost was under half the real bill because of a long-context price tier. A fix with step limits and loop detection was said to be in progress.
- Overhead: roughly 15-25k tokens consumed by tool and MCP definitions before a greeting is answered; about three times the tokens on a single-context task with no better output; one cited benchmark had it slightly worse than plain OpenCode (69% vs 73% pass, 96 vs 27 requests). Without the explicit keyword the main agent often skips delegation and just searches itself.
- The current issues page is mostly packaging, device/thread sync, credential storage, bundle size and a rename-similarity bypass of an import guard. Nothing about loops was visible on that snapshot.

## PART C.1: mechanism table

| Mechanism | What it does | Zoe equivalent? | Verdict | Why | Effort |
|---|---|---|---|---|---|
| Todo-continuation enforcer | Sends an idle agent back to unfinished todos | Partial: coordinator plus landing session, no mechanical enforcement | Adapt | Fixes "helper stopped early / said done"; do it as a Claude Code Stop hook that checks a checklist file | S |
| Plan reviewer from another model family, one-shot, gated | Different-family critic reviews the plan before any code | Cross-vendor review exists, but only on the finished PR | Adapt | Catch bad plans before spending implementation tokens; Codex reviews a plan once | S |
| Read-before-write guard | Blocks edits to a file not read this session | None | Borrow | Cheap, mechanical, stops blind edits | S |
| Role-limited agents (planner only edits Markdown; explore agents read-only, cannot delegate) | Hook-enforced tool limits per role | Rules in prose only | Borrow | Directly answers sub-agents running shell near live config | S-M |
| Category routing with explicit fallback chains and "no fallback" rungs | Task kind selects model and effort | Smaller model by default, ad hoc | Adapt | Write a small table, but no silent cross-vendor routing | S |
| Per-sub-agent step limit and loop detection | Circuit breaker on turns | Review round cap exists, no agent turn cap | Borrow | The $438 incident is exactly the review-never-terminates failure | S-M |
| Concurrency limits per provider with queue | Caps parallel agents | One shared test lane | Skip | Zoe already has the lane; keep it | - |
| Boulder/plan file for resume | Work state survives sessions | ROADMAP, PLANS, memory dir; no per-task state file | Adapt | A per-task plan file the coordinator and sub-agents both update; helps context loss | M |
| Directory AGENTS.md injector | Injects nearest AGENTS.md when a file is touched | Hierarchy exists, but agents must remember to read it | Adapt | A hook that surfaces the chain on first edit in a folder; fixes stale-rule drift | M |
| Rules injector by glob | Rules load only when files match | Single long AGENTS.md read every time | Adapt | Root file is very long; glob-scoped rules cut tokens | M |
| Comment checker | Flags filler AI comments | None | Skip | Low value for Zoe's pain | - |
| Hashline edits | Reject edits against a stale file | Serena symbolic edits; worktrees | Skip | Zoe's isolation covers it | - |
| Anti-pattern list (no deleting tests to go green, no weakened assertions) | Written rule plus review | Partly | Borrow | Add "no test deletion/weakening" as a reviewer checklist line | S |
| Kibitzer (cheap side model warns from past mistakes) | Memory-driven pre-warning | Memory dir read by a person-driven session | Adapt (later) | Idea is good; needs the memory index to be short and curated first | M |
| Compaction hooks (keep todos and critical context) | Preserve state across compaction | None | Adapt | Claude Code has pre-compaction hooks; save checklist and open PR list | S |
| First-prompt watchdog on sub-sessions | Detect stalled sub-agents | None | Adapt | Coordinator timeout rule | S |
| Team Mode with per-member worktrees and mailbox | Parallel agents isolated | Worktrees already | Skip | Overlap with existing practice; more PR sprawl | - |
| ultrawork keyword mode | One word enables the heavy workflow | None | Skip | Zoe wants predictable cost; make it an explicit named checklist, not a magic word | - |
| Telemetry, `/bug` upload, subscription login | Support features | n/a | Skip | See risks | - |

## PART C.2: five ideas for the engineering fleet

1. Mechanical "not done yet" check. Failure: helpers report verified when it was not. Change: a Stop hook for sub-agents that refuses to end until the task's checklist file shows each item with a pasted command result (test name and pass line, not the word "verified"). The coordinator re-runs one item at random. Learned from the todo enforcer, but tied to evidence, which the project itself does not require.
2. Per-agent circuit breaker. Failure: review rounds that never terminate, runaway spend. Change: a counter in the landing session script and in each sub-agent brief: hard cap on turns and on review rounds, forced stop with a written handoff note at the cap. The reported $438 loop is the cautionary case. Zoe already has a round-cap rule in memory; this makes it a counter, not a norm.
3. Role-scoped permissions by hook. Failure: sub-agents running shell near live config or killing processes. Change: three roles with a tool allow-list each: researcher (read only, cannot delegate), implementer (edit only inside its worktree, no process-kill commands, no touching live paths), reviewer (read plus test-run). A pre-tool hook denies out-of-role calls. The project's planner-can-only-edit-Markdown rule is the model.
4. Plan review before code, by the other vendor. Failure: expensive per-push reviews after the fact. Change: for any task bigger than a small fix, the coordinator writes a short plan file; Codex reviews the plan once (one shot, no rounds); only then are implementers dispatched. Cheaper than finding a wrong approach at PR time.
5. Plan file plus compaction-safe state. Failure: context loss across long sessions, PR sprawl. Change: one file per workstream (goal, steps, branch, PR number, what is verified and how). A pre-compaction hook and a session-start hook both read and print it. It also gives a list of open PRs per workstream, which is the lever against sprawl.
Runner-up: a glob-scoped rules loader so the root AGENTS.md can shrink.

## PART C.3: runtime relevance

The planner / worker / critic split, continuation enforcement and context injection all exist at the harness level and assume strong models with a lot of context. For Zoe's small local brain:
- Continuation enforcement and an iteration cap survive well, because they are plain code outside the model: "if the tool call returned an error, retry at most twice, then say so". Keep it deterministic.
- Planner / critic splits do not survive a small model on the voice path; latency and the fixed brain rule it out. They fit only in the nightly larger model that reviews the day, where a second pass with a different prompt is affordable.
- Directory-scoped context injection maps neatly to the router: inject only the rules for the matched skill or area, which is what the retrained router is for. This is the most transferable idea.
- Kibitzer-style pre-warning from past mistakes maps to the nightly review writing a short "watch out" list that the brain reads. Needs a hard size cap; a small model degrades with long prompts.
- Reported evidence cuts the other way for weak models: they are more sensitive to heavy harnesses and did better with a clean, short prompt. Do not add orchestration layers to the small brain.
- For the self-heal lab: the project's own bounded-attempt and "planner can only write Markdown" patterns match the current fault-packet to patch to bounded-rounds design; add a per-attempt turn cap and a read-only researcher stage.

## PART C.4: what not to take, and risks

- Do not use the tool with the Claude subscription: likely against Anthropic's terms for consumer plans, and a ban would take out the fleet's primary implementer. Unverified but the downside is large.
- Do not copy code: the licence is non-OSI and limits use to internal or non-commercial; ideas only.
- Cost: heavy orchestration roughly tripled tokens in the one review's test with no gain on single-context tasks; large fixed tool-definition overhead.
- Silent model routing to another vendor: a data and cost risk; keep Zoe's routing explicit.
- Over-delegation: the main agent in the review often skipped delegation without the keyword; in other setups agents delegate too much. Zoe's pain is over-reach, so fewer agents with narrower scope beats more.
- Prompt-injection surface: skill-embedded MCP servers with OAuth, rules injected from files, and third-party skills are all untrusted text feeding the agent. Zoe's skill-scan rule already covers this; do not weaken it.
- Merge style: the project merges with merge commits; Zoe squashes. Do not import that.
- Lock-in and churn: three names, a runtime change to a pi fork, releases every day or two. Anything depending on its structure will break.
- Telemetry and bug-report uploads can include account identity; not suitable near a household project.

## PART C.5: adopt the tool?

No. Ideas only. The fleet already has the parts (worktrees, cross-vendor review, hierarchical AGENTS.md, memory); the tool's overlap is high and its risks (terms, licence, cost, churn) are real.

Cheapest experiment (one afternoon, no new software): add the circuit breaker plus the evidence-bearing completion check to the next three sub-agent briefs and the landing script. Pass: across those three tasks, zero stops on "said done without a pasted test line", zero sub-agent runs past the turn cap without a handoff note, and review rounds per PR no higher than the last three PRs. Fail: any helper still reports unverified work as verified, or the cap triggers on a legitimately long task more than once (then raise it, retest once).

## PART C.6: could not verify

- Anthropic's actual terms and whether omo/OpenCode plugin use was actually banned; only search summaries seen.
- The $438 incident, issue and fix numbers, and the 69%/73% benchmark: single secondary review, not checked against the issue tracker.
- Hook list completeness and default model names; the feature page shows model names that may be placeholders or change quickly, and the earlier agent set (Sisyphus, Prometheus, Atlas, Momus) coexists with newer names (plan-consultant, plan-reviewer) so I could not tell which is current.
- The rename history, the project's real age (no creation date shown), and release notes before 19 Nov.
- Whether ultragoal and UltraQA have real mechanics; no description found.
- Whether the Keychain-related hotfix indicates a real vulnerability; only a one-line release note.
- Issue-tracker health beyond one snapshot; no search of closed issues for loops or over-delegation.
- I did not open the repo's agent and hook source files; claims come from summaries of AGENTS.md, the README and the features page.
