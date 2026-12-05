/**
 * Bind the built sidecar to LOOPBACK (flag `ZOE_BRAIN_HOST`, default `127.0.0.1`).
 *
 * Flue's generated Node entry (`@flue/vite/dist/bootstrap/node-entry.mjs`) passes only `port` to `startFlueNodeServer`,
 * which then listens on every interface; Flue's server already accepts a `hostname` option. This Vite transform adds
 * `hostname: process.env.ZOE_BRAIN_HOST || '127.0.0.1'` to that one call. Every caller of the brain (zoe-data, the health
 * check, the replay tools) uses 127.0.0.1, and the box has no firewall, so the LAN never needs this port. The token gate
 * (src/auth.ts) still applies on top.
 *
 * Fails the BUILD if the entry no longer has the expected call (a Flue upgrade changed it): never a silent all-interfaces
 * server.
 */
import type { Plugin } from 'vite';

const ENTRY = /@flue\/vite\/dist\/bootstrap\/node-entry\.mjs$/;
const CALL = 'startFlueNodeServer({ port: Number.parseInt(process.env.PORT || "3000", 10) })';
const BOUND = 'startFlueNodeServer({ port: Number.parseInt(process.env.PORT || "3000", 10), '
  + 'hostname: process.env.ZOE_BRAIN_HOST || "127.0.0.1" })';

/** The entry's source with the hostname added; throws when the expected call is missing. */
export function bindHostSource(code: string): string {
  if (!code.includes(CALL)) {
    throw new Error('bind-host: Flue node entry changed shape; the sidecar would listen on every interface. Update bind-host.ts.');
  }
  return code.replace(CALL, BOUND);
}

export function bindHost(): Plugin {
  let bound = false;
  return {
    name: 'zoe-bind-host',
    enforce: 'pre',
    buildStart() {
      bound = false;
    },
    transform(code, id) {
      if (!ENTRY.test(id.split('?')[0])) return null;
      bound = true;
      return { code: bindHostSource(code), map: null };
    },
    // A built server whose entry this plugin never saw (a Flue upgrade moved or renamed it) would listen on every
    // interface again: fail the build instead (review on #2800).
    generateBundle(_options, bundle) {
      const server = Object.keys(bundle).some((f) => /(^|\/)server\.mjs$/.test(f));
      if (server && !bound) {
        this.error('bind-host: the Flue node entry was never transformed; the server would listen on every interface. Update bind-host.ts.');
      }
    },
  };
}
