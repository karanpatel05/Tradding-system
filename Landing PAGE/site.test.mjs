import assert from "node:assert/strict";
import { existsSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { build } from "./build.mjs";
import { problems, textProblems } from "./check.mjs";
import { fill } from "./content.mjs";
import { serve } from "./open.mjs";
import { dashboardAddress } from "./src/panel.js";

const repo = fileURLToPath(new URL("..", import.meta.url));
const source = readFileSync(join(repo, "Landing PAGE/src/index.html"), "utf8");

test("the page builds and nothing private is in it", () => {
  const out = join(mkdtempSync(join(tmpdir(), "site-")), "dist");
  try {
    build(out);
    assert.deepEqual(problems(out), []);
    assert.ok(readdirSync(out).includes("index.html"));
  } finally {
    rmSync(join(out, ".."), { recursive: true, force: true });
  }
});

test("the check catches what must never be published", () => {
  const bad = {
    "an IP address": ["192.168.1.20", "http://10.0.0.5/", "100.101.102.103"],
    "a local host name": ["localhost", "my-mac.local", "box.tail1234.ts.net"],
    "a host with a port": ["mymac:8765"],
    "a path on someone's computer": ["/Users/someone/app"],
    "an email address": ["someone@example.com"],
    "a key or token": ["PK" + "A1B2C3D4E5F6G7H8I9", "ghp_" + "a".repeat(36), "0123456789abcdef".repeat(2)],
    "a secret's name": ["ALPACA_SECRET_KEY"],
    "a private key": ["-----BEGIN PRIVATE KEY-----"],
    "a money figure": ["$1,234", "$9"],
    "a link that isn't to this repo": ["https://fonts.googleapis.com/x", "https://github.com/someone/else", "https://github.com/karanpatel05/another", "wss://x.example/"],
  };
  for (const [what, samples] of Object.entries(bad)) {
    for (const text of samples) {
      assert.ok(textProblems("a.css", ` ${text} `).some((p) => p.includes(what)), `${what}: ${text}`);
    }
  }
  // In the words on the page. Styles and drawings are full of harmless numbers.
  for (const [what, text] of [["an amount in a currency", "USD 1,234.56"], ["a large number", "Balance 48,213.55"], ["a percentage", "+12.4%"], ["a percentage", "up 7 %"], ["something like an account id", "PA1AAAA0BBBB"], ["a long number", "123456789"], ["an amount in a currency", "500 dollars"]]) {
    assert.ok(textProblems("index.html", `<p>${text}</p>`).some((p) => p.includes(what)), text);
    assert.ok(textProblems("index.html", `<svg aria-label="${text}"></svg>`).some((p) => p.includes(what)), "in a label: " + text);
  }
  assert.ok(textProblems("a.js", "fetch('/x')").length, "a network call");
  assert.ok(textProblems("index.html", "<p onclick=x>").length, "an inline script and no content policy");
  assert.deepEqual(textProblems("a.css", "a { color: #0a1a21; } /* 9:30 am, $0.31 */"), []);
});

test("every link to the code points at a file that exists", () => {
  const links = [...source.matchAll(/kesha-capitals\/blob\/main\/([^"#]+)"/g)].map((m) => m[1]);
  assert.ok(links.length >= 8);
  for (const path of links) assert.ok(existsSync(join(repo, path)), path);
});

test("the page makes no claims it shouldn't", () => {
  const words = source.replace(/<[^>]+>/g, " ");
  assert.doesNotMatch(words, /profit|\breturns?\b|guarantee|\bclients?\b|testimonial|invest with|our fund|win rate/i);
  assert.equal(words.match(/A personal software project\. Not investment advice, and not open to the public\./g).length, 2);
  assert.match(words, /Sample data/);
});

test("the owner's name and the real-money line, and each can be switched off", () => {
  const page = fill(source);
  assert.equal(page.split('Built by <a href="https://github.com/karanpatel05">Karan Patel</a>.').length - 1, 2, "near the top and in the footer");
  assert.match(page, /It trades real money, in its owner's own account\.<\/p>\s*<p class="small">A personal software project\. Not investment advice, and not open to the public\./);
  const plain = fill(source, { owner: null, realMoney: false });
  assert.doesNotMatch(plain, /Built by|real money|{{/);
  assert.match(fill(source, { owner: { name: "A <b>", url: "https://github.com/karanpatel05" } }), />A &#60;b&#62;</);
});

test("Log in opens only a plain http(s) address", () => {
  assert.equal(dashboardAddress(" https://app.example/path?x=1#y "), "https://app.example/");
  assert.equal(dashboardAddress("http://app.example:8080"), "http://app.example:8080/");
  for (const bad of ["", null, "app.example", "app.example:8080", "javascript:alert(1)", "data:text/html,x", "https://name:pass@app.example", "http://", "//app.example", "ftp://app.example"]) {
    assert.equal(dashboardAddress(bad), null, String(bad));
  }
});

const flows = join(repo, ".github/workflows");

test("the page stands alone: nothing here comes from the app", () => {
  const here = join(repo, "Landing PAGE");
  for (const file of readdirSync(here).filter((f) => f.endsWith(".mjs") && !f.endsWith(".test.mjs"))) {
    const code = readFileSync(join(here, file), "utf8");
    for (const [, from] of code.matchAll(/^import [^"]*"([^"]+)"/gm)) assert.match(from, /^(node:|\.\/)/, `${file}: ${from}`);
  }
});

test("opening it on this computer: the page and its files, and nothing outside its folder", async () => {
  const temp = mkdtempSync(join(tmpdir(), "site-"));
  const server = serve(build(join(temp, "dist")));
  try {
    writeFileSync(join(temp, "secret.txt"), "no");
    await new Promise((done) => server.listen(0, "127.0.0.1", done));
    const at = `http://127.0.0.1:${server.address().port}`;
    const home = await fetch(at + "/");
    assert.equal(home.status, 200);
    assert.match(await home.text(), /Automated trading that checks first/);
    for (const path of ["/style.css", "/panel.js", "/fonts/geist-latin.woff2"]) assert.equal((await fetch(at + path)).status, 200, path);
    for (const path of ["/%2e%2e/secret.txt", "/..%2fsecret.txt", "/fonts", "/nothing", "/%00", "/%zz"]) assert.equal((await fetch(at + path)).status, 404, path);
    assert.equal((await fetch(at + "/", { method: "POST" })).status, 405);
  } finally {
    server.close();
    rmSync(temp, { recursive: true, force: true });
  }
});

test("no workflow can publish the page on a merge", () => {
  for (const file of readdirSync(flows)) {
    if (file !== "site.yml") assert.doesNotMatch(readFileSync(join(flows, file), "utf8"), /deploy-pages|pages: write/, file);
  }
});

test("the page's own workflow publishes only by hand, with the word typed in", { skip: !existsSync(join(flows, "site.yml")) && "no site.yml yet" }, () => {
  const flow = readFileSync(join(flows, "site.yml"), "utf8");
  const on = flow.slice(flow.indexOf("\non:"), flow.indexOf("\npermissions:"));
  assert.doesNotMatch(on, /push:|schedule:|workflow_run:|release:|pull_request_target:/);
  assert.match(flow, /if: github\.event_name == 'workflow_dispatch' && inputs\.confirm == 'publish' && github\.ref == 'refs\/heads\/main'/);
});
