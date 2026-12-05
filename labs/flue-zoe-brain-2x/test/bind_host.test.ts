/**
 * bind-host.ts: the built sidecar listens on loopback (ZOE_BRAIN_HOST, default 127.0.0.1), not every interface.
 * Checked against the REAL Flue node entry shipped in node_modules, so a Flue upgrade that changes it fails here.
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { it } from 'node:test';
import { bindHostSource, bindHost } from '../bind-host.ts';

const entryPath = fileURLToPath(new URL('../node_modules/@flue/vite/dist/bootstrap/node-entry.mjs', import.meta.url));
const entry = readFileSync(entryPath, 'utf8');

it('adds a loopback hostname to the real Flue node entry', () => {
  const out = bindHostSource(entry);
  assert.match(out, /hostname: process\.env\.ZOE_BRAIN_HOST \|\| "127\.0\.0\.1"/);
  assert.equal(out.split('startFlueNodeServer(').length, entry.split('startFlueNodeServer(').length, 'one call changed, nothing added');
});

it('fails loudly when the entry changes shape', () => {
  assert.throws(() => bindHostSource('await startFlueNodeServer({ port: 1 })'), /changed shape/);
});

it('the plugin transforms only the Flue node entry', () => {
  const t = bindHost().transform as (code: string, id: string) => { code: string } | null;
  assert.equal(t('x', '/a/src/app.ts'), null);
  assert.match(t(entry, entryPath)!.code, /ZOE_BRAIN_HOST/);
});

it("Flue's node server honours the hostname option", () => {
  // the real startFlueNodeServer honours `hostname` (node-server.mjs: `...options.hostname ? { hostname } : {}`)
  const server = readFileSync(entryPath.replace('node-entry.mjs', 'node-server.mjs'), 'utf8');
  assert.match(server, /options\.hostname \? \{ hostname: options\.hostname \}/);
});
