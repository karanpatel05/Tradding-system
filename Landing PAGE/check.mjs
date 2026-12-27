// What must never be on the public page: private addresses, keys, personal details, real
// figures, or anything loaded from or sent to another site. Runs on every build.
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";

const OWNER = "https://github.com/karanpatel05"; // the profile, and the repo under it
const REPO = OWNER + "/kesha-capitals";
const TEXT = /\.(html|css|js|txt)$/;
const BINARY = /\.(woff2|png)$/;
// The only dollar figures: the made-up trade in the sample dashboard.
const SAMPLE_DOLLARS = new Set(["$0.31", "$0.08"]);

const BANNED = [
  ["an IP address", /(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])/],
  ["an IPv6 address", /\[[0-9a-f:]*:[0-9a-f:]+\]/i],
  ["a local host name", /\blocalhost\b|\b[\w-]+\.(?:local|lan|internal|home|intranet|ts\.net|arpa)\b/i],
  ["a host with a port", /\b[a-z][\w.-]*:\d{2,5}\b(?=[/"'\s]|$)/i],
  ["a path on someone's computer", /\/Users\/|\/home\/|C:\\/],
  ["an email address", /[\w.+-]+@[\w-]+\.[a-z]{2,}/i],
  ["a private key", /-----BEGIN/],
  ["a key or token", /\b(?:AKIA|ASIA|PK|AK|CK)[A-Z0-9]{16,}\b|\bgh[pousr]_\w{20,}|\bsk-[\w-]{16,}|\beyJ[\w-]{10,}\.|\b[0-9a-f]{32,}\b/],
  ["a secret's name", /\b(?:APCA|ALPACA|TASTYTRADE|TT)_[A-Z_]+|X-Monitor-Token/],
];
// Figures and ids in the words people see. Written numbers need a reason to be here.
const WRITTEN = [
  ["a percentage", /[+−-]?\d[\d,.]*\s?%/g],
  ["a large number", /\b\d{1,3}(?:,\d{3})+(?:\.\d+)?\b/g],
  ["an amount in a currency", /\b(?:USD|EUR|GBP|CAD)\s?[\d,.]+|\b[\d,.]+\s?(?:USD|EUR|GBP|CAD|dollars|euros|pounds)\b/gi],
  ["a long number", /(?<![\d.])\d{7,}(?![\d.])/g],
  ["something like an account id", /\b(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{8,}\b/g],
];
const ALLOWED = new Set(["2,000"]); // "More than 2,000 automated tests"
const WORDS_IN = /\b(?:aria-label|title|alt|content|value|placeholder)="([^"]*)"/g;
const NO_NETWORK = /\bfetch\s*\(|XMLHttpRequest|WebSocket|EventSource|sendBeacon|\bimport\s*\(|\beval\s*\(/;

export function textProblems(name, text) {
  // Font licences carry their authors' own links and addresses.
  if (/(^|\/)OFL-[\w-]+\.txt$/.test(name)) return [];
  const found = [];
  const say = (what, hit) => found.push(`${name}: ${what}${hit ? ` (${String(hit).slice(0, 60)})` : ""}`);
  for (const [what, pattern] of BANNED) {
    const hit = pattern.exec(text);
    if (hit) say(what, hit[0]);
  }
  for (const [url] of text.matchAll(/\b(?:https?|wss?):\/\/[\w[][^\s"'<>)]*/g)) {
    if (url !== OWNER && url !== REPO && !url.startsWith(REPO + "/blob/main/")) say("a link that isn't to this repo or its owner", url);
  }
  if (/["'(=]\s*\/\/[\w[]/.test(text)) say("a link without http(s)");
  for (const [amount] of text.matchAll(/[$€£]\s?\d[\d,.]*\d|[$€£]\d/g)) {
    if (!SAMPLE_DOLLARS.has(amount)) say("a money figure that isn't the sample's", amount);
  }
  if (name.endsWith(".js") && NO_NETWORK.test(text)) say("a network call or loaded code");
  if (name.endsWith(".html")) {
    const words = [text.replace(/<(style|script)\b[\s\S]*?<\/\1>/g, " ").replace(/<[^>]*>/g, " "), ...[...text.matchAll(WORDS_IN)].map((m) => m[1])].join(" \n ");
    for (const [what, pattern] of WRITTEN) {
      for (const [hit] of words.matchAll(pattern)) if (!ALLOWED.has(hit.trim())) say(what, hit.trim());
    }
    if (!text.includes("default-src 'none'")) say("no content policy");
    if (/<script(?![^>]*\bsrc=)|\son\w+=|javascript:/i.test(text)) say("a script inside the page");
    if (/{{[\w-]+}}/.test(text)) say("a line that wasn't filled in");
  }
  return found;
}

export function problems(folder) {
  const found = [];
  const walk = (dir) => {
    for (const entry of readdirSync(dir)) {
      const path = join(dir, entry);
      const name = relative(folder, path);
      if (statSync(path).isDirectory()) walk(path);
      else if (TEXT.test(entry)) found.push(...textProblems(name, readFileSync(path, "utf8")));
      else if (!BINARY.test(entry)) found.push(`${name}: a file type the page doesn't use`);
    }
  };
  walk(folder);
  return found;
}
