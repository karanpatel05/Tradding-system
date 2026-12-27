// Opens the landing page in the browser, on this Mac only: node "Landing PAGE/open.mjs"
// It builds the page first, with the privacy check, and needs nothing from the app.
// Press Ctrl+C to stop.
import { spawn } from "node:child_process";
import { createReadStream, statSync } from "node:fs";
import { createServer } from "node:http";
import { extname, join, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "./build.mjs";

const TYPES = { ".html": "text/html; charset=utf-8", ".css": "text/css", ".js": "text/javascript", ".png": "image/png", ".woff2": "font/woff2", ".txt": "text/plain; charset=utf-8" };

// Only files inside `folder`, and only reading them.
export function serve(folder) {
  const root = resolve(folder);
  return createServer((req, res) => {
    const refuse = (code) => res.writeHead(code).end();
    if (req.method !== "GET" && req.method !== "HEAD") return refuse(405);
    let file;
    try {
      const path = decodeURIComponent(new URL(req.url, "http://localhost").pathname);
      file = resolve(join(root, path.endsWith("/") ? path + "index.html" : path));
      if (!file.startsWith(root + sep) || !statSync(file).isFile()) return refuse(404);
    } catch {
      return refuse(404);
    }
    res.writeHead(200, { "Content-Type": TYPES[extname(file)] || "application/octet-stream", "Cache-Control": "no-store" });
    if (req.method === "HEAD") return res.end();
    return createReadStream(file).pipe(res);
  });
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const server = serve(build());
  // The usual port, so an address saved on the page is still there next time; any free one
  // if it's taken. 127.0.0.1: nobody else on the network can open it.
  server.once("error", () => server.listen(0, "127.0.0.1"));
  server.on("listening", () => {
    const url = `http://127.0.0.1:${server.address().port}/`;
    console.log(`The landing page is at ${url}\nPress Ctrl+C to stop.`);
    spawn("open", [url], { stdio: "ignore" }).on("error", () => {});
  });
  server.listen(4180, "127.0.0.1");
}
