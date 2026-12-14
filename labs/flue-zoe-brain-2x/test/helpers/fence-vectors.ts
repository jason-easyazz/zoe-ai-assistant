/**
 * Shared vectors for the untrusted-content fence (test/fixtures/untrusted-fence-vectors.json)
 * and the by-class look-alike generator both TypeScript copies are tested with. zoe-data's
 * Python copy reads the same file (tests/unit/test_untrusted_fence_markers.py).
 *
 * Look-alikes are never listed: `lookalikesByTarget` derives them from the runtime's own
 * Unicode tables (every code point whose NFKC form is exactly one fold target), and
 * `lookalikeVariants` rewrites a seed with them so every derived look-alike is used.
 */
import { readFileSync } from 'node:fs';

export type FenceVectors = {
  fold_targets: string;
  fold_samples: { in: string; out: string }[];
  hostile_seeds: { in: string; neutralised: string }[];
  ordinary_text: string[];
  detection: { text: string; source: string | null }[];
};

export function loadFenceVectors(): FenceVectors {
  return JSON.parse(
    readFileSync(new URL('../fixtures/untrusted-fence-vectors.json', import.meta.url), 'utf8'),
  ) as FenceVectors;
}

/** Every non-ASCII code point (BMP + SMP) whose NFKC form is exactly one of `targets`. */
export function lookalikesByTarget(targets: string): Map<string, string[]> {
  const wanted = new Set(targets);
  const out = new Map<string, string[]>();
  for (let cp = 0x80; cp <= 0x1ffff; cp++) {
    if (cp >= 0xd800 && cp <= 0xdfff) continue;
    const ch = String.fromCodePoint(cp);
    const f = ch.normalize('NFKC');
    if (f !== ch && wanted.has(f)) {
      const list = out.get(f) ?? [];
      list.push(ch);
      out.set(f, list);
    }
  }
  return out;
}

/** Rewrites of `seed` in which every foldable character is replaced by its look-alikes in turn. */
export function lookalikeVariants(seed: string, table: Map<string, string[]>): string[] {
  const chars = [...seed];
  const rounds = Math.max(0, ...chars.map((c) => table.get(c)?.length ?? 0));
  const variants: string[] = [];
  for (let k = 0; k < rounds; k++) {
    variants.push(chars.map((c) => {
      const alts = table.get(c);
      return alts ? alts[k % alts.length] : c;
    }).join(''));
  }
  return variants;
}
