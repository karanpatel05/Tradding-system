// Builds the public page into site/dist: node site/build.mjs
// It copies src/, fills in the two lines below, then checks the result and refuses to
// finish if anything private is in it.
import { cpSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { problems } from "./check.mjs";

// The owner's two choices (Karan's, 2026-12-26). null or false leaves the line out.
export const OWNER = { name: "Karan Patel", url: "https://github.com/karanpatel05" };
export const SAYS_REAL_MONEY = true;

const here = (path) => fileURLToPath(new URL(path, import.meta.url));
const escape = (text) => text.replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);

export function fill(html, { owner = OWNER, realMoney = SAYS_REAL_MONEY } = {}) {
  const by = owner ? `Built by <a href="${escape(owner.url)}">${escape(owner.name)}</a>.` : "";
  return html
    .replace("{{owner}}", by && `<p class="small">${by}</p>`)
    .replace(" {{footer-owner}}", by && " " + by)
    .replace("{{money}}", realMoney ? '<p class="small">It trades real money, in its owner\'s own account.</p>' : "");
}

export function build(out = here("dist")) {
  rmSync(out, { recursive: true, force: true });
  cpSync(here("src"), out, { recursive: true });
  const page = `${out}/index.html`;
  writeFileSync(page, fill(readFileSync(page, "utf8")));
  const found = problems(out);
  if (found.length) {
    rmSync(out, { recursive: true, force: true });
    throw new Error("Not built. The page has something private or unexpected:\n" + found.join("\n"));
  }
  return out;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) console.log("Built", build());
