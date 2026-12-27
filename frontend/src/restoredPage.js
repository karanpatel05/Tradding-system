// Back or Forward can bring a page back exactly as it was left, account figures and all,
// even after a logout or an expired login. So the dashboard blanks itself as it is left,
// and when it is brought back it loads again, which checks the session first. The browser
// keeps the blanked version, so the old figures aren't drawn while it loads.
export function guardRestoredPage(win = window) {
  win.addEventListener("pagehide", () => {
    win.document.documentElement.style.visibility = "hidden";
  });
  win.addEventListener("pageshow", (e) => {
    if (e.persisted) win.location.reload();
  });
}
