/**
 * The channel's identity gates, as pure decisions.
 *
 * Ported verbatim in intent from the 1.x beta's src/handler.test.ts (the
 * labs/flue-zoe-telegram/ tree, removed from the repo 2026-09-25), and
 * EXTENDED to the two gates the beta could not test: `/start` (deliberately
 * ungated, so the test pins that it links only on a valid token) and `/new`
 * (identity-gated, and the negative control below is the one that matters — an
 * unlinked stranger must not be able to rotate a session epoch).
 *
 * No grammY, no bot token, no network.
 */
import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  NO_ANSWER_REPLY,
  UNCONFIRMED_REPLY,
  createUnlinkedReplyGate,
  handleIncoming,
  handleNew,
  handleStart,
  startReply,
  unlinkedMessage,
} from '../src/handler.ts';

// ─── handleIncoming: resolve → forward, and unlinked → refuse ────────────────

test('linked sender: forwards the turn AS the resolved user and relays the reply', async () => {
  const asks: Array<{ text: string; session: string; userId: string }> = [];
  const replies: string[] = [];

  await handleIncoming(99999, 42, 'what did I have for lunch?', {
    resolve: async (id) => (id === 99999 ? 'jason' : null),
    ask: async (text, session, userId) => {
      asks.push({ text, session, userId });
      return 'You mentioned a burrito.';
    },
    session: (chatId) => `telegram-${chatId}`,
    reply: async (t) => {
      replies.push(t);
    },
  });

  assert.deepEqual(asks, [
    { text: 'what did I have for lunch?', session: 'telegram-42', userId: 'jason' },
  ]);
  assert.deepEqual(replies, ['You mentioned a burrito.']);
});

test('unlinked sender: refuses with the link instructions incl. their numeric id, never asks the brain', async () => {
  let asked = false;
  const replies: string[] = [];

  await handleIncoming(77777, 42, 'hi', {
    resolve: async () => null, // not linked
    ask: async () => {
      asked = true;
      return 'should not be called';
    },
    session: (chatId) => `telegram-${chatId}`,
    reply: async (t) => {
      replies.push(t);
    },
  });

  assert.equal(asked, false, 'the brain must NOT be asked for an unlinked sender');
  assert.equal(replies.length, 1);
  assert.equal(replies[0], unlinkedMessage(77777));
  assert.match(replies[0]!, /77777/); // includes their numeric id to copy
  assert.match(replies[0]!, /not linked/i);
});

// ─── startReply: /start deep-link outcomes ───────────────────────────────────

test('startReply: successful link is a friendly confirmation', () => {
  assert.match(startReply('jason', true), /Linked/i);
});

test('startReply: invalid/expired token tells them to regenerate', () => {
  const msg = startReply(null, true);
  assert.match(msg, /expired|invalid/i);
  assert.match(msg, /Settings/i);
});

test('startReply: bare /start (no token) is a welcome with instructions', () => {
  const msg = startReply(null, false);
  assert.match(msg, /Settings/i);
  assert.doesNotMatch(msg, /expired/i);
});

// ─── handleStart: linking only ever happens through a valid signed token ─────

test('handleStart: a valid token links and confirms, forwarding the VERIFIED sender id', async () => {
  const consumed: Array<{ token: string; telegramId: number; username?: string }> = [];
  const replies: string[] = [];

  await handleStart(6308082458, ' tok123 ', 'jbert', {
    consume: async (token, telegramId, username) => {
      consumed.push({ token, telegramId, username });
      return 'jason';
    },
    reply: async (t) => {
      replies.push(t);
    },
  });

  // The token is trimmed; the id is the Telegram-verified one, never user input.
  assert.deepEqual(consumed, [{ token: 'tok123', telegramId: 6308082458, username: 'jbert' }]);
  assert.match(replies[0]!, /Linked/i);
});

test('handleStart NEGATIVE CONTROL: a bare /start never calls the token redeemer at all', async () => {
  let consumeCalled = false;
  const replies: string[] = [];

  await handleStart(6308082458, '   ', undefined, {
    consume: async () => {
      consumeCalled = true;
      return 'jason';
    },
    reply: async (t) => {
      replies.push(t);
    },
  });

  assert.equal(consumeCalled, false, 'an empty payload must not reach the redeemer');
  assert.doesNotMatch(replies[0]!, /Linked/i);
});

test('handleStart: a rejected token replies "expired", links nobody', async () => {
  const replies: string[] = [];
  await handleStart(1, 'bad', undefined, {
    consume: async () => null,
    reply: async (t) => {
      replies.push(t);
    },
  });
  assert.match(replies[0]!, /expired|invalid/i);
});

test('handleStart: a redeemer failure is answered generically, not with a stack trace', async () => {
  const replies: string[] = [];
  await handleStart(1, 'tok', undefined, {
    consume: async () => {
      throw new Error('zoe-data exploded: secret-looking detail');
    },
    reply: async (t) => {
      replies.push(t);
    },
  });
  assert.match(replies[0]!, /went wrong/i);
  assert.doesNotMatch(replies[0]!, /secret-looking/);
});

// ─── handleNew: the /new session-epoch gate ─────────────────────────────────

test('handleNew: a linked sender rotates the epoch for THEIR chat', async () => {
  const bumped: number[] = [];
  const replies: string[] = [];

  await handleNew(99999, 42, {
    resolve: async () => 'jason',
    bump: (chatId) => {
      bumped.push(chatId);
    },
    reply: async (t) => {
      replies.push(t);
    },
  });

  assert.deepEqual(bumped, [42]);
  assert.match(replies[0]!, /fresh conversation/i);
});

test('handleNew NEGATIVE CONTROL: an unlinked stranger cannot rotate a session epoch', async () => {
  let bumped = false;
  const replies: string[] = [];

  await handleNew(77777, 42, {
    resolve: async () => null,
    bump: () => {
      bumped = true;
    },
    reply: async (t) => {
      replies.push(t);
    },
  });

  assert.equal(bumped, false, 'an unlinked sender must NOT reach bumpSession');
  assert.match(replies[0]!, /link your Zoe account/i);
});

test('handleNew: a resolver failure does not rotate the epoch either (fail closed)', async () => {
  let bumped = false;
  const replies: string[] = [];

  await handleNew(77777, 42, {
    resolve: async () => {
      throw new Error('resolver down');
    },
    bump: () => {
      bumped = true;
    },
    reply: async (t) => {
      replies.push(t);
    },
  });

  assert.equal(bumped, false, 'a resolver error must fail closed, not open');
  assert.match(replies[0]!, /went wrong/i);
});

// ─── strangers: one linking reply per sender per day ─────────────────────────

/**
 * NEGATIVE CONTROL run: with the `unlinkedOnce` check removed from handleIncoming the
 * second and third messages each got the linking reply (3 replies, not 1) and this failed.
 */
test('an unlinked sender gets the linking reply once per 24 h, stamped BEFORE the send', async () => {
  let clock = 1_000_000;
  const gate = createUnlinkedReplyGate(24 * 60 * 60 * 1000, () => clock);
  const replies: Array<[number, string]> = [];
  let failNext = true;
  const deps = (from: number) => ({
    resolve: async () => null,
    ask: async () => assert.fail('the brain must not be asked for a stranger'),
    session: (chatId: number) => `telegram-${chatId}`,
    reply: async (t: string) => {
      if (failNext) {
        failNext = false;
        throw new Error('send failed'); // the first send fails: the stamp must already be down
      }
      replies.push([from, t]);
    },
    unlinkedOnce: gate,
  });

  await assert.rejects(handleIncoming(55501, 55501, 'hi', deps(55501)));
  await handleIncoming(55501, 55501, 'hello?', deps(55501));
  await handleIncoming(55501, 55501, 'anyone?', deps(55501));
  assert.deepEqual(replies, [], 'a failed send must not become a reply on every later message');

  await handleIncoming(55502, 55502, 'hi', deps(55502)); // another stranger is counted on their own
  clock += 24 * 60 * 60 * 1000; // a day later the first one may be told again
  await handleIncoming(55501, 55501, 'hi again', deps(55501));
  assert.deepEqual(replies, [[55502, unlinkedMessage(55502)], [55501, unlinkedMessage(55501)]]);
});

test('the stranger gate stays bounded: past the cap the oldest stamp is dropped', () => {
  const gate = createUnlinkedReplyGate(1000, () => 0, 2);
  assert.equal(gate(1), true);
  assert.equal(gate(2), true);
  assert.equal(gate(3), true); // evicts 1
  assert.equal(gate(2), false);
  assert.equal(gate(1), true);
});

// ─── a brain failure gets one fixed sentence, never silence ──────────────────

/**
 * NEGATIVE CONTROL run: with handleIncoming calling deps.ask directly (no askOrExplain)
 * the error escaped to app.ts and the person got nothing (replies = []), and this failed.
 */
test('a brain error or timeout gets ONE fixed sentence; "could not confirm" unless the request never left', async () => {
  const cases: Array<[unknown, string]> = [
    [Object.assign(new TypeError('fetch failed'), { cause: { code: 'ECONNREFUSED' } }), NO_ANSWER_REPLY],
    [new DOMException('The operation was aborted due to timeout', 'TimeoutError'), UNCONFIRMED_REPLY],
    [Object.assign(new TypeError('fetch failed'), { cause: { code: 'ECONNRESET' } }), UNCONFIRMED_REPLY],
    [new Error('brain 500 boom'), UNCONFIRMED_REPLY],
  ];
  for (const [err, expected] of cases) {
    const replies: string[] = [];
    await handleIncoming(99999, 42, 'add milk to the list', {
      resolve: async () => 'member-a',
      ask: async () => {
        throw err;
      },
      session: (chatId) => `telegram-${chatId}`,
      reply: async (t) => void replies.push(t),
    });
    assert.deepEqual(replies, [expected], String(err));
  }
  assert.match(UNCONFIRMED_REPLY, /couldn't confirm/);
});
