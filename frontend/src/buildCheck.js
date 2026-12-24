// Is this tab running an older build than the server now serves? After a restart with
// a new build, an open tab keeps its old JavaScript until reloaded. Vite names the entry
// bundle by content hash (/assets/index-<hash>.js), so comparing that file name between
// this page and a fresh index.html tells whether they differ.

// The entry bundle's path in an index.html: the first module script under /assets/, with
// its attributes in any order. Null when there is none (e.g. the dev server's /src/main.jsx).
export function entryFromHtml(html) {
  for (const [, attrs] of String(html || "").matchAll(/<script\b([^>]*)>/gi)) {
    if (!/\btype=["']module["']/i.test(attrs)) continue;
    const src = /\bsrc=["']([^"']+)["']/i.exec(attrs)?.[1];
    if (src && /\/assets\/[^/]+\.js$/.test(src)) return new URL(src, "http://x").pathname;
  }
  return null;
}

// The entry bundle this page was loaded with, or null when not a built page.
export function currentEntry(doc = globalThis.document) {
  const el = doc?.querySelector?.('script[type="module"][src*="/assets/"]');
  if (!el) return null;
  try {
    return new URL(el.getAttribute("src"), "http://x").pathname;
  } catch {
    return null;
  }
}

// Stale only when both are known and differ: an unreadable page never nags.
export function isStale(current, served) {
  return Boolean(current && served && current !== served);
}
