# The public page

A static page that shows the project. It never talks to the app, and loads only its own files.

- **Build:** `node site/build.mjs` writes `site/dist`. It needs no packages.
- **Test:** `node --test site/*.test.mjs`
- **The owner's choices:** `OWNER` (name and link) and `SAYS_REAL_MONEY`, at the top of `build.mjs`. Both are on.
- **Nothing private:** `check.mjs` runs on every build, and stops it if it finds a private address, a key, an
  email address, a money figure other than the sample trade's, or a link other than this
  repo and its owner's profile.
- **Log in:** the page doesn't know the dashboard's address. Its owner can save it in their own browser.
- **Publishing:** nothing publishes it yet, and GitHub Pages is off. The workflow comes in its own PR: it will run
  the tests on pull requests, and publish only when someone starts it by hand on `main` and types `publish`.
