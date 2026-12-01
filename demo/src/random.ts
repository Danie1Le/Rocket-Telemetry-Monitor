/**
 * A seeded source of uniform numbers in [0, 1): the same seed always gives the same sequence.
 *
 * It plays the role of Python's random.Random(seed) in the simulator, but not its numbers: the
 * golden tests feed the TypeScript Rules Batches made by the Python simulator (ADR 0002).
 * FNV-1a hashes the seed string into the state of a mulberry32 generator.
 */
export function seededRandom(seed: string): () => number {
  let state = 0x811c9dc5;
  for (let i = 0; i < seed.length; i++) state = Math.imul(state ^ seed.charCodeAt(i), 0x01000193);
  return () => {
    state = (state + 0x6d2b79f5) | 0;
    let t = Math.imul(state ^ (state >>> 15), 1 | state);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 2 ** 32;
  };
}
