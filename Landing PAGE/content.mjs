// The words on the page that are the owner's choice. build.mjs fills them in.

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
