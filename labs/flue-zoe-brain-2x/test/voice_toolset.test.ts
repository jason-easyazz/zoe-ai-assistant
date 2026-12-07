/**
 * ZOE_BRAIN_VOICE_TOOLSET (default OFF): the common voice tool groups are always disclosed in a fixed order, so the wake warm,
 * the prefix keeper and a first turn for any of those domains render the SAME tool block (brain prompt-cache work 2026-12-05).
 *
 * Run (Node 22, type-stripping): node --experimental-strip-types --test test/voice_toolset.test.ts
 */
import assert from 'node:assert/strict';
import { test } from 'node:test';
import type { Message } from '@earendil-works/pi-ai';

const { groupActivationOrder, VOICE_FIXED_GROUPS } = await import('../src/tools/tool-groups.ts');

const user = (text: string): Message => ({ role: 'user', content: text, timestamp: 0 }) as Message;
const WARM = 'Reply with the single word: ready.';   // zoe_flue_client._KV_WARM_MESSAGE
const FIRST_TURNS = [
  'set a timer for ten minutes',
  'add milk to the shopping list',
  'remind me to call the plumber at five',
  'turn off the kitchen lights',
  'play some jazz',
];

function withFlag<T>(value: string | undefined, fn: () => T): T {
  const prev = process.env.ZOE_BRAIN_VOICE_TOOLSET;
  if (value === undefined) delete process.env.ZOE_BRAIN_VOICE_TOOLSET;
  else process.env.ZOE_BRAIN_VOICE_TOOLSET = value;
  try {
    return fn();
  } finally {
    if (prev === undefined) delete process.env.ZOE_BRAIN_VOICE_TOOLSET;
    else process.env.ZOE_BRAIN_VOICE_TOOLSET = prev;
  }
}

test('flag on: the warm and a first turn for every common voice domain render the same tool groups, in the same order', () => {
  withFlag('true', () => {
    const warm = groupActivationOrder([user(WARM)]);
    assert.deepEqual(warm, [...VOICE_FIXED_GROUPS]);
    for (const text of FIRST_TURNS) assert.deepEqual(groupActivationOrder([user(text)]), warm, text);
  });
});

test('flag on: a rarer group still APPENDS after the fixed set (the block stays append-only)', () => {
  withFlag('true', () => {
    const order = groupActivationOrder([user('what is the weather tomorrow?')]);
    assert.deepEqual(order, [...VOICE_FIXED_GROUPS, 'weather']);
  });
});

test('control, flag off: the warm renders the core only and a timer first turn adds a group (the miss the flag removes)', () => {
  withFlag(undefined, () => {
    assert.deepEqual(groupActivationOrder([user(WARM)]), []);
    assert.deepEqual(groupActivationOrder([user(FIRST_TURNS[0])]), ['timers']);
  });
});
