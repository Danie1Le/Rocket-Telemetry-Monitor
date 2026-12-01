// How the page writes numbers and times, shared by the live view and the RECORDED panels.

/** Four significant digits: the page's readings, limits, peaks and ranges. */
export const fourDigits = new Intl.NumberFormat("en-US", { maximumSignificantDigits: 4 });

/** A whole number with thousands separators. */
export const count = new Intl.NumberFormat("en-US");

/** Flight time as the page shows it: `T+48.0 s`. */
export const tPlus = (ms: number) => `T+${(ms / 1000).toFixed(1)} s`;

/** A duration in seconds to 0.1 s: `1.1 s`. */
export const seconds = (s: number) => `${s.toFixed(1)} s`;
