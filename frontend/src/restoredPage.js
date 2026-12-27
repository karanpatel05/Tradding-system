// Back or Forward can bring a page back exactly as it was left, account figures and all,
// even after a logout or an expired login. So the dashboard blanks itself as it is left.
// If that same page is ever in front of someone again, it stays blank and loads again,
// which checks the session: then the dashboard with Emergency stop, or the login.
//
// It is never simply un-hidden, because a restored page may be shown before the browser
// says it was restored. Switching apps or tabs doesn't leave the page, so nothing happens.
const RETRY_MS = 5000;

export function guardRestoredPage(win = window) {
  let left = false;
  let reloadedAt = null;

  win.addEventListener("pagehide", () => {
    left = true;
    win.document.documentElement.style.visibility = "hidden";
  });

  const shownAgain = () => {
    if (!left) return;
    // One reload, however many events come. A later showing may try again, so a reload that
    // was stopped halfway doesn't leave the page blank for good.
    const now = win.performance.now();
    if (reloadedAt !== null && now - reloadedAt < RETRY_MS) return;
    reloadedAt = now;
    win.location.reload();
  };
  win.addEventListener("pageshow", shownAgain);
  win.addEventListener("focus", shownAgain);
  win.document.addEventListener("visibilitychange", () => {
    if (win.document.visibilityState === "visible") shownAgain();
  });
}
