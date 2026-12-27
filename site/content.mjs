// What both copies of the landing page share: the app's front page (frontend/src/landing.js)
// and the public one (build.mjs). They are made from the same src/index.html and style.css,
// so they can't drift apart. No imports here: this also runs in the browser.

// The owner's two choices (Karan's, 2026-12-26). null or false leaves the line out.
export const OWNER = { name: "Karan Patel", url: "https://github.com/karanpatel05" };
export const SAYS_REAL_MONEY = true;

const escape = (text) => text.replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);

export function fill(html, { owner = OWNER, realMoney = SAYS_REAL_MONEY } = {}) {
  const by = owner ? `Built by <a href="${escape(owner.url)}">${escape(owner.name)}</a>.` : "";
  return html
    .replace("{{owner}}", by && `<p class="small">${by}</p>`)
    .replace(" {{footer-owner}}", by && " " + by)
    .replace("{{money}}", realMoney ? '<p class="small">It trades real money, in its owner\'s own account.</p>' : "");
}

// The page's body for the app's own front page: without the public copy's saved-address
// panel, and with Log in going straight to the dashboard's address, which asks for the
// password when it's needed.
export function appPage(html, dashboard) {
  const body = fill(html).match(/<body>([\s\S]*)<\/body>/)[1];
  return body
    .replace(/<!-- public copy only -->[\s\S]*?<!-- end -->/g, "")
    .replace(/(<a [^>]*id="login"[^>]*href=")[^"]*"/, `$1${dashboard}"`);
}
