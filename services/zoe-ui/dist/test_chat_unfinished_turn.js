#!/usr/bin/env node
/**
 * Node harness: chat.html after the run-replay retirement (2026-11-29).
 *
 * The page used to offer "/resume last operation" (POST /api/chat/runs/{sid}/resume
 * handed back the stored request text and the page SENT IT AGAIN, a replay of
 * whatever that request did) and "/cancel operation" (it only relabelled a row).
 * Both are gone with the openclaw_run_state table. What the page does instead:
 * a reply still streaming when the tab reloads leaves a word-free flag in
 * sessionStorage, and the next load of that tab says the last message may not
 * have finished. Nothing is re-sent.
 *
 * Negative controls run by hand: (a) deleting the `markTurnOpen();` line before
 * the stream fetch fails "the stream marks the turn open before it fetches";
 * (b) making showUnfinishedTurnNotice skip the removeItem fails "the notice shows
 * once"; (c) restoring the '/resume last operation' block fails "no replay".
 *
 * Run: node services/zoe-ui/dist/test_chat_unfinished_turn.js
 */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const html = fs.readFileSync(path.join(__dirname, 'chat.html'), 'utf8');

function stripComments(src) {
    return src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/\/\/.*$/gm, '');
}

let passed = 0;
function check(name, fn) {
    try { fn(); passed++; console.log('  ok  - ' + name); }
    catch (e) { console.error('  FAIL - ' + name + '\n        ' + e.message); process.exitCode = 1; }
}

const block = html.match(/\/\/ UNFINISHED-TURN BEGIN([\s\S]*?)\/\/ UNFINISHED-TURN END/);

function makeStorage() {
    const m = new Map();
    return {
        getItem: (k) => (m.has(k) ? m.get(k) : null),
        setItem: (k, v) => m.set(k, String(v)),
        removeItem: (k) => m.delete(k),
        _map: m,
    };
}

/** One page load: a fresh script context over the tab's (shared) sessionStorage. */
function loadPage(storage) {
    const appended = [];
    const container = {
        appendChild: (el) => appended.push(el),
    };
    const document = {
        getElementById: (id) => (id === 'messagesContainer' ? container : null),
        createElement: () => ({
            className: '', textContent: '', attrs: {},
            setAttribute(k, v) { this.attrs[k] = v; },
        }),
    };
    const ctx = vm.createContext({ document, sessionStorage: storage });
    vm.runInContext(block[1] + '\nthis.api = { markTurnOpen, markTurnClosed, showUnfinishedTurnNotice };', ctx);
    return { api: ctx.api, appended };
}

console.log('chat.html unfinished-turn notice (run replay retired)');

check('the helper block exists', () => assert.ok(block, 'UNFINISHED-TURN markers missing'));

check('every inline <script> block parses', () => {
    const blocks = [...html.matchAll(/<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/gi)]
        .map(m => m[1]).filter(b => b.trim());
    blocks.forEach((b, i) => new vm.Script(b, { filename: `chat.html#inline-${i}` }));
});

check('a reload mid-turn shows the notice on the next load', () => {
    const tab = makeStorage();
    loadPage(tab).api.markTurnOpen();                 // the stream started, then the page went away
    const next = loadPage(tab);
    assert.strictEqual(next.api.showUnfinishedTurnNotice(), true);
    assert.strictEqual(next.appended.length, 1);
    const note = next.appended[0];
    assert.strictEqual(note.className, 'chat-unfinished-notice');
    assert.strictEqual(note.attrs.role, 'status');
    assert.ok(/may not have finished/.test(note.textContent), note.textContent);
});

check('the notice shows once', () => {
    const tab = makeStorage();
    loadPage(tab).api.markTurnOpen();
    loadPage(tab).api.showUnfinishedTurnNotice();
    const third = loadPage(tab);
    assert.strictEqual(third.api.showUnfinishedTurnNotice(), false);
    assert.strictEqual(third.appended.length, 0);
});

check('a finished turn leaves no notice', () => {
    const tab = makeStorage();
    const page = loadPage(tab);
    page.api.markTurnOpen();
    page.api.markTurnClosed();
    const next = loadPage(tab);
    assert.strictEqual(next.api.showUnfinishedTurnNotice(), false);
    assert.strictEqual(next.appended.length, 0);
});

check('the flag holds no words', () => {
    const tab = makeStorage();
    loadPage(tab).api.markTurnOpen();
    assert.deepStrictEqual([...tab._map.values()], ['1']);
});

check('blocked storage never throws', () => {
    const broken = { getItem() { throw new Error('denied'); }, setItem() { throw new Error('denied'); }, removeItem() { throw new Error('denied'); } };
    const page = loadPage(broken);
    page.api.markTurnOpen();
    page.api.markTurnClosed();
    assert.strictEqual(page.api.showUnfinishedTurnNotice(), false);
});

const code = stripComments(html);

check('the stream marks the turn open before it fetches and closes it in finally', () => {
    const fn = code.match(/async function executeGeneralResponse[\s\S]*?\n {8}\}\n/);
    assert.ok(fn, 'executeGeneralResponse must exist');
    const body = fn[0];
    const open = body.indexOf('markTurnOpen();');
    const fetchAt = body.indexOf('fetch(`/api/chat/?stream=true`');
    assert.ok(open > -1 && fetchAt > -1 && open < fetchAt, 'markTurnOpen() must run before the stream fetch');
    assert.ok(/finally \{\s*markTurnClosed\(\);/.test(body), 'finally must clear the flag');
});

check('init shows the notice and a pagehide mid-stream re-marks the turn', () => {
    const fn = code.match(/function init\(\) \{[\s\S]*?\n {8}\}\n/);
    assert.ok(fn, 'init must exist');
    assert.ok(/showUnfinishedTurnNotice\(\);/.test(fn[0]));
    assert.ok(/addEventListener\('pagehide', \(\) => \{ if \(isStreaming\) markTurnOpen\(\); \}\)/.test(fn[0]));
});

check('no replay: the page never calls the retired /api/chat/runs routes', () => {
    assert.ok(!/\/api\/chat\/runs\//.test(code), 'a /api/chat/runs call is back');
    assert.ok(!/resume_prompt/.test(code), 'the page reads a resume_prompt again');
    assert.ok(!/\/resume last operation/.test(code) && !/\/cancel operation/.test(code),
        'the retired slash commands are back');
});

console.log(`\n${passed} checks passed`);
