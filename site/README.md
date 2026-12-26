# The landing page

One page, used twice from the same files:

- **In the app**, at its main address (`frontend/src/landing.js`). Log in goes to `/dashboard`.
- **A public copy**, built here. It never talks to the app, and loads only its own files.

- **Build:** `node site/build.mjs` writes `site/dist`. It needs no packages.
- **Test:** `node --test site/*.test.mjs`. The frontend's tests run them too.
- **The owner's choices:** `OWNER` (name and link) and `SAYS_REAL_MONEY`, in `content.mjs`. Both are on.
- **Nothing private:** `check.mjs` runs on every build, and stops it if it finds a private address, a key, an
  email address, a money figure other than the sample trade's, or a link other than this
  repo and its owner's profile.
- **Log in (public copy):** the page doesn't know the dashboard's address. Its owner can save it in their own browser.
- **Publishing:** merging never publishes. Someone runs the "Public page" workflow on `main` and types `publish`.
  GitHub Pages is off until the owner turns it on, and publishing needs the owner's OK each time.
