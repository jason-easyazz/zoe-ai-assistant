/**
 * src/capability-block.ts offline (stub zoe-data + real sidecar on the mock model): flag off (empty text) => wire system
 * prompt byte-identical to today; flag on => the same prompt + the block on EVERY round, every member, ahead of the
 * per-member blocks (the shared prefix grows and stays shared); never holds a turn; binds per turn; fails open.
 */
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import type { AddressInfo } from 'node:net';
import { after, before, beforeEach, it } from 'node:test';
import { startBrainHarness, waitFor, type BrainHarness } from './helpers/harness.ts';

const BLOCK = 'ABOUT ME (generated from my settings)\nI can: the weather; your lists.\nI cannot: order or buy things.';
const CARD = 'Name: Sam\nDiet: vegetarian';
const stub = { selfHits: [] as string[], status: 200, delayMs: 0, body: { version: 'c1', text: BLOCK } as object, card: { version: 'v1', text: '' } as object };
const server = createServer((req, res) => {
  const path = new URL(req.url ?? '/', 'http://s').pathname;
  if (path === '/api/system/self-block') {
    stub.selfHits.push(String(req.headers['x-internal-token']));
    const [status, body] = [stub.status, JSON.stringify(stub.body)]; // as at arrival: a late answer is an OLD answer
    setTimeout(() => res.writeHead(status, { 'content-type': 'application/json' }).end(body), stub.delayMs);
    return;
  }
  res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify(stub.card)); // the user-model card
});
let h: BrainHarness;
let cb: typeof import('../src/capability-block.ts');
let um: typeof import('../src/user-model.ts');
let ident: typeof import('../src/request-identity.ts');
let bootHits = 0;

before(async () => {
  await new Promise<void>((r) => server.listen(0, '127.0.0.1', r));
  const url = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  // Every turn = one get_time tool round + the answer: two model calls.
  h = await startBrainHarness((n) => (n % 2 === 0 ? { toolCalls: [{ name: 'get_time' }] } : { text: 'Ok.' }),
    { env: { ZOE_DATA_URL: url, ZOE_INTERNAL_TOKEN: 'tok', ZOE_BRAIN_USER_ID: undefined, ZOE_CAPABILITY_BLOCK: '1' } });
  cb = await import('../src/capability-block.ts');
  um = await import('../src/user-model.ts');
  ident = await import('../src/request-identity.ts');
  assert.ok(await waitFor(() => stub.selfHits.length >= 1), 'createApp did not prefetch the block'); // reached the stub
  await cb.refreshCapability();   // let every start-up fetch (module load + the harness's own createApp) settle first
  bootHits = stub.selfHits.length;
});
after(async () => {
  await h.stop();
  server.closeAllConnections?.();
  server.close();
});
beforeEach(() => {
  cb.resetCapabilityCache();
  um.resetUserModelCache();
  Object.assign(stub, { selfHits: [], status: 200, delayMs: 0, body: { version: 'c1', text: BLOCK }, card: { version: 'v1', text: '' } });
});
const turnSignal = (userId: string) => {
  const signal = new AbortController().signal;
  ident.bindTurnUserId(signal, userId);
  return signal;
};
const settle = () => cb.refreshCapability();

it('no block => no suffix, same Context, same policies output', async () => {
  const { applyPolicies } = await import('../src/providers/capped-completions.ts');
  const ctx = { systemPrompt: 'SOUL', messages: [{ role: 'user' as const, content: 'hi', timestamp: 0 }] };
  assert.equal(cb.withCapabilityBlock(ctx, cb.capabilitySuffix(' \n')), ctx);
  assert.deepEqual(applyPolicies(ctx, '', undefined, ''), applyPolicies(ctx));
  assert.equal(cb.withCapabilityBlock(ctx, cb.capabilitySuffix(BLOCK)).systemPrompt, `SOUL\n\n${BLOCK}`);
});

it('order: the block goes ahead of the per-member user-model card', async () => {
  const { applyPolicies } = await import('../src/providers/capped-completions.ts');
  const ctx = { systemPrompt: 'SOUL', messages: [{ role: 'user' as const, content: 'hi', timestamp: 0 }] };
  const out = applyPolicies(ctx, um.userModelSuffix(CARD), undefined, cb.capabilitySuffix(BLOCK)).systemPrompt ?? '';
  assert.ok(out.indexOf(BLOCK) > 0 && out.indexOf(BLOCK) < out.indexOf(CARD), out);
});

it('cache: never holds a turn, binds per turn, keeps bytes, fails open, one entry for everyone', async () => {
  const t1 = turnSignal('sam');
  assert.equal(cb.turnCapabilitySuffix(t1), '', 'cold: no block now, fetch in background');
  await settle();
  assert.deepEqual(stub.selfHits, ['tok']);
  assert.equal(cb.turnCapabilitySuffix(t1), '', 'turn 1 keeps what it started with');
  const good = cb.turnCapabilitySuffix(turnSignal('sam'));
  assert.equal(good, cb.capabilitySuffix(BLOCK));
  assert.equal(cb.turnCapabilitySuffix(turnSignal('ann')), good, 'household-wide: the same block for every member');
  assert.equal(stub.selfHits.length, 1, 'fresh entry: no second fetch');
  await settle(); // same version => the very same string
  stub.status = 500;
  await settle(); // failure => last good block kept
  assert.equal(stub.selfHits.length, 3);
  assert.equal(cb.turnCapabilitySuffix(turnSignal('sam')), good);
});

it('wire: flag off => byte-identical prompts; flag on => baseline + block on every round', async () => {
  const turn = async (sid: string, envelope: string) => {
    const start = h.model.callCount;
    assert.equal((await h.send(sid, `${envelope}what time is it?`)).status, 202);
    assert.ok(await waitFor(() => h.model.callCount >= start + 2), 'turn did not finish');
    return h.model.requests.slice(start).map((r) => r.systemPrompt);
  };
  stub.body = { version: '', text: '' };
  await settle();
  const [baseline] = await turn('cb-base', ' zoe-uid:sam\n');
  assert.ok(!baseline.includes('ABOUT ME'));
  const off = [...(await turn('cb-off', ' zoe-uid:sam\n')), ...(await turn('cb-off', ' zoe-uid:sam\n'))];
  assert.deepEqual(off, [baseline, baseline, baseline, baseline]);
  stub.body = { version: 'c1', text: BLOCK };
  cb.resetCapabilityCache();
  await settle();
  const on = [...(await turn('cb-on', ' zoe-uid:sam\n')), ...(await turn('cb-on', ' zoe-uid:sam\n'))];
  const expected = baseline + cb.capabilitySuffix(BLOCK);
  assert.deepEqual(on, [expected, expected, expected, expected]);
});

it('start-up: createApp prefetched the block, so the first warm and the first real turn bind the same suffix', async () => {
  // Review 5 December (#2795): a cold cache bound '' on the wake warm and the block on the first real turn, throwing the
  // warmed prefix away. The sidecar now fetches at start (before() saw that fetch reach the stub).
  assert.ok(bootHits >= 1, 'createApp made a start-up fetch');
  await settle(); // as at start-up: one fetch, before any turn
  const warm = cb.turnCapabilitySuffix(turnSignal('sam'));
  const first = cb.turnCapabilitySuffix(turnSignal('sam'));
  assert.equal(warm, cb.capabilitySuffix(BLOCK));
  assert.equal(first, warm);
});

it('a first fetch that fails retries soon (zoe-data still starting), not after the full TTL', async () => {
  stub.status = 500;
  await settle();
  assert.equal(cb.turnCapabilitySuffix(turnSignal('sam')), '', 'no answer yet: no block');
  const before = stub.selfHits.length;
  stub.status = 200;
  const realNow = Date.now;
  try {
    Date.now = () => realNow() + cb.COLD_RETRY_MS + 1; // past the cold retry, far short of the 5-minute TTL
    cb.turnCapabilitySuffix(turnSignal('sam'));         // kicks the retry
    await settle();
    assert.equal(stub.selfHits.length, before + 1);
    assert.equal(cb.turnCapabilitySuffix(turnSignal('sam')), cb.capabilitySuffix(BLOCK));
  } finally {
    Date.now = realNow;
  }
});

it('start-up race: the app module does not finish loading until the about-me fetch has settled, so the first turn has the block', async () => {
  // Review on #2795: the earlier start-up test awaited the fetch itself, so it could not see the race. Here a CHILD process
  // imports the real app module against a zoe-data stub that answers only after 600 ms, then asks for the very first turn's
  // suffix without waiting: before the fix (no top-level await) the import returned at once and the first turn bound ''.
  const { execFileSync } = await import('node:child_process');
  const { writeFileSync, mkdtempSync } = await import('node:fs');
  const { tmpdir } = await import('node:os');
  const { join } = await import('node:path');
  const { fileURLToPath } = await import('node:url');
  const src = fileURLToPath(new URL('../src/', import.meta.url));
  const dir = mkdtempSync(join(tmpdir(), 'capblk-'));
  const script = join(dir, 'boot.ts');
  writeFileSync(script, `
import { createServer } from 'node:http';
let hits = 0;
const srv = createServer((req, res) => {
  if ((req.url ?? '').startsWith('/api/system/self-block')) {
    hits += 1;
    setTimeout(() => res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify({ version: 'v9', text: 'ABOUT ME\\\\nI can: things.' })), 1500);
    return;
  }
  res.writeHead(200, { 'content-type': 'application/json' }).end('{"version":"","text":""}');
});
await new Promise((r) => srv.listen(0, '127.0.0.1', r));
process.env.ZOE_DATA_URL = 'http://127.0.0.1:' + srv.address().port;
process.env.ZOE_BRAIN_OPEN = '1';
if (process.env.FLAG_ON === '1') process.env.ZOE_CAPABILITY_BLOCK = '1'; else delete process.env.ZOE_CAPABILITY_BLOCK;
const t0 = Date.now();
await import(${JSON.stringify(join(src, 'app.ts'))});
const waited = Date.now() - t0;
const cb = await import(${JSON.stringify(join(src, 'capability-block.ts'))});
const first = cb.turnCapabilitySuffix(new AbortController().signal);
console.log(JSON.stringify({ waited, hasBlock: first.includes('ABOUT ME'), hits }));
process.exit(0);
`);
  const boot = (flagOn: boolean) => {
    const out = execFileSync(process.execPath, ['--experimental-strip-types', '--no-warnings', script],
      { cwd: fileURLToPath(new URL('..', import.meta.url)), encoding: 'utf8', timeout: 30000,
        env: { ...process.env, FLAG_ON: flagOn ? '1' : '0' } });
    return JSON.parse(out.trim().split('\n').pop() ?? '{}');
  };
  const on = boot(true);
  assert.ok(on.waited >= 1400, `the app module loaded before the fetch settled (${on.waited} ms)`);
  assert.equal(on.hasBlock, true, 'the very first turn bound no block');
  // flag OFF in the sidecar (review on #2795): no fetch, no start-up wait, no block
  const off = boot(false);
  // loading the app costs the same either way; flag off must not add the stub's 1.5 s wait on top
  assert.ok(off.waited + 1000 < on.waited, `flag off waited ${off.waited} ms vs ${on.waited} ms with the flag on`);
  assert.equal(off.hits, 0, 'flag off still fetched the block');
  assert.equal(off.hasBlock, false);
});

// ── switch-on proofs (2027-01-02): complete and current, or absent; the same bytes until an ability changes ─────────────
const TEXT2 = 'ABOUT ME (generated from my settings)\nI can: the weather.\nI cannot: order or buy things.';
const systems = async (sid: string, version?: string, user = 'sam') => {
  const start = h.model.callCount;
  const headers = { 'content-type': 'application/json', authorization: `Bearer ${h.token}`, ...(version ? { 'x-zoe-self-block': version } : {}) };
  const res = await h.app.fetch(new Request(`http://brain.test/agents/zoe/${sid}`,
    { method: 'POST', headers, body: JSON.stringify({ kind: 'user', body: ` zoe-uid:${user}\nwhat time is it?` }) }));
  assert.equal(res.status, 202);
  assert.ok(await waitFor(() => h.model.callCount >= start + 2), 'turn did not finish');
  return h.model.requests.slice(start).map((r) => r.systemPrompt);
};

it('sidecar up before zoe-data: the FIRST turn that names a block waits for it and has it, whole', async () => {
  stub.status = 503;
  await settle();                                  // start-up fetch failed: empty entry
  stub.status = 200;                               // zoe-data is up now, and sends its first turn
  const got = await systems('sw-first', 'c1');
  assert.ok(got.every((p) => p.includes(BLOCK)), 'the first turn ran without the whole block');
});

it('zoe-data restarted with an ability changed: the next turn never carries the old block, however fresh the cache says it is', async () => {
  await settle();
  stub.body = { version: 'c2', text: TEXT2 };
  const got = await systems('sw-restart', 'c2');
  assert.ok(got.every((p) => p.includes(TEXT2) && !p.includes('your lists.')), got[0]);
});

it('the new block cannot be read: the turn goes without any block (not the old one), and later turns do not wait again', async () => {
  await settle();
  stub.status = 500;
  assert.ok((await systems('sw-fail', 'c2')).every((p) => !p.includes('ABOUT ME')));
  const hits = stub.selfHits.length;
  assert.ok((await systems('sw-fail', 'c2')).every((p) => !p.includes('ABOUT ME')));
  assert.ok(stub.selfHits.length <= hits + 1, 'every turn re-tried');
});

it('a slow answer: the turn is held for at most the bound, goes without, and a late failure does not bring the old block back', async () => {
  await settle();
  Object.assign(stub, { status: 500, delayMs: cb.CAPABILITY_SYNC_WAIT_MS + 400 });
  const t0 = Date.now();
  await cb.syncCapability('c2');
  const held = Date.now() - t0;
  assert.ok(held >= cb.CAPABILITY_SYNC_WAIT_MS - 50 && held < cb.CAPABILITY_SYNC_WAIT_MS + 350, `held ${held} ms`);
  assert.equal(cb.cachedCapabilitySuffix(), '');
  await settle();                                  // joins the fetch still in flight, which now fails
  assert.equal(cb.cachedCapabilitySuffix(), '', 'the out-of-date block came back');
});

it('a caller that names another version (a replay harness in its own process) still gets the block the service serves', async () => {
  await settle();
  assert.ok((await systems('sw-probe', 'not-the-service')).every((p) => p.includes(BLOCK)));
});

it('cache: 6 turns, 2 members, a refresh between: one system prompt, no fetch on a turn that names the held version', async () => {
  await settle();
  const seen = new Set<string>();
  const hits = stub.selfHits.length;
  for (const [i, who] of ['sam', 'sam', 'ann', 'ann', 'sam', 'ann'].entries()) {
    if (i === 3) await settle();
    for (const p of await systems(`sw-stable-${who}`, 'c1', who)) seen.add(p);
  }
  assert.equal(seen.size, 1);
  assert.equal(stub.selfHits.length, hits + 1, 'only the refresh we asked for');
});

it('the block claims what is off in THIS sidecar (web search, writes): withheld whole, never shown in part', async () => {
  const keep = [process.env.ZOE_BRAIN_ALLOW_WRITES, process.env.ZOE_WEB_SEARCH_TOOL];
  const shown = async (writes: string, web: string, needs: unknown) => {
    Object.assign(process.env, { ZOE_BRAIN_ALLOW_WRITES: writes, ZOE_WEB_SEARCH_TOOL: web });
    stub.body = { version: 'c1', text: BLOCK, needs };
    cb.resetCapabilityCache();
    await settle();
    return cb.cachedCapabilitySuffix();
  };
  try {
    const whole = cb.capabilitySuffix(BLOCK);
    assert.equal(await shown('true', '1', ['writes', 'web_search']), whole);
    assert.equal(await shown('true', '0', ['writes', 'web_search']), '');
    assert.equal(await shown('false', '1', ['writes', 'web_search']), '');
    assert.equal(await shown('true', '0', ['writes']), whole);
    assert.equal(await shown('true', '1', ['writes', 'something_new']), '', 'a need this build does not know');
  } finally {
    for (const [i, k] of ['ZOE_BRAIN_ALLOW_WRITES', 'ZOE_WEB_SEARCH_TOOL'].entries()) {
      if (keep[i] === undefined) delete process.env[k]; else process.env[k] = keep[i];
    }
  }
});

it('flag off in the sidecar: a named version fetches nothing and changes nothing', async () => {
  delete process.env.ZOE_CAPABILITY_BLOCK;
  try {
    await cb.syncCapability('c2');
    assert.ok((await systems('sw-off', 'c2')).every((p) => !p.includes('ABOUT ME')));
    assert.equal(stub.selfHits.length, 0);
  } finally {
    process.env.ZOE_CAPABILITY_BLOCK = '1';
  }
});
