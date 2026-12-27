// The login screen: each message renders, it says nothing about the account or the market,
// and the dashboard's code isn't part of what the page loads first.
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));

// Every file main.jsx reaches through plain imports; import("…") is left out.
function firstLoad(file, seen = new Set()) {
  if (seen.has(file)) return seen;
  seen.add(file);
  if (!/\.jsx?$/.test(file)) return seen;
  for (const [, path] of readFileSync(file, "utf8").matchAll(/^(?:import|export)\s+(?:[\w$*{},\s]+?\s+from\s+)?["'](\.[^"']+)["']/gm)) {
    const next = resolve(dirname(file), path);
    assert.ok(existsSync(next), next);
    firstLoad(next, seen);
  }
  return seen;
}

test("the dashboard isn't loaded before the session check", () => {
  const files = [...firstLoad(resolve(root, "src/main.jsx"))].map((f) => f.slice(root.length));
  assert.ok(files.includes("src/components/LoginScreen.jsx"), "the walk works");
  for (const f of ["src/App.jsx", "src/Operator.jsx", "src/operator.css", "src/styles.css", "src/components/Dashboard.jsx"]) {
    assert.ok(!files.includes(f), f + " is in the first load");
  }
  assert.match(readFileSync(resolve(root, "src/components/LoadOperator.jsx"), "utf8"), /import\("\.\.\/Operator\.jsx"\)/);
});

test("no font or script comes from another site", () => {
  assert.doesNotMatch(readFileSync(resolve(root, "index.html"), "utf8"), /https?:\/\//);
});

test("the login screen renders", async (t) => {
  const vite = await createServer({
    root, logLevel: "error", appType: "custom",
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true, include: [] },
  });
  try {
    const React = (await import("react")).default;
    const { renderToString } = (await import("react-dom/server")).default;
    const login = await vite.ssrLoadModule("/src/components/LoginScreen.jsx");
    const html = (component, props) => renderToString(React.createElement(component, props)).replaceAll("<!-- -->", "");

    await t.test("the form works with a password manager and says nothing about the account or market", () => {
      const page = html(login.default, {});
      assert.match(page, /<input id="login-password" type="password" autoComplete="current-password"/);
      assert.match(page, /New York/);
      assert.match(page, /disabled="">Log in<\/button>/, "nothing typed yet");
      assert.doesNotMatch(page, /market|open|closed|paper|live|account|equity|\$/i);
    });
    await t.test("no password set, and a refused address", () => {
      assert.match(html(login.default, { noPassword: true }), /role="alert">No app password is set/);
      assert.match(html(login.default, { originRefused: true }), /role="alert">This address isn&#x27;t allowed to log in/);
    });
    await t.test("an unfinished logout, and a message with a button", () => {
      assert.match(html(login.LogoutUnfinished, { onRetry() {} }), /Logout didn&#x27;t finish.*may still be active on the server.*Try logging out again/s);
      assert.match(html(login.LoginNotice, { title: "Can't reach the app", action: "Try again", hollow: true }), /login-line hollow/);
    });
    await t.test("the dashboard is only a loading message until its code arrives", async () => {
      const { default: LoadOperator } = await vite.ssrLoadModule("/src/components/LoadOperator.jsx");
      assert.match(html(LoadOperator, { load: () => new Promise(() => {}) }), /Loading…/);
    });
  } finally {
    await vite.close();
  }
});
