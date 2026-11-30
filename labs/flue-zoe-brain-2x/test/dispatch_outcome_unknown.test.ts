/**
 * dispatchIntent tells "not sent" from "sent, no answer" (LAB-ONLY, offline; fetch is stubbed).
 *
 * A write whose request timed out AFTER it was sent may have landed. It used to come back as "I couldn't reach the list
 * service", which invites the model to try again, so "add milk" could be added twice. Now:
 *   - connection refused before sending (or nothing sent at all) -> "couldn't reach ... so it did not run";
 *   - a write sent with no answer (timeout, reset socket, unreadable body) -> outcome UNKNOWN: do not try again, the
 *     user should check;
 *   - a read sent with no answer keeps the old "couldn't reach" line (nothing to repeat);
 *   - a real refusal (422 verdict) keeps its own wording;
 *   - any 5xx on a WRITE is UNKNOWN too (the endpoint can answer 500 after the write ran); a read keeps its line;
 *   - set_timer (the one write that does not go through runWrite) gets the same split.
 *
 * Negative controls run while writing this (each made the named test fail, then restored):
 *   - catch reverted to the single "couldn't reach" line -> "a write that timed out after sending ..." fails;
 *   - `requestNotSent` returning false always -> "connection refused before sending ..." fails (said UNKNOWN);
 *   - runWrite passing isWrite=false -> the timeout test fails (reads and writes indistinguishable);
 *   - deleting the `isWrite && res.status >= 500` line -> "a write answered 5xx ..." fails;
 *   - set_timer calling dispatchIntent without isWrite=true -> both set_timer tests fail (the "try the panel" line).
 *
 * Run (Node 22, type-stripping):
 *   node --experimental-strip-types --test test/dispatch_outcome_unknown.test.ts
 */
process.env.ZOE_BRAIN_USER_ID = 'member-ts1';
process.env.ZOE_BRAIN_ALLOW_WRITES = 'true';
process.env.ZOE_DATA_URL = 'http://127.0.0.1:9';

import assert from 'node:assert/strict';
import { test } from 'node:test';

const { zoeTools, requestNotSent } = await import('../src/tools/zoe-tools.ts');

type RunnableTool = {
  name: string;
  run: (ctx: { data: Record<string, unknown>; signal?: AbortSignal }) => Promise<unknown>;
};
const byName = (n: string) => zoeTools.find((t) => t.name === n)! as unknown as RunnableTool;
const addReminder = byName('add_reminder');
const weather = byName('get_weather');
const setTimer = byName('set_timer');

const REMINDER = { title: 'water the ferns', date: 'tomorrow', time: '9am' };

async function withFetch(impl: () => Promise<unknown>, fn: (calls: { n: number }) => Promise<void>): Promise<void> {
  const real = globalThis.fetch;
  const calls = { n: 0 };
  globalThis.fetch = (async () => {
    calls.n += 1;
    return impl();
  }) as unknown as typeof fetch;
  try {
    await fn(calls);
  } finally {
    globalThis.fetch = real;
  }
}

const refused = () => {
  const err = new TypeError('fetch failed');
  (err as { cause?: unknown }).cause = Object.assign(new Error('connect ECONNREFUSED 127.0.0.1:8000'), { code: 'ECONNREFUSED' });
  return Promise.reject(err);
};
const timedOut = () => Promise.reject(new DOMException('The operation was aborted due to timeout', 'TimeoutError'));
const reset = () => {
  const err = new TypeError('fetch failed');
  (err as { cause?: unknown }).cause = Object.assign(new Error('other side closed'), { code: 'UND_ERR_SOCKET' });
  return Promise.reject(err);
};

test('a write that timed out after sending is reported as UNKNOWN: do not try again, tell the user to check', async () => {
  await withFetch(timedOut, async (calls) => {
    const out = (await addReminder.run({ data: REMINDER })) as string;
    assert.equal(calls.n, 1);
    assert.match(out, /couldn't confirm whether that was saved/);
    assert.match(out, /Do not try again; tell the user to check\./);
    assert.doesNotMatch(out, /couldn't reach/);
  });
});

test('a write whose socket dropped after sending is UNKNOWN too', async () => {
  await withFetch(reset, async () => {
    assert.match((await addReminder.run({ data: REMINDER })) as string, /Do not try again/);
  });
});

test('a write whose 200 body could not be read is UNKNOWN (it probably landed)', async () => {
  await withFetch(async () => ({ ok: true, status: 200, json: async () => { throw new SyntaxError('bad json'); } }), async () => {
    assert.match((await addReminder.run({ data: REMINDER })) as string, /couldn't confirm whether that was saved/);
  });
});

test('connection refused before sending says it did not run', async () => {
  await withFetch(refused, async () => {
    const out = (await addReminder.run({ data: REMINDER })) as string;
    assert.match(out, /couldn't reach the reminder service right now, so it did not run\./);
    assert.doesNotMatch(out, /Do not try again/);
  });
});

test('a read that timed out keeps the plain "couldn\'t reach" line (nothing to repeat)', async () => {
  await withFetch(timedOut, async () => {
    const out = (await weather.run({ data: {} })) as string;
    assert.doesNotMatch(out, /Do not try again|whether that was saved/);
  });
});

test('a real refusal (422 verdict) keeps its own wording', async () => {
  await withFetch(async () => ({ ok: false, status: 422, json: async () => ({ detail: "due_time '9am' is not a clock time" }) }), async () => {
    const out = (await addReminder.run({ data: REMINDER })) as string;
    assert.match(out, /did not accept that, so nothing was saved/);
    assert.doesNotMatch(out, /Do not try again/);
  });
});

test('requestNotSent reads the socket code on the error or its cause, and nothing else', () => {
  assert.equal(requestNotSent(Object.assign(new Error('x'), { code: 'ENOTFOUND' })), true);
  assert.equal(requestNotSent({ cause: { code: 'ECONNREFUSED' } }), true);
  assert.equal(requestNotSent({ cause: { code: 'ECONNRESET' } }), false);
  assert.equal(requestNotSent(new DOMException('t', 'TimeoutError')), false);
  assert.equal(requestNotSent(undefined), false);
});

test('a write answered 5xx is UNKNOWN (it may have run); a 4xx refusal and a read 5xx keep their lines', async () => {
  for (const status of [500, 502, 503]) {
    await withFetch(async () => ({ ok: false, status, json: async () => ({ detail: 'intent execution failed' }) }), async () => {
      const out = (await addReminder.run({ data: REMINDER })) as string;
      assert.match(out, /couldn't confirm whether that was saved by the reminder service\. Do not try again/);
    });
  }
  await withFetch(async () => ({ ok: false, status: 403, json: async () => ({}) }), async () => {
    assert.match((await addReminder.run({ data: REMINDER })) as string, /couldn't reach the reminder service right now \(it returned 403\)/);
  });
  await withFetch(async () => ({ ok: false, status: 500, json: async () => ({}) }), async () => {
    const out = (await weather.run({ data: {} })) as string;
    assert.doesNotMatch(out, /Do not try again/);
  });
});

test('set_timer: a timeout or a 500 after sending is UNKNOWN, never "try the panel" (no second timer)', async () => {
  for (const impl of [timedOut, async () => ({ ok: false, status: 500, json: async () => ({}) })]) {
    await withFetch(impl as () => Promise<unknown>, async (calls) => {
      const out = (await setTimer.run({ data: { minutes: 10, label: 'eggs' } })) as string;
      assert.equal(calls.n, 1);
      assert.match(out, /couldn't confirm whether that was saved by the timer service\. Do not try again; tell the user to check\./);
      assert.doesNotMatch(out, /kitchen panel/);
    });
  }
});

test('set_timer: refused before sending keeps the honest "did not start" line', async () => {
  await withFetch(refused, async () => {
    assert.match((await setTimer.run({ data: { minutes: 10 } })) as string, /can't reliably start a real timer/);
  });
});

// Control: revert the `if (isWrite) return outcomeUnknown(service)` line in the `data.ok !== true` branch -> these three fail.
test('a write SENT and answered 200 without ok:true is UNKNOWN: do not try again (generic tool and set_timer)', async () => {
  for (const body of [{}, { ok: false }, { ok: 'yes' }, { intent: 'x', result: 'Done.' }]) {
    await withFetch(async () => ({ ok: true, status: 200, json: async () => body }), async (calls) => {
      const out = (await addReminder.run({ data: REMINDER })) as string;
      assert.equal(calls.n, 1);
      assert.match(out, /couldn't confirm whether that was saved by the reminder service\. Do not try again; tell the user to check\./);
      const timer = (await setTimer.run({ data: { minutes: 10, label: 'eggs' } })) as string;
      assert.match(timer, /couldn't confirm whether that was saved by the timer service\. Do not try again; tell the user to check\./);
      assert.doesNotMatch(timer, /kitchen panel|reminder instead/);
    });
  }
});

// Control: make a read use outcomeUnknown too -> this fails.
test('a read answered 200 without ok:true keeps the plain non-confirming line', async () => {
  await withFetch(async () => ({ ok: true, status: 200, json: async () => ({}) }), async () => {
    const out = (await weather.run({ data: {} })) as string;
    assert.doesNotMatch(out, /Do not try again/);
  });
});

// Control: break the explicit-confirmation branch (e.g. treat ok:true as unknown) -> this fails.
test('an explicit ok:true is still a confirmation', async () => {
  await withFetch(async () => ({ ok: true, status: 200, json: async () => ({ ok: true, result: 'Reminder set.' }) }), async () => {
    assert.equal((await addReminder.run({ data: REMINDER })) as string, 'Reminder set.');
  });
});
