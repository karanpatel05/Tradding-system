// Builds the public page into its own dist folder: node "Landing PAGE/build.mjs"
// It copies src/, fills in the owner's lines (content.mjs), then checks the result and refuses to
// finish if anything private is in it.
import { cpSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { problems } from "./check.mjs";
import { fill } from "./content.mjs";

const here = (path) => fileURLToPath(new URL(path, import.meta.url));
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
