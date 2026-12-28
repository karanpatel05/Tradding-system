// When the page may try the live-price stream again. One state for the whole tab, so
// several charts, or a change of page, never add tries of their own. The waits are the
// server's own ones, up to a minute.
export const WAITS_S = [1, 2, 5, 10, 20, 30, 60];

export function createFeedRetry(now = () => Date.now()) {
  let failures = 0;
  let nextAt = 0;
  let since = null; // when prices were first missing
  return {
    failed() {
      // Several streams that drop together are one failure.
      if (now() < nextAt) return;
      since ??= now();
      nextAt = now() + WAITS_S[Math.min(failures, WAITS_S.length - 1)] * 1000;
      failures += 1;
    },
    // Only once prices really come: "connected" alone may drop again at once.
    worked() {
      failures = 0;
      nextAt = 0;
      since = null;
    },
    waitMs: () => Math.max(0, nextAt - now()),
    failing: () => failures > 0,
    // One short drop isn't worth a notice.
    downSince: () => (failures > 1 ? since : null),
  };
}
