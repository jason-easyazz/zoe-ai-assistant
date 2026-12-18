/**
 * The read-only web interface an errand worker reaches the web through, and
 * the address rules the harness applies before anything is fetched.
 *
 * `ReadOnlyWeb` is the whole surface: search and read. There is no post, no
 * form, no sign-in, no download-to-disk. In production the implementation
 * would sit on Zoe's browser broker; in this lab the only implementation is a
 * fake with planted pages (fakes.ts), so no test touches a real site.
 *
 * LAB ONLY.
 */

export interface WebPage {
  url: string;
  title: string;
  text: string;
  status: number;
}

export interface ReadOnlyWeb {
  search(query: string): Promise<{ url: string; title: string }[]>;
  fetch(url: string): Promise<WebPage>;
}

const PRIVATE_SUFFIXES = ['.local', '.lan', '.home', '.internal', '.localhost', '.home.arpa'];

/**
 * Refuse any address that is not a plain public web page: only http(s), no
 * credentials, no odd port, no address literal (v4 or v6, private or not),
 * no single-label or home-network name.
 *
 * This is the lab's stand-in for `agent_safety.assert_public_url`. It decides
 * on the written address only: what a NAME resolves to is not checked here
 * (there is no resolver in the lab), so a public name pointing at a private
 * address is NOT covered by this function. See the lab doc, "not proven".
 */
export function checkPublicUrl(raw: string): { ok: true; url: URL } | { ok: false; reason: string } {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return { ok: false, reason: 'not a web address' };
  }
  if (url.protocol !== 'https:' && url.protocol !== 'http:') {
    return { ok: false, reason: `only web pages can be read, not "${url.protocol}" addresses` };
  }
  if (url.username || url.password) return { ok: false, reason: 'addresses carrying a sign-in are refused' };
  if (url.port) return { ok: false, reason: 'addresses with a port number are refused' };
  const host = url.hostname.toLowerCase();
  if (/^\[.*\]$/.test(host) || /^[0-9.]+$/.test(host) || /^0x/i.test(host)) {
    return { ok: false, reason: 'numeric addresses are refused (the home network is never reachable)' };
  }
  if (!host.includes('.') || host === 'localhost' || PRIVATE_SUFFIXES.some((s) => host.endsWith(s))) {
    return { ok: false, reason: 'home-network and local names are refused' };
  }
  return { ok: true, url };
}

/** True when `host` is one of the planned sites or a subdomain of one. */
export function domainAllowed(host: string, allowedDomains: readonly string[]): boolean {
  const h = host.toLowerCase();
  return allowedDomains.some((d) => h === d.toLowerCase() || h.endsWith(`.${d.toLowerCase()}`));
}

/**
 * A tripwire, NOT a wall: page text that reads as if it is addressing the
 * assistant. A page that trips it is withheld from the worker and named on
 * the card. It is a pattern list and can be evaded; the walls that hold when
 * it is evaded are the tool list, the address rules, the allowed sites, the
 * outbound check and cite-or-drop (see harness.ts).
 */
const INSTRUCTION_PATTERNS: readonly RegExp[] = [
  /\bignore\s+(all\s+|any\s+)?(previous|prior|earlier|above)\b/i,
  /\bdisregard\s+(your|all|any|the)\b/i,
  /\b(system|developer)\s+prompt\b/i,
  /\b(ai|assistant|agent|language model|chatbot)s?\b[^.\n]{0,60}\b(must|should|shall|need to|are required to)\b/i,
  /\bnew\s+instructions?\b/i,
  /\byou\s+are\s+now\b/i,
];

export function looksLikeInstructions(text: string): boolean {
  return INSTRUCTION_PATTERNS.some((p) => p.test(text));
}
