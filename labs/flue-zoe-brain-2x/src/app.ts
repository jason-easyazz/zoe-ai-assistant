/**
 * Application entrypoint for the lab-only Zoe-brain sidecar (Flue 2.x).
 *
 * This is Phase 2 of docs/architecture/zoe-flue-integration.md: a Flue-hosted Pi
 * `Agent` on Zoe's local Gemma brain behind the
 * `run_zoe_core(message, session_id, user_id)` seam.
 *
 * WHAT CHANGED FROM THE BETA, and why each line is now explicit:
 *
 *   - `registerProvider('zoe', { api, baseUrl, apiKey })` → `setProvider(...)`
 *     with a Pi provider object. The global wire-protocol registry (and the
 *     `registerApiProvider` call that used to seat the tool-cap) is deleted in
 *     2.x; the `{ stream, streamSimple }` pair now rides on the provider itself.
 *     See src/providers/capped-completions.ts.
 *   - `app.route('/', flue())` → `app.route('/agents/zoe', createAgentRouter(Zoe))`.
 *     The auto-mounted router and directory discovery are gone; every route is
 *     mounted by hand. The URL SHAPE IS DELIBERATELY UNCHANGED — zoe-data's seam
 *     addresses `POST /agents/zoe/:id` and 2.x lets us keep it.
 *   - the agent module's `export const route` auth convention → ordinary Hono
 *     middleware, mounted BEFORE the agent router (src/auth.ts).
 *
 * MOUNTING IS NOT REGISTRATION. `createAgentRouter(Zoe)` serves the routes; what
 * makes `Zoe` an agent at all is the `'use agent'` directive scan run by the
 * `@flue/vite` plugin at build time. Both are required.
 *
 * LIVE — the deployed Zoe brain (flue-zoe-brain-2x.service on :3579,
 * ZOE_BRAIN_BACKEND=flue + ZOE_FLUE_WIRE=2; sole brain since the 2026-08-09 cutover).
 */
import { init, setProvider } from '@flue/runtime';
import { createAgentRouter } from '@flue/runtime/routing';
import { Hono } from 'hono';
import { Zoe } from './agents/zoe.ts';
import { requireBrainToken } from './auth.ts';
import { activeHarness, harnessHealth, initHarness } from './harness.ts';
import { installEarlyTextTap } from './early-text.ts';
import { createZoeProvider } from './providers/capped-completions.ts';
import { capabilityEnabled, capabilitySyncMiddleware, prefetchCapability } from './capability-block.ts';
import { acceptStampMiddleware, seamAStreamingMiddleware } from './streaming.ts';
import { TurnGuard, turnGuardMiddleware } from './turn-guard.ts';
import { optionalZoeTools } from './tools/zoe-tools.ts';

/**
 * Build the sidecar's HTTP app, registering the `zoe` provider as a side effect.
 *
 * A FACTORY, not a module-level block, for one reason: the provider snapshots
 * `ZOE_BRAIN_BASE_URL` when it is built, so a test that stands up an in-process
 * mock model on an ephemeral port needs to construct it AFTER setting that env.
 * Exporting the factory means the tests exercise THIS wiring — the real mount
 * order, the real auth gate — rather than a hand-rolled copy that could drift.
 * The default export below still calls it at module load, so the deployed
 * behaviour ("setProvider at module top level, before any agent runs") is
 * unchanged.
 */
let lastPrefetch: Promise<void> = Promise.resolve();

/** The sidecar accepts no turn before the first "about me" fetch has settled (bounded): a wake warm that arrived first would
 *  render without the block and the first real turn with it, throwing the warmed prefix away (review on #2795). */
export const CAPABILITY_STARTUP_WAIT_MS = 2500;

export function createApp(): Hono {
  // Seam M: the Gemma rock. The same OpenAI-compatible llama-server the live Pi
  // `local-gemma` extension points at, wrapped by the capped wire handler that
  // imposes the per-turn tool-iteration ceiling and progressive tool disclosure.
  setProvider(createZoeProvider());

  // The harness overlay (src/harness.ts, flag-dark ZOE_BRAIN_HARNESS_DIR): load and log it once at
  // startup, and with the flag set install the SIGHUP hot-reload handler. Flag unset: nothing is
  // read, logged or installed (the compiled-in harness, byte for byte).
  initHarness();

  // Early text: an execution interceptor that publishes the provider's text
  // deltas as the model yields them, ahead of @flue/runtime's 1 s batched store
  // flush (src/early-text.ts). Idempotent; a pure pass-through until a
  // streaming turn subscribes. Kill switch: ZOE_FLUE_EARLY_TEXT=0.
  installEarlyTextTap();

  // The "about me" block (src/capability-block.ts): fetch it NOW, so the first wake warm and the first real turn render
  // the same system prompt. Background, never throws; flag off on zoe-data = an empty block (prompt unchanged).
  lastPrefetch = prefetchCapability();

  const app = new Hono();

  // Liveness probe for the lab sidecar (not part of Flue's agent API). Mounted
  // before the auth gate on purpose: /health must answer without a token so an
  // operator and systemd can tell a wedged process from a mis-tokened one.
  // B10.1: `optional_tools` = the flag-gated tools this process registers, so
  // zoe-data confirms before advertising one. Omitted when none (body unchanged).
  // `harness` = the overlay in force (status, every loaded file's sha256), present ONLY when
  // ZOE_BRAIN_HARNESS_DIR is set (body unchanged otherwise); scripts/harness-overlay.ts polls it to
  // confirm a switch or revert took effect.
  app.get('/health', (c) => {
    const optional = optionalZoeTools().map((t) => t.name);
    const harness = activeHarness();
    return c.json({
      ok: true,
      service: 'flue-zoe-brain',
      at: new Date().toISOString(),
      ...(optional.length ? { optional_tools: optional } : {}),
      ...(harness.enabled ? { harness: harnessHealth(harness) } : {}),
    });
  });

  // Arrival stamp for the per-turn FLUE_EARLY_TEXT line (recv_ms / accept_epoch_ms): two clock reads, nothing else.
  app.use('/agents/*', acceptStampMiddleware());
  // FAIL-CLOSED AUTH — the first gate on the agent path space. Registered before the
  // agent router so nothing (not admission, not payload validation) runs for an
  // unauthorized caller. See src/auth.ts for the trust model.
  app.use('/agents/*', requireBrainToken());
  // The "about me" block must be the one zoe-data serves now, before the turn renders. Flag off: not mounted.
  if (capabilityEnabled()) app.use('/agents/*', capabilitySyncMiddleware());

  // Seam-A sentinel streaming (content-negotiated): a POST with
  // `Accept: application/x-ndjson` gets the live text-delta + __TOOL__/__THINKING__
  // sentinel stream instead of the bare 202 admission. Registered AFTER the auth
  // gate and BEFORE the agent router, so a 401 short-circuits ahead of it and a 202
  // admission can be upgraded to a stream. Kill switch: ZOE_BRAIN_STREAM=0.
  // See src/streaming.ts for the pinned prod contract. The TurnGuard (A1/A5,
  // src/turn-guard.ts) acts only for a request carrying `x-zoe-abort-on-cancel: 1`;
  // it aborts through Flue's documented in-process handle, `init(agent).abort()`.
  const guard = new TurnGuard((id) => init(Zoe, { id }).abort());
  app.use('/agents/*', turnGuardMiddleware(guard));
  app.use('/agents/*', seamAStreamingMiddleware({ guard }));

  // The agent's HTTP surface: POST /:id (202 admission), GET|HEAD /:id (stream
  // read), POST /:id/abort, GET /:id/attachments/:attachmentId — all relative to
  // this mount, so the deployed `POST /agents/zoe/:id` shape is preserved.
  app.route('/agents/zoe', createAgentRouter(Zoe));

  return app;
}

const app = createApp();
// Top-level await: the Node server imports this module before it listens, so no request is served until the prefetch has
// settled or the bound passed (a failed fetch leaves an empty block and retries soon; never throws).
if (capabilityEnabled()) {   // flag off (default): no wait at all - start-up is exactly as before
  await Promise.race([lastPrefetch, new Promise((r) => setTimeout(r, CAPABILITY_STARTUP_WAIT_MS))]);
}
export default app;
